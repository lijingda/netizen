"""Keep native SDK imports and the two backend implementations separate."""

import ast
from importlib.util import resolve_name
from pathlib import Path
import unittest


PACKAGE = Path(__file__).resolve().parents[1] / "netizen_cli"
CODEX = "netizen_cli.runtime.codex"
AGY = "netizen_cli.runtime.agy"


def _imports(path: Path):
    package = ".".join(path.parent.relative_to(PACKAGE.parent).parts)
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), filename=str(path))):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name, node
        elif isinstance(node, ast.ImportFrom):
            source = resolve_name("." * node.level + (node.module or ""), package)
            for alias in node.names:
                yield f"{source}.{alias.name}", node


def _under(name: str, package: str) -> bool:
    return name == package or name.startswith(package + ".")


class BackendBoundariesTest(unittest.TestCase):
    def test_backend_imports(self):
        for path in PACKAGE.rglob("*.py"):
            module = ".".join(path.relative_to(PACKAGE.parent).with_suffix("").parts)
            codex = _under(module, CODEX)
            agy = _under(module, AGY)
            for name, node in _imports(path):
                if _under(name, "openai_codex"):
                    allowed = codex or module == "netizen_cli.main"
                elif _under(name, "acp"):
                    allowed = agy
                else:
                    allowed = not (codex and _under(name, AGY) or agy and _under(name, CODEX))
                if not allowed:
                    self.fail(f"{module}:{node.lineno} imports {name} via {ast.unparse(node)}")
