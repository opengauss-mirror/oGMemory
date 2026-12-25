"""In-process httpx transport forwarding QwenPaw requests through Flask routes."""

import json
from dataclasses import dataclass
from typing import Any

import httpx

WAIT, COMPACT, TURN = "/api/v1/call/wait_until_idle", "/api/v1/compact", "/api/v1/after_turn"
_ROUTES = frozenset({WAIT, COMPACT, TURN})
_STRIPPED_REQUEST_HEADERS = frozenset({"host", "content-length"})


@dataclass(frozen=True)
class ServiceCall:
    path: str
    request_body: dict[str, Any]
    response_body: dict[str, Any]
    status_code: int


def real_service_transport(service: Any) -> tuple[httpx.MockTransport, list[ServiceCall]]:
    import server.app as app_module

    calls: list[ServiceCall] = []

    def handle(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body = json.loads(request.content) if request.content else {}
        if path not in _ROUTES:
            payload: dict[str, Any] = {"ok": True}
            calls.append(ServiceCall(path=path, request_body=body, response_body=payload, status_code=200))
            return httpx.Response(200, json=payload)

        headers = [
            (name, value)
            for name, value in request.headers.multi_items()
            if name.lower() not in _STRIPPED_REQUEST_HEADERS
        ]
        previous_service = app_module._service
        app_module._service = service
        try:
            with app_module.app.test_client() as client:
                raw = client.open(
                    path,
                    method=request.method,
                    headers=headers,
                    data=request.content,
                    query_string=request.url.query,
                )
                raw_bytes = raw.get_data()
                raw_headers = list(raw.headers)
                status = raw.status_code
                parsed = raw.get_json(silent=True)
        finally:
            app_module._service = previous_service

        payload = parsed if isinstance(parsed, dict) else {}
        calls.append(ServiceCall(path=path, request_body=body, response_body=payload, status_code=status))
        return httpx.Response(status, headers=raw_headers, content=raw_bytes)

    return httpx.MockTransport(handle), calls
