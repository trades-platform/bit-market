"""Dependency direction of the trend_insight package (§2, §6.11)."""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
PACKAGE = ROOT / "app" / "services" / "trend_insight"
#: The only momentum modules the core may import (by module; never the ``momentum`` package itself).
MOMENTUM_ALLOWED = {"app.services.strategy.momentum.scorers", "app.services.strategy.momentum.bars",
                    "app.services.strategy.momentum.errors"}
#: Third-party top-level packages the core may import (plus the standard library).
THIRD_PARTY_ALLOWED = {"numpy", "pandas"}
#: summarize.py only: imports inside a function body (``lazy``) or under ``if TYPE_CHECKING:``.
SUMMARIZE_LAZY = {"app.services.ai_insight.chat_model.make_chat_model",
                  "langchain_core.messages.HumanMessage", "langchain_core.messages.SystemMessage"}
SUMMARIZE_TYPE_ONLY = {"app.crud.llm_provider.ResolvedProvider"}
#: agent.py only: the optional ``polyagent`` package, inside a function body (never at import).
AGENT_LAZY_PREFIX = "polyagent"
AGENT_TYPE_ONLY = {"app.crud.llm_provider.ResolvedProvider"}

Scope = str  # "top" (module level, also inside a module-level if/try/with) | "lazy" | "type_checking"


def _module_of(path: Path) -> tuple[str, bool]:
    """(dotted module, is_package) of a source file under ROOT."""
    rel = path.relative_to(ROOT).with_suffix("")
    parts = list(rel.parts)
    if parts[-1] == "__init__":
        return ".".join(parts[:-1]), True
    return ".".join(parts), False


#: Pseudo-imports reported for constructs the allowlist always refuses.
REBINDS_GUARD = "<rebinds TYPE_CHECKING>"
DYNAMIC_IMPORT = "<__import__ call>"


def _guards(tree: ast.Module) -> tuple[set[str], set[str], bool]:
    """``(names, modules, rebound)``: the names bound to ``typing.TYPE_CHECKING`` (``from typing
    import TYPE_CHECKING [as TC]``), the names bound to the ``typing`` module, and whether any of
    those names (or ``typing.TYPE_CHECKING`` itself) is bound again anywhere else."""
    names: set[str] = set()
    mods: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "typing" and not node.level:
            names.update(a.asname or a.name for a in node.names if a.name == "TYPE_CHECKING")
        elif isinstance(node, ast.Import):
            mods.update(a.asname or a.name for a in node.names if a.name == "typing")
    bound = names | mods
    rebound = False
    for node in ast.walk(tree):
        stored = isinstance(node, (ast.Name, ast.Attribute)) and not isinstance(node.ctx, ast.Load)
        if stored and (
            (isinstance(node, ast.Name) and node.id in bound)
            or (isinstance(node, ast.Attribute) and node.attr == "TYPE_CHECKING"
                and isinstance(node.value, ast.Name) and node.value.id in mods)
        ):
            rebound = True
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            legit = (isinstance(node, ast.ImportFrom) and node.module == "typing" and not node.level)
            for a in node.names:
                target = a.asname or a.name.split(".")[0]
                if target in bound and not legit and not (isinstance(node, ast.Import) and a.name == "typing"):
                    rebound = True
                if legit and target in bound and a.name != "TYPE_CHECKING":
                    rebound = True
        elif isinstance(node, (ast.Global, ast.Nonlocal)) and bound & set(node.names):
            rebound = True
    return names, mods, rebound


def _is_type_checking(test: ast.expr, names: set[str], mods: set[str]) -> bool:
    return (isinstance(test, ast.Name) and test.id in names) or (
        isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"
        and isinstance(test.value, ast.Name) and test.value.id in mods)


