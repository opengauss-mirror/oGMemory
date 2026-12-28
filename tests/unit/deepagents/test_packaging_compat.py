"""Verify Deep Agents wheel/sdist packaging and legacy import compatibility."""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import tarfile
import textwrap
import zipfile
from pathlib import Path

import pytest

hb = pytest.importorskip("hatchling.build")

ROOT = Path(__file__).resolve().parents[3]
EXPECTED_PLUGIN_WHEEL_ENTRIES = [
    "plugins/__init__.py",
    "plugins/deepagents/__init__.py",
    "plugins/deepagents/middleware.py",
]
EXPECTED_LEGACY_WHEEL_ENTRIES = [
    "integrations/__init__.py",
    "integrations/deepagents/__init__.py",
    "integrations/deepagents/middleware.py",
]


def _wheel_entries(wheel_path: Path) -> tuple[list[str], list[str]]:
    with zipfile.ZipFile(wheel_path) as archive:
        names = archive.namelist()
    plugins = sorted(name for name in names if name.startswith("plugins/"))
    legacy = sorted(name for name in names if name.startswith("integrations/"))
    return plugins, legacy


def _install_wheel(wheel_path: Path, target_dir: Path, cwd: Path) -> None:
    if importlib.util.find_spec("pip") is not None:
        subprocess.run(
            [
                sys.executable,
                "-m",
                "pip",
                "install",
                "--no-deps",
                "--no-index",
                "--target",
                str(target_dir),
                str(wheel_path),
            ],
            cwd=cwd,
            check=True,
            capture_output=True,
            text=True,
        )
    else:
        with zipfile.ZipFile(wheel_path) as archive:
            archive.extractall(target_dir)


def test_wheel_and_sdist_preserve_deepagents_and_legacy_shim(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(ROOT)

    wheel_dir = tmp_path / "wheel"
    wheel_dir.mkdir()
    wheel_path = wheel_dir / hb.build_wheel(str(wheel_dir))
    assert _wheel_entries(wheel_path) == (
        EXPECTED_PLUGIN_WHEEL_ENTRIES,
        EXPECTED_LEGACY_WHEEL_ENTRIES,
    )

    sdist_dir = tmp_path / "sdist"
    sdist_dir.mkdir()
    sdist_path = sdist_dir / hb.build_sdist(str(sdist_dir))
    extract_dir = tmp_path / "extracted_sdist"
    extract_dir.mkdir()
    with tarfile.open(sdist_path, "r:gz") as archive:
        sdist_names = archive.getnames()
        if hasattr(tarfile, "data_filter"):
            archive.extractall(extract_dir, filter="data")
        else:
            archive.extractall(extract_dir)

    sdist_plugins = sorted(name for name in sdist_names if "/plugins/" in name)
    assert any(name.endswith("/plugins/__init__.py") for name in sdist_plugins)
    assert any(name.endswith("/plugins/deepagents/__init__.py") for name in sdist_plugins)
    assert any(name.endswith("/plugins/deepagents/middleware.py") for name in sdist_plugins)
    assert any(
        name.endswith("/plugins/deepagents/_compat/integrations_init.py")
        for name in sdist_plugins
    )
    assert any(
        name.endswith("/plugins/deepagents/_compat/deepagents_init.py")
        for name in sdist_plugins
    )
    assert any(
        name.endswith("/plugins/deepagents/_compat/deepagents_middleware.py")
        for name in sdist_plugins
    )
    assert all(
        name.endswith("/plugins/__init__.py") or "/plugins/deepagents/" in name
        for name in sdist_plugins
    )

    source_root = extract_dir / sdist_path.name.removesuffix(".tar.gz")
    rebuilt_dir = tmp_path / "wheel_from_sdist"
    rebuilt_dir.mkdir()
    monkeypatch.chdir(source_root)
    rebuilt_wheel = rebuilt_dir / hb.build_wheel(str(rebuilt_dir))
    assert _wheel_entries(rebuilt_wheel) == (
        EXPECTED_PLUGIN_WHEEL_ENTRIES,
        EXPECTED_LEGACY_WHEEL_ENTRIES,
    )

    installed_site = tmp_path / "installed_site"
    installed_site.mkdir()
    _install_wheel(rebuilt_wheel, installed_site, cwd=tmp_path)

    probe = textwrap.dedent(
        """
        import importlib.util
        import pathlib
        import sys
        import types
        import warnings

        site = pathlib.Path(sys.argv[1]).resolve()
        sys.path.insert(0, str(site))
        if (
            importlib.util.find_spec("langchain") is None
            or importlib.util.find_spec("langchain_core") is None
            or importlib.util.find_spec("langgraph") is None
        ):
            for mod_name in (
                "langchain",
                "langchain.agents",
                "langchain.agents.middleware",
                "langchain.agents.middleware.types",
                "langchain_core",
                "langchain_core.messages",
                "langgraph",
                "langgraph.config",
                "langgraph.runtime",
                "langgraph.types",
            ):
                sys.modules[mod_name] = types.ModuleType(mod_name)

            class _DummyBase:
                def __class_getitem__(cls, item):
                    return cls

            sys.modules["langchain.agents.middleware"].AgentMiddleware = _DummyBase
            sys.modules["langchain.agents.middleware"].AgentState = dict
            sys.modules["langchain.agents.middleware"].ModelRequest = object
            sys.modules["langchain.agents.middleware"].ModelResponse = object
            sys.modules["langchain.agents.middleware.types"].PrivateStateAttr = (
                lambda *a, **k: None
            )
            sys.modules["langchain.agents.middleware.types"].ToolCallRequest = object
            sys.modules["langchain_core.messages"].BaseMessage = object
            sys.modules["langchain_core.messages"].HumanMessage = object
            sys.modules["langchain_core.messages"].ToolMessage = object
            sys.modules["langchain_core.messages"].convert_to_messages = lambda x: x
            sys.modules["langgraph.config"].get_config = lambda: {}
            sys.modules["langgraph.runtime"].Runtime = object
            sys.modules["langgraph.types"].Command = object
            sys.modules["langgraph.types"].Overwrite = object

        import plugins.deepagents as new_pkg
        from plugins.deepagents import OGMemoryMiddleware as NewMiddleware

        assert pathlib.Path(new_pkg.__file__).resolve().is_relative_to(site), new_pkg.__file__

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", DeprecationWarning)
            import integrations.deepagents as old_pkg
            from integrations.deepagents import OGMemoryMiddleware as OldMiddleware
            from integrations.deepagents.middleware import (
                OGMemoryMiddleware as OldSubMiddleware,
                TraceCaptureError as OldError,
                _serialize as old_serialize,
            )

        assert pathlib.Path(old_pkg.__file__).resolve().is_relative_to(site), old_pkg.__file__
        assert OldMiddleware is NewMiddleware
        assert OldSubMiddleware is NewMiddleware
        assert OldError is new_pkg.middleware.TraceCaptureError
        assert old_serialize is new_pkg.middleware._serialize
        assert len(caught) >= 2
        assert all(issubclass(item.category, DeprecationWarning) for item in caught)
        """
    )
    env = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
    env["PYTHONPATH"] = str(installed_site)
    result = subprocess.run(
        [sys.executable, "-c", probe, str(installed_site)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr or result.stdout
