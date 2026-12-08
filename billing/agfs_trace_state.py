from hashlib import sha256

from pyagfs.exceptions import AGFSClientError

from core.models import RequestContext
from fs.agfs_adapter.agfs_context_fs import RESOURCE_LOCK_SUFFIX, AGFSContextFS
from fs.agfs_adapter.client import NativeAGFSHTTPError, enable_registration_fence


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
        scope = sha256(account_id.encode("utf-8")).hexdigest()
        context = RequestContext(account_id=scope, user_id="", agent_id="", session_id="", trace_id="")
        return self.resource_mutation_lock(f"ctx://{scope}/resources/billing-ledger", context)
