# -*- coding: utf-8 -*-
"""Build BIGQMT_DRYRUN_PIPE_FLAT_ALL_IN_ONE.py.

与 build_no_redis_single_file_flat.py 同机制（flat 真实代码内嵌），但强制
**命名管道传输**——给「禁 socket、禁 pip、EDR 抓到 connect() 就杀进程」的
券商沙箱用（2026-09-24 实盘报告：pipe 模式下桥仍外发 socket 连接被杀，
根因是 redis 块默认还在、exec 事件链路的懒 client 首个命令就拨号）。

与 no-redis 版的差异：
- 不替换 zmq_transport（pipe_transport 本来就在包里，ctypes/kernel32 零依赖）；
- 不内嵌 bigqmt_no_redis/；
- 强制 transport=pipe + redis_enabled=False；行情和执行回报走独立事件管道。
  download_jobs / full_tick_cache 关
  （这两个需要 redis）。

用法：python tools/build_pipe_single_file_flat.py [--pure-ascii]，产物在
src/BIGQMT_DRYRUN_PIPE_FLAT_ALL_IN_ONE.py（或用 BIGQMT_BUILD_OUT 指定）。
传 --pure-ascii 或设 BIGQMT_PURE_ASCII=1 可输出纯 7-bit ASCII 产物
（代码中文字符串转义为 \\uXXXX，注释剔除非 ASCII），避免国金 2.0.8 等
自动加密 .py 的终端在 GBK/UTF-8 编码往返中破坏多字节字符（如 0xfe）。
"""
import argparse
import ast
import io
import os
import tokenize

import build_single_file as bsf
import build_no_redis_single_file_flat as flat

ROOT = flat.ROOT
OUT_PATH = os.environ.get(
    "BIGQMT_BUILD_OUT", os.path.join(ROOT, "src", "BIGQMT_DRYRUN_PIPE_FLAT_ALL_IN_ONE.py"))

PIPE_TEMPLATE = flat.FLAT_TEMPLATE

# --- docstring: no-redis 措辞换成 pipe 措辞 ---
PIPE_TEMPLATE = PIPE_TEMPLATE.replace(
    '"""Single-file self-contained Big QMT dry-run strategy (no-redis version).',
    '"""Single-file self-contained Big QMT dry-run strategy (named-pipe version).')
PIPE_TEMPLATE = PIPE_TEMPLATE.replace(
    """All custom modules referenced by bigqmt_no_redis/DRYRUN_no_redis.py are
embedded into this file and loaded in-memory at runtime:

    * bigqmt_signal_trader package (all submodules, with
      transports/zmq_transport overridden by the self-contained no-redis
      version that inlines the encoding helpers)
    * bigqmt_signal_trader_strategy
    * bigqmt_signal_trader_redis_rpc_runtime
    * bigqmt_signal_trader_local_config  (generated from the config block below)

The RPC transport is forced to ZMQ; the third-party redis package is never
imported and the zmq transport path never touches a redis-named module, so
this file loads cleanly in QMT sandboxes whose whitelist rejects redis.

This file never imports any other custom module from disk. It only uses the
standard library plus third-party libraries (zmq, pandas, ...). The embedded
loader below resolves relative imports against the in-memory modules, so you
can copy this one file to a QMT python directory and run it as a strategy
without shipping the package alongside.

Edit BIGQMT_ACCOUNT_ID / BIGQMT_REDIS_CONFIG below before running. The redis
connection fields in the config are ignored in no-redis mode.
""",
    """All custom modules the bridge needs are embedded into this file and
loaded in-memory at runtime:

    * bigqmt_signal_trader package (all submodules)
    * bigqmt_signal_trader_strategy
    * bigqmt_signal_trader_redis_rpc_runtime
    * bigqmt_signal_trader_local_config  (generated from the config block below)

The RPC transport is forced to the Windows named pipe (ctypes/kernel32 only).
No redis, no zmq, no outbound socket connections anywhere: this build is for
QMT sandboxes that kill the process when it dials out. The redis connection
fields in the config below are ignored in pipe mode.

This file never imports any other custom module from disk. The embedded
loader below resolves relative imports against the in-memory modules, so you
can copy this one file to a QMT python directory and run it as a strategy
without shipping the package alongside.

Callbacks and whole-quote subscriptions use a separate events pipe (#408).
Each configured account has its own RPC and events pipes. Secondary-account
execution events are read on the QMT strategy thread (default interval 1s).

Edit BIGQMT_ACCOUNT_ID below before running.
""")

