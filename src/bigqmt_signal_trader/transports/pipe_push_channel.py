# coding: utf-8
"""Server->client event push over a dedicated named pipe (#408).

The RPC pipe (pipe_transport) is request/response with single-threaded I/O
per connection -- a WriteFile concurrent with a pending ReadFile blocks
forever on a synchronous handle. Interleaving server-initiated frames there
would break that serialization, so push gets its own pipe: upon connecting, a
client writes one small subscribe handshake frame declaring its topic prefixes
and then enters a pure ReadFile loop; the server reads that handshake before
registering the handle and only writes afterward, so no handle ever sees
concurrent read+write. Legacy clients that never write a handshake fall back
to wildcard subscription after a short timeout.

Same publish/subscriber interface as ZmqQuotePushChannel, so exec events
(order/trade/order_error/cancel_error) and whole-quote frames ride it
unchanged. The publisher filters handles by subscribed topic prefix before
serializing JSON (skipping serialization completely when no handle matches),
fan-outs each frame under that handle's write lock, and drops dead handles on
write failure. The subscriber loops a blocking ReadFile with reconnect, keeps
a local prefix filter as a safety net against older servers, and owns the same
per-subscriber stop Event as the zmq channel (#403): a join timeout can never
leak a zombie that a later start revives.
"""

import ctypes
import json
import threading
import time

from .pipe_transport import (
    _BUFFER_BYTES,
    _CONNECT_POLL_SECONDS,
    _kernel32,
    pipe_path,
    DEFAULT_PIPE_NAME,
    ERROR_BROKEN_PIPE,
    ERROR_FILE_NOT_FOUND,
    ERROR_INVALID_HANDLE,
    ERROR_MORE_DATA,
    ERROR_OPERATION_ABORTED,
    ERROR_PIPE_BUSY,
    ERROR_PIPE_CONNECTED,
    GENERIC_READ,
    GENERIC_WRITE,
    INVALID_HANDLE_VALUE,
    OPEN_EXISTING,
    PIPE_READMODE_MESSAGE,
    PIPE_TYPE_MESSAGE,
    PIPE_ACCESS_DUPLEX,
    PIPE_UNLIMITED_INSTANCES,
    PIPE_WAIT,
)


_HANDSHAKE_BUFFER_BYTES = 64 * 1024
_HANDSHAKE_POLL_SECONDS = 0.005
_DEFAULT_HANDSHAKE_TIMEOUT_SECONDS = 0.15


def pipe_events_path(name=DEFAULT_PIPE_NAME, account_id=""):
    """The event-push pipe path, derived from the RPC pipe name so both
    sides compute it from the same config block without discovery (#408)."""
    return pipe_path(str(name or DEFAULT_PIPE_NAME) + "_events", account_id)


def _normalize_topics(topics):
    """Normalize a topic filter iterable into a sorted tuple of non-empty
    prefixes. Empty tuple means wildcard (subscribe to every topic)."""
    if not topics:
        return ()
    out = []
    for item in topics:
        text = str(item)
        if text == "":
            return ()
        if text not in out:
            out.append(text)
    out.sort()
    return tuple(out)


def _topic_matches(topic, topics):
    """ZMQ-style prefix match; empty topics matches every topic."""
    if not topics:
        return True
    text = str(topic or "")
    return any(text.startswith(prefix) for prefix in topics)


def _encode_subscribe_handshake(topics):
    normalized = _normalize_topics(topics)
    payload = json.dumps(
        {"op": "subscribe", "topics": list(normalized)},
        ensure_ascii=False,
    ).encode("utf-8")
    if len(payload) > _HANDSHAKE_BUFFER_BYTES:
        # Guard against ever filling an old server's inbound buffer: fall back
        # to wildcard on the wire and let the client filter locally.
        return b'{"op": "subscribe", "topics": []}'
    return payload


