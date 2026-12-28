from hashlib import sha256

from pyagfs.exceptions import AGFSClientError

from core.models import RequestContext
from fs.agfs_adapter.agfs_context_fs import RESOURCE_LOCK_SUFFIX, AGFSContextFS
from fs.agfs_adapter.client import (
    NativeAGFSHTTPError,
    enable_registration_fence,
    is_agfs_path_missing,
)

_PRICING_CONFIG_SCOPE = "billing-plan-config"


class _BillingLockClient:
    def __init__(self, client):
        self._client = client
        if (backend := vars(client).get("_pathlock_backend")) is not None:
            self._pathlock_backend = backend

    def __getattr__(self, name):
        return getattr(self._client, name)

    def mv(self, source: str, destination: str):
        try:
            return self._client.mv(source, destination)
        except AGFSClientError as exc:
            message = str(exc).removeprefix("failed to rename: ")
            if (destination.endswith(RESOURCE_LOCK_SUFFIX) and source.startswith(destination + "-")
                    and message.startswith("rename ") and message.rsplit(": ", 1)[-1] in {"file exists", "directory not empty"}):
                raise NativeAGFSHTTPError(str(exc), status_code=409) from exc
            raise


class BillingLeaseFS(AGFSContextFS):
    def __init__(self, client, mount_prefix):
        enable_registration_fence(client)
        super().__init__(_BillingLockClient(client), mount_prefix)

    def _uri_to_agfs_path(self, uri: str) -> str:
        account_hash = uri.removeprefix("ctx://").split("/", 1)[0]
        return f"{self._mount_prefix}/accounts/{account_hash}/.ogmemory/billing-store/trace-locks/commit/"

    def account_lease(self, account_id: str):
        return self._scope_lease(sha256(account_id.encode("utf-8")).hexdigest())

    def pricing_config_lease(self):
        return self._scope_lease(_PRICING_CONFIG_SCOPE)

    def pricing_config_locked(self) -> bool:
        if vars(self._client).get("_pathlock_backend") is not None:
            return True
        node = self._uri_to_agfs_path(self._scope_uri(_PRICING_CONFIG_SCOPE))
        try:
            self._client.stat(self._resource_mutation_lock_path(node))
        except Exception as exc:
            if is_agfs_path_missing(exc):
                return False
            raise
        return True

    @staticmethod
    def _scope_uri(scope: str) -> str:
        return f"ctx://{scope}/resources/billing-ledger"

    def _scope_lease(self, scope: str):
        context = RequestContext(account_id=scope, user_id="", agent_id="", session_id="", trace_id="")
        return self.resource_mutation_lock(self._scope_uri(scope), context)
