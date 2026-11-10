"""Structure of the strategy core: pure package, no infrastructure imports (task 1.1)."""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

PACKAGE = Path(__file__).resolve().parents[1] / "app" / "services" / "strategy" / "momentum"
FORBIDDEN = ("sqlalchemy", "app.services.scheduler", "app.core.database", "app.api", "app.models", "core_data")


def _imports(path: Path) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
    return names


def test_modules_present():
    expected = {"bars", "scorers", "signal", "selection", "hold", "policy", "paper", "cutoff", "replay",
                "snapshot", "presets", "jsonable", "errors", "wavelet"}
    assert expected <= {p.stem for p in PACKAGE.glob("*.py")}


def test_no_infrastructure_imports_in_source():
    for path in PACKAGE.glob("*.py"):
        for name in _imports(path):
            assert not name.startswith(FORBIDDEN), f"{path.name} imports {name}"


def test_importing_the_package_loads_no_infrastructure():
    code = (
        "import sys, app.services.strategy.momentum as m; "
        f"bad = [k for k in sys.modules if k.startswith({FORBIDDEN!r})]; print(bad)"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True,
                         cwd=PACKAGE.parents[3])
    assert out.stdout.strip() == "[]"
