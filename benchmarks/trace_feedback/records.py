"""Content-addressed records shared by the offline acceptance runners."""

import hashlib
import json
from pathlib import Path

from benchmarks.swebench.prepare import digest, read_json


def source_hash(root, paths):
    files = {}
    for name in paths:
        path = root / name
        for file in sorted(path.rglob("*.py")) if path.is_dir() else [path]:
            files[str(file.relative_to(root))] = hashlib.sha256(file.read_bytes()).hexdigest()
    return digest(files)


def build_hash():
    import core.models

    root = Path(core.models.__file__).resolve().parents[1]
    return source_hash(root, ("core", "retrieval", "providers", "server", "service", "fs", "session",
                              "benchmarks/swebench/prepare.py", "uv.lock"))


def ref(name, value):
    key = digest(value)
    return {"id": f"{name}/{key[:16]}", "version": 1, "sha256": key}


def seal(path, value):
    """Publish once. A partial write or a modified record is not readable as a receipt."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    key = ref(path.stem, value)
    with path.open("x", encoding="utf-8") as stream:
        json.dump({"ref": key, "data": value}, stream, ensure_ascii=False, indent=2, allow_nan=False)
    return key


def checked(path):
    record = read_json(path)
    if record["ref"] != ref(path.stem, record["data"]):
        raise ValueError(f"record mismatch: {path}")
    return record
