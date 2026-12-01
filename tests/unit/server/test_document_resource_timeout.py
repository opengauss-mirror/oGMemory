from dataclasses import asdict
from uuid import UUID

import httpx
import pytest

from core.resource_models import DocumentResource
from providers import unified_config
from providers.resource_store.ragflow import RagFlowDocumentRef, RagFlowResourceAdapter
from providers.unified_config import OgMemConfig
from server import document_resource_runtime
from server.control_plane_store import ControlPlaneStore
from server.document_resource_runtime import DocumentResourceRuntime


@pytest.mark.parametrize(
    ("yaml_timeout", "env_timeout", "expected"),
    [(None, None, 10.0), (None, "35.5", 35.5), (60, None, 60.0), (45.25, "35.5", 45.25)],
    ids=["default", "environment", "yaml", "yaml-overrides-environment"],
)
def test_external_knowledge_timeout_reaches_http_requests(
    monkeypatch, tmp_path, yaml_timeout, env_timeout, expected
):
    external = {
        "provider": "ragflow",
        "base_url": "https://ragflow.example.com",
        "api_key": "fixture-provider-key",
        "account_namespaces": {},
    }
    if yaml_timeout is not None:
        external["request_timeout_seconds"] = yaml_timeout
    variable = "OGMEM_KNOWLEDGE_BASE_EXTERNAL_REQUEST_TIMEOUT_SECONDS"
    monkeypatch.delenv(variable, raising=False)
    if env_timeout is not None:
        monkeypatch.setenv(variable, env_timeout)
    monkeypatch.setattr(
        unified_config,
        "_load_yaml",
        lambda _path: {"knowledge_base": {"mode": "external", "external": external}},
    )
    config = OgMemConfig.load(str(tmp_path / "config.yaml"))
    assert config.knowledge_base.external.request_timeout_seconds == expected
    assert asdict(config.knowledge_base.external)["request_timeout_seconds"] == expected

    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "code": 0,
                "data": {
                    "docs": [
                        {
                            "id": "document-one",
                            "dataset_id": "dataset-one",
                            "ingestion_status": "COMPLETED",
                            "chunk_count": 1,
                        }
                    ]
                },
            },
        )

    transport = httpx.MockTransport(respond)
    monkeypatch.setattr(
        document_resource_runtime,
        "RagFlowResourceAdapter",
        lambda **kwargs: RagFlowResourceAdapter(**kwargs, transport=transport),
    )
    control = ControlPlaneStore(mount_prefix="", local_root=str(tmp_path / "control"))
    runtime = DocumentResourceRuntime(config, object(), control)
    resource = DocumentResource("acme", UUID(int=1), "release.md", "text/markdown")
    reference = RagFlowDocumentRef(resource, "dataset-one", "document-one")
    with runtime._adapter() as adapter:
        status = adapter.get_status(reference)
    assert status.ingestion_status == "COMPLETED"
    assert status.chunk_count == 1
    assert len(requests) == 1
    assert requests[0].extensions["timeout"] == dict.fromkeys(
        ("connect", "read", "write", "pool"), expected
    )