def _is_dynamic_import(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    f = node.func
    return (isinstance(f, ast.Name) and f.id == "__import__") or (
        isinstance(f, ast.Attribute) and f.attr in ("__import__", "import_module"))


def _imports_src(source: str, module: str, is_package: bool) -> list[tuple[str, Scope]]:
    """``(imported name, scope)`` for every import, by walking the scope tree: ``import a.b`` gives
    ``a.b``; ``from X import y`` (relative ``X`` resolved against ``module``) gives ``X.y`` per alias
    and ``X.*`` for a star. A function body makes an import ``lazy``; the body of an ``if`` on
    ``typing.TYPE_CHECKING`` (as imported from ``typing``, under any alias) makes it ``type_checking``;
    any other block keeps the enclosing scope. Rebinding the guard and ``__import__`` /
    ``import_module`` calls are reported as pseudo-imports the allowlist refuses."""
    tree = ast.parse(source)
    package = module if is_package else module.rpartition(".")[0]
    out: list[tuple[str, Scope]] = []
    names, mods, rebound = _guards(tree)
    if rebound:
        out.append((REBINDS_GUARD, "top"))

    def visit(node: ast.AST, scope: Scope) -> None:
        if isinstance(node, ast.Import):
            out.extend((a.name, scope) for a in node.names)
            return
        if isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                anchor = package.split(".")
                anchor = anchor[: len(anchor) - (node.level - 1)]
                base = ".".join(anchor + ([base] if base else []))
            out.extend((f"{base}.{a.name}", scope) for a in node.names)
            return
        if _is_dynamic_import(node):
            out.append((DYNAMIC_IMPORT, scope))
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            scope = "lazy"
        if isinstance(node, ast.If) and scope == "top" and _is_type_checking(node.test, names, mods):
            for child in node.body:
                visit(child, "type_checking")
            for child in node.orelse:
                visit(child, scope)
            return
        for child in ast.iter_child_nodes(node):
            visit(child, scope)

    visit(tree, "top")
    return out


def _imports(path: Path) -> list[tuple[str, Scope]]:
    module, is_package = _module_of(path)
    return _imports_src(path.read_text(encoding="utf-8"), module, is_package)


def _under(name: str, prefixes) -> bool:
    return any(name == p or name.startswith(p + ".") for p in prefixes)


def _allowed(path_name: str, name: str, scope: Scope) -> bool:
    if name.endswith(".*"):
        return False
    top = name.split(".", 1)[0]
    if top in ("importlib", REBINDS_GUARD, DYNAMIC_IMPORT):
        return False
    if top in sys.stdlib_module_names or top in THIRD_PARTY_ALLOWED:
        return True
    if _under(name, ("app.services.trend_insight",)):
        return True
    # A module, or a name inside one; never the momentum package (or its parents) itself.
    if any(name.startswith(m + ".") or name == m for m in MOMENTUM_ALLOWED):
        return True
    if path_name == "summarize.py":
        return (scope == "lazy" and name in SUMMARIZE_LAZY) or (
            scope == "type_checking" and name in SUMMARIZE_TYPE_ONLY)
    if path_name == "agent.py":
        return (scope == "lazy" and _under(name, (AGENT_LAZY_PREFIX,))) or (
            scope == "type_checking" and name in AGENT_TYPE_ONLY)
    return False


def _violations(path_name: str, imports: list[tuple[str, Scope]]) -> list[str]:
    """Allowlist: the standard library, numpy/pandas, the package itself, three momentum modules,
    summarize.py's lazy LLM / type-only provider imports and agent.py's lazy ``polyagent`` imports.
    Everything else is a violation."""
    return [f"{path_name} imports {name} ({scope})" for name, scope in imports
            if not _allowed(path_name, name, scope)]


def _reverse_violations(path_name: str, imports: list[tuple[str, Scope]]) -> list[str]:
    return [f"{path_name} imports {n}" for n, _ in imports if _under(n, ("app.services.trend_insight",))]


def test_trend_insight_imports_point_one_way():
    bad = [v for path in PACKAGE.rglob("*.py") for v in _violations(path.name, _imports(path))]
    assert bad == []


def test_momentum_and_analysis_never_import_trend_insight():
    bad = [v for pkg in ("strategy", "analysis") for path in (ROOT / "app" / "services" / pkg).rglob("*.py")
           for v in _reverse_violations(str(path.relative_to(ROOT)), _imports(path))]
    assert bad == []


_TI = "app.services.trend_insight"
_TYPE_ONLY = "    from app.crud.llm_provider import ResolvedProvider\n"


# One sample per independent bypass form; ``marker`` must appear in a reported violation, so a sample
# that also happens to import something forbidden cannot hide a missed construct.
@pytest.mark.parametrize("direction,source,module,is_package,where,marker", [
    # absolute import / from-import, outside the allowlist
    ("fwd", "import app.services.scheduler.runner as runner\n", f"{_TI}.app", False, "app.py",
     "app.services.scheduler.runner (top)"),
    ("fwd", "from app.services.screening.provider import MarketDataProvider\n", f"{_TI}.app", False, "app.py",
     "app.services.screening.provider.MarketDataProvider (top)"),
    ("fwd", "import openai\n", f"{_TI}.summarize", False, "summarize.py", "openai (top)"),
    # relative imports, resolved against a plain module and against a package
    ("fwd", "from ..ai_insight.cache import MarketDataCache\n", f"{_TI}.brief", False, "brief.py",
     "app.services.ai_insight.cache.MarketDataCache"),
    ("fwd", "from ..ai_insight import cache\n", _TI, True, "__init__.py", "app.services.ai_insight.cache"),
    ("fwd", "from ..strategy.momentum import *\n", f"{_TI}.frame", False, "frame.py",
     "app.services.strategy.momentum.*"),
    # momentum: the package object, a star, one bad name in a multi-import; a star even of the package itself
    ("fwd", "from app.services.strategy import momentum\n", f"{_TI}.frame", False, "frame.py",
     "app.services.strategy.momentum (top)"),
    ("fwd", "import app.services.strategy.momentum\n", f"{_TI}.frame", False, "frame.py",
     "app.services.strategy.momentum (top)"),
    ("fwd", "from app.services.strategy.momentum import *\n", f"{_TI}.frame", False, "frame.py",
     "app.services.strategy.momentum.*"),
    ("fwd", "from app.services.strategy.momentum import bars, replay\n", f"{_TI}.frame", False, "frame.py",
     "app.services.strategy.momentum.replay"),
    ("fwd", "from .frame import *\n", f"{_TI}.brief", False, "brief.py", f"{_TI}.frame.*"),
    # function-level imports are lazy, but still only for the exact per-file allowlist
    ("fwd", "def f():\n    from app.services.ai_insight import graph\n", f"{_TI}.summarize", False,
     "summarize.py", "app.services.ai_insight.graph (lazy)"),
    ("fwd", "def f():\n    from app.crud.llm_provider import resolve_provider\n", f"{_TI}.summarize", False,
     "summarize.py", "app.crud.llm_provider.resolve_provider (lazy)"),
    ("fwd", "def f():\n    from app.services.ai_insight.chat_model import make_chat_model\n", f"{_TI}.brief",
     False, "brief.py", "make_chat_model (lazy)"),
    ("fwd", "def f():\n    import polyagent\n", f"{_TI}.summarize", False, "summarize.py", "polyagent (lazy)"),
    ("fwd", "def f():\n    from app.services.trend_agent import agent_config\n", f"{_TI}.agent", False,
     "agent.py", "app.services.trend_agent.agent_config (lazy)"),
    # a module-level if / try is still the top level, never lazy
    ("fwd", "if True:\n    from app.services.ai_insight.chat_model import make_chat_model\n",
     f"{_TI}.summarize", False, "summarize.py", "make_chat_model (top)"),
    ("fwd", "try:\n    import polyagent\nexcept ImportError:\n    pass\n", f"{_TI}.agent", False, "agent.py",
     "polyagent (top)"),
    # type-only names: at the top level, in another file, or under a TYPE_CHECKING never imported from typing
    ("fwd", "from app.crud.llm_provider import ResolvedProvider\n", f"{_TI}.summarize", False, "summarize.py",
     "ResolvedProvider (top)"),
    ("fwd", "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n" + _TYPE_ONLY, f"{_TI}.brief", False,
     "brief.py", "ResolvedProvider (type_checking)"),
    ("fwd", "TYPE_CHECKING = True\nif TYPE_CHECKING:\n" + _TYPE_ONLY, f"{_TI}.summarize", False,
     "summarize.py", "ResolvedProvider (top)"),
    ("fwd", "from typing_extensions import TYPE_CHECKING\nif TYPE_CHECKING:\n" + _TYPE_ONLY, f"{_TI}.summarize",
     False, "summarize.py", "ResolvedProvider (top)"),
    # the else branch of a real guard keeps the enclosing scope
    ("fwd", "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    pass\nelse:\n" + _TYPE_ONLY,
     f"{_TI}.summarize", False, "summarize.py", "ResolvedProvider (top)"),
    # rebinding the guard: a name, an import alias, the typing attribute
    ("fwd", "from typing import TYPE_CHECKING\nTYPE_CHECKING = True\nif TYPE_CHECKING:\n" + _TYPE_ONLY,
     f"{_TI}.summarize", False, "summarize.py", REBINDS_GUARD),
    ("fwd", "from typing import TYPE_CHECKING\nfrom os import sep as TYPE_CHECKING\nif TYPE_CHECKING:\n"
     + _TYPE_ONLY, f"{_TI}.summarize", False, "summarize.py", REBINDS_GUARD),
    ("fwd", "import typing\ntyping.TYPE_CHECKING = True\nif typing.TYPE_CHECKING:\n" + _TYPE_ONLY,
     f"{_TI}.summarize", False, "summarize.py", REBINDS_GUARD),
    # dynamic imports: bare __import__, builtins.__import__, importlib.import_module
    ("fwd", "def f():\n    __import__('app.services.scheduler')\n", f"{_TI}.summarize", False, "summarize.py",
     DYNAMIC_IMPORT),
    ("fwd", "import builtins\ndef f():\n    builtins.__import__('app.api')\n", f"{_TI}.summarize", False,
     "summarize.py", DYNAMIC_IMPORT),
    ("fwd", "def f():\n    import importlib\n    importlib.import_module('app.api')\n", f"{_TI}.summarize",
     False, "summarize.py", DYNAMIC_IMPORT),
    ("fwd", "from importlib import import_module\n", f"{_TI}.summarize", False, "summarize.py",
     "importlib.import_module"),
    # reverse: momentum / analysis reaching into trend_insight, absolute or relative
    ("rev", "from .. import trend_insight\n", "app.services.strategy.replay", False, "replay.py",
     "imports app.services.trend_insight"),
    ("rev", "from ...trend_insight.brief import make_brief\n", "app.services.strategy.momentum.engine", False,
     "engine.py", "app.services.trend_insight.brief.make_brief"),
    ("rev", "import app.services.trend_insight as ti\n", "app.services.analysis.scoring", False, "scoring.py",
     "imports app.services.trend_insight"),
])
def test_bypass_forms_are_caught(direction, source, module, is_package, where, marker):
    check = _violations if direction == "fwd" else _reverse_violations
    found = check(where, _imports_src(source, module, is_package))
    assert any(marker in v for v in found), found


_ALLOWED_SUMMARIZE = ("from __future__ import annotations\n"
                      "import numpy as np\nimport pandas as pd\nfrom collections.abc import Mapping\n"
                      "from typing import TYPE_CHECKING\n"
                      "from app.services.strategy.momentum.scorers import get_scorer\n"
                      "from app.services.strategy.momentum import bars, errors\n"
                      "import app.services.strategy.momentum.scorers\n"
                      "from .frame import compute\n"
                      "from . import brief\n"
                      "if TYPE_CHECKING:\n    from app.crud.llm_provider import ResolvedProvider\n"
                      "def f():\n    from app.services.ai_insight.chat_model import make_chat_model\n"
                      "class C:\n    async def g(self):\n        if True:\n"
                      "            from langchain_core.messages import HumanMessage, SystemMessage\n")


# Legal controls: an extractor that returned nothing could not pass the cases above, and these keep
# it from refusing every import.
@pytest.mark.parametrize("source,module,where", [
    (_ALLOWED_SUMMARIZE, f"{_TI}.summarize", "summarize.py"),
    ("from typing import TYPE_CHECKING as TC\nif TC:\n" + _TYPE_ONLY, f"{_TI}.summarize", "summarize.py"),
    ("import typing as t\nif t.TYPE_CHECKING:\n" + _TYPE_ONLY, f"{_TI}.summarize", "summarize.py"),
    ("from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n" + _TYPE_ONLY
     + "def f():\n    import polyagent\n    from polyagent import Discussion\n", f"{_TI}.agent", "agent.py"),
])
def test_allowed_import_forms_pass(source, module, where):
    imports = _imports_src(source, module, False)
    assert imports and _violations(where, imports) == []


def test_importing_the_package_loads_no_llm_or_infrastructure():
    code = (
        "import sys, app.services.trend_insight, app.services.trend_insight.agent; "
        "bad = sorted(k for k in sys.modules if k.startswith(('langchain', 'app.services.ai_insight', "
        "'app.services.scheduler', 'app.api', 'polyagent', 'sqlalchemy'))); print(bad)"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True, cwd=ROOT)
    assert out.stdout.strip() == "[]"
