"""FAISS onboarding must always verify the wheel in the service interpreter."""

import hashlib
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

import pytest

from cli.commands import onboard
from cli.lib import faiss_install as installer

KUNPENG = """processor : 0
Features : fp asimd asimdhp asimdfhm asimddp
CPU implementer : 0x48
CPU part : 0xd01
"""


@pytest.fixture
def arm_host(monkeypatch):
    monkeypatch.setattr(
        installer,
        "sys",
        SimpleNamespace(
            executable=sys.executable,
            implementation=sys.implementation,
            platform="linux",
            version_info=(3, 11, 2),
        ),
    )
    monkeypatch.setattr(installer.platform, "machine", lambda: "aarch64")
    monkeypatch.setattr(Path, "read_text", lambda *a, **kw: KUNPENG)


@pytest.mark.parametrize(
    "cpuinfo",
    [
        KUNPENG.replace("0x48", "0x41"),
        KUNPENG.replace("0xd01", "0x000"),
        KUNPENG.replace("asimdfhm", ""),
        KUNPENG + "\nprocessor : 1\nFeatures : fp asimd asimddp\n",
        "model name : Kunpeng 920",
    ],
)
def test_unknown_cpu_or_missing_instructions_use_standard_wheel(cpuinfo):
    assert not installer._supported_cpu(cpuinfo)


def test_different_abi_and_bad_wheel_are_rejected(arm_host, monkeypatch, tmp_path):
    monkeypatch.setattr(installer.sys, "version_info", (3, 12))
    assert installer._kunpeng_wheel() is None
    monkeypatch.setattr(installer.sys, "version_info", (3, 11))
    corrupt = tmp_path / "wrong.whl"
    corrupt.write_bytes(b"bad")
    monkeypatch.setattr(installer, "_WHEEL", corrupt)
    assert installer._kunpeng_wheel() is None


def test_native_loader_rejects_unloadable_extension_before_install(
    arm_host, monkeypatch, tmp_path, capsys
):
    # Exercise the actual loader in a child process, even on non-ARM CI hosts.
    wheel = tmp_path / "test.whl"
    with ZipFile(wheel, "w") as archive:
        archive.writestr(installer._EXTENSION, b"invalid native extension")
    monkeypatch.setattr(installer, "_WHEEL", wheel)
    monkeypatch.setattr(installer, "_SHA256", hashlib.sha256(wheel.read_bytes()).hexdigest())
    assert installer._kunpeng_wheel() is None
    assert "Cannot load Kunpeng FAISS" in capsys.readouterr().out


@pytest.mark.parametrize("uv", [True, False])
@pytest.mark.parametrize(
    "outcome",
    ["success", "no_libs", "bad_abi", "timeout", "install_error", "native_crash", "both_failed"],
)
def test_choose_and_verify_distribution_from_subdirectory(
    arm_host, monkeypatch, tmp_path, capsys, uv, outcome
):
    root = tmp_path / "project with spaces"
    subdir = root / "docs" / "guide"
    subdir.mkdir(parents=True)
    (root / "pyproject.toml").touch()
    monkeypatch.chdir(subdir)
    calls = []
    probes = []
    extensions = []

    def run(cmd, **kwargs):
        assert kwargs["cwd"] == root
        if "-c" in cmd:
            assert not calls
            extension = Path(cmd[-1])
            with ZipFile(installer._WHEEL) as wheel:
                assert extension.read_bytes() == wheel.read(
                    "faiss/_swigfaiss.cpython-311-aarch64-linux-gnu.so"
                )
            extensions.append(extension)
            if outcome == "bad_abi":
                return subprocess.CompletedProcess(cmd, 1, stderr=b"GLIBCXX_3.4.30 not found")
            if outcome == "timeout":
                raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])
            return subprocess.CompletedProcess(cmd, int(outcome == "no_libs"))
        if "install" in cmd:
            assert extensions and not extensions[0].exists()
            calls.append(cmd)
            if outcome == "bad_abi":
                return subprocess.CompletedProcess(cmd, 1)
            return subprocess.CompletedProcess(
                cmd, int(outcome == "install_error" and len(calls) == 1)
            )
        assert cmd[:3] == [sys.executable, "-m", "cli.lib.faiss_install"]
        probes.append(cmd[-1])
        crashed = outcome == "both_failed" or (cmd[-1] == "kunpeng" and outcome == "native_crash")
        return subprocess.CompletedProcess(cmd, -4 if crashed else 0)

    monkeypatch.setattr(onboard.shutil, "which", lambda _: "uv" if uv else None)
    monkeypatch.setattr(installer.subprocess, "run", run)
    result = onboard._step_install_deps(
        SimpleNamespace(non_interactive=True), {"provider": "st"}, {"type": "faiss"}
    )
    output = capsys.readouterr().out
    assert result is (outcome not in {"both_failed", "bad_abi"})
    assert all(sys.executable in cmd for cmd in calls)
    if outcome in {"no_libs", "bad_abi", "timeout"}:
        assert len(calls) == 1
        assert str(installer._WHEEL) not in calls[0]
    else:
        assert calls[0][-2:] == [".[sentence-transformers]", str(installer._WHEEL)]
    if outcome == "success":
        assert len(calls) == 1
        assert probes == ["kunpeng"]
        assert "glibc" not in output
    else:
        assert calls[-1][-1] == ".[sentence-transformers,faiss]"
        if outcome == "bad_abi":
            assert not probes
            assert "GLIBCXX_3.4.30 not found" in output
        else:
            assert probes[-1] == "standard"
        assert "glibc >= 2.27 or musl >= 1.2" in output
        assert "macOS 15+" in output and "Windows (CPython 3.11-3.14)" in output
        if outcome in {"native_crash", "both_failed"}:
            assert probes == ["kunpeng", "standard"]


def test_current_faiss_can_run_isolated_probe(monkeypatch):
    pytest.importorskip("faiss")
    monkeypatch.chdir(Path(__file__).parent)
    assert installer.check_faiss()
