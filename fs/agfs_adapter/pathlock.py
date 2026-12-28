"""Exact business leases using the AGFS-owned CacheRuntime.

The HTTP client never loads a Go shared library. Native clients call the same
engine in their existing libagfsbinding. There is no fallback between lock domains.
"""

import logging
import math
import os
import time
import uuid
from contextlib import contextmanager
from threading import Event

from urllib3.util import Timeout

from . import pathlock_renewal
from .client import rejection_status
from .pathlock_request import LeaseLocation, encode_bounded_request, lease_request, refresh_request

logger = logging.getLogger(__name__)


class CachePathLocks:
    def __init__(self, client):
        self.client = client
        self.pid = os.getpid()
        self.lease_ms = self.execute("probe")["lease_ms"]

    def execute(self, op, scope="", path="", owner="", mount_prefix=None):
        if os.getpid() != self.pid:
            raise RuntimeError("cache pathlock client cannot be reused after fork")
        request = {"op": op, "scope": scope, "path": path, "owner": owner}
        if mount_prefix is not None:
            request["mount_prefix"] = mount_prefix
        result = self._request(request)
        return self._validate(result, op, owner)

    def _request(self, request, *, deadline=None):
        if os.getpid() != self.pid:
            raise RuntimeError("cache pathlock client cannot be reused after fork")
        remaining = None if deadline is None else deadline - time.monotonic()
        if remaining is not None and remaining <= 0:
            raise TimeoutError("cache pathlock request deadline expired")
        body = encode_bounded_request(request)
        native = getattr(type(self.client), "pathlock_execute", None)
        if native is not None:
            result = native(self.client, request)
        else:
            response = self.client.session.post(
                self.client.api_base + "/pathlocks",
                data=body,
                headers={"Content-Type": "application/json"},
                timeout=(self.client.timeout if remaining is None else
                         Timeout(total=remaining, connect=remaining, read=remaining)),
                allow_redirects=False,
            )
            try:
                response.raise_for_status()
                result = response.json()
            finally:
                response.close()
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError("cache pathlock response exceeded renewal deadline")
        return result

    def _validate(self, result, op, owner):
        if (
            not isinstance(result, dict)
            or result.get("contract") != "ogmemory.pathlock.exact.v1"
            or result.get("status")
            not in {"ready", "pending", "acquired", "conflict", "lost", "released"}
            or type(result.get("lease_ms")) is not int
            or not 1000 <= result["lease_ms"] <= 300000
        ):
            raise RuntimeError("invalid cache pathlock response")
        if hasattr(self, "lease_ms") and result["lease_ms"] != self.lease_ms:
            raise RuntimeError("cache pathlock lease configuration changed")
        if op == "probe" and result["status"] != "ready":
            raise RuntimeError("cache pathlock backend is unavailable")
        retired = result.get("retired", [])
        if (
            not isinstance(retired, list)
            or len(retired) > 64
            or any(
                not isinstance(token, str)
                or len(token) != 32
                or any(c not in "0123456789abcdef" for c in token)
                or token == owner
                for token in retired
            )
        ):
            raise RuntimeError("invalid retired cache pathlock owners")
        return result

    def refresh_many(self, scope, leases, *, deadline=None, mount_prefix=None):
        timeout_ms = None
        if deadline is not None:
            timeout_ms = min(300000, math.floor((deadline - time.monotonic()) * 1000))
            if timeout_ms < 1:
                raise TimeoutError("cache pathlock renewal deadline expired")
        request = refresh_request(scope, leases, timeout_ms, mount_prefix)
        result = self._request(request) if deadline is None else self._request(request, deadline=deadline)
        if (not isinstance(result, dict)
                or result.get("contract") != "ogmemory.pathlock.refresh_batch.v1"
                or result.get("status") != "refreshed"
                or type(result.get("lease_ms")) is not int
                or result["lease_ms"] != self.lease_ms
                or not isinstance(result.get("statuses"), list)
                or len(result["statuses"]) != len(leases)
                or any(status not in {"pending", "acquired", "lost", "error"} for status in result["statuses"])):
            raise RuntimeError("invalid cache pathlock batch response")
        return result["statuses"]

    @contextmanager
    def acquire(self, fs, uri, ctx, timeout_seconds):
        from .agfs_context_fs import _ResourceMutationLease, _settled_agfs_rejection

        if not math.isfinite(timeout_seconds) or timeout_seconds < 0:
            raise ValueError("pathlock timeout must be finite and nonnegative")
        node = fs._uri_to_agfs_path(uri)
        canonical = fs._resource_mutation_lock_path(node)
        owner = uuid.uuid4().hex
        location = LeaseLocation(ctx.account_id, node.rstrip("/"), owner, fs._mount_prefix)
        # Verify the largest one-lease renewal before acquiring any authority
        # state; a batch cannot split an individually oversized request.
        encode_bounded_request(refresh_request(
            location.scope, [lease_request(location)], 300000, location.mount_prefix,
        ))
        staging = canonical + "-" + owner
        deadline = time.monotonic() + timeout_seconds
        lost = Event()
        renewal = None
        active = False
        staging_attempted = False

        def owned():
            return (
                self.execute("owned", *location)["status"]
                == "acquired"
            )

        def remove_source(source, recursive=False):
            try:
                fs._client.rm(source, recursive=recursive)
            except Exception as exc:
                if rejection_status(exc) != 404:
                    raise

        try:
            while True:
                attempted_at = time.monotonic()
                result = self.execute("acquire", *location)
                if result["status"] == "pending":
                    break
                if result["status"] != "conflict":
                    raise RuntimeError("cache pathlock acquisition lost ownership")
                if time.monotonic() >= deadline:
                    raise _settled_agfs_rejection(
                        TimeoutError(f"timed out acquiring cache pathlock: {uri}")
                    )
                time.sleep(min(0.05, max(0, deadline - time.monotonic())))
            renewal = pathlock_renewal.renewals.add(
                self, lost=lost, **location._asdict(),
                expires_at=attempted_at + self.lease_ms / 1000,
            )
            # Revoke token-bound publication sources before making the lease
            # usable. A crashed recovery leaves its retired chain for the next
            # owner; the authority never expires this recovery evidence.
            for retired in result.get("retired", []):
                fs._revoke_resource_mutation_sources(node, retired)
                remove_source(canonical + "-" + retired, recursive=True)
            staging_attempted = True
            fs._mkdir_p(staging)
            fs._write_resource_mutation_marker(staging, uri=uri, owner_token=owner)
            if lost.is_set():
                raise RuntimeError("cache pathlock lost during recovery")
            if (
                self.execute("activate", *location)["status"]
                != "acquired"
            ):
                raise RuntimeError("cache pathlock expired during recovery")
            active = True
            lease = _ResourceMutationLease(
                fs,
                uri=uri,
                node_path=node,
                lock_path=staging,
                owner_token=owner,
                lost=lost,
                ownership_check=owned,
            )
            lease.ensure_owned()
            yield lease
            lease.ensure_owned()
        finally:
            if renewal is not None:
                pathlock_renewal.renewals.remove(renewal)
            # Remove publication sources before release; never delete the next
            # owner's directory. Failure leaves the record to expire/recover.
            try:
                if staging_attempted:
                    remove_source(staging, recursive=True)
                if active:
                    self.execute("release", *location)
            except Exception:
                # Finalization cannot undo committed work or replace its error.
                # Retain the record for expiry/recovery if cleanup did not finish.
                logger.warning("Failed to finalize cache pathlock for %s", uri, exc_info=True)


def configure_pathlock(client, config):
    if getattr(config, "pathlock_backend", "filesystem") == "cache":
        client._pathlock_backend = CachePathLocks(client)
    return client
