"""Shared environment isolation for QwenPaw real-service tests."""

import pytest

TEST_MEMORY_URL = "http://127.0.0.1:8090"
_CLIENT_ENV_VARS = (
    "OG_MEMORY_URL", "OGMEMORY_URL",
    "OG_AUTH_ACCOUNT_ID", "OGMEMORY_ACCOUNT_ID", "OG_AUTH_USER_ID", "OGMEMORY_USER_ID",
    "OG_AUTH_AGENT_ID", "OGMEMORY_AGENT_ID", "OG_AUTH_API_KEY", "OGMEMORY_API_KEY",
    "OGMEMORY_TIMEOUT_SECONDS", "OGMEMORY_COMPOSE_TIMEOUT_SECONDS", "OGMEMORY_BOOTSTRAP_TIMEOUT_SECONDS", "OGMEMORY_TRACE_TIMEOUT_SECONDS", "OGMEM_TRACE_CAPTURE_CONTENT",
)


def isolate_qwenpaw_client_env(monkeypatch: pytest.MonkeyPatch) -> str:
    for name in _CLIENT_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    return TEST_MEMORY_URL


@pytest.fixture
def qwenpaw_real_service_env(monkeypatch: pytest.MonkeyPatch) -> str:
    return isolate_qwenpaw_client_env(monkeypatch)
