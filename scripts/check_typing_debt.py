"""Fail when a module's typing debt override no longer suppresses an error."""

import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import tomllib


def main() -> int:
    config = Path("pyproject.toml").read_text()
    base, _, debt = config.partition("# ---- Typing debt baseline")
    overrides = tomllib.loads(debt.split("\n", 1)[1])["tool"]["mypy"]["overrides"]
    expected = {(module, code) for entry in overrides for module in entry["module"]
                for code in entry["disable_error_code"]}
    with TemporaryDirectory() as temp:
        path = Path(temp, "pyproject.toml")
        path.write_text(base)
        result = subprocess.run(
            [sys.executable, "-m", "mypy", "--config-file", str(path), "--cache-dir", temp, "--output", "json"],
            stdout=subprocess.PIPE, text=True,
        )
    if result.returncode not in (0, 1):
        print(result.stdout, file=sys.stderr)
        return result.returncode
    for line in result.stdout.splitlines():
        error = json.loads(line)
        if error["severity"] == "error":
            module = ".".join(Path(error["file"]).with_suffix("").parts)
            expected.discard((module.removesuffix(".__init__"), error["code"]))
    for module, code in sorted(expected):
        print(f"Unused typing debt: {module} [{code}]")
    return int(bool(expected))


if __name__ == "__main__":
    sys.exit(main())