def _parse_subscribe_handshake(raw):
    """Return normalized topic tuple from a handshake frame, or None if invalid."""
    try:
        message = json.loads(raw.decode("utf-8"))
    except Exception:
        return None
    if not isinstance(message, dict) or message.get("op") != "subscribe":
        return None
    raw_topics = message.get("topics")
    if not isinstance(raw_topics, list):
        return None
    return _normalize_topics(raw_topics)


def _encode_event_payload(topic, data):
    return json.dumps(
        {"topic": str(topic), "data": data},
        ensure_ascii=False, default=str).encode("utf-8")


class MultiAccountPipePushChannel(object):
    """Publish quotes to all accounts and execution events only to their owner."""

    def __init__(self, account_ids, pipe_name=None):
        self.channels = {}
        for account_id in account_ids:
            account_id = str(account_id)
            if account_id not in self.channels:
                self.channels[account_id] = PipeQuotePushChannel(
                    bind_address=pipe_events_path(pipe_name, account_id))
        self.bind_address = next(iter(self.channels.values())).bind_address

    def start_publisher(self):
        try:
            for channel in self.channels.values():
                channel.start_publisher()
        except Exception:
            self.stop()
            raise

    def publish(self, topic, data):
        if str(topic).startswith("exec:"):
            account_id = str(data.get("account_id") or "") if isinstance(data, dict) else ""
            channel = self.channels.get(account_id)
            if channel is not None:
                channel.publish(topic, data)
            return
        channels = list(self.channels.values())
        if channels and all(isinstance(ch, PipeQuotePushChannel) for ch in channels):
            active = []
            for ch in channels:
                items = ch._snapshot_subscribers(topic=topic)
                if items:
                    active.append((ch, items))
            if not active:
                return
            payload = _encode_event_payload(topic, data)
            for ch, items in active:
                ch._write_payload(payload, items)
            return
        for channel in channels:
            channel.publish(topic, data)

    def stop(self):
        for channel in self.channels.values():
            channel.stop()


