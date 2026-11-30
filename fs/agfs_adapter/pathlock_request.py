"""Shared PathLock request construction and wire encoding."""

import json


def encode_request(request):
    return json.dumps(request).encode("utf-8")


def lease_request(entry):
    return {"path": entry.path, "owner": entry.owner}


def refresh_request(scope, leases, timeout_ms=None, mount_prefix=None):
    request = {"op": "refresh_batch", "scope": scope, "leases": leases}
    if timeout_ms is not None:
        request["timeout_ms"] = timeout_ms
    if mount_prefix is not None:
        request["mount_prefix"] = mount_prefix
    return request
