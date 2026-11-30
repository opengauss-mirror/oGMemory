"""Shared PathLock request construction and wire encoding."""

import json


def encode_request(request):
    return json.dumps(request).encode("utf-8")


def refresh_request(scope, leases):
    return {"op": "refresh_batch", "scope": scope, "leases": leases}
