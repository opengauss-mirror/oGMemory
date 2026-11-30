"""Shared PathLock request construction and wire encoding."""

import json
from typing import NamedTuple

MAX_REQUEST_BYTES = 15000


class LeaseLocation(NamedTuple):
    scope: str
    path: str
    owner: str
    mount_prefix: str


def encode_request(request):
    return json.dumps(request, ensure_ascii=False).encode("utf-8")


def encode_bounded_request(request):
    body = encode_request(request)
    if len(body) > MAX_REQUEST_BYTES:
        raise ValueError("cache pathlock request exceeds byte budget")
    return body


def lease_request(entry):
    return {"path": entry.path, "owner": entry.owner}


def refresh_request(scope, leases, timeout_ms=None, mount_prefix=None):
    request = {"op": "refresh_batch", "scope": scope, "leases": leases}
    if timeout_ms is not None:
        request["timeout_ms"] = timeout_ms
    if mount_prefix is not None:
        request["mount_prefix"] = mount_prefix
    return request
