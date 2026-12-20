"""The actual pipe build must preserve the account map and enable its events pipe."""

import ast
import os
import subprocess
import sys
import types
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_pipe_build_keeps_multi_account_config_and_push(tmp_path):
    target = tmp_path / "pipe_bridge.py"
    env = dict(os.environ, BIGQMT_BUILD_OUT=str(target))
    result = subprocess.run(
        [sys.executable, str(ROOT / "tools" / "build_pipe_single_file_flat.py")],
        cwd=str(ROOT), env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    source = target.read_text(encoding="gbk")
    compile(source, str(target), "exec")
    tree = ast.parse(source)
    function = next(n for n in tree.body if isinstance(n, ast.FunctionDef)
                    and n.name == "_mod_local_config")
    namespace = {}
    exec(compile(ast.Module(body=[function], type_ignores=[]), "<config>", "exec"), namespace)
    expected = {"stock": "STOCK", "credit": "CREDIT"}
    config = {"_SHELL_CONFIG": {
        "BIGQMT_ACCOUNT_ID": "stock", "BIGQMT_ACCOUNT_TYPE": "STOCK",
        "BIGQMT_ACCOUNT_TYPE_MAP": expected,
        "BIGQMT_REDIS_CONFIG": {"transport": "pipe"},
    }}
    types.FunctionType(namespace["_mod_local_config"].__code__, config)()
    assert config["BIGQMT_ACCOUNT_TYPE_MAP"] == expected
    assert config["BIGQMT_ACCOUNT_ID"] == "stock"
    assert 'setdefault("quote_push", {"enabled": True})' in source
    assert 'BIGQMT_REDIS_CONFIG["redis_enabled"] = False' in source

    # Execute only the generated entry's API-binding block with synthetic QMT
    # globals. Never execute the strategy or connect to a running terminal.
    from bigqmt_signal_trader_strategy import capture_qmt_injected_funcs

    binding = next(node for node in tree.body if isinstance(node, ast.Try) and any(
        isinstance(statement, ast.Assign) and any(
            isinstance(name, ast.Name) and name.id == "qmt_extra"
            for name in statement.targets)
        for statement in node.body))
    names = ("passorder", "cancel", "get_trade_detail_data", "download_history_data",
             "download_history_data2", "down_history_data", "query_credit_account",
             "call_formula", "subscribe_formula", "unsubscribe_formula",
             "get_formula_result", "gen_factor_index")
    injected = {name: (lambda *args, _name=name, **kwargs: _name) for name in names}
    captured = []
    namespace = dict(injected, _strategy=types.SimpleNamespace(
        capture_qmt_injected_funcs=capture_qmt_injected_funcs),
        _runtime=types.SimpleNamespace(bind_runtime_api=lambda **kwargs: captured.append(kwargs)))
    exec(compile(ast.Module(body=[binding], type_ignores=[]), "<entry-binding>", "exec"), namespace)
    assert len(captured) == 1
    assert set(captured[0]["extra_funcs"]) == set(names)
    assert all(captured[0]["extra_funcs"][name] is injected[name] for name in names)

    # Verify _load_local_config propagates BIGQMT_ACCOUNT_TYPE and
    # BIGQMT_ACCOUNT_TYPE_MAP onto the synthetic local config module too.
    load_cfg_fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef)
                       and n.name == "_load_local_config")
    loader_ns = {
        "sys": types.SimpleNamespace(modules={}),
        "types": types,
        "_SHELL_CONFIG": {
            "BIGQMT_ACCOUNT_ID": "stock",
            "BIGQMT_ACCOUNT_TYPE": "CREDIT",
            "BIGQMT_ACCOUNT_TYPE_MAP": expected,
            "BIGQMT_REDIS_CONFIG": {"transport": "pipe"},
        },
    }
    exec(compile(ast.Module(body=[load_cfg_fn], type_ignores=[]), "<load-cfg>", "exec"), loader_ns)
    mod = loader_ns["_load_local_config"]()
    assert mod.BIGQMT_ACCOUNT_ID == "stock"
    assert mod.BIGQMT_ACCOUNT_TYPE == "CREDIT"
    assert mod.BIGQMT_ACCOUNT_TYPE_MAP == expected
    assert mod.BIGQMT_REDIS_CONFIG == {"transport": "pipe"}


def test_pipe_build_pure_ascii_mode_eliminates_non_ascii_and_preserves_strings(tmp_path):
    target = tmp_path / "pipe_bridge_ascii.py"
    result = subprocess.run(
        [sys.executable, str(ROOT / "tools" / "build_pipe_single_file_flat.py"),
         "--pure-ascii", "-o", str(target)],
        cwd=str(ROOT), capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr

    raw = target.read_bytes()
    assert all(byte < 128 for byte in raw), "pure-ascii build emitted non-ASCII bytes"
    source = raw.decode("ascii")
    tree = ast.parse(source, filename=str(target), feature_version=(3, 6))
    compile(source, str(target), "exec")

    # Escaped Chinese literals in embedded modules must still evaluate to the
    # exact original Chinese strings at runtime (e.g. market_bigqmt sectors).
    functions = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
    mapping = next(
        n.value for n in tree.body
        if isinstance(n, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "_MODULE_FUNCS" for t in n.targets)
    )
    entries = {
        ast.literal_eval(k): functions[v.id]
        for k, v in zip(mapping.keys, mapping.values)
    }
    market_fn = entries["bigqmt_signal_trader/adapters/market_bigqmt.py"]
    string_literals = [
        node.value for node in ast.walk(market_fn)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    ]
    assert any("沪市A股" in value or "沪深A股" in value for value in string_literals)

    # Also verify BIGQMT_PURE_ASCII=1 env var triggers pure-ASCII output.
    target_env = tmp_path / "pipe_bridge_env_ascii.py"
    env = dict(os.environ, BIGQMT_BUILD_OUT=str(target_env), BIGQMT_PURE_ASCII="1")
    result_env = subprocess.run(
        [sys.executable, str(ROOT / "tools" / "build_pipe_single_file_flat.py")],
        cwd=str(ROOT), env=env, capture_output=True, text=True)
    assert result_env.returncode == 0, result_env.stdout + result_env.stderr
    assert all(byte < 128 for byte in target_env.read_bytes())


def test_to_pure_ascii_python_handles_strings_raw_strings_fstrings_and_comments():
    tools_dir = str(ROOT / "tools")
    if tools_dir not in sys.path:
        sys.path.insert(0, tools_dir)
    import build_pipe_single_file_flat as builder

    sample = (
        "# coding: gbk\n"
        "# 中文注释：测试\n"
        "A = '沪市A股'\n"
        'B = """多行\n中文"""\n'
        "C = r'\\d+中文'\n"
        "def fmt(x):\n"
        "    return f'价格:{x}元'\n"
    )
    converted = builder.to_pure_ascii_python(sample)
    converted.encode("ascii")
    ns = {}
    exec(compile(converted, "<ascii-sample>", "exec"), ns)
    assert ns["A"] == "沪市A股"
    assert ns["B"] == "多行\n中文"
    assert ns["C"] == r"\d+中文"
    assert ns["fmt"](12.5) == "价格:12.5元"