# --- config block：redis 字段后加 pipe 传输与子配置 ---
PIPE_TEMPLATE = PIPE_TEMPLATE.replace(
    '''    "redis_enabled": False,
    "rpc_allow_order_methods": False,''',
    '''    "redis_enabled": False,
    "rpc_allow_order_methods": False,
    # 命名管道传输（本机同主机；ctypes/kernel32，零第三方依赖，不碰 socket）。
    "transport": "pipe",
    # 原生 xtdata SDK 的调用会拨 127.0.0.1:58610；QMT 把它判为「非法IP」并弹
    # 模态框，卡住策略线程。pipe 构建默认关掉（显式写出来，避免任何 provider
    # 忘了按 transport 推导时回落到构造器默认的 True）。
    "native_xtdata_enabled": False,
    "pipe": {
        "pipe_name": "bigqmt_rpc",   # 管道名前缀，账号 id 自动拼在后面；客户端要一致
    },''')

# --- 强制块：zmq 换成 pipe ---
PIPE_TEMPLATE = PIPE_TEMPLATE.replace(
    '''    # Force zmq transport (this is the no-redis version).
    BIGQMT_REDIS_CONFIG = dict(BIGQMT_REDIS_CONFIG or {})
    BIGQMT_REDIS_CONFIG["transport"] = "zmq"
    # setdefault: an explicit False is the #183 drain opt-in, worth 4-6x lower
    # latency on zmq, and assignment overwrote it (#188).
    BIGQMT_REDIS_CONFIG.setdefault("rpc_background_threads", True)
    # Nothing here can reach redis, so say so instead of letting the runtime
    # fill in 127.0.0.1:6379 from its defaults (issues #145 / #147).
    BIGQMT_REDIS_CONFIG["redis_enabled"] = False
    print("[bigqmt_shell] no-redis mode: transport=zmq background_threads=%s "
          "redis_enabled=False" % BIGQMT_REDIS_CONFIG["rpc_background_threads"])''',
    '''    # Force pipe transport (this is the named-pipe build: no socket anywhere).
    BIGQMT_REDIS_CONFIG = dict(BIGQMT_REDIS_CONFIG or {})
    BIGQMT_REDIS_CONFIG["transport"] = "pipe"
    # drain 轮询（adjust 拍），后台线程在这类沙箱里只有 GIL 代价没有收益。
    BIGQMT_REDIS_CONFIG.setdefault("rpc_background_threads", False)
    # Nothing here may dial out: redis 块不下发（懒 client 首个命令就 connect，
    # EDR 抓到就杀进程，2026-09-24 实盘）。
    BIGQMT_REDIS_CONFIG["redis_enabled"] = False
    # #408: 行情与执行回报有独立事件管道，不需要 Redis/socket。
    # 显式关闭仍然有效；下载队列和快照缓存需要 Redis，保持关闭。
    BIGQMT_REDIS_CONFIG.setdefault("quote_push", {"enabled": True})
    BIGQMT_REDIS_CONFIG.setdefault("download_jobs_enabled", False)
    BIGQMT_REDIS_CONFIG.setdefault("full_tick_cache_enabled", False)
    print("[bigqmt_shell] pipe mode: transport=pipe background_threads=%s "
          "redis_enabled=False quote_push=%s" % (
              BIGQMT_REDIS_CONFIG["rpc_background_threads"],
              BIGQMT_REDIS_CONFIG["quote_push"].get("enabled", True)))''')

assert "transport=pipe" in PIPE_TEMPLATE and '"transport": "pipe",' in PIPE_TEMPLATE, \
    "template replacements did not land"


_FSTRING_MIDDLE = getattr(tokenize, "FSTRING_MIDDLE", None)


def _escape_non_ascii_chars(text):
    out = []
    for ch in text:
        code = ord(ch)
        if code < 128:
            out.append(ch)
        elif code <= 0xFFFF:
            out.append("\\u%04x" % code)
        else:
            out.append("\\U%08x" % code)
    return "".join(out)


def _escape_non_ascii_string_token(tok_str):
    if all(ord(ch) < 128 for ch in tok_str):
        return tok_str
    quote_idx = 0
    while quote_idx < len(tok_str) and tok_str[quote_idx] not in ("'", '"'):
        quote_idx += 1
    prefix = tok_str[:quote_idx].lower()
    if "r" in prefix or "b" in prefix:
        original_val = ast.literal_eval(tok_str)
        escaped = ascii(original_val)
    else:
        escaped = _escape_non_ascii_chars(tok_str)
    if "f" not in prefix:
        original_val = ast.literal_eval(tok_str)
        if ast.literal_eval(escaped) != original_val:
            raise ValueError("Escaped string mismatch for token: %r" % (tok_str,))
    escaped.encode("ascii")
    return escaped


