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
