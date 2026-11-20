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
    src = ("from __future__ import annotations\n"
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
    assert _violations("summarize.py", _imports_src(src, "app.services.trend_insight.summarize", False)) == []


_TYPE_ONLY = "    from app.crud.llm_provider import ResolvedProvider\n"


@pytest.mark.parametrize("source", [
    "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n" + _TYPE_ONLY,
    "from typing import TYPE_CHECKING as TC\nif TC:\n" + _TYPE_ONLY,
    "import typing\nif typing.TYPE_CHECKING:\n" + _TYPE_ONLY,
    "import typing as t\nif t.TYPE_CHECKING:\n" + _TYPE_ONLY,
])
def test_type_checking_guards_are_recognised_by_binding(source):
    assert _violations("summarize.py", _imports_src(source, "app.services.trend_insight.summarize", False)) == []


@pytest.mark.parametrize("source", [
    "TYPE_CHECKING = True\nif TYPE_CHECKING:\n" + _TYPE_ONLY,                       # never imported
    "from typing import TYPE_CHECKING\nTYPE_CHECKING = True\nif TYPE_CHECKING:\n" + _TYPE_ONLY,
    "from typing import TYPE_CHECKING as TC\nTC = 1\nif TC:\n" + _TYPE_ONLY,
    "from typing import TYPE_CHECKING\nfrom os import sep as TYPE_CHECKING\nif TYPE_CHECKING:\n" + _TYPE_ONLY,
    "import typing\ntyping.TYPE_CHECKING = True\nif typing.TYPE_CHECKING:\n" + _TYPE_ONLY,
    "from typing import TYPE_CHECKING\nfor TYPE_CHECKING in (1,):\n    pass\nif TYPE_CHECKING:\n" + _TYPE_ONLY,
    "from typing import TYPE_CHECKING\nif (TYPE_CHECKING := 1):\n" + _TYPE_ONLY,
    "from typing_extensions import TYPE_CHECKING\nif TYPE_CHECKING:\n" + _TYPE_ONLY,
    "import importlib\n",
    "def f():\n    import importlib\n    importlib.import_module('app.api')\n",
    "def f():\n    __import__('app.services.scheduler')\n",
    "import builtins\ndef f():\n    builtins.__import__('app.api')\n",
])
def test_guard_rebinding_and_dynamic_imports_are_refused(source):
    assert _violations("summarize.py", _imports_src(source, "app.services.trend_insight.summarize", False))


@pytest.mark.parametrize("source,module,where", [
    # momentum: the package object, a star, or a parent import (absolute and relative)
    ("from app.services.strategy import momentum\n", "app.services.trend_insight.frame", "frame.py"),
    ("import app.services.strategy.momentum as m\n", "app.services.trend_insight.frame", "frame.py"),
    ("import app.services.strategy.momentum\n", "app.services.trend_insight.frame", "frame.py"),
    ("from app.services.strategy.momentum import *\n", "app.services.trend_insight.frame", "frame.py"),
    ("from ..strategy import momentum\n", "app.services.trend_insight.frame", "frame.py"),
    ("from ..strategy.momentum import *\n", "app.services.trend_insight.frame", "frame.py"),
    ("from app.services.strategy.momentum import bars, replay\n", "app.services.trend_insight.frame",
     "frame.py"),
    ("from .frame import *\n", "app.services.trend_insight.brief", "brief.py"),
    # a module-level if / try is still the top level
    ("if True:\n    from app.services.ai_insight.chat_model import make_chat_model\n",
     "app.services.trend_insight.summarize", "summarize.py"),
    ("try:\n    from langchain_core.messages import HumanMessage\nexcept ImportError:\n    pass\n",
     "app.services.trend_insight.summarize", "summarize.py"),
    ("if TYPE_CHECKING:\n    pass\nelse:\n    from app.crud.llm_provider import ResolvedProvider\n",
     "app.services.trend_insight.summarize", "summarize.py"),
    ("from app.crud.llm_provider import ResolvedProvider\n", "app.services.trend_insight.summarize",
     "summarize.py"),
    ("def f():\n    from app.crud.llm_provider import resolve_provider\n",
     "app.services.trend_insight.summarize", "summarize.py"),
    ("if TYPE_CHECKING:\n    from app.crud.llm_provider import ResolvedProvider\n",
     "app.services.trend_insight.brief", "brief.py"),
    # cross-layer dependencies outside the allowlist
    ("from app.services.screening.provider import MarketDataProvider\n", "app.services.trend_insight.app",
     "app.py"),
    ("from app.services.analysis import scoring\n", "app.services.trend_insight.app", "app.py"),
    ("from app.crud import instrument\n", "app.services.trend_insight.app", "app.py"),
    ("from app.models.instrument import Instrument\n", "app.services.trend_insight.app", "app.py"),
    ("import core_data\n", "app.services.trend_insight.app", "app.py"),
    ("import openai\n", "app.services.trend_insight.summarize", "summarize.py"),
    ("def f():\n    import anthropic\n", "app.services.trend_insight.summarize", "summarize.py"),
    ("import sqlalchemy\n", "app.services.trend_insight.ports", "ports.py"),
    # polyagent: agent.py only, and only inside a function
    ("import polyagent\n", "app.services.trend_insight.agent", "agent.py"),
    ("from polyagent import Discussion\n", "app.services.trend_insight.agent", "agent.py"),
    ("try:\n    import polyagent\nexcept ImportError:\n    pass\n", "app.services.trend_insight.agent",
     "agent.py"),
    ("def f():\n    import polyagent\n", "app.services.trend_insight.summarize", "summarize.py"),
    ("def f():\n    from polyagent import Discussion\n", "app.services.trend_insight.app", "app.py"),
    ("def f():\n    from app.services.trend_agent import agent_config\n", "app.services.trend_insight.agent",
     "agent.py"),
    ("from app.crud.llm_provider import ResolvedProvider\n", "app.services.trend_insight.agent", "agent.py"),
])
def test_gemini_bypass_forms_are_caught(source, module, where):
    assert _violations(where, _imports_src(source, module, False))


def test_agent_lazy_polyagent_imports_pass():
    source = ("from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n"
              "    from app.crud.llm_provider import ResolvedProvider\n"
              "def f():\n    import polyagent\n    from polyagent import Discussion\n")
    assert _violations("agent.py", _imports_src(source, "app.services.trend_insight.agent", False)) == []


def test_importing_the_package_loads_no_llm_or_infrastructure():
    code = (
        "import sys, app.services.trend_insight, app.services.trend_insight.agent; "
        "bad = sorted(k for k in sys.modules if k.startswith(('langchain', 'app.services.ai_insight', "
        "'app.services.scheduler', 'app.api', 'polyagent', 'sqlalchemy'))); print(bad)"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True, cwd=ROOT)
    assert out.stdout.strip() == "[]"