def to_pure_ascii_python(source_text):
    """Convert Python source to 100% 7-bit ASCII preserving runtime string values."""
    if all(ord(ch) < 128 for ch in source_text):
        return source_text
    lines = source_text.splitlines(keepends=True)
    line_offsets = [0]
    for line in lines:
        line_offsets.append(line_offsets[-1] + len(line))

    replacements = []
    for tok in tokenize.generate_tokens(io.StringIO(source_text).readline):
        if not any(ord(ch) > 127 for ch in tok.string):
            continue
        start_abs = line_offsets[tok.start[0] - 1] + tok.start[1]
        end_abs = line_offsets[tok.end[0] - 1] + tok.end[1]
        if tok.type == tokenize.STRING:
            replacements.append((start_abs, end_abs, _escape_non_ascii_string_token(tok.string)))
        elif _FSTRING_MIDDLE is not None and tok.type == _FSTRING_MIDDLE:
            replacements.append((start_abs, end_abs, _escape_non_ascii_chars(tok.string)))
        elif tok.type == tokenize.COMMENT:
            ascii_comment = "".join(ch if ord(ch) < 128 else " " for ch in tok.string).rstrip()
            if not ascii_comment.startswith("#"):
                ascii_comment = "#"
            replacements.append((start_abs, end_abs, ascii_comment))
        else:
            raise ValueError(
                "Unsupported non-ASCII token %s at %s: %r"
                % (tokenize.tok_name[tok.type], tok.start, tok.string)
            )

    parts = []
    cursor = 0
    for start_abs, end_abs, new_text in replacements:
        parts.append(source_text[cursor:start_abs])
        parts.append(new_text)
        cursor = end_abs
    parts.append(source_text[cursor:])
    result = "".join(parts)
    result.encode("ascii")
    return result


def _env_truthy(name):
    value = str(os.environ.get(name) or "").strip().lower()
    return value in ("1", "true", "yes", "on")


def main(pure_ascii=None, out_path=None):
    if pure_ascii is None:
        pure_ascii = _env_truthy("BIGQMT_PURE_ASCII")
    target_path = out_path or os.environ.get("BIGQMT_BUILD_OUT") or OUT_PATH

    top_dir, package_dir = bsf.resolve_source_dirs()
    sources = bsf.collect_package(package_dir, top_dir)

    extra = {}
    for name in ("bigqmt_signal_trader_strategy.py",
                 "bigqmt_signal_trader_redis_rpc_runtime.py"):
        full = os.path.join(top_dir, name)
        with open(full, "rb") as f:
            extra[name] = f.read()

    if pure_ascii:
        sources = {
            rel: to_pure_ascii_python(flat._decode(raw)).encode("ascii")
            for rel, raw in sources.items()
        }
        extra = {
            rel: to_pure_ascii_python(flat._decode(raw)).encode("ascii")
            for rel, raw in extra.items()
        }

    funcs_block = flat.module_funcs_block(sources, extra)
    template = PIPE_TEMPLATE.replace("__MODULE_FUNCS_BLOCK__", funcs_block)
    if pure_ascii:
        template = to_pure_ascii_python(template)

    total = sum(len(v) for v in sources.values()) + sum(len(v) for v in extra.values())
    if pure_ascii:
        with open(target_path, "w", encoding="ascii", newline="\r\n") as f:
            f.write(template)
    else:
        with open(target_path, "w", encoding="gbk", newline="\n") as f:
            f.write(template)
    print("WROTE %s" % target_path)
    print("embedded files: %d package + %d top-level" % (len(sources), len(extra)))
    mode = "pure-ascii flat real code" if pure_ascii else "flat real code, not string/base64"
    print("embedded raw bytes: %d (%s)" % (total, mode))


def _parse_cli(argv=None):
    parser = argparse.ArgumentParser(description="Build BIGQMT_DRYRUN_PIPE_FLAT_ALL_IN_ONE.py")
    parser.add_argument(
        "--pure-ascii", action="store_true", default=None,
        help="emit 100%% 7-bit ASCII output (escapes non-ASCII strings via \\uXXXX, strips non-ASCII comments)",
    )
    parser.add_argument(
        "-o", "--output", default=None,
        help="output path (defaults to BIGQMT_BUILD_OUT or src/BIGQMT_DRYRUN_PIPE_FLAT_ALL_IN_ONE.py)",
    )
    return parser.parse_args(argv)


if __name__ == "__main__":
    _args = _parse_cli()
    main(pure_ascii=_args.pure_ascii, out_path=_args.output)
