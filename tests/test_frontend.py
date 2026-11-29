"""Static checks on the Streamlit app (it cannot be imported without a Streamlit runtime)."""
from __future__ import annotations

import ast
from pathlib import Path

APP = Path(__file__).resolve().parents[1] / "src" / "frontend" / "streamlit_app.py"


def cached_functions(tree: ast.AST) -> list[ast.FunctionDef]:
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef):
            for dec in node.decorator_list:
                target = dec.func if isinstance(dec, ast.Call) else dec
                if isinstance(target, ast.Attribute) and target.attr in ("cache_data", "cache_resource"):
                    found.append(node)
    return found


def test_app_parses():
    ast.parse(APP.read_text())


def test_cached_fetchers_do_not_swallow_errors():
    """st.cache_data caches return values. A cached function that catches its own error
    and returns None caches the failure for the whole TTL, for every viewer - the UI
    showed "API unreachable" for minutes after a single blip. Errors must propagate
    (exceptions are not cached) and be handled by the caller."""
    tree = ast.parse(APP.read_text())
    functions = cached_functions(tree)
    assert functions, "expected at least one cached fetcher"
    for fn in functions:
        assert not any(isinstance(n, ast.Try) for n in ast.walk(fn)), (
            f"{fn.name} is cached and catches exceptions; a failure would be cached"
        )


def test_ui_can_generate_missing_rag_dashboards():
    assert "/dashboard/rag" in APP.read_text()
