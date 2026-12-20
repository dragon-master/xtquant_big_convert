# coding: utf-8
"""#408: pipe deployments get real server->client event push.

Before this, a pipe bridge answered RPCs but pushed nothing: exec events
went to a NullQuotePushChannel and the client synthesized callbacks by
polling (#372). The dedicated events pipe carries one direction (server
writes, clients read), so order/trade/order_error/cancel_error and
whole-quote frames now ride it natively.

These tests run real named pipes on this Windows host -- no mock sockets:
the publisher accepts genuine CreateFile connections and the subscriber
loops genuine ReadFile calls, which is exactly the deployment topology.
"""
import json
import os
import sys
import threading
import time
import unittest

import pytest

# Real Windows named pipes: CreateNamedPipeW/CreateFileW do not exist off
# Windows, so the E2E file skips cleanly there (contributors run macOS/Linux).
pytestmark = pytest.mark.skipif(os.name != "nt", reason="named pipes are Windows-only")


ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "src"))

from bigqmt_signal_trader.transports.pipe_push_channel import (  # noqa: E402
    PipeQuotePushChannel,
    pipe_events_path,
)


def _paths():
    return pipe_events_path("bigqmt_rpc_test_%d" % os.getpid(), "acct")


def _pair(path=None):
    path = path or _paths()
    server = PipeQuotePushChannel(bind_address=path)
    server.start_publisher()
    client = PipeQuotePushChannel(connect_address=path)
    return server, client


