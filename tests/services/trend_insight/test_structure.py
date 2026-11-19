"""Dependency direction of the trend_insight package (§2, §6.11)."""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
PACKAGE = ROOT / "app" / "services" / "trend_insight"
FORBIDDEN = ("app.services.ai_insight.tools", "app.services.ai_insight.cache", "app.services.scheduler",
             "app.api", "polyagent")
MOMENTUM_ALLOWED = {"app.services.strategy.momentum.scorers", "app.services.strategy.momentum.bars",
                    "app.services.strategy.momentum.errors"}


def _module_of(path: Path) -> tuple[str, bool]:
    """(dotted module, is_package) of a source file under ROOT."""
    rel = path.relative_to(ROOT).with_suffix("")
    parts = list(rel.parts)
    if parts[-1] == "__init__":
        return ".".join(parts[:-1]), True
    return ".".join(parts), False


def _imports_src(source: str, module: str, is_package: bool) -> list[tuple[str, bool]]:
    """``(full name, top_level)`` for every import: ``import a.b`` gives ``a.b``; ``from X import
    y`` (relative ``X`` resolved against ``module``) gives ``X`` and ``X.y`` for each alias."""
    tree = ast.parse(source)
    top = {id(n) for n in tree.body}
    package = module if is_package else module.rpartition(".")[0]
    out: list[tuple[str, bool]] = []
    for node in ast.walk(tree):
        at_top = id(node) in top
        if isinstance(node, ast.Import):
            out += [(a.name, at_top) for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                anchor = package.split(".")
                anchor = anchor[: len(anchor) - (node.level - 1)]
                base = ".".join(anchor + ([base] if base else []))
            out.append((base, at_top))
            out += [(f"{base}.{a.name}", at_top) for a in node.names if a.name != "*"]
    return out


def _imports(path: Path) -> list[tuple[str, bool]]:
    module, is_package = _module_of(path)
    return _imports_src(path.read_text(encoding="utf-8"), module, is_package)


def _under(name: str, prefixes) -> bool:
    return any(name == p or name.startswith(p + ".") for p in prefixes)


# The only ai_insight / LLM-client imports allowed anywhere: summarize.py, inside a function.
LAZY_ALLOWED = {
    "app.services.ai_insight.chat_model": {"make_chat_model"},
    "langchain_core.messages": {"HumanMessage", "SystemMessage"},
}


def _llm_side(name: str) -> bool:
    top = name.split(".", 1)[0]
    return _under(name, ("app.services.ai_insight",)) or top == "langchain" or top.startswith("langchain_")


def _lazy_allowed(name: str) -> bool:
    return any(name == mod or name in {f"{mod}.{n}" for n in names} for mod, names in LAZY_ALLOWED.items())


def _violations(path_name: str, imports: list[tuple[str, bool]]) -> list[str]:
    bad = []
    for name, top_level in imports:
        if _under(name, FORBIDDEN):
            bad.append(f"{path_name} imports {name}")
        if _under(name, ("app.services.strategy",)) and not _under(name, MOMENTUM_ALLOWED) \
                and not any(m.startswith(name + ".") for m in MOMENTUM_ALLOWED):
            bad.append(f"{path_name} imports {name}")
        if _llm_side(name) and not (path_name == "summarize.py" and not top_level and _lazy_allowed(name)):
            bad.append(f"{path_name} imports {name}")
    return bad


def _reverse_violations(path_name: str, imports: list[tuple[str, bool]]) -> list[str]:
    return [f"{path_name} imports {n}" for n, _ in imports if _under(n, ("app.services.trend_insight",))]


def test_modules_present():
    expected = {"__init__", "series", "profile", "frame", "labels", "brief", "ports", "app", "summarize"}
    assert expected <= {p.stem for p in PACKAGE.glob("*.py")}


def test_trend_insight_imports_point_one_way():
    bad = [v for path in PACKAGE.rglob("*.py") for v in _violations(path.name, _imports(path))]
    assert bad == []


def test_momentum_and_analysis_never_import_trend_insight():
    bad = [v for pkg in ("strategy", "analysis") for path in (ROOT / "app" / "services" / pkg).rglob("*.py")
           for v in _reverse_violations(str(path.relative_to(ROOT)), _imports(path))]
    assert bad == []


@pytest.mark.parametrize("source,module,is_package,where", [
    ("def f():\n    from app.services.ai_insight import tools\n",
     "app.services.trend_insight.summarize", False, "summarize.py"),
    ("from ..ai_insight.cache import MarketDataCache\n", "app.services.trend_insight.brief", False, "brief.py"),
    ("from ..ai_insight import cache\n", "app.services.trend_insight", True, "__init__.py"),
    ("import app.services.scheduler.runner as runner\n", "app.services.trend_insight.app", False, "app.py"),
    ("from app.services.strategy.momentum import replay\n", "app.services.trend_insight.frame", False,
     "frame.py"),
    ("from app.services import ai_insight\n", "app.services.trend_insight.summarize", False, "summarize.py"),
    ("def f():\n    from langchain_core import messages\n", "app.services.trend_insight.labels", False,
     "labels.py"),
    ("def f():\n    from app.services.ai_insight import graph\n",
     "app.services.trend_insight.summarize", False, "summarize.py"),
    ("def f():\n    from langchain_anthropic import ChatAnthropic\n", "app.services.trend_insight.labels", False,
     "labels.py"),
    ("def f():\n    from langchain_anthropic import ChatAnthropic\n",
     "app.services.trend_insight.summarize", False, "summarize.py"),
    ("def f():\n    import langchain_openai\n", "app.services.trend_insight.summarize", False, "summarize.py"),
    ("def f():\n    from app.services.ai_insight.chat_model import other\n",
     "app.services.trend_insight.summarize", False, "summarize.py"),
    ("from app.services.ai_insight.chat_model import make_chat_model\n",
     "app.services.trend_insight.summarize", False, "summarize.py"),
    ("def f():\n    from app.services.ai_insight.chat_model import make_chat_model\n",
     "app.services.trend_insight.brief", False, "brief.py"),
])
def test_forbidden_import_forms_are_caught(source, module, is_package, where):
    assert _violations(where, _imports_src(source, module, is_package))


@pytest.mark.parametrize("source,module", [
    ("from .. import trend_insight\n", "app.services.strategy.replay"),
    ("from ...trend_insight.brief import make_brief\n", "app.services.strategy.momentum.engine"),
    ("import app.services.trend_insight as ti\n", "app.services.analysis.scoring"),
])
def test_reverse_import_forms_are_caught(source, module):
    assert _reverse_violations(module, _imports_src(source, module, False))


def test_allowed_import_forms_pass():
    src = ("from app.services.strategy.momentum.scorers import get_scorer\n"
           "from app.services.strategy.momentum import bars, errors\n"
           "from .frame import compute\n"
           "def f():\n    from app.services.ai_insight.chat_model import make_chat_model\n"
           "async def g():\n    from langchain_core.messages import HumanMessage, SystemMessage\n")
    assert _violations("summarize.py", _imports_src(src, "app.services.trend_insight.summarize", False)) == []


def test_importing_the_package_loads_no_llm_or_infrastructure():
    code = (
        "import sys, app.services.trend_insight; "
        "bad = sorted(k for k in sys.modules if k.startswith(('langchain', 'app.services.ai_insight', "
        "'app.services.scheduler', 'app.api', 'polyagent', 'sqlalchemy'))); print(bad)"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True, cwd=ROOT)
    assert out.stdout.strip() == "[]"
