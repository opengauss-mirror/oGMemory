# oGMemory is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Choose a FAISS distribution and check it in the Python used by the service."""

from __future__ import annotations

import hashlib
import platform
import re
import subprocess
import sys
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import BadZipFile, ZipFile

from cli.lib.colors import fail, info, ok, warn
from cli.lib.process import find_project_root

_WHEEL = (
    Path(__file__).resolve().parents[1]
    / "vendor"
    / "faiss_cpu-1.8.0+kunpeng.1-cp311-cp311-linux_aarch64.whl"
)
_SHA256 = "1309502074bc9b618c823fde4faa0f6b64c816c2a261f859f7d6b64051ecdf3d"
_EXTENSION = "faiss/_swigfaiss.cpython-311-aarch64-linux-gnu.so"


def _supported_cpu(cpuinfo: str) -> bool:
    # Linux often lists only MIDR fields on ARM, without a marketing name.
    text = cpuinfo.lower()
    kunpeng = "kunpeng" in text or "鲲鹏" in text
    for stanza in re.split(r"\n\s*\n", text):
        fields = {k.strip(): v.strip() for k, v in re.findall(r"^([^:\n]+):(.*)$", stanza, re.M)}
        if fields.get("cpu implementer") == "0x48" and fields.get("cpu part") == "0xd01":
            kunpeng = True  # HiSilicon TaiShan v110 (Kunpeng 920)
    features = re.findall(r"^features\s*:(.*)$", text, re.M)
    return (
        kunpeng
        and bool(features)
        and all({"asimdfhm", "asimddp"}.issubset(line.split()) for line in features)
    )


def _kunpeng_wheel() -> Path | None:
    if (
        sys.platform != "linux"
        or platform.machine().lower() not in {"aarch64", "arm64"}
        or sys.implementation.name != "cpython"
        or sys.version_info[:2] != (3, 11)
    ):
        return None
    try:
        if not _supported_cpu(Path("/proc/cpuinfo").read_text(errors="replace")):
            return None
        wheel = _WHEEL.read_bytes()
        if hashlib.sha256(wheel).hexdigest() != _SHA256:
            print(warn("Kunpeng wheel checksum mismatch. Using standard faiss-cpu."))
            return None
        # Resolve the actual wheel's dependencies and versioned symbols before
        # replacing any installed FAISS. ctypes.CDLL always uses RTLD_NOW on POSIX
        # and does not run the Python module initializer or require NumPy.
        with (
            TemporaryDirectory(prefix="ogmem-faiss-") as directory,
            ZipFile(BytesIO(wheel)) as archive,
        ):
            extension = Path(archive.extract(_EXTENSION, directory)).resolve()
            loaded = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-S",
                    "-c",
                    "import ctypes, sys; ctypes.CDLL(sys.argv[1])",
                    str(extension),
                ],
                cwd=find_project_root(),
                capture_output=True,
                timeout=15,
                check=False,
            )
        if loaded.returncode:
            lines = (loaded.stderr or b"").decode(errors="replace").strip().splitlines()
            reason = lines[-1] if lines else f"exit code {loaded.returncode}"
            print(warn(f"Cannot load Kunpeng FAISS ({reason}). Using standard faiss-cpu."))
            return None
    except (OSError, BadZipFile, KeyError, subprocess.TimeoutExpired) as exc:
        print(warn(f"Kunpeng detection unavailable ({exc}). Using standard faiss-cpu."))
        return None
    return _WHEEL


def check_faiss(expected: str = "") -> bool:
    # A native extension can terminate the interpreter on unsupported hardware.
    try:
        result = subprocess.run(
            [sys.executable, "-m", "cli.lib.faiss_install", expected],
            cwd=find_project_root(),
            timeout=45,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(warn(f"FAISS check failed ({exc})"))
        return False
    return result.returncode == 0


def install_faiss(extras: list[str], *, use_uv: bool) -> bool:
    # Bind both installers to the interpreter used by ogmem start. The normal
    # faiss extra requires >=1.16.1 and would replace the bundled 1.8.0 wheel.
    installer = (
        ["uv", "pip", "install", "--python", sys.executable]
        if use_uv
        else [sys.executable, "-m", "pip", "install"]
    )
    root = find_project_root()
    wheel = _kunpeng_wheel()
    if wheel:
        print(info(f"Installing Kunpeng FAISS from {wheel.name}"))
        project = ".[" + ",".join(extras) + "]" if extras else "."
        result = subprocess.run([*installer, "-e", project, str(wheel)], cwd=root, check=False)
        if result.returncode == 0 and check_faiss("kunpeng"):
            return True
        print(warn("Kunpeng FAISS installation or check failed. Retrying with standard faiss-cpu."))

    # The resolver may find another compatible build in the allowed range.
    print(
        info(
            "Installing standard faiss-cpu. The 1.16.1 wheels in uv.lock target CPython on "
            "x86-64 and ARM64 with Linux (glibc >= 2.27 or musl >= 1.2), macOS 15+, "
            "or Windows (CPython 3.11-3.14)."
        )
    )
    project = ".[" + ",".join([*extras, "faiss"]) + "]"
    result = subprocess.run([*installer, "-e", project], cwd=root, check=False)
    if result.returncode != 0 or not check_faiss("standard"):
        print(fail("FAISS installation or search check failed. Configuration was not saved."))
        return False
    return True


def _probe(expected: str) -> None:
    from importlib.metadata import version

    import faiss
    import numpy as np

    release = version("faiss-cpu")
    if expected == "kunpeng":
        if release != "1.8.0+kunpeng.1" or faiss.__version__ != "1.8.0":
            raise RuntimeError(f"Unexpected Kunpeng FAISS version {release}")
        # Filtered searches alone can bypass the BoostKit FP32 kernels.
        batch = np.eye(32, dtype=np.float32)
        query = np.arange(32, dtype=np.float32)
        products = np.empty(32, dtype=np.float32)
        faiss.fvec_inner_products_ny(
            faiss.swig_ptr(products), faiss.swig_ptr(query), faiss.swig_ptr(batch), 32, 32
        )
        if not np.array_equal(products, query):
            raise RuntimeError("Kunpeng FAISS batch inner products failed")
    if expected == "standard" and "kunpeng" in release:
        raise RuntimeError("Kunpeng wheel was not replaced")

    index = faiss.IndexFlatIP(3)
    vectors = np.eye(3, dtype=np.float32)
    index.add(vectors)
    ids = np.array([1, 2], dtype=np.int64)
    selector = faiss.IDSelectorArray(ids)
    # The unfiltered winner (0) must be excluded before ranking.
    query = np.array([[1, 0.5, 0]], dtype=np.float32)
    scores, labels = index.search(query, 1, params=faiss.SearchParameters(sel=selector))
    if labels[0, 0] != 1 or scores[0, 0] != 0.5:
        raise RuntimeError("FAISS candidate filtering failed")
    removed = index.remove_ids(np.array([1], dtype=np.int64))
    if removed != 1 or not np.array_equal(index.reconstruct(1), vectors[2]):
        raise RuntimeError("FAISS removal changed vector order")
    print(ok(f"faiss-cpu {release} passed filtered search and deletion checks"))


if __name__ == "__main__":
    _probe(sys.argv[1] if len(sys.argv) > 1 else "")