class PipeQuotePushChannel(object):
    """Named-pipe push channel: bind_address publishes, connect_address subscribes."""

    def __init__(self, bind_address=None, connect_address=None,
                 print_prefix="[bigqmt_quote_push]",
                 handshake_timeout_seconds=_DEFAULT_HANDSHAKE_TIMEOUT_SECONDS):
        self.bind_address = bind_address
        self.connect_address = connect_address
        self.print_prefix = print_prefix
        self.handshake_timeout_seconds = float(handshake_timeout_seconds)
        self._running = False
        self._accept_thread = None
        self._sub_handles = {}
        self._sub_topics = {}
        self._pending_handles = set()
        self._handshake_threads = []
        self._sub_handles_lock = threading.Lock()
        self._sub_thread = None
        self._subscriber_stop = None
        self._stale_subscriber_threads = []
        self.subscriber_join_seconds = 1.0
        self._client_handle = None
        self._client_handle_lock = threading.Lock()
        self._send_handshake = True

    def _dll(self):
        return _kernel32()

    def _last_error(self):
        return ctypes.get_last_error()

    def _close_handle(self, handle):
        dll, _ = self._dll()
        try:
            dll.DisconnectNamedPipe(handle)
        except Exception:
            pass
        try:
            dll.CloseHandle(handle)
        except Exception:
            pass

    # -- server side -------------------------------------------------------
    def start_publisher(self):
        if not self.bind_address:
            raise ValueError("bind_address is required to start a publisher")
        self._running = True
        thread = threading.Thread(
            target=self._accept_loop, name="bigqmt-quote-push-pipe-accept")
        thread.daemon = True
        thread.start()
        self._accept_thread = thread

    def _accept_loop(self):
        dll, _ = self._dll()
        while self._running:
            # DUPLEX, not OUTBOUND: the client's SetNamedPipeHandleState
            # (message read mode) needs GENERIC_WRITE on its handle, and the
            # client optionally sends a single subscribe handshake frame right
            # after connecting before entering its pure-read loop.
            handle = dll.CreateNamedPipeW(
                self.bind_address, PIPE_ACCESS_DUPLEX,
                PIPE_TYPE_MESSAGE | PIPE_READMODE_MESSAGE | PIPE_WAIT,
                PIPE_UNLIMITED_INSTANCES, _BUFFER_BYTES, _BUFFER_BYTES, 0, None)
            if handle == INVALID_HANDLE_VALUE:
                if not self._running:
                    return
                time.sleep(_CONNECT_POLL_SECONDS)
                continue
            connected = dll.ConnectNamedPipe(handle, None)
            if not connected and self._last_error() != ERROR_PIPE_CONNECTED:
                try:
                    dll.CloseHandle(handle)
                except Exception:
                    pass
                continue
            with self._sub_handles_lock:
                if not self._running:
                    should_close = True
                else:
                    should_close = False
                    self._pending_handles.add(handle)
                    self._handshake_threads = [
                        t for t in self._handshake_threads if t.is_alive()
                    ]
                    thread = threading.Thread(
                        target=self._register_handle, args=(handle,),
                        name="bigqmt-quote-push-pipe-handshake")
                    thread.daemon = True
                    self._handshake_threads.append(thread)
            if should_close:
                try:
                    dll.CloseHandle(handle)
                except Exception:
                    pass
                return
            thread.start()

    def _read_handshake_topics(self, handle):
        """Wait briefly for a client subscribe handshake without blocking
        accept; returns (ok, topics). ok=False means the peer disconnected
        or the publisher stopped before registration."""
        dll, wintypes = self._dll()
        avail = wintypes.DWORD(0)
        deadline = time.monotonic() + max(0.0, self.handshake_timeout_seconds)
        while self._running:
            ok = dll.PeekNamedPipe(handle, None, 0, None,
                                   ctypes.byref(avail), None)
            if not ok:
                return False, ()
            if avail.value > 0:
                buf = ctypes.create_string_buffer(_HANDSHAKE_BUFFER_BYTES)
                raw = self._read_one_message(dll, wintypes, handle, buf)
                if raw is None:
                    return False, ()
                parsed = _parse_subscribe_handshake(raw)
                return True, (() if parsed is None else parsed)
            if time.monotonic() >= deadline:
                # Legacy client that never writes a handshake: fall back to
                # wildcard so older clients keep receiving all events.
                return True, ()
            time.sleep(_HANDSHAKE_POLL_SECONDS)
        return False, ()

    def _register_handle(self, handle):
        ok, topics = self._read_handshake_topics(handle)
        should_close = False
        with self._sub_handles_lock:
            if handle not in self._pending_handles:
                # stop() already reclaimed and closed this handle.
                return
            self._pending_handles.remove(handle)
            if ok and self._running:
                self._sub_handles[handle] = threading.Lock()
                self._sub_topics[handle] = topics
            else:
                should_close = True
        if should_close:
            self._close_handle(handle)

    def _snapshot_subscribers(self, topic=None):
        if not self._running:
            return []
        with self._sub_handles_lock:
            if topic is None:
                return list(self._sub_handles.items())
            topic_str = str(topic)
            return [
                (handle, lock)
                for handle, lock in self._sub_handles.items()
                if _topic_matches(topic_str, self._sub_topics.get(handle, ()))
            ]

    def _write_payload(self, payload, items=None):
        if items is None:
            items = self._snapshot_subscribers()
        if not items:
            return
        dll, wintypes = self._dll()
        dead = []
        for handle, lock in items:
            written = wintypes.DWORD()
            with lock:
                ok = dll.WriteFile(handle, payload, len(payload),
                                   ctypes.byref(written), None)
            if not ok:
                dead.append(handle)
        for handle in dead:
            self._drop_handle(handle)

    def publish(self, topic, data):
        items = self._snapshot_subscribers(topic=topic)
        if not items:
            return
        payload = _encode_event_payload(topic, data)
        self._write_payload(payload, items)

    def _drop_handle(self, handle):
        with self._sub_handles_lock:
            removed = self._sub_handles.pop(handle, None) is not None
            self._sub_topics.pop(handle, None)
            if not removed and handle in self._pending_handles:
                self._pending_handles.remove(handle)
                removed = True
        if removed:
            self._close_handle(handle)

    def publisher_subscriber_count(self):
        """Connected clients right now (diagnostic)."""
        with self._sub_handles_lock:
            return len(self._sub_handles)

    def publisher_subscriber_topics(self):
        """Topic filters registered per active subscriber (diagnostic)."""
        with self._sub_handles_lock:
            return [self._sub_topics.get(h, ()) for h in self._sub_handles]

    # -- client side -------------------------------------------------------
    def start_subscriber(self, topics, on_msg):
        if not self.connect_address:
            raise ValueError("connect_address is required to start a subscriber")
        # Self-contained, same lifecycle as the zmq channel (#403): never
        # rely on the caller to stop() first, and a join timeout means "still
        # in its callback", not "leaked".
        self._stop_subscriber()
        self._running = True
        stopped = self._subscriber_stop = threading.Event()
        self._sub_thread = threading.Thread(
            target=self._sub_loop,
            args=(_normalize_topics(topics), on_msg, stopped),
            name="bigqmt-quote-push-pipe-sub")
        self._sub_thread.daemon = True
        self._sub_thread.start()

    def _send_subscribe_handshake(self, dll, wintypes, handle, topics):
        if not self._send_handshake:
            return True
        payload = _encode_subscribe_handshake(topics)
        written = wintypes.DWORD()
        return bool(dll.WriteFile(
            handle, payload, len(payload), ctypes.byref(written), None))

    def _connect_client(self, stopped):
        dll, wintypes = self._dll()
        while not stopped.is_set():
            handle = dll.CreateFileW(self.connect_address,
                                     GENERIC_READ | GENERIC_WRITE,
                                     0, None, OPEN_EXISTING, 0, None)
            if handle != INVALID_HANDLE_VALUE:
                # The handle's read mode defaults to BYTE, where a message
                # larger than one ReadFile buffer comes back ok=TRUE in
                # buffer-sized slices and the JSON reassembly below decodes
                # each slice as its own (broken) event -- small frames work,
                # big frames vanish silently. MESSAGE mode is what surfaces
                # ERROR_MORE_DATA (the RPC pipe client sets it too).
                mode = wintypes.DWORD(PIPE_READMODE_MESSAGE)
                dll.SetNamedPipeHandleState(handle, ctypes.byref(mode), None, None)
                return handle
            err = self._last_error()
            if err == ERROR_PIPE_BUSY:
                dll.WaitNamedPipeW(self.connect_address, 200)
            else:
                # ERROR_FILE_NOT_FOUND: the publisher is not up (yet). Retry
                # at the same cadence as the RPC pipe's connect.
                time.sleep(_CONNECT_POLL_SECONDS)
        return None

    def _read_one_message(self, dll, wintypes, handle, buf):
        """One complete message, or None on close/abort (caller decides)."""
        read = wintypes.DWORD()
        chunks = []
        buf_size = len(buf)
        while True:
            ok = dll.ReadFile(handle, buf, buf_size,
                              ctypes.byref(read), None)
            if read.value:
                chunks.append(ctypes.string_at(buf, read.value))
            if ok:
                return b"".join(chunks)
            err = self._last_error()
            if err == ERROR_MORE_DATA:
                continue
            if err in (ERROR_OPERATION_ABORTED, ERROR_INVALID_HANDLE,
                       ERROR_BROKEN_PIPE):
                return None
            return None

    def _sub_loop(self, topics, on_msg, stopped):
        dll, wintypes = self._dll()
        buf = ctypes.create_string_buffer(_BUFFER_BYTES)
        try:
            while not stopped.is_set():
                handle = self._connect_client(stopped)
                if handle is None:
                    return
                with self._client_handle_lock:
                    self._client_handle = handle
                try:
                    if not self._send_subscribe_handshake(dll, wintypes, handle, topics):
                        continue
                    while not stopped.is_set():
                        raw = self._read_one_message(dll, wintypes, handle, buf)
                        if raw is None:
                            # Server restart (reconnect) or stop() (the loop
                            # condition exits).
                            break
                        try:
                            event = json.loads(raw.decode("utf-8"))
                        except Exception:
                            continue
                        topic = str(event.get("topic") or "")
                        if not _topic_matches(topic, topics):
                            continue
                        try:
                            on_msg(topic, event.get("data"))
                        except Exception as exc:
                            print("%s subscriber callback failed: %s"
                                  % (self.print_prefix, exc))
                finally:
                    with self._client_handle_lock:
                        if self._client_handle is handle:
                            self._client_handle = None
                    try:
                        dll.CloseHandle(handle)
                    except Exception:
                        pass
                if not stopped.is_set():
                    time.sleep(_CONNECT_POLL_SECONDS)
        except Exception:
            return

    def _stop_subscriber(self):
        event = self._subscriber_stop
        if event is not None:
            event.set()
        with self._client_handle_lock:
            handle = self._client_handle
        if handle is not None:
            try:
                dll, _ = self._dll()
                # Wake the blocking ReadFile so the loop sees the set Event;
                # CloseHandle on a handle with pending I/O would block until
                # the read completes (the RPC pipe's stop() learned this the
                # hard way).
                dll.CancelIoEx(handle, None)
            except Exception:
                pass
        thread = self._sub_thread
        if thread is not None and thread.is_alive():
            thread.join(self.subscriber_join_seconds)
            if thread.is_alive():
                self._stale_subscriber_threads.append(thread)
                print("%s subscriber did not stop within %.1fs; its stop "
                      "event is set and it will exit when its callback "
                      "returns (tracked, not abandoned)"
                      % (self.print_prefix, self.subscriber_join_seconds))
        self._sub_thread = None
        self._subscriber_stop = None

    def active_subscribers(self):
        """Live subscriber threads right now; healthy is 0 or 1 (#403)."""
        alive = []
        for thread in self._stale_subscriber_threads:
            if thread.is_alive():
                alive.append(thread)
        self._stale_subscriber_threads = alive
        current = self._sub_thread
        return len(alive) + (1 if current is not None and current.is_alive() else 0)

    # -- both --------------------------------------------------------------
    def stop(self):
        self._running = False
        self._stop_subscriber()
        if self.bind_address:
            try:
                dll, _ = self._dll()
                # Unblock the accept loop: ConnectNamedPipe only returns once
                # somebody connects, so connect to our own pipe once (the RPC
                # transport's stop() uses the same trick).
                handle = dll.CreateFileW(self.bind_address,
                                         GENERIC_READ | GENERIC_WRITE,
                                         0, None, OPEN_EXISTING, 0, None)
                if handle != INVALID_HANDLE_VALUE:
                    dll.CloseHandle(handle)
            except Exception:
                pass
        thread = self._accept_thread
        if thread is not None and thread.is_alive():
            thread.join(1.0)
        self._accept_thread = None
        with self._sub_handles_lock:
            handshake_threads = list(self._handshake_threads)
            self._handshake_threads = []
        for hthread in handshake_threads:
            if hthread.is_alive():
                hthread.join(0.5)
        with self._sub_handles_lock:
            handles = list(self._sub_handles) + list(self._pending_handles)
            self._sub_handles.clear()
            self._sub_topics.clear()
            self._pending_handles.clear()
        for handle in handles:
            self._close_handle(handle)