class PipePushChannelTest(unittest.TestCase):

    def test_roundtrip_and_topic_filter(self):
        server, client = _pair()
        received = []
        done = threading.Event()

        def on_msg(topic, data):
            received.append((topic, data))
            done.set()

        client.start_subscriber(["exec:order"], on_msg)
        try:
            deadline = time.time() + 3.0
            while time.time() < deadline and server.publisher_subscriber_count() < 1:
                time.sleep(0.05)
            server.publish("exec:order", {"order_sys_id": "S1"})
            server.publish("exec:trade", {"trade_id": "T1"})  # filtered out
            self.assertTrue(done.wait(2.0), "subscriber did not receive the exec:order push")
        finally:
            client.stop()
            server.stop()

        self.assertEqual(received, [("exec:order", {"order_sys_id": "S1"})])

    def test_fanout_to_two_subscribers(self):
        server, client_a = _pair()
        client_b = PipeQuotePushChannel(connect_address=client_a.connect_address)
        got_a, got_b = [], []
        done = threading.Event()
        done2 = threading.Event()
        client_a.start_subscriber(["q"], lambda t, d: (got_a.append(d), done.set()))
        client_b.start_subscriber(["q"], lambda t, d: (got_b.append(d), done2.set()))
        try:
            deadline = time.time() + 3.0
            while time.time() < deadline and server.publisher_subscriber_count() < 2:
                time.sleep(0.05)
            self.assertEqual(server.publisher_subscriber_count(), 2)
            server.publish("q", {"n": 1})
            self.assertTrue(done.wait(2.0) and done2.wait(2.0),
                            "both subscribers must receive the frame")
        finally:
            client_a.stop()
            client_b.stop()
            server.stop()
        self.assertEqual(got_a, [{"n": 1}])
        self.assertEqual(got_b, [{"n": 1}])

    def test_publish_with_no_subscribers_is_a_noop(self):
        from unittest import mock

        path = _paths()
        server = PipeQuotePushChannel(bind_address=path)
        server.start_publisher()
        try:
            # No subscriber at all: pub/sub semantics -- dropped before json.dumps.
            with mock.patch(
                "bigqmt_signal_trader.transports.pipe_push_channel.json.dumps",
                side_effect=AssertionError("must not serialize when nobody subscribes"),
            ):
                server.publish("exec:order", {"order_sys_id": "S1"})
                server.publish("SH,SZ", {"000001.SZ": {"lastPrice": 10.5}})
        finally:
            server.stop()

    def test_subscriber_reconnects_after_server_restart(self):
        path = _paths()
        server = PipeQuotePushChannel(bind_address=path)
        server.start_publisher()
        client = PipeQuotePushChannel(connect_address=path)
        received = []
        client.start_subscriber(["q"], lambda t, d: received.append(d))
        try:
            deadline = time.time() + 3.0
            while time.time() < deadline and server.publisher_subscriber_count() < 1:
                time.sleep(0.05)
            server.publish("q", {"n": 1})
            server.stop()

            server2 = PipeQuotePushChannel(bind_address=path)
            server2.start_publisher()
            try:
                deadline = time.time() + 3.0
                while time.time() < deadline and server2.publisher_subscriber_count() < 1:
                    time.sleep(0.05)
                server2.publish("q", {"n": 2})
                deadline = time.time() + 2.0
                while time.time() < deadline and len(received) < 2:
                    time.sleep(0.05)
            finally:
                server2.stop()
        finally:
            client.stop()

        self.assertEqual(received, [{"n": 1}, {"n": 2}])

    def test_large_frame_survives_the_buffer(self):
        # A whole-quote snapshot frame is far larger than one ReadFile chunk:
        # the ERROR_MORE_DATA assembly must put it back together.
        server, client = _pair()
        received = []
        done = threading.Event()

        def on_msg(topic, data):
            received.append(data)
            done.set()

        client.start_subscriber(["big"], on_msg)
        try:
            deadline = time.time() + 3.0
            while time.time() < deadline and server.publisher_subscriber_count() < 1:
                time.sleep(0.05)
            big = {"codes": ["%06d.SH" % i for i in range(20000)],
                   "blob": "x" * (3 * 1024 * 1024)}
            server.publish("big", big)
            self.assertTrue(done.wait(5.0), "large frame did not arrive")
        finally:
            client.stop()
            server.stop()
        self.assertEqual(received[0]["blob"], "x" * (3 * 1024 * 1024))
        self.assertEqual(len(received[0]["codes"]), 20000)

    def test_stop_start_subscriber_lifecycle(self):
        # #403 lifecycle, pipe edition: stop + start with a changed topic set
        # leaves exactly one live subscriber and delivers to the new one.
        server, client = _pair()
        client.start_subscriber(["old"], lambda t, d: None)
        time.sleep(0.2)
        client.stop()
        received = []
        done = threading.Event()
        client.start_subscriber(["new"], lambda t, d: (received.append(d), done.set()))
        try:
            self.assertEqual(client.active_subscribers(), 1)
            # Wait for THIS subscriber to be connected: the publisher's count
            # includes not-yet-reaped stale handles from the old connection,
            # so it cannot say when the new one is on. The client side knows.
            deadline = time.time() + 3.0
            while time.time() < deadline and client._client_handle is None:
                time.sleep(0.05)
            time.sleep(0.2)  # let the accept loop register the handle
            server.publish("new", {"n": 1})
            self.assertTrue(done.wait(2.0), "the new subscriber must receive after re-start")
        finally:
            client.stop()
            server.stop()
        self.assertEqual(client.active_subscribers(), 0)
        self.assertEqual(received, [{"n": 1}])

    def test_pipe_events_path_derives_from_rpc_name(self):
        self.assertEqual(
            pipe_events_path("bigqmt_rpc", "888"),
            "\\\\.\\pipe\\bigqmt_rpc_events_888")
        self.assertEqual(
            pipe_events_path(None, ""),
            "\\\\.\\pipe\\bigqmt_rpc_events")

    def test_server_filters_topics_before_serialization_and_write(self):
        from unittest import mock

        server, exec_client = _pair()
        quote_client = PipeQuotePushChannel(connect_address=exec_client.connect_address)
        exec_msgs, quote_msgs = [], []
        exec_done, quote_done = threading.Event(), threading.Event()
        exec_raw_reads, quote_raw_reads = [], []

        orig_exec_read = exec_client._read_one_message
        orig_quote_read = quote_client._read_one_message

        def spy_exec_read(*args, **kwargs):
            raw = orig_exec_read(*args, **kwargs)
            if raw is not None:
                exec_raw_reads.append(raw)
            return raw

        def spy_quote_read(*args, **kwargs):
            raw = orig_quote_read(*args, **kwargs)
            if raw is not None:
                quote_raw_reads.append(raw)
            return raw

        exec_client._read_one_message = spy_exec_read
        quote_client._read_one_message = spy_quote_read

        exec_client.start_subscriber(
            ["exec:order", "exec:trade"],
            lambda t, d: (exec_msgs.append((t, d)), exec_done.set()),
        )
        quote_client.start_subscriber(
            ["SH,SZ"],
            lambda t, d: (quote_msgs.append((t, d)), quote_done.set()),
        )
        try:
            deadline = time.time() + 3.0
            while time.time() < deadline and server.publisher_subscriber_count() < 2:
                time.sleep(0.02)
            self.assertEqual(server.publisher_subscriber_count(), 2)
            self.assertEqual(
                sorted(server.publisher_subscriber_topics()),
                [("SH,SZ",), ("exec:order", "exec:trade")],
            )

            # Unmatched topic must not even call json.dumps on the server.
            with mock.patch(
                "bigqmt_signal_trader.transports.pipe_push_channel.json.dumps",
                side_effect=AssertionError("must skip serialization for unmatched topic"),
            ):
                server.publish("BJ", {"830799.BJ": {"lastPrice": 5.0}})

            # Quote frame goes ONLY to quote_client; exec_client sees zero wire reads.
            server.publish("SH,SZ", {"000001.SZ": {"lastPrice": 11.7}})
            self.assertTrue(quote_done.wait(2.0), "quote_client did not receive SH,SZ")

            # Exec frame goes ONLY to exec_client; quote_client sees zero extra wire reads.
            server.publish("exec:order", {"order_sys_id": "S9"})
            self.assertTrue(exec_done.wait(2.0), "exec_client did not receive exec:order")
            time.sleep(0.1)
        finally:
            exec_client.stop()
            quote_client.stop()
            server.stop()

        self.assertEqual(quote_msgs, [("SH,SZ", {"000001.SZ": {"lastPrice": 11.7}})])
        self.assertEqual(exec_msgs, [("exec:order", {"order_sys_id": "S9"})])
        self.assertEqual(len(quote_raw_reads), 1)
        self.assertEqual(len(exec_raw_reads), 1)

    def test_legacy_client_without_handshake_falls_back_to_wildcard(self):
        path = _paths()
        server = PipeQuotePushChannel(bind_address=path, handshake_timeout_seconds=0.05)
        server.start_publisher()
        client = PipeQuotePushChannel(connect_address=path)
        client._send_handshake = False  # emulate old client that never writes
        received = []
        done = threading.Event()
        client.start_subscriber(["exec:order"], lambda t, d: (received.append((t, d)), done.set()))
        try:
            deadline = time.time() + 3.0
            while time.time() < deadline and server.publisher_subscriber_count() < 1:
                time.sleep(0.02)
            self.assertEqual(server.publisher_subscriber_topics(), [()])
            server.publish("SH,SZ", {"000001.SZ": 1})
            server.publish("exec:order", {"order_sys_id": "LEGACY1"})
            self.assertTrue(done.wait(2.0), "legacy client did not receive exec:order")
        finally:
            client.stop()
            server.stop()
        self.assertEqual(received, [("exec:order", {"order_sys_id": "LEGACY1"})])

    def test_new_client_works_against_legacy_server_ignoring_handshake(self):
        path = _paths()
        server = PipeQuotePushChannel(bind_address=path)
        # Emulate an older server that never reads from the events pipe and
        # registers every handle as wildcard immediately.
        server._read_handshake_topics = lambda handle: (True, ())
        server.start_publisher()
        client = PipeQuotePushChannel(connect_address=path)
        received = []
        done = threading.Event()
        client.start_subscriber(["exec:order"], lambda t, d: (received.append((t, d)), done.set()))
        try:
            deadline = time.time() + 3.0
            while time.time() < deadline and server.publisher_subscriber_count() < 1:
                time.sleep(0.02)
            server.publish("SH,SZ", {"000001.SZ": 1})  # filtered locally by client
            server.publish("exec:order", {"order_sys_id": "L1"})
            self.assertTrue(done.wait(2.0), "new client failed against legacy server")
        finally:
            client.stop()
            server.stop()
        self.assertEqual(received, [("exec:order", {"order_sys_id": "L1"})])

    def test_handshake_helpers_and_oversize_fallback(self):
        from bigqmt_signal_trader.transports.pipe_push_channel import (
            _encode_subscribe_handshake,
            _normalize_topics,
            _parse_subscribe_handshake,
            _topic_matches,
        )

        self.assertEqual(_normalize_topics(None), ())
        self.assertEqual(_normalize_topics([]), ())
        self.assertEqual(_normalize_topics(["", "exec:order"]), ())
        self.assertEqual(_normalize_topics(["b", "a", "a"]), ("a", "b"))

        self.assertTrue(_topic_matches("anything", ()))
        self.assertTrue(_topic_matches("exec:order", ("exec:",)))
        self.assertFalse(_topic_matches("SH,SZ", ("exec:",)))

        wire = _encode_subscribe_handshake(["exec:trade", "exec:order"])
        self.assertEqual(_parse_subscribe_handshake(wire), ("exec:order", "exec:trade"))
        self.assertIsNone(_parse_subscribe_handshake(b"not-json"))
        self.assertIsNone(_parse_subscribe_handshake(b'{"op": "other", "topics": []}'))
        self.assertIsNone(_parse_subscribe_handshake(b'{"op": "subscribe", "topics": "bad"}'))

        huge_topics = ["T%05d" % i for i in range(15000)]
        fallback_wire = _encode_subscribe_handshake(huge_topics)
        self.assertEqual(_parse_subscribe_handshake(fallback_wire), ())


