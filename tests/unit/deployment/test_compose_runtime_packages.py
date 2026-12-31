"""Keep first-party runtime imports inside the standalone image's COPY boundary."""

import ast
import shlex
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


def test_compose_image_includes_runtime_package_dependencies():
    # Early CPython 3.11 shares AST recursion state between threads (gh-106905).
    # Keep this scan separate from background threads in the pytest worker.
    result = subprocess.run(
        [sys.executable, "-I", "-S", "-X", "utf8", __file__],
        capture_output=True,
        encoding="utf-8",
        timeout=120,
    )
    assert result.returncode == 0, result.stderr


def _check_runtime_packages():
    packages = {path.name for path in ROOT.iterdir() if (path / "__init__.py").is_file()}
    copied = set()
    for line in (ROOT / "docker/Dockerfile.compose").read_text().splitlines():
        if not line.startswith("COPY "):
            continue
        parts = shlex.split(line, comments=True)
        if len(parts) == 3 and parts[0] == "COPY":
            source, destination = parts[1:]
            name = source.rstrip("/")
            if name in packages and destination == f"/opt/ogmem/{name}/":
                copied.add(name)

    assert {"server", "cli"} <= copied, "Standalone HTTP and MCP entry packages must be copied"

    # Check all shipped packages, including lazy imports used after startup.
    # Benchmark and optional integration scripts are not standalone services.
    files = sorted(path for name in copied for path in (ROOT / name).rglob("*.py"))
    files.extend(
        ROOT / "scripts" / name
        for name in (
            "standalone_runtime.py",
            "run_index_service.py",
        )
    )
    missing = []
    for path in files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            names = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names = [node.module]
            for name in names:
                package = name.split(".")[0]
                if package in packages - copied:
                    missing.append(f"{path.relative_to(ROOT)}:{node.lineno}: {name}")
    assert not missing, "Runtime packages missing from Dockerfile.compose:\n" + "\n".join(missing)


if __name__ == "__main__":
    _check_runtime_packages()
