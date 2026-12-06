import json
from unittest.mock import Mock

import pytest
import yaml
from pyagfs.exceptions import AGFSClientError

from fs.agfs_adapter import client as clients
from fs.agfs_adapter.client import create_agfs_client
from providers.unified_config import OgMemConfig


def test_bundled_transport_and_explicit_http_endpoint(tmp_path, monkeypatch):
    config = tmp_path / "ogmemory.yaml"
    config.write_text("{}")
    monkeypatch.delenv("AGFS_TRANSPORT", raising=False)
    monkeypatch.delenv("AGFS_BASE_URL", raising=False)
    monkeypatch.setenv("AGFS_DEFAULT_TRANSPORT", "native")
    assert OgMemConfig.load(str(config)).agfs_transport == "native"

    url = "http://storage:1833"
    monkeypatch.setenv("AGFS_BASE_URL", url)
    cfg = OgMemConfig.load(str(config))
    assert cfg.agfs_transport == "http"
    assert create_agfs_client(cfg).api_base == url + "/api/v1"

    config.write_text("agfs:\n  transport: native\n")
    assert OgMemConfig.load(str(config)).agfs_transport == "native"


@pytest.fixture
def native_library(tmp_path, monkeypatch):
    library = Mock()
    library.AGFS_ConfigureCache.return_value = None
    monkeypatch.setattr(clients.c, "CDLL", lambda _: library)
    # Process-global state belongs to this test's library only.
    monkeypatch.setattr(clients, "_consumer_configs", {})
    monkeypatch.setattr(clients, "_mounts", {})
    return library


@pytest.mark.parametrize("backend", [None, "filesystem", "other"])
def test_native_cachefs_configures_without_pathlock_symbol(tmp_path, native_library, backend):
    del native_library.AGFS_PathLock
    settings = {
        "cache": {"provider": "redis", "params": {"endpoints": ["redis://localhost:6379"]}},
        "cachefs": {"enabled": True, "namespace": "native", "mounts": ["/local"]},
        "plugins": {},
    }
    if backend is not None:
        settings["pathlock"] = {"backend": backend}
    config = tmp_path / "agfs.yaml"
    config.write_text(yaml.safe_dump(settings))
    clients.NativeAGFSClient(tmp_path / "library.so", config)
    clients.NativeAGFSClient(tmp_path / "library.so", config)
    native_library.AGFS_ConfigureCache.assert_called_once()
    assert json.loads(native_library.AGFS_ConfigureCache.call_args.args[0]) == {
        "cache": settings["cache"], "cachefs": settings["cachefs"],
        "pathlock": settings.get("pathlock"),
    }


def test_native_cachefs_requires_configuration_symbol(tmp_path, native_library):
    del native_library.AGFS_ConfigureCache
    config = tmp_path / "agfs.yaml"
    config.write_text("cachefs:\n  enabled: true\nplugins: {}\n")
    with pytest.raises(AGFSClientError, match="cache configuration support"):
        clients.NativeAGFSClient(tmp_path / "library.so", config)


def test_native_cache_pathlock_still_requires_pathlock_symbol(tmp_path, native_library):
    del native_library.AGFS_PathLock
    config = tmp_path / "agfs.yaml"
    config.write_text("cachefs:\n  enabled: true\npathlock:\n  backend: cache\nplugins: {}\n")
    with pytest.raises(AGFSClientError, match="cache pathlock support"):
        clients.NativeAGFSClient(tmp_path / "library.so", config)


@pytest.mark.parametrize("replacement", [
    "cachefs:\n  enabled: true\n  namespace: second\nplugins: {}\n",
    "cachefs:\n  enabled: false\nplugins: {}\n",
])
def test_native_cachefs_rejects_conflicting_configuration(tmp_path, native_library, replacement):
    config = tmp_path / "agfs.yaml"
    config.write_text("cachefs:\n  enabled: true\n  namespace: first\nplugins: {}\n")
    clients.NativeAGFSClient(tmp_path / "library.so", config)
    config.write_text(replacement)
    with pytest.raises(AGFSClientError, match="Conflicting native cache consumer configuration"):
        clients.NativeAGFSClient(tmp_path / "library.so", config)


def test_native_client_without_cache_settings_preserves_existing_consumers(tmp_path, native_library):
    config = tmp_path / "agfs.yaml"
    config.write_text("cachefs:\n  enabled: true\n  namespace: native\nplugins: {}\n")
    clients.NativeAGFSClient(tmp_path / "library.so", config)
    config.write_text("plugins: {}\n")
    clients.NativeAGFSClient(tmp_path / "library.so", config)
    native_library.AGFS_ConfigureCache.assert_called_once()


@pytest.mark.parametrize(("message", "status"), [
    ("failed to stat: stat /data/not found/account: permission denied", 403),
    ("failed to stat: stat /data/permission denied/account: no such file or directory", 404),
    ("mkdir: /not found: permission denied (use a mounted directory)", 403),
    ("not found: no such directory: /local/tenant", 404),
    ("already exists: directory already exists: /local/not found", 409),
    ("failed to stat: stat /data/not found/account: input/output error", None),
    ("failed to stat: stat /data/not found/account: not a directory", None),
    ("not a directory: /local/file: permission denied (archive)", None),
    ("is a directory: /local/file: permission denied (archive)", None),
    ("directory not empty: /local/file: permission denied (archive)", None),
    ("remove: /local/file: permission denied (archive)", 403),
    ("remove: /local/file: not found", 404),
    ("remove: missing: not found", 404),
    ("mkdir: relative path: permission denied (use a mounted directory)", 403),
])
def test_native_agfs_classifies_error_reason_without_searching_paths(message, status, monkeypatch):
    from types import SimpleNamespace

    from fs.agfs_adapter.client import NativeAGFSClient, is_agfs_path_missing, rejection_status

    client = NativeAGFSClient.__new__(NativeAGFSClient)
    client.lib = SimpleNamespace(AGFS_GetLastError=lambda _: None)
    monkeypatch.setattr(client, "_string", lambda _: message)
    with pytest.raises(AGFSClientError) as failure:
        client._error(1)
    assert rejection_status(failure.value) == status
    assert is_agfs_path_missing(failure.value) is (status == 404)


def test_native_agfs_missing_backing_directory_is_a_volume_error(tmp_path):
    from fs.agfs_adapter.client import AGFSUnclassifiedError, NativeAGFSClient, is_agfs_path_missing

    client = NativeAGFSClient.__new__(NativeAGFSClient)
    client._volumes = (('/local', str(tmp_path / 'missing-volume')),)
    with pytest.raises(AGFSUnclassifiedError, match='cannot open AGFS volume lock') as failure:
        with client._volume_lock('/local/accounts', shared=True):
            pytest.fail('cannot read without the volume lock')
    assert not is_agfs_path_missing(failure.value)