if __name__ == "__main__":
    unittest.main()


class PipePushWiringTest(unittest.TestCase):
    """Both ends of the wire must pick the pipe channel (#408)."""

    def test_server_build_uses_pipe_channel_with_derived_path(self):
        from bigqmt_signal_trader.quote_subscription_manager import (
            build_quote_subscription_service,
        )

        class _Ctx(object):
            def subscribe_whole_quote(self, codes, callback=None):
                return 0

        manager, channel = build_quote_subscription_service(
            _Ctx(), transport_name="pipe", account_id="888",
            pipe_name="bigqmt_rpc")
        try:
            self.assertIsInstance(channel, PipeQuotePushChannel)
            self.assertEqual(channel.bind_address,
                             "\\\\.\\pipe\\bigqmt_rpc_events_888")
        finally:
            channel.stop()

    def test_client_build_uses_pipe_channel_with_derived_path(self):
        from bigqmt_signal_trader.xtquant_compat import _build_quote_push_channel

        client = type("C", (), {
            "transport_name": "pipe",
            "account_id": "888",
            "pipe_config": {"pipe_name": "bigqmt_rpc"},
        })()
        channel = _build_quote_push_channel(client)
        self.assertIsInstance(channel, PipeQuotePushChannel)
        self.assertEqual(channel.connect_address,
                         "\\\\.\\pipe\\bigqmt_rpc_events_888")

    def test_event_loop_routes_pipe_to_push_channel(self):
        from bigqmt_signal_trader.xtquant_compat import BigQmtXtTrader

        trader = BigQmtXtTrader.__new__(BigQmtXtTrader)
        trader.client = type("C", (), {"transport_name": "pipe"})()
        self.assertTrue(trader._exec_transport_uses_push_channel())

        trader.client = type("C", (), {"transport_name": "mysql"})()
        self.assertFalse(trader._exec_transport_uses_push_channel())

    def test_server_pipe_channel_serves_exec_events_end_to_end(self):
        """The exact #408 ask: a QMT-side exec event reaches the client."""
        from bigqmt_signal_trader.exec_events import (
            exec_topic, normalize_order_event,
        )

        server, client = _pair()
        received = []
        done = threading.Event()

        def on_msg(topic, data):
            received.append((topic, data))
            done.set()

        client.start_subscriber([exec_topic("order")], on_msg)
        try:
            deadline = time.time() + 3.0
            while time.time() < deadline and client._client_handle is None:
                time.sleep(0.05)
            time.sleep(0.2)

            class _Order(object):
                m_strAccountID = "acct"
                m_strInstrumentID = "600000"
                m_strExchangeID = "SH"
                m_strOrderSysID = "S1"
                m_strRemark = "probe"

            event = normalize_order_event(_Order(), "acct")
            # What the strategy's _publish_one does with a push-channel sink:
            server.publish(exec_topic("order"), event)
            self.assertTrue(done.wait(2.0), "exec event did not ride the pipe")
        finally:
            client.stop()
            server.stop()
        topic, data = received[0]
        self.assertEqual(topic, exec_topic("order"))
        self.assertEqual(data["order_sys_id"], "S1")
