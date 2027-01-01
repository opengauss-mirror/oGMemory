# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# oGMemory is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""AGFS adapter for ContextFS interface.

Implements ContextFS protocol using AGFS (Adaptive Globally-addressable File System)
as the physical storage layer.

Phase 1 implementation:
- P1-W1: URI to AGFS path mapping
- P1-W2: Access control via _is_accessible()
- P1-W3: write_node with atomic 4-step order
- P1-W4: read_node/exists/list_children/delete_node
"""

import codecs
import hashlib
import json
import logging
import re
import time
import uuid
from collections import deque
from collections.abc import Callable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, nullcontext
from contextvars import ContextVar, copy_context
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta, timezone
from pathlib import PurePosixPath
from threading import Event, Thread
from typing import cast
from urllib.parse import unquote

from pyagfs import AGFSClient
from pyagfs.exceptions import AGFSClientError
from requests.exceptions import Timeout as RequestsTimeout

from core.dreaming_evidence import node_created_at
from core.enums import EventType, NodeStatus
from core.errors import (
    AccessDeniedError,
    ConcurrentModificationError,
    NodeBrokenError,
    NodeNotFoundError,
    OperationDeadlineExceededError,
    WriteCompletionUnconfirmedError,
)
from core.memory_names import is_safe_memory_key
from core.models import ContextNode, OutboxEvent, RelationEdge, RequestContext
from core.operation_deadline import check_deadline, current_deadline, operation_deadline_expired
from core.resource_identity import (
    CODE_WORKSPACE_SYNC_BINDINGS_ROOT_ID,
    RootBindingError,
    reserve_workspace_root_binding_state,
    resolve_workspace_root_binding_state,
    validate_resource_uri_slug,
)
from fs.access_control import check_uri_access
from fs.agfs_adapter.client import (
    confirmed_rejection,
    enable_registration_fence,
    ensure_agfs_directory,
    is_agfs_path_missing,
    is_not_found_error as _is_not_found_error,
    publish_staged_file,
    rejection_status,
)

logger = logging.getLogger(__name__)

_UPDATE_LOCK_STALE_AFTER = timedelta(minutes=1)
_UPDATE_LOCK_RENEW_INTERVAL_SECONDS = 20
_RESOURCE_MUTATION_LOCK_STALE_AFTER = timedelta(minutes=1)
_RESOURCE_MUTATION_LOCK_RENEW_INTERVAL_SECONDS = 20
_RESOURCE_MUTATION_LOCK_TIMEOUT_SECONDS = 10.0
_MEMORY_IDENTITY_LOCK_TIMEOUT_SECONDS = 120.0
_RESOURCE_MUTATION_LOCK_POLL_SECONDS = 0.05
_WORKSPACE_BINDING_MUTEX_TTL_SECONDS = 60.0
_WORKSPACE_BINDING_MUTEX_TIMEOUT_SECONDS = 10.0
_WORKSPACE_BINDING_MUTEX_POLL_SECONDS = 0.05
_SESSION_RECOVERY = ContextVar("agfs_session_recovery", default=None)
_NODE_READS = ThreadPoolExecutor(max_workers=8, thread_name_prefix="agfs-node-read")


class AGFSWriteCompletionUnconfirmedError(AGFSClientError, WriteCompletionUnconfirmedError):
    """An AGFS write or lock request could still be in flight."""


def _settled_agfs_rejection(error):
    """Mark a definite rejection for the migration gate."""
    error.agfs_rejection_settled = True
    return error


def _raise_for_unconfirmed_completion(settled, error, message, *, cleanup_error=None):
    if settled or isinstance(error, WriteCompletionUnconfirmedError):
        return
    if error is None and isinstance(cleanup_error, WriteCompletionUnconfirmedError):
        raise cleanup_error
    if error is None or isinstance(error, Exception):
        raise AGFSWriteCompletionUnconfirmedError(message) from (error or cleanup_error)


class _ResourceMutationLease:
    """Ownership token yielded by the cross-process RESOURCE mutation lock."""

    post_commit_drain = False

    def __init__(
        self,
        fs: "AGFSContextFS",
        *,
        uri: str,
        node_path: str,
        lock_path: str,
        owner_token: str,
        lost: Event,
        ownership_check=None,
    ) -> None:
        self._fs = fs
        self.uri = uri
        self.node_path = node_path
        self.lock_path = lock_path
        self.owner_token = owner_token
        self._lost = lost
        self._ownership_check = ownership_check

    def ensure_owned(self) -> None:
        """Fail closed once the lease or canonical lock ownership is lost."""

        try:
            owned = not self._lost.is_set() and (
                self._ownership_check() if self._ownership_check is not None else
                self._fs._owns_resource_mutation_lock(self.lock_path, self.owner_token)
            )
        except WriteCompletionUnconfirmedError:
            raise
        except Exception as exc:
            raise AGFSWriteCompletionUnconfirmedError(
                f"AGFS resource lock ownership is unconfirmed for {self.uri}"
            ) from exc
        if not owned:
            raise AGFSWriteCompletionUnconfirmedError(
                f"lost AGFS code-resource mutation lock for {self.uri}"
            )


@dataclass(frozen=True)
class MemoryCreatePublication:
    """Publish the same staged event to the node and the lexical queue under one lease."""

    event: OutboxEvent
    lease: _ResourceMutationLease
    track: Callable[[str, bytes], None]

    # The event already carries its ID. Only the node needs a copy.
    STAGED = "staged_memory_create"
    NODE_EVENT_ID = "_memory_create_event_id"

    def staged_event(self, node: ContextNode) -> OutboxEvent:
        from index.index_record_builder import build_write_records

        return replace(self.event, payload={
            **self.event.payload, "records": build_write_records(node), self.STAGED: True,
        })


RESOURCE_LOCK_SUFFIX = ".resource-mutation-lock"
RESOURCE_LOCK_MARKER = "transaction.json"
RESOURCE_LOCK_KIND = "CODE_RESOURCE_MUTATION_LOCK"


def resource_lock_temporary_marker(owner_token):
    return f".transaction-{owner_token}.json"


def is_resource_lock_name(name):
    return re.fullmatch(r"\..+" + re.escape(RESOURCE_LOCK_SUFFIX) + r"(?:-[0-9a-f]{32})?", name) is not None


def resource_mutation_lock_path(node_path):
    final_path = PurePosixPath(node_path.rstrip('/'))
    return str(final_path.parent) + f'/.{final_path.name}{RESOURCE_LOCK_SUFFIX}'


def _read_with_deadline_check(read, *args):
    """Check before reading and translate client timeouts.

    The client controls the timeout of an in-flight read.
    """
    check_deadline()
    try:
        return read(*args)
    except AGFSClientError as exc:
        # pyagfs wraps Requests exceptions in AGFSClientError.
        if current_deadline() is not None and isinstance(exc.__cause__ or exc.__context__, RequestsTimeout):
            raise OperationDeadlineExceededError("AGFS read timed out") from exc
        raise


# URI patterns for different memory types
# Pattern 1: Skills (different path structure)
# ctx://{account}/agents/{agent}/skills/{generated|imported}/{skill_name}
_SKILL_URI_PATTERN = re.compile(
    r'^ctx://(?P<account>[^/]+)/agents/(?P<owner_id>[^/]+)/'
    r'(?P<skill_root>skills)/(?P<skill_source>generated|imported)/'
    r'(?P<skill_name>[^/]+)$'
)
_LEGACY_SKILL_URI_PATTERN = re.compile(
    r'^ctx://(?P<account>[^/]+)/agents/(?P<owner_id>[^/]+)/'
    r'(?P<skill_root>skills)/(?P<skill_name>[^/]+)$'
)
_SKILLS_DIR_PATTERN = re.compile(
    r'^ctx://(?P<account>[^/]+)/agents/(?P<owner_id>[^/]+)/'
    r'(?P<skill_root>skills)(?:/(?P<skill_source>generated|imported))?/?$'
)

# Account-scoped Resource nodes have no user/agent owner segment.
_RESOURCE_URI_PATTERN = re.compile(
    r'^ctx://(?P<account>[^/]+)/resources/(?P<slug>[^/]+)$'
)
_RESOURCES_DIR_PATTERN = re.compile(
    r'^ctx://(?P<account>[^/]+)/resources/?$'
)

# Pattern 2: Profile (no slug)
# ctx://{account}/users/{user}/memories/profile
_PROFILE_URI_PATTERN = re.compile(
    r'^ctx://(?P<account>[^/]+)/users/(?P<owner_id>[^/]+)/memories/profile$'
)

# Pattern 3: Standard memories with slug
# ctx://{account}/{owner_type}/{owner_id}/memories/{category}/{slug}
_MEMORY_URI_PATTERN = re.compile(
    r'^ctx://(?P<account>[^/]+)/(?P<owner_type>users|agents)/(?P<owner_id>[^/]+)/'
    r'memories/(?P<category>[^/]+)/(?P<slug>[^/]+)$'
)

# Pattern 4: Category-level directory (no slug)
# ctx://{account}/{owner_type}/{owner_id}/memories/{category}
# Also matches trailing slash: ctx://…/memories/{category}/
_CATEGORY_DIR_PATTERN = re.compile(
    r'^ctx://(?P<account>[^/]+)/(?P<owner_type>users|agents)/(?P<owner_id>[^/]+)/'
    r'memories/(?P<category>[^/]+)/?$'
)

# Pattern 5: Memories root directory
# ctx://{account}/{owner_type}/{owner_id}/memories
_MEMORIES_ROOT_PATTERN = re.compile(
    r'^ctx://(?P<account>[^/]+)/(?P<owner_type>users|agents)/(?P<owner_id>[^/]+)/memories/?$'
)

# Pattern 6: Session archive (specific archive)
# ctx://{account}/sessions/{session_id}/history/{archive_id}
_SESSION_ARCHIVE_PATTERN = re.compile(
    r'^ctx://(?P<account>[^/]+)/sessions/(?P<session_id>[^/]+)/history/(?P<archive_id>[^/]+)$'
)

# Pattern 7: Session history directory
# ctx://{account}/sessions/{session_id}/history/
_SESSION_HISTORY_PATTERN = re.compile(
    r'^ctx://(?P<account>[^/]+)/sessions/(?P<session_id>[^/]+)/history/?$'
)

# Pattern 8: Session state
# ctx://{account}/sessions/{session_id}/state
_SESSION_STATE_PATTERN = re.compile(
    r'^ctx://(?P<account>[^/]+)/sessions/(?P<session_id>[^/]+)/state(?:\.json)?$'
)

_SESSION_STAGE_PATTERN = re.compile(
    r'^ctx://(?P<account>[^/]+)/sessions/(?P<session_id>[^/]+)/stage_results(?:/(?P<stage_id>[0-9a-f]{64}))?$'
)


def uri_to_path(uri: str) -> str:
    """Convert a ContextEngine URI to AGFS physical path.

    Mapping rules (from CLAUDE.md §1 URI Spec and §2 AGFS Directory Spec):
    - ctx://{account}/users/{user}/memories/profile
      → /accounts/{account}/users/{user}/memories/profile/
    - ctx://{account}/users/{user}/memories/{category}/{slug}
      → /accounts/{account}/users/{user}/memories/{category}/{slug}/
    - ctx://{account}/agents/{agent}/memories/{category}/{slug}
      → /accounts/{account}/agents/{agent}/memories/{category}/{slug}/
    - ctx://{account}/agents/{agent}/skills/{skill_name}
      → /accounts/{account}/agents/{agent}/skills/{skill_name}/

    Args:
        uri: ContextEngine URI (e.g., "ctx://acme/users/alice/memories/profile")

    Returns:
        AGFS physical path (e.g., "/accounts/acme/users/alice/memories/profile/")

    Raises:
        ValueError: If URI format is invalid
    """
    from core.evidence import parse_evidence_uri

    evidence = parse_evidence_uri(uri)
    if evidence is not None:
        path = (PurePosixPath('/accounts') / evidence['account'] / 'users'
                / evidence['owner_id'] / evidence['category'])
        if evidence['slug']:
            path /= evidence['slug']
        return str(path) + '/'
    # Try skill pattern first (different path structure)
    match = _SKILL_URI_PATTERN.match(uri)
    if match:
        groups = match.groupdict()
        account = groups['account']
        owner_id = groups['owner_id']
        skill_name = unquote(groups['skill_name'])
        path = (
            PurePosixPath('/accounts') / account / 'agents' / owner_id
            / groups['skill_root'] / groups['skill_source'] / skill_name
        )
        return str(path) + '/'

    match = _LEGACY_SKILL_URI_PATTERN.match(uri)
    if match:
        groups = match.groupdict()
        path = (
            PurePosixPath('/accounts') / groups['account'] / 'agents'
            / groups['owner_id'] / groups['skill_root']
            / unquote(groups['skill_name'])
        )
        return str(path) + '/'

    match = _SKILLS_DIR_PATTERN.match(uri.rstrip('/'))
    if match:
        groups = match.groupdict()
        account = groups['account']
        owner_id = groups['owner_id']
        path = PurePosixPath('/accounts') / account / 'agents' / owner_id / groups['skill_root']
        if groups.get('skill_source'):
            path /= groups['skill_source']
        return str(path) + '/'

    match = _RESOURCE_URI_PATTERN.match(uri)
    if match:
        groups = match.groupdict()
        slug = validate_resource_uri_slug(groups['slug'])
        resources_path = (
            PurePosixPath('/accounts') / groups['account'] / 'resources'
        )
        path = resources_path / slug
        if path.parent != resources_path or path.name != slug:
            raise ValueError(f"Invalid URI format: {uri}")
        return str(path) + '/'

    match = _RESOURCES_DIR_PATTERN.match(uri.rstrip('/'))
    if match:
        path = PurePosixPath('/accounts') / match.group('account') / 'resources'
        return str(path) + '/'

    # Try profile pattern (no slug)
    match = _PROFILE_URI_PATTERN.match(uri)
    if match:
        groups = match.groupdict()
        account = groups['account']
        owner_id = groups['owner_id']
        path = PurePosixPath('/accounts') / account / 'users' / owner_id / 'memories' / 'profile'
        return str(path) + '/'

    # Try standard memory pattern with slug
    match = _MEMORY_URI_PATTERN.match(uri)
    if match:
        groups = match.groupdict()
        account = groups['account']
        owner_type = groups['owner_type']  # 'users' or 'agents'
        owner_id = groups['owner_id']
        category = groups['category']
        slug = unquote(groups['slug'])
        if not is_safe_memory_key(slug):
            raise ValueError(f"Invalid URI format: {uri}")
        path = PurePosixPath('/accounts') / account / owner_type / owner_id / 'memories' / category / slug
        return str(path) + '/'

    # Try category-level directory (no slug)
    match = _CATEGORY_DIR_PATTERN.match(uri.rstrip('/'))
    if match:
        groups = match.groupdict()
        path = PurePosixPath('/accounts') / groups['account'] / groups['owner_type'] / groups['owner_id'] / 'memories' / groups['category']
        return str(path) + '/'

    # Try memories root directory
    match = _MEMORIES_ROOT_PATTERN.match(uri.rstrip('/'))
    if match:
        groups = match.groupdict()
        path = PurePosixPath('/accounts') / groups['account'] / groups['owner_type'] / groups['owner_id'] / 'memories'
        return str(path) + '/'

    # Try session archive pattern
    match = _SESSION_ARCHIVE_PATTERN.match(uri)
    if match:
        groups = match.groupdict()
        path = PurePosixPath('/accounts') / groups['account'] / 'sessions' / groups['session_id'] / 'history' / groups['archive_id']
        return str(path) + '/'

    # Try session history directory
    match = _SESSION_HISTORY_PATTERN.match(uri.rstrip('/'))
    if match:
        groups = match.groupdict()
        path = PurePosixPath('/accounts') / groups['account'] / 'sessions' / groups['session_id'] / 'history'
        return str(path) + '/'

    match = _SESSION_STAGE_PATTERN.fullmatch(uri)
    if match:
        groups = match.groupdict()
        path = (PurePosixPath('/accounts') / groups['account'] / 'sessions'
                / groups['session_id'] / 'stage_results' / (groups['stage_id'] or ''))
        return str(path) + '/'

    # Try session state pattern
    match = _SESSION_STATE_PATTERN.match(uri)
    if match:
        groups = match.groupdict()
        state_name = 'state.json' if uri.endswith('state.json') else 'state'
        path = PurePosixPath('/accounts') / groups['account'] / 'sessions' / groups['session_id'] / state_name
        return str(path) + '/'

    raise ValueError(f"Invalid URI format: {uri}")


def parse_uri(uri: str) -> dict:
    """Parse a ContextEngine URI into its components.

    Args:
        uri: ContextEngine URI

    Returns:
        Dict with keys: account, owner_type, owner_id, category, slug
        For skills: category='skills', slug=skill_name
        For profile: category='profile', slug='profile'

    Raises:
        ValueError: If URI format is invalid
    """
    from core.evidence import parse_evidence_uri

    evidence = parse_evidence_uri(uri)
    if evidence is not None:
        return evidence
    # Try skill pattern first
    match = _SKILL_URI_PATTERN.match(uri)
    if match:
        groups = match.groupdict()
        return {
            'account': groups['account'],
            'owner_type': 'agents',
            'owner_id': groups['owner_id'],
            'category': f"{groups['skill_root']}/{groups['skill_source']}",
            'slug': unquote(groups['skill_name']),
        }

    match = _LEGACY_SKILL_URI_PATTERN.match(uri)
    if match:
        groups = match.groupdict()
        return {
            'account': groups['account'],
            'owner_type': 'agents',
            'owner_id': groups['owner_id'],
            'category': groups['skill_root'],
            'slug': unquote(groups['skill_name']),
        }

    match = _SKILLS_DIR_PATTERN.match(uri.rstrip('/'))
    if match:
        groups = match.groupdict()
        return {
            'account': groups['account'],
            'owner_type': 'agents',
            'owner_id': groups['owner_id'],
            'category': (
                f"{groups['skill_root']}/{groups['skill_source']}"
                if groups.get('skill_source')
                else groups['skill_root']
            ),
            'slug': '',
        }

    match = _RESOURCE_URI_PATTERN.match(uri)
    if match:
        groups = match.groupdict()
        return {
            'account': groups['account'],
            'owner_type': 'resources',
            'owner_id': '',
            'category': 'resource',
            'slug': validate_resource_uri_slug(groups['slug']),
        }

    match = _RESOURCES_DIR_PATTERN.match(uri.rstrip('/'))
    if match:
        return {
            'account': match.group('account'),
            'owner_type': 'resources',
            'owner_id': '',
            'category': 'resource',
            'slug': '',
        }

    # Try profile pattern
    match = _PROFILE_URI_PATTERN.match(uri)
    if match:
        groups = match.groupdict()
        return {
            'account': groups['account'],
            'owner_type': 'users',
            'owner_id': groups['owner_id'],
            'category': 'profile',
            'slug': 'profile',
        }

    # Try standard memory pattern
    match = _MEMORY_URI_PATTERN.match(uri)
    if match:
        groups = match.groupdict()
        return {
            'account': groups['account'],
            'owner_type': groups['owner_type'],
            'owner_id': groups['owner_id'],
            'category': groups['category'],
            'slug': unquote(groups['slug']),
        }

    # Try category-level directory (no slug)
    stripped = uri.rstrip('/')
    match = _CATEGORY_DIR_PATTERN.match(stripped)
    if match:
        groups = match.groupdict()
        return {
            'account': groups['account'],
            'owner_type': groups['owner_type'],
            'owner_id': groups['owner_id'],
            'category': groups['category'],
            'slug': '',
        }

    # Try memories root directory
    match = _MEMORIES_ROOT_PATTERN.match(stripped)
    if match:
        groups = match.groupdict()
        return {
            'account': groups['account'],
            'owner_type': groups['owner_type'],
            'owner_id': groups['owner_id'],
            'category': '',
            'slug': '',
        }

    # Try session archive pattern (specific archive)
    match = _SESSION_ARCHIVE_PATTERN.match(uri)
    if match:
        groups = match.groupdict()
        return {
            'account': groups['account'],
            'owner_type': 'sessions',
            'owner_id': groups['session_id'],
            'category': 'history',
            'slug': groups['archive_id'],
        }

    # Try session history directory
    match = _SESSION_HISTORY_PATTERN.match(uri.rstrip('/'))
    if match:
        groups = match.groupdict()
        return {
            'account': groups['account'],
            'owner_type': 'sessions',
            'owner_id': groups['session_id'],
            'category': 'history',
            'slug': '',
        }

    match = _SESSION_STAGE_PATTERN.fullmatch(uri)
    if match:
        groups = match.groupdict()
        return {'account': groups['account'], 'owner_type': 'sessions',
                'owner_id': groups['session_id'], 'category': 'stage_result',
                'slug': groups['stage_id'] or ''}

    # Try session state pattern
    match = _SESSION_STATE_PATTERN.match(uri)
    if match:
        groups = match.groupdict()
        return {
            'account': groups['account'],
            'owner_type': 'sessions',
            'owner_id': groups['session_id'],
            'category': 'state',
            'slug': 'state',
        }

    raise ValueError(f"Invalid URI format: {uri}")


def build_uri(
    account: str,
    owner_type: str,
    owner_id: str,
    category: str,
    slug: str
) -> str:
    """Build a ContextEngine URI from components.

    Args:
        account: Account ID
        owner_type: 'users' or 'agents'
        owner_id: User or agent ID
        category: Memory/skill category (e.g., 'profile', 'preferences', 'skills')
        slug: URL-safe identifier (for profile, use 'profile'; for skills, use skill name)

    Returns:
        ContextEngine URI
    """
    # Ensure owner_type is plural
    if owner_type in ('user', 'agent'):
        owner_type = owner_type + 's'

    # Skills have a different path structure
    if category == 'skills' or category.startswith('skills/'):
        return f"ctx://{account}/{owner_type}/{owner_id}/{category}/{slug}"

    if owner_type in ('resource', 'resources') or category == 'resource':
        base = f"ctx://{account}/resources"
        return f"{base}/{slug}" if slug else base

    # Profile has no slug component
    if category == 'profile':
        return f"ctx://{account}/{owner_type}/{owner_id}/memories/profile"

    # Standard memory URI
    return f"ctx://{account}/{owner_type}/{owner_id}/memories/{category}/{slug}"


def can_read_uri(uri: str, ctx: RequestContext) -> bool:
    try:
        return check_uri_access(ctx, parse_uri(uri), strict_mode=True)
    except ValueError:
        return False


class AGFSContextFS:
    """AGFS implementation of ContextFS protocol.

    This adapter provides:
    - Multi-tenant isolation via account-based path separation
    - Access control via RequestContext validation
    - Atomic write order for node durability
    - PENDING node visibility control

    Usage:
        client = AGFSClient(api_base_url="http://localhost:1833")
        fs = AGFSContextFS(client, mount_prefix="/local")
        fs.write_node(node, context)
    """

    migration_private_writes = frozenset({"_recover_acknowledging_delete", "_mkdir_p"})
    migration_runtime_writes = frozenset({'memory_identity_lock', 'resource_mutation_lock', 'session_recovery_lock'})

    migration_read_methods = frozenset({
        'exists', 'read_node', 'find_archive_uri', 'find_dreaming_archive_uri',
        'resolve_dreaming_relation_target',
        'is_tombstoned', 'iter_dreaming_nodes', 'list_children', 'list_children_including_inactive',
        'list_identity_node_summaries_page', 'list_node_order_key', 'list_node_summaries',
        'list_node_summaries_page', 'read_code_workspace_root_binding', 'read_dreaming_alias',
        'read_node_fields', 'read_node_metadata_including_inactive', 'read_nodes',
        'read_search_node', 'scan_session_recovery'
    })

    # File names within a node directory
    FILE_CONTENT = "content.md"
    FILE_RELATIONS = ".relations.json"
    FILE_ABSTRACT = ".abstract.md"
    FILE_OVERVIEW = ".overview.md"
    FILE_META = ".meta.json"
    FILE_DELETE_TOMBSTONE = ".delete_tombstone.json"
    DIR_OUTBOX = ".outbox"
    _DELETE_TOMBSTONE_PENDING = "PENDING"
    _DELETE_TOMBSTONE_ACKNOWLEDGING = "ACKNOWLEDGING"
    _STRUCTURAL_META_FIELDS = {
        MemoryCreatePublication.NODE_EVENT_ID,
        "uri",
        "context_type",
        "category",
        "level",
        "owner_space",
        "expected_version",
    }
    _WRITE_RESERVED_META_FIELDS = _STRUCTURAL_META_FIELDS | {
        "status",
        "created_at",
        "updated_at",
        "version",
        "session_state_layout",
    }

    def __init__(self, client: AGFSClient, mount_prefix: str = "/local", *,
                 on_node_change=None, dreaming_enabled=False):
        """Initialize AGFS context filesystem adapter.

        Args:
            client: AGFS Python SDK client instance
            mount_prefix: AGFS mount point prefix (default: "/local")
                         Use "" for root mount, "/local" for localfs, etc.
        """
        self._client = client
        enable_registration_fence(client)
        self._mount_prefix = mount_prefix.rstrip("/")
        self._on_node_change = on_node_change
        self.dreaming_enabled = dreaming_enabled
        self._ensure_mount_prefix()

    def recovery_account_ids(self):
        """List account directories owned by this configured storage mount."""
        try:
            entries = self._client.ls(f"{self._mount_prefix}/accounts/")
        except AGFSClientError as exc:
            if _is_not_found_error(exc):
                return []
            raise
        return sorted(entry["name"] for entry in entries if entry.get("isDir")
                      and isinstance(entry.get("name"), str) and entry["name"] not in {".", ".."}
                      and "/" not in entry["name"] and "\\" not in entry["name"])

    def find_archive_uri(self, archive_id: str, ctx: RequestContext) -> str | None:
        """Resolve a unique archive ID within its account and owner scope."""
        if not (ctx.user_id or ctx.agent_id):
            return None
        owners = {"owner_user_id": ctx.user_id}
        if ctx.agent_id:
            owners["owner_agent_id"] = ctx.agent_id
        return self._locate_archive_uri(archive_id, ctx, owners)

    def find_dreaming_archive_uri(
        self, archive_id: str, ctx: RequestContext, *, owner_kind: str | None = None,
    ) -> str | None:
        if owner_kind is None:
            owner_kind = "agent" if ctx.user_id in {"", "outbox-worker"} else "user"
        owner_id = {"user": ctx.user_id, "agent": ctx.agent_id}[owner_kind]
        if not owner_id or owner_id == "outbox-worker":
            return None
        return self._locate_archive_uri(archive_id, ctx, {f"owner_{owner_kind}_id": owner_id})

    def _locate_archive_uri(self, archive_id: str, ctx: RequestContext, owners: dict[str, str]) -> str | None:
        for part in (ctx.account_id, archive_id):
            if not part or part in {".", ".."} or "/" in part or "\\" in part:
                raise ValueError("invalid archive identity")
        root = f"{self._mount_prefix}/accounts/{ctx.account_id}/sessions/"
        try:
            sessions = self._client.ls(root)
        except AGFSClientError as exc:
            if _is_not_found_error(exc):
                return None
            raise
        matches = []
        for entry in sessions:
            name = entry.get("name")
            if (not entry.get("isDir") or not isinstance(name, str) or not name
                    or name in {".", ".."} or "/" in name or "\\" in name):
                continue
            uri = f"ctx://{ctx.account_id}/sessions/{name}/history/{archive_id}"
            try:
                meta = json.loads(self._read_file(self._uri_to_agfs_path(uri) + self.FILE_META))
            except NodeNotFoundError:
                continue
            if meta.get("status") == "ACTIVE" and all(
                meta.get(key, "") == owner_id for key, owner_id in owners.items()
            ):
                matches.append(uri)
                if len(matches) > 1:
                    return None
        return matches[0] if matches else None

    def scan_session_recovery(self, account_id, *, cursor=None, limit=32):
        """Read one state page from a directory snapshot retained for this cycle."""
        if (not isinstance(account_id, str) or not account_id or account_id in {".", ".."}
                or "/" in account_id or "\\" in account_id):
            raise ValueError("invalid recovery account")
        limit = max(1, min(int(limit), 50))
        root = f"{self._mount_prefix}/accounts/{account_id}/sessions/"
        if cursor is None:
            try:
                entries = self._client.ls(root)
            except AGFSClientError as exc:
                if _is_not_found_error(exc):
                    return [], None
                raise
            names = sorted(entry["name"] for entry in entries if entry.get("isDir")
                           and isinstance(entry.get("name"), str)
                           and entry["name"] not in {".", ".."}
                           and "/" not in entry["name"] and "\\" not in entry["name"])
            offset = 0
        else:
            names, offset = cursor
        rows = []
        for session_id in names[offset:offset + limit]:
            for state_name in ("state.json", "state"):
                try:
                    meta = json.loads(self._read_file(root + session_id + "/" + state_name + "/" + self.FILE_META))
                except NodeNotFoundError:
                    continue
                except (json.JSONDecodeError, UnicodeDecodeError):
                    logger.warning("Invalid recovery metadata for account=%s session=%s", account_id, session_id)
                    break
                if not isinstance(meta, dict):
                    break
                if meta.get("status") == "ACTIVE" and meta.get("category") == "state":
                    try:
                        content = self._read_file(root + session_id + "/" + state_name + "/" + self.FILE_CONTENT)
                    except (NodeNotFoundError, UnicodeDecodeError):
                        logger.warning("Unreadable recovery state for account=%s session=%s", account_id, session_id)
                        break
                    rows.append({"uri": f"ctx://{account_id}/sessions/{session_id}/{state_name}",
                                 "owner_space": meta.get("owner_space"), "metadata": meta, "content": content,
                                 "version": meta.get("version"), "updated_at": meta.get("updated_at")})
                break
        offset += limit
        return rows, (names, offset) if offset < len(names) else None

    def _ensure_mount_prefix(self) -> None:
        """Ensure the full mount_prefix directory exists in AGFS.

        AGFS only auto-creates the top-level mount point (e.g. /local).
        Subdirectories within the mount point (e.g. /local/plugin) must
        be created explicitly.
        """
        if not self._mount_prefix:
            return
        parts = [p for p in self._mount_prefix.split("/") if p]
        if len(parts) <= 1:
            return
        current = "/" + parts[0]
        for part in parts[1:]:
            current += "/" + part
            try:
                self._client.mkdir(current)
            except AGFSClientError as e:
                if "exists" not in str(e).lower():
                    logger.warning("Failed to ensure mount prefix dir %s: %s", current, e)

    def _uri_to_agfs_path(self, uri: str) -> str:
        """Convert ContextEngine URI to AGFS path with mount prefix.

        Args:
            uri: ContextEngine URI

        Returns:
            Full AGFS path including mount prefix
        """
        base_path = uri_to_path(uri)
        if self._mount_prefix:
            return self._mount_prefix + base_path
        return base_path

    def _is_accessible(self, uri: str, ctx: RequestContext) -> bool:
        """Check if the given RequestContext can access the URI.

        Access control rules (CLAUDE.md §8):
        - URI account prefix must match RequestContext.account_id
        - Cross-account access is ALWAYS DENIED (v1)
        - AGFS uses strict mode (ignores visible_owner_spaces)

        Args:
            uri: ContextEngine URI to check
            ctx: Request context containing account_id

        Returns:
            True if accessible, False otherwise
        """
        return can_read_uri(uri, ctx)

    def _validate_write_access(self, uri: str, ctx: RequestContext) -> None:
        """Mark deterministic access rejection before starting a mutation."""
        try:
            if uri.rstrip("/").endswith("/stage_results") and _SESSION_STAGE_PATTERN.fullmatch(uri.rstrip("/")):
                raise AccessDeniedError(uri, ctx.account_id, "stage collection is read-only")
            self._ensure_accessible(uri, ctx)
        except AccessDeniedError as exc:
            _settled_agfs_rejection(exc)
            raise

    def _ensure_accessible(self, uri: str, ctx: RequestContext) -> None:
        """Raise AccessDeniedError if URI is not accessible.

        Args:
            uri: ContextEngine URI to check
            ctx: Request context

        Raises:
            AccessDeniedError: If account_id doesn't match URI prefix
        """
        if not self._is_accessible(uri, ctx):
            try:
                components = parse_uri(uri)
                raise AccessDeniedError(
                    uri,
                    ctx.account_id,
                    f"URI belongs to account '{components['account']}'"
                )
            except ValueError:
                raise AccessDeniedError(uri, ctx.account_id, "Invalid URI format")

    def _mkdir_p(self, path: str) -> None:
        ensure_agfs_directory(self._client, path, existing_root=self._mount_prefix)

    def _write_file(self, path: str, content: str) -> None:
        """Write content to a file.

        Args:
            path: File path to write
            content: String content to write
        """
        self._client.write(path, content.encode('utf-8'))

    def _read_file(self, path: str) -> str:
        """Read content from a file.

        Args:
            path: File path to read

        Returns:
            File content as string

        Raises:
            NodeNotFoundError: If file doesn't exist
        """
        try:
            content = self._client.read(path)
            return content.decode('utf-8')
        except AGFSClientError as e:
            if _is_not_found_error(e):
                raise NodeNotFoundError(path)
            raise

    def read_code_workspace_root_binding(
        self,
        *,
        ctx: RequestContext,
        root_slug: str | None = None,
        root_fingerprint: str | None = None,
    ) -> tuple[str, str, str] | None:
        """Read one protected account-wide code-workspace root binding."""

        state = self._read_code_workspace_binding_state(ctx.account_id)
        return cast(
            tuple[str, str, str] | None,
            resolve_workspace_root_binding_state(
                state,
                account_id=ctx.account_id,
                root_slug=root_slug,
                root_fingerprint=root_fingerprint,
            ),
        )

    def reserve_code_workspace_root_binding(
        self,
        *,
        ctx: RequestContext,
        root_slug: str,
        root_fingerprint: str,
    ) -> tuple[str, str, str]:
        """Atomically reserve the account-wide slug/fingerprint bijection."""

        state_path = self._code_workspace_binding_state_path(ctx.account_id)
        self._mkdir_p(state_path.rsplit("/", 1)[0])
        lock = self._acquire_workspace_binding_mutex(state_path)
        try:
            self._ensure_workspace_binding_mutex_owned(lock[0], lock[1])
            current = self._read_code_workspace_binding_state(ctx.account_id)
            updated = reserve_workspace_root_binding_state(
                current,
                account_id=ctx.account_id,
                root_slug=root_slug,
                root_fingerprint=root_fingerprint,
            )
            self._write_code_workspace_binding_state(state_path, updated, lock[1])
        finally:
            self._release_workspace_binding_mutex(lock)
        binding = cast(
            tuple[str, str, str] | None,
            resolve_workspace_root_binding_state(
                updated,
                account_id=ctx.account_id,
                root_fingerprint=root_fingerprint,
            ),
        )
        if binding is None:
            raise RootBindingError("workspace root binding state is invalid")
        return binding

    def _code_workspace_binding_state_path(self, account_id: str) -> str:
        if (
            not isinstance(account_id, str)
            or not account_id
            or len(account_id) > 128
            or "/" in account_id
            or "\\" in account_id
            or account_id in {".", ".."}
        ):
            raise ValueError("workspace binding account_id is invalid")
        path = str(
            PurePosixPath("/accounts")
            / account_id
            / "_system"
            / "code_workspace_sync"
            / f"{CODE_WORKSPACE_SYNC_BINDINGS_ROOT_ID}.json"
        )
        return self._mount_prefix + path if self._mount_prefix else path

    def _read_code_workspace_binding_state(self, account_id: str) -> dict | None:
        state_path = self._code_workspace_binding_state_path(account_id)
        try:
            raw = self._client.read(state_path)
        except Exception as exc:
            if self._is_not_found_error(exc):
                return None
            raise
        try:
            if isinstance(raw, (bytes, bytearray)):
                raw = raw.decode("utf-8")
            state = json.loads(raw)
        except (TypeError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RootBindingError("workspace root binding state is invalid") from exc
        if not isinstance(state, Mapping):
            raise RootBindingError("workspace root binding state is invalid")
        return dict(state)

    def _write_code_workspace_binding_state(
        self,
        state_path: str,
        state: Mapping[str, object],
        owner_token: str,
    ) -> None:
        lock_path = state_path + ".lock"
        temporary_path = state_path + f".mutation-{owner_token}"
        payload = json.dumps(state, ensure_ascii=False, separators=(",", ":"))
        self._write_file(temporary_path, payload)
        try:
            self._ensure_workspace_binding_mutex_owned(lock_path, owner_token)
            try:
                publish_staged_file(self._client, temporary_path, state_path, payload.encode("utf-8"))
            except Exception:
                try:
                    persisted = self._read_code_workspace_binding_state_from_path(
                        state_path
                    )
                except Exception:
                    persisted = None
                if persisted != dict(state):
                    raise
        finally:
            self._remove_file_if_present(temporary_path)
        self._ensure_workspace_binding_mutex_owned(lock_path, owner_token)
        persisted = self._read_code_workspace_binding_state_from_path(state_path)
        if persisted != dict(state):
            raise RuntimeError("AGFS workspace root binding publication is ambiguous")

    def _read_code_workspace_binding_state_from_path(self, state_path: str) -> dict | None:
        try:
            raw = self._client.read(state_path)
        except Exception as exc:
            if self._is_not_found_error(exc):
                return None
            raise
        if isinstance(raw, (bytes, bytearray)):
            raw = raw.decode("utf-8")
        state = json.loads(raw)
        return dict(state) if isinstance(state, Mapping) else None

    def _acquire_workspace_binding_mutex(self, state_path: str) -> tuple[str, str]:
        create = getattr(self._client, "create", None)
        remove = getattr(self._client, "rm", None) or getattr(self._client, "remove", None)
        stat = getattr(self._client, "stat", None)
        if not callable(create) or not callable(remove) or not callable(stat):
            raise RuntimeError("AGFS does not support atomic workspace root binding")

        lock_path = state_path + ".lock"
        owner_token = uuid.uuid4().hex
        payload = json.dumps(
            {
                "kind": "code_workspace_sync_mutex",
                "token": owner_token,
                "expires_at": time.time() + _WORKSPACE_BINDING_MUTEX_TTL_SECONDS,
            },
            separators=(",", ":"),
        ).encode("utf-8")
        deadline = time.monotonic() + _WORKSPACE_BINDING_MUTEX_TIMEOUT_SECONDS
        while True:
            try:
                create(lock_path)
            except Exception as exc:
                if "exists" not in str(exc).lower():
                    raise
                marker = self._read_workspace_binding_mutex(lock_path)
                if marker is not None and marker.get("token") == owner_token:
                    self._ensure_workspace_binding_mutex_owned(lock_path, owner_token)
                    return lock_path, owner_token
                if self._recover_workspace_binding_mutex(
                    state_path=state_path,
                    lock_path=lock_path,
                    marker=marker,
                    owner_token=owner_token,
                    payload=payload,
                    create=create,
                    remove=remove,
                ):
                    return lock_path, owner_token
                if time.monotonic() >= deadline:
                    raise RuntimeError("workspace root binding transition is busy") from exc
                time.sleep(_WORKSPACE_BINDING_MUTEX_POLL_SECONDS)
                continue
            try:
                self._client.write(lock_path, payload)
            except Exception:
                try:
                    remove(lock_path)
                except Exception:
                    pass
                raise
            marker = self._read_workspace_binding_mutex(lock_path)
            if marker is not None and marker.get("token") == owner_token:
                self._ensure_workspace_binding_mutex_owned(lock_path, owner_token)
                return lock_path, owner_token
            if time.monotonic() >= deadline:
                raise RuntimeError("workspace root binding transition is busy")
            time.sleep(_WORKSPACE_BINDING_MUTEX_POLL_SECONDS)

    def _release_workspace_binding_mutex(self, lock: tuple[str, str]) -> None:
        lock_path, owner_token = lock
        remove = getattr(self._client, "rm", None) or getattr(self._client, "remove", None)
        if not callable(remove):
            return
        try:
            marker = self._read_workspace_binding_mutex(lock_path)
            if marker is not None and marker.get("token") == owner_token:
                remove(lock_path)
        except Exception:
            return

    def _read_workspace_binding_mutex(self, lock_path: str) -> dict | None:
        try:
            raw = self._client.read(lock_path)
        except Exception as exc:
            if self._is_not_found_error(exc):
                return None
            raise
        if isinstance(raw, (bytes, bytearray)):
            raw = raw.decode("utf-8")
        if not isinstance(raw, str):
            return None
        try:
            marker = json.loads(raw)
        except (TypeError, ValueError):
            return None
        return dict(marker) if isinstance(marker, Mapping) else None

    @staticmethod
    def _workspace_binding_mutex_expires_at(
        marker: Mapping[str, object],
    ) -> float | None:
        if marker.get("kind") != "code_workspace_sync_mutex":
            return None
        value = marker.get("expires_at")
        if not isinstance(value, (int, float, str, bytes, bytearray)):
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    def _ensure_workspace_binding_mutex_owned(
        self,
        lock_path: str,
        owner_token: str,
    ) -> dict:
        """Fail closed unless the caller owns a live binding mutex."""

        marker = self._read_workspace_binding_mutex(lock_path)
        expires_at = (
            self._workspace_binding_mutex_expires_at(marker)
            if marker is not None
            else None
        )
        if (
            marker is None
            or marker.get("token") != owner_token
            or expires_at is None
            or expires_at <= time.time()
        ):
            raise RuntimeError("lost AGFS workspace root binding mutex")
        return marker

    @staticmethod
    def _workspace_binding_mutex_expired(marker: Mapping[str, object]) -> bool:
        expires_at = AGFSContextFS._workspace_binding_mutex_expires_at(marker)
        return expires_at is not None and expires_at <= time.time()

    def _remove_workspace_binding_path_and_verify(
        self,
        path: str,
        remove,
    ) -> bool:
        try:
            remove(path)
        except Exception as exc:
            if not self._is_not_found_error(exc):
                try:
                    self._client.read(path)
                except Exception as inspect_exc:
                    if not self._is_not_found_error(inspect_exc):
                        return False
                else:
                    return False
        try:
            self._client.read(path)
        except Exception as exc:
            return self._is_not_found_error(exc)
        return False

    def _recover_workspace_binding_mutex(
        self,
        *,
        state_path: str,
        lock_path: str,
        marker: Mapping[str, object] | None,
        owner_token: str,
        payload: bytes,
        create,
        remove,
    ) -> bool:
        """Fence one expired owner before acquiring its canonical mutex."""

        if marker is None or not self._workspace_binding_mutex_expired(marker):
            return False
        old_token = marker.get("token")
        if not isinstance(old_token, str) or not old_token:
            return False
        inherited_retired_tokens = marker.get("retired_tokens", [])
        if not isinstance(inherited_retired_tokens, list) or any(
            not isinstance(token, str) or not token
            for token in inherited_retired_tokens
        ):
            return False
        retired_tokens = tuple(
            dict.fromkeys([*inherited_retired_tokens, old_token])
        )

        try:
            recovery_payload = json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RuntimeError("invalid workspace binding mutex payload") from exc
        if not isinstance(recovery_payload, dict):
            raise RuntimeError("invalid workspace binding mutex payload")
        recovery_payload["retired_tokens"] = list(retired_tokens)
        encoded_recovery_payload = json.dumps(
            recovery_payload,
            separators=(",", ":"),
        ).encode("utf-8")

        created_lock = False
        owns_lock = False
        try:
            confirmed = self._read_workspace_binding_mutex(lock_path)
            if (
                confirmed is None
                or confirmed.get("token") != old_token
                or not self._workspace_binding_mutex_expired(confirmed)
            ):
                return False

            old_publish_sources = tuple(
                state_path + f".mutation-{token}"
                for token in retired_tokens
            )
            for old_publish_source in old_publish_sources:
                if not self._remove_workspace_binding_path_and_verify(
                    old_publish_source,
                    remove,
                ):
                    return False

            confirmed = self._read_workspace_binding_mutex(lock_path)
            if (
                confirmed is None
                or confirmed.get("token") != old_token
                or not self._workspace_binding_mutex_expired(confirmed)
            ):
                return False
            if not self._remove_workspace_binding_path_and_verify(lock_path, remove):
                return False

            try:
                create(lock_path)
            except Exception as exc:
                for old_publish_source in old_publish_sources:
                    self._remove_workspace_binding_path_and_verify(
                        old_publish_source,
                        remove,
                    )
                if "exists" in str(exc).lower():
                    return False
                raise
            created_lock = True
            self._client.write(lock_path, encoded_recovery_payload)
            self._ensure_workspace_binding_mutex_owned(lock_path, owner_token)
            owns_lock = True
            for old_publish_source in old_publish_sources:
                if not self._remove_workspace_binding_path_and_verify(
                    old_publish_source,
                    remove,
                ):
                    raise RuntimeError(
                        "AGFS workspace root binding fencing cannot be proven"
                    )
            return True
        finally:
            if created_lock and not owns_lock:
                try:
                    marker = self._read_workspace_binding_mutex(lock_path)
                    if marker is None or marker.get("token") == owner_token:
                        remove(lock_path)
                except Exception:
                    pass

    @staticmethod
    def _is_not_found_error(exc: Exception) -> bool:
        return _is_not_found_error(exc)

    def _resource_mutation_lock_path(self, node_path: str) -> str:
        return resource_mutation_lock_path(node_path)

    def _resource_mutation_publish_paths(
        self,
        node_path: str,
        owner_token: str,
    ) -> tuple[str, ...]:
        final_path = PurePosixPath(node_path.rstrip("/"))
        parent_path = str(final_path.parent) + "/"
        return (
            f"{parent_path}.{final_path.name}.resource-create-{owner_token}",
            node_path + self.DIR_OUTBOX + f"/.mutation-{owner_token}.json",
            node_path + f".meta.mutation-{owner_token}.json",
            node_path + f".delete_tombstone.mutation-{owner_token}.json",
        )

    def _revoke_resource_mutation_sources(self, node_path: str, owner_token: str) -> None:
        """Revoke only this owner's publication sources; propagate uncertain cleanup."""
        for path in self._resource_mutation_publish_paths(node_path, owner_token):
            try:
                self._client.rm(path, recursive=path.endswith(owner_token))
            except Exception as exc:
                if rejection_status(exc) != 404:
                    raise

    @contextmanager
    def resource_mutation_lock(
        self,
        uri: str,
        ctx: RequestContext,
        *,
        timeout_seconds: float = _RESOURCE_MUTATION_LOCK_TIMEOUT_SECONDS,
    ) -> Iterator[_ResourceMutationLease]:
        """Serialize code-resource writes and deletes across AGFS processes."""

        self._validate_write_access(uri, ctx)
        backend = vars(self._client).get("_pathlock_backend")
        if backend is not None:
            with backend.acquire(self, uri, ctx, timeout_seconds) as lease:
                yield lease
            return
        node_path = self._uri_to_agfs_path(uri)
        final_path = PurePosixPath(node_path.rstrip("/"))
        parent_path = str(final_path.parent) + "/"
        self._mkdir_p(parent_path)

        owner_token = uuid.uuid4().hex
        lock_path = self._resource_mutation_lock_path(node_path)
        candidate_path = lock_path + "-" + owner_token
        deadline = time.monotonic() + timeout_seconds
        acquired = False
        moves_settled = True
        rejection = None
        body_error = None
        lease_stop = Event()
        lease_lost = Event()
        lease_thread = None

        try:
            self._client.mkdir(candidate_path)
            self._write_resource_mutation_marker(
                candidate_path,
                uri=uri,
                owner_token=owner_token,
            )
            self._write_resource_mutation_lease(candidate_path, owner_token)

            while not acquired:
                try:
                    self._client.mv(candidate_path, lock_path)
                    acquired = True
                except Exception as exc:
                    moves_settled = moves_settled and confirmed_rejection(exc)
                    if self._owns_resource_mutation_lock(lock_path, owner_token):
                        acquired = True
                        break
                    if self._recover_resource_mutation_lock(node_path, lock_path):
                        continue
                    if time.monotonic() >= deadline:
                        timeout = TimeoutError(
                            f"timed out acquiring AGFS code-resource mutation lock: {uri}"
                        )
                        if moves_settled:
                            rejection = _settled_agfs_rejection(timeout)
                        raise timeout from exc
                    time.sleep(_RESOURCE_MUTATION_LOCK_POLL_SECONDS)

            lease_thread = Thread(
                target=self._bind_lease_worker(self._renew_resource_mutation_lease),
                args=(lock_path, owner_token, lease_stop, lease_lost),
                daemon=True,
            )
            lease_thread.start()
            lease = _ResourceMutationLease(
                self,
                uri=uri,
                node_path=node_path,
                lock_path=lock_path,
                owner_token=owner_token,
                lost=lease_lost,
            )
            lease.ensure_owned()
            yield lease
            lease.ensure_owned()
        except BaseException as exc:
            body_error = exc
            if not acquired and exc is not rejection and not confirmed_rejection(exc):
                moves_settled = False
            raise
        finally:
            lease_stop.set()
            if lease_thread is not None:
                lease_thread.join()
            candidate_error = self._remove_staging(candidate_path, recursive=True)
            released, release_error = (
                self._release_owned_lock(lock_path, owner_token, self._owns_resource_mutation_lock)
                if acquired else (True, None)
            )
            settled = moves_settled and candidate_error is None and released and not lease_lost.is_set()
            _raise_for_unconfirmed_completion(
                settled, body_error, "AGFS resource lock completion is unconfirmed",
                cleanup_error=candidate_error or release_error,
            )

    @contextmanager
    def session_recovery_lock(self, uri: str, ctx: RequestContext, *, timeout_seconds=1.0):
        """Serialize session requests and recovery, including HTTP/MCP handoff."""
        current = self.active_session_recovery()
        if current is not None:
            lease, owner = current
            if (lease.uri != uri or owner != (ctx.account_id, ctx.user_id, ctx.agent_id, ctx.session_id)
                    or lease._fs._uri_to_agfs_path(uri) != self._uri_to_agfs_path(uri)
                    or lease._fs._client.api_base != self._client.api_base):
                raise ValueError("nested AGFS recovery changed its session")
            lease.ensure_owned()
            yield lease
            return
        from fs.sql_adapter.session_mutation import SessionMutationBusyError
        with ExitStack() as stack:
            try:
                lease = stack.enter_context(self.resource_mutation_lock(uri, ctx, timeout_seconds=timeout_seconds))
            except TimeoutError as exc:
                busy = SessionMutationBusyError("AGFS session recovery is busy")
                busy.agfs_rejection_settled = getattr(exc, "agfs_rejection_settled", False)
                raise busy from exc
            token = _SESSION_RECOVERY.set((lease, (ctx.account_id, ctx.user_id, ctx.agent_id, ctx.session_id)))
            try:
                yield lease
            finally:
                _SESSION_RECOVERY.reset(token)

    @staticmethod
    def active_session_recovery():
        return _SESSION_RECOVERY.get()

    @contextmanager
    def tool_output_mutation_lock(
        self,
        uri: str,
        ctx: RequestContext,
    ) -> Iterator[_ResourceMutationLease]:
        """Reuse the durable cross-process lease for Tool Output retention."""

        with self.resource_mutation_lock(uri, ctx) as lease:
            yield lease

    @contextmanager
    def memory_identity_lock(self, directory: str, ctx: RequestContext):
        with self.resource_mutation_lock(
            directory, ctx, timeout_seconds=_MEMORY_IDENTITY_LOCK_TIMEOUT_SECONDS,
        ):
            yield

    def _write_resource_mutation_marker(
        self,
        lock_path: str,
        *,
        uri: str,
        owner_token: str,
    ) -> None:
        marker_path = lock_path + '/' + RESOURCE_LOCK_MARKER
        temporary_path = lock_path + '/' + resource_lock_temporary_marker(owner_token)
        marker = {
            "kind": RESOURCE_LOCK_KIND,
            "uri": uri,
            "owner_token": owner_token,
        }
        self._write_file(temporary_path, json.dumps(marker))
        self._client.mv(temporary_path, marker_path)

    def _write_resource_mutation_lease(
        self,
        lock_path: str,
        owner_token: str,
    ) -> None:
        lease_path = lock_path + f"/lease-{owner_token}.json"
        temporary_path = lock_path + f"/.lease-{owner_token}.json"
        lease = {
            "owner_token": owner_token,
            "lease_updated_at": datetime.now(UTC).isoformat(),
        }
        self._write_file(temporary_path, json.dumps(lease))
        self._client.mv(temporary_path, lease_path)

    def _renew_resource_mutation_lease(
        self,
        lock_path: str,
        owner_token: str,
        stop: Event,
        lost: Event,
    ) -> None:
        while not stop.wait(_RESOURCE_MUTATION_LOCK_RENEW_INTERVAL_SECONDS):
            try:
                if not self._owns_resource_mutation_lock(lock_path, owner_token):
                    lost.set()
                    return
                self._write_resource_mutation_lease(lock_path, owner_token)
            except Exception:
                lost.set()
                return

    def _read_resource_mutation_marker(self, marker_path: str) -> dict | None:
        try:
            raw = self._client.read(marker_path)
        except Exception as exc:
            if self._is_not_found_error(exc):
                return None
            raise
        try:
            if isinstance(raw, (bytes, bytearray)):
                raw = raw.decode("utf-8")
            marker = json.loads(raw)
        except (TypeError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RuntimeError("invalid AGFS code-resource mutation lock") from exc
        if not isinstance(marker, dict):
            raise RuntimeError("invalid AGFS code-resource mutation lock")
        return marker

    def _owns_resource_mutation_lock(
        self,
        lock_path: str,
        owner_token: str,
    ) -> bool:
        marker = self._read_resource_mutation_marker(
            lock_path + "/transaction.json"
        )
        return (
            marker is not None
            and marker.get("kind") == "CODE_RESOURCE_MUTATION_LOCK"
            and marker.get("owner_token") == owner_token
        )

    def _read_resource_mutation_lease(
        self,
        lock_path: str,
        owner_token: str,
    ) -> datetime | None:
        marker = self._read_resource_mutation_marker(
            lock_path + f"/lease-{owner_token}.json"
        )
        if marker is None or marker.get("owner_token") != owner_token:
            return None
        try:
            updated_at = datetime.fromisoformat(marker["lease_updated_at"])
        except (KeyError, TypeError, ValueError):
            return None
        return updated_at if updated_at.tzinfo is not None else None

    def _recover_resource_mutation_lock(
        self,
        node_path: str,
        lock_path: str,
    ) -> bool:
        marker = self._read_resource_mutation_marker(
            lock_path + "/transaction.json"
        )
        if marker is None:
            return False
        owner_token = marker.get("owner_token")
        marker_uri = marker.get("uri")
        if (
            marker.get("kind") != "CODE_RESOURCE_MUTATION_LOCK"
            or not isinstance(marker_uri, str)
            or self._uri_to_agfs_path(marker_uri) != node_path
            or not isinstance(owner_token, str)
            or not owner_token
        ):
            raise RuntimeError("invalid AGFS code-resource mutation lock")

        lease_updated_at = self._read_resource_mutation_lease(
            lock_path,
            owner_token,
        )
        if lease_updated_at is None or (
            datetime.now(UTC) - lease_updated_at
            <= _RESOURCE_MUTATION_LOCK_STALE_AFTER
        ):
            return False

        confirmed = self._read_resource_mutation_marker(
            lock_path + "/transaction.json"
        )
        confirmed_lease = self._read_resource_mutation_lease(
            lock_path,
            owner_token,
        )
        if (
            confirmed is None
            or confirmed.get("owner_token") != owner_token
            or confirmed_lease is None
            or datetime.now(UTC) - confirmed_lease
            <= _RESOURCE_MUTATION_LOCK_STALE_AFTER
        ):
            return False

        # Invalidate every source from which the retired writer could still
        # publish after losing the lock.  The paths are token-derived so a
        # successor never removes another owner's candidate.
        try:
            self._revoke_resource_mutation_sources(node_path, owner_token)
        except Exception as exc:
            if rejection_status(exc) is None:
                raise
            return False

        final_confirmation = self._read_resource_mutation_marker(
            lock_path + "/transaction.json"
        )
        if final_confirmation is None or final_confirmation.get(
            "owner_token"
        ) != owner_token:
            return False
        try:
            self._client.rm(lock_path, recursive=True)
        except Exception as exc:
            status = rejection_status(exc)
            if status is None:
                raise
            if status != 404:
                return False
        return True

    def is_tombstoned(self, uri: str, ctx: RequestContext) -> bool:
        """Return whether a durable delete tombstone exists for ``uri``."""

        self._ensure_accessible(uri, ctx)
        node_path = self._uri_to_agfs_path(uri)
        tombstone_path = node_path + self.FILE_DELETE_TOMBSTONE
        try:
            raw = self._client.read(tombstone_path)
            if isinstance(raw, (bytes, bytearray)):
                raw = raw.decode("utf-8")
            if not isinstance(raw, str) or not raw.strip():
                raise RuntimeError("invalid durable delete tombstone")
            marker = json.loads(raw)
        except Exception as exc:
            if self._is_not_found_error(exc):
                return False
            if isinstance(exc, (UnicodeDecodeError, json.JSONDecodeError)):
                raise RuntimeError("invalid durable delete tombstone") from exc
            raise

        if (
            not isinstance(marker, dict)
            or marker.get("kind") != "DELETE_TOMBSTONE"
            or marker.get("uri") != uri
        ):
            raise RuntimeError("invalid durable delete tombstone")

        status = marker.get("status", self._DELETE_TOMBSTONE_PENDING)
        if status == self._DELETE_TOMBSTONE_PENDING:
            # A missing event in PENDING is ambiguous: publication may have
            # crashed before the event became visible.  Keep writes blocked.
            return True
        if status != self._DELETE_TOMBSTONE_ACKNOWLEDGING:
            raise RuntimeError("invalid durable delete tombstone status")
        return self._recover_acknowledging_delete(node_path, tombstone_path, marker)

    def _recover_acknowledging_delete(
        self,
        node_path: str,
        tombstone_path: str,
        marker: dict,
    ) -> bool:
        """Finish an interrupted acknowledgement without exposing stale work."""

        event_id = marker.get("delete_event_id")
        if not isinstance(event_id, str) or not event_id:
            raise RuntimeError("invalid durable delete tombstone")

        outbox_dir = node_path + self.DIR_OUTBOX
        event_path = outbox_dir + "/" + event_id + ".json"
        try:
            self._client.read(event_path)
            return True
        except Exception as exc:
            if not self._is_not_found_error(exc):
                raise

        # The ACKNOWLEDGING marker proves payload cleanup completed before the
        # live event was removed.  Complete stale lock/directory cleanup while
        # the marker still blocks writes; marker removal is the final release
        # point and must succeed before this URI is reported writable again.
        processing_path = outbox_dir + "/" + event_id + ".processing"
        try:
            self._client.rm(processing_path)
        except Exception as exc:
            if not self._is_not_found_error(exc):
                raise
        try:
            entries = self._client.ls(outbox_dir + "/")
            remaining = [
                entry
                for entry in entries
                if entry.get("name") not in {"", ".", ".."}
            ]
            if not remaining:
                self._client.rm(outbox_dir, recursive=True)
        except Exception as exc:
            if not self._is_not_found_error(exc):
                raise

        try:
            self._client.rm(tombstone_path)
        except Exception as exc:
            if self._is_not_found_error(exc):
                return False
            raise
        return False

    def write_delete_tombstone(
        self,
        uri: str,
        ctx: RequestContext,
        payload: dict | None = None,
        *,
        mutation_lease: _ResourceMutationLease | None = None,
    ) -> None:
        """Atomically persist the durable-delete marker for a node."""

        self._validate_write_access(uri, ctx)
        if mutation_lease is not None:
            if mutation_lease.uri != uri:
                raise ValueError("mutation lease URI does not match tombstone URI")
            mutation_lease.ensure_owned()
        node_path = self._uri_to_agfs_path(uri)
        self._mkdir_p(node_path)
        tombstone_path = node_path + self.FILE_DELETE_TOMBSTONE
        if mutation_lease is None:
            temp_path = tombstone_path + f".tmp-{uuid.uuid4().hex}"
        else:
            temp_path = (
                node_path
                + f".delete_tombstone.mutation-{mutation_lease.owner_token}.json"
            )
        now = datetime.now(UTC).isoformat()
        tombstone = {
            "kind": "DELETE_TOMBSTONE",
            "uri": uri,
            "status": "PENDING",
            "created_at": now,
            **dict(payload or {}),
        }
        encoded = json.dumps(tombstone, ensure_ascii=False, indent=2).encode("utf-8")
        self._client.write(temp_path, encoded)
        try:
            if mutation_lease is not None:
                mutation_lease.ensure_owned()
            try:
                self._client.mv(temp_path, tombstone_path)
            except Exception as exc:
                try:
                    final_raw = self._read_optional_raw(tombstone_path)
                except Exception as inspect_exc:
                    raise RuntimeError(
                        "AGFS delete tombstone publish outcome cannot be proven"
                    ) from inspect_exc
                if final_raw == encoded:
                    return
                if final_raw is None:
                    raise
                raise RuntimeError(
                    "AGFS delete tombstone publish outcome cannot be proven"
                ) from exc
        finally:
            self._remove_file_if_present(temp_path)

    def clear_delete_tombstone(
        self,
        uri: str,
        ctx: RequestContext,
        *,
        mutation_lease: _ResourceMutationLease | None = None,
    ) -> None:
        """Remove a tombstone when deletion has not yet been durably accepted."""

        self._validate_write_access(uri, ctx)
        if mutation_lease is not None:
            if mutation_lease.uri != uri:
                raise ValueError("mutation lease URI does not match tombstone URI")
            mutation_lease.ensure_owned()
        tombstone_path = self._uri_to_agfs_path(uri) + self.FILE_DELETE_TOMBSTONE
        try:
            if mutation_lease is not None:
                mutation_lease.ensure_owned()
            self._client.rm(tombstone_path)
        except Exception as exc:
            if not self._is_not_found_error(exc):
                raise

    def delete_node_payload(
        self,
        uri: str,
        ctx: RequestContext,
        *,
        mutation_lease: _ResourceMutationLease | None = None,
    ) -> None:
        """Delete node payload files while preserving tombstone and Outbox."""

        self._validate_write_access(uri, ctx)
        if mutation_lease is not None:
            if mutation_lease.uri != uri:
                raise ValueError("mutation lease URI does not match payload URI")
            mutation_lease.ensure_owned()
        node_path = self._uri_to_agfs_path(uri)
        payload_filenames = (
            self.FILE_CONTENT,
            self.FILE_RELATIONS,
            self.FILE_ABSTRACT,
            self.FILE_OVERVIEW,
            self.FILE_META,
        )
        if not self.is_tombstoned(uri, ctx):
            # The worker may have completed and acknowledged the same delete
            # before the lifecycle caller reaches this idempotent cleanup.
            # Accept that race only when every payload file is already absent.
            for filename in payload_filenames:
                try:
                    self._client.read(node_path + filename)
                except Exception as exc:
                    if self._is_not_found_error(exc):
                        continue
                    raise
                raise RuntimeError(
                    "durable delete tombstone is required before payload deletion"
                )
            return

        for filename in payload_filenames:
            try:
                if mutation_lease is not None:
                    mutation_lease.ensure_owned()
                self._client.rm(node_path + filename)
            except Exception as exc:
                if not self._is_not_found_error(exc):
                    raise
        if mutation_lease is not None:
            mutation_lease.ensure_owned()

    def _relation_edge_to_dict(self, edge: RelationEdge) -> dict:
        """Convert RelationEdge to dict for JSON serialization."""
        return {
            "from_uri": edge.from_uri,
            "to_uri": edge.to_uri,
            "relation_type": edge.relation_type,
            "weight": edge.weight,
            "reason": edge.reason,
            **({"target_created_at": edge.target_created_at} if edge.target_created_at is not None else {}),
        }

    def _dict_to_relation_edge(self, d: dict) -> RelationEdge:
        """Convert dict to RelationEdge."""
        return RelationEdge(
            from_uri=d["from_uri"],
            to_uri=d["to_uri"],
            relation_type=d["relation_type"],
            weight=d["weight"],
            reason=d["reason"],
            target_created_at=d.get("target_created_at", "legacy"),
        )

    @classmethod
    def _context_metadata(cls, meta: dict, **extra) -> dict:
        """Round-trip every non-structural .meta.json field to ContextNode."""
        metadata = {
            key: value
            for key, value in meta.items()
            if key not in cls._STRUCTURAL_META_FIELDS
        }
        metadata.update(extra)
        return metadata

    @staticmethod
    def _canonical_index_records(records: object) -> str:
        """Serialize the Worker-visible IndexRecord fields deterministically."""

        if not isinstance(records, list):
            raise ValueError("UPSERT event records must be a list")
        required = {"id", "uri", "level", "text", "filters", "metadata"}
        normalized = []
        for record in records:
            if not isinstance(record, dict) or not required.issubset(record):
                raise ValueError("UPSERT event contains an incomplete IndexRecord")
            normalized.append({key: record[key] for key in sorted(required)})
        normalized.sort(
            key=lambda record: (
                str(record["id"]),
                int(record["level"]),
                str(record["uri"]),
            )
        )
        return json.dumps(
            normalized,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )

    @classmethod
    def _canonical_node_index_records(cls, node: ContextNode) -> str:
        from index.index_record_builder import build_write_records

        return cls._canonical_index_records(build_write_records(node))

    def _validate_code_resource_write_event(
        self,
        node: ContextNode,
        event: OutboxEvent,
    ) -> str:
        if (
            node.context_type != "RESOURCE"
            or node.category != "code"
            or node.metadata.get("resource_type") != "code"
        ):
            raise ValueError(
                "AGFS atomic node/Outbox writes are limited to code RESOURCE nodes"
            )
        return self._validate_node_write_event(node, event)

    def _validate_node_write_event(self, node: ContextNode, event: OutboxEvent) -> str:
        if (
            event.event_type != EventType.UPSERT_CONTEXT.value
            or event.uri != node.uri
            or event.status != "PENDING"
        ):
            raise ValueError("invalid pending node UPSERT event")
        event_records = self._canonical_index_records(event.payload.get("records"))
        node_records = self._canonical_node_index_records(node)
        if event_records != node_records:
            raise ValueError("UPSERT event records do not match the node")
        return event_records

    @staticmethod
    def _code_resource_storage_payload_matches(
        existing: ContextNode,
        requested: ContextNode,
    ) -> bool:
        """Return whether an existing-URI rewrite changes only metadata."""

        return bool(
            existing.uri == requested.uri
            and existing.context_type == requested.context_type
            and existing.category == requested.category
            and existing.level == requested.level
            and existing.owner_space == requested.owner_space
            and existing.abstract == requested.abstract
            and existing.overview == requested.overview
            and existing.content == requested.content
            and existing.metadata.get("_relations", [])
            == requested.metadata.get("_relations", [])
        )

    @staticmethod
    def supports_atomic_outbox_write(node: ContextNode) -> bool:
        """Return whether this AGFS protocol owns the supplied node type."""

        resource_type = node.metadata.get("resource_type")
        return (
            node.context_type == "RESOURCE"
            and node.category == "code"
            and isinstance(resource_type, str)
            and resource_type == "code"
        )

    def write_node_with_outbox(
        self,
        node: ContextNode,
        ctx: RequestContext,
        event: OutboxEvent,
    ) -> None:
        """Atomically publish a deterministic code node with its UPSERT event."""

        self._validate_write_access(node.uri, ctx)
        expected_version = node.metadata.get("_expected_version")
        if (
            isinstance(expected_version, bool)
            or not isinstance(expected_version, int)
            or expected_version < 0
        ):
            raise ValueError(
                "AGFS atomic code-resource writes require _expected_version"
            )
        event_records = self._validate_code_resource_write_event(node, event)
        final_node_path = self._uri_to_agfs_path(node.uri)
        meta_path = final_node_path + self.FILE_META

        with self.resource_mutation_lock(node.uri, ctx) as lease:
            lease.ensure_owned()
            if self.is_tombstoned(node.uri, ctx):
                raise RuntimeError("cannot write a node while durable deletion is pending")

            existing_meta_raw = self._read_optional_raw(meta_path)
            if existing_meta_raw is None:
                if expected_version != 0:
                    raise _settled_agfs_rejection(ConcurrentModificationError(node.uri, expected_version, 0))
                self._remove_empty_code_resource_destination(
                    final_node_path,
                    lease,
                )
                self._publish_new_code_resource(
                    node,
                    ctx,
                    event,
                    expected_version,
                    lease,
                )
                if self._on_node_change is not None:
                    self._on_node_change(node.uri)
                return

            try:
                existing_meta = json.loads(existing_meta_raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise RuntimeError("invalid committed AGFS code-resource metadata") from exc
            if not isinstance(existing_meta, dict):
                raise RuntimeError("invalid committed AGFS code-resource metadata")
            actual_version = existing_meta.get("version")
            if (
                isinstance(actual_version, bool)
                or not isinstance(actual_version, int)
                or actual_version < 1
            ):
                raise RuntimeError("invalid committed AGFS code-resource version")
            if expected_version != actual_version:
                raise _settled_agfs_rejection(ConcurrentModificationError(node.uri, expected_version, actual_version))

            existing = self.read_node(node.uri, ctx)
            if self._canonical_node_index_records(existing) != event_records:
                raise RuntimeError(
                    "cannot rewrite a deterministic code RESOURCE with different index records"
                )
            if not self._code_resource_storage_payload_matches(existing, node):
                raise RuntimeError(
                    "cannot rewrite a deterministic code RESOURCE with "
                    "different stored payload"
                )

            # The durable event is published first.  If the metadata rewrite
            # fails, the event still exactly describes the committed node.
            self._publish_existing_code_event(final_node_path, event, lease)
            self._publish_existing_code_metadata(
                final_node_path,
                node,
                existing_meta,
                expected_version,
                lease,
            )
            if self._on_node_change is not None:
                self._on_node_change(node.uri)

    def _remove_empty_code_resource_destination(
        self,
        node_path: str,
        lease: _ResourceMutationLease,
    ) -> None:
        """Remove only a verified-empty legacy destination before atomic create."""

        final_path = node_path.rstrip("/")
        try:
            self._client.stat(final_path)
        except Exception as exc:
            if self._is_not_found_error(exc):
                return
            raise

        try:
            entries = self._client.ls(final_path + "/")
        except Exception as exc:
            if self._is_not_found_error(exc):
                return
            raise
        remaining = [
            entry
            for entry in entries
            if str(entry.get("name", "")).rsplit("/", 1)[-1]
            not in {"", ".", ".."}
        ]
        if remaining:
            raise RuntimeError(
                "cannot replace a non-empty AGFS code-resource destination"
            )

        lease.ensure_owned()
        try:
            self._client.rm(final_path, recursive=True)
        except Exception as exc:
            try:
                self._client.stat(final_path)
            except Exception as inspect_exc:
                if self._is_not_found_error(inspect_exc):
                    lease.ensure_owned()
                    return
                raise RuntimeError(
                    "AGFS empty destination removal cannot be proven"
                ) from inspect_exc
            raise RuntimeError(
                "AGFS empty destination removal cannot be proven"
            ) from exc

        lease.ensure_owned()
        try:
            self._client.stat(final_path)
        except Exception as exc:
            if self._is_not_found_error(exc):
                return
            raise RuntimeError(
                "AGFS empty destination removal cannot be proven"
            ) from exc
        raise RuntimeError("AGFS empty code-resource destination still exists")

    def _publish_new_code_resource(
        self,
        node: ContextNode,
        ctx: RequestContext,
        event: OutboxEvent,
        expected_version: int,
        lease: _ResourceMutationLease,
    ) -> None:
        """Publish a hidden complete node+event tree through one directory mv."""

        from commit.outbox_store import serialize_outbox_event

        final_node_path = self._uri_to_agfs_path(node.uri)
        final_path = PurePosixPath(final_node_path.rstrip("/"))
        parent_path = str(final_path.parent) + "/"
        staging_path = (
            f"{parent_path}.{final_path.name}.resource-create-{lease.owner_token}"
        )
        staging_node_path = staging_path + "/"
        staging_outbox_path = staging_node_path + self.DIR_OUTBOX
        staging_event_path = staging_outbox_path + f"/{event.event_id}.json"

        try:
            self._mkdir_p(staging_node_path)
            self._write_node_files(staging_node_path, node, expected_version)
            self._mkdir_p(staging_outbox_path)
            raw = serialize_outbox_event(event)
            self._client.write(staging_event_path, raw)
            lease.ensure_owned()
            try:
                self._client.mv(staging_path, final_node_path.rstrip("/"))
            except Exception as exc:
                try:
                    outcome = self._inspect_new_node_publish(
                        node,
                        ctx,
                        event,
                        raw,
                    )
                except Exception as inspect_exc:
                    raise RuntimeError(
                        "AGFS code-resource publish outcome cannot be proven"
                    ) from inspect_exc
                if outcome == "COMMITTED":
                    return
                if outcome == "ABSENT":
                    raise
                raise RuntimeError(
                    "AGFS code-resource publish outcome cannot be proven"
                ) from exc
            lease.ensure_owned()
        finally:
            self._remove_tree_if_present(staging_path)

    def _inspect_new_node_publish(
        self,
        node: ContextNode,
        ctx: RequestContext,
        event: OutboxEvent,
        expected_raw: bytes,
    ) -> str:
        """Classify an ambiguous final directory move without guessing."""

        final_node_path = self._uri_to_agfs_path(node.uri)
        meta_raw = self._read_optional_raw(final_node_path + self.FILE_META)
        event_raw = self._read_optional_raw(
            final_node_path + self.DIR_OUTBOX + f"/{event.event_id}.json"
        )
        if meta_raw is None and event_raw is None:
            return "ABSENT"
        if meta_raw is None or event_raw is None:
            return "UNKNOWN"
        if event_raw != expected_raw:
            return "UNKNOWN"
        try:
            committed = self.read_node(node.uri, ctx)
        except Exception:
            return "UNKNOWN"
        if self._canonical_node_index_records(committed) != self._canonical_index_records(event.payload["records"]):
            return "UNKNOWN"
        return "COMMITTED"

    def _publish_existing_code_event(
        self,
        node_path: str,
        event: OutboxEvent,
        lease: _ResourceMutationLease,
    ) -> None:
        """Publish the UPSERT before a same-record metadata rewrite."""

        from commit.outbox_store import serialize_outbox_event

        outbox_path = node_path + self.DIR_OUTBOX
        self._mkdir_p(outbox_path)
        event_path = outbox_path + f"/{event.event_id}.json"
        temporary_path = outbox_path + f"/.mutation-{lease.owner_token}.json"
        encoded = serialize_outbox_event(event)
        self._client.write(temporary_path, encoded)
        try:
            lease.ensure_owned()
            try:
                self._client.mv(temporary_path, event_path)
            except Exception as exc:
                try:
                    final_raw = self._read_optional_raw(event_path)
                except Exception as inspect_exc:
                    raise RuntimeError(
                        "AGFS code-resource Outbox publish outcome cannot be proven"
                    ) from inspect_exc
                if final_raw == encoded:
                    return
                if final_raw is None:
                    raise
                raise RuntimeError(
                    "AGFS code-resource Outbox publish outcome cannot be proven"
                ) from exc
            lease.ensure_owned()
        finally:
            self._remove_file_if_present(temporary_path)

    def _publish_existing_code_metadata(
        self,
        node_path: str,
        node: ContextNode,
        existing_meta: dict,
        expected_version: int,
        lease: _ResourceMutationLease,
    ) -> None:
        """Atomically rewrite non-index storage metadata after event publish."""

        meta = self._build_node_metadata(
            node,
            expected_version,
            created_at=existing_meta.get("created_at"),
            existing_meta=existing_meta,
        )
        encoded = json.dumps(meta, ensure_ascii=False, indent=2).encode("utf-8")
        meta_path = node_path + self.FILE_META
        temporary_path = node_path + f".meta.mutation-{lease.owner_token}.json"
        self._client.write(temporary_path, encoded)
        try:
            lease.ensure_owned()
            try:
                self._client.mv(temporary_path, meta_path)
            except Exception as exc:
                final_raw = self._read_optional_raw(meta_path)
                if final_raw == encoded:
                    return
                if final_raw is None:
                    raise RuntimeError(
                        "committed AGFS code-resource metadata disappeared"
                    ) from exc
                # The old committed node remains valid and the event was
                # deliberately published first, so report the storage failure.
                raise
            lease.ensure_owned()
        finally:
            self._remove_file_if_present(temporary_path)

    def _read_optional_raw(self, path: str) -> bytes | None:
        try:
            raw = self._client.read(path)
        except Exception as exc:
            if is_agfs_path_missing(exc):
                return None
            raise
        if isinstance(raw, bytes):
            return raw
        if isinstance(raw, bytearray):
            return bytes(raw)
        if isinstance(raw, str):
            return raw.encode("utf-8")
        raise RuntimeError(f"invalid AGFS file payload: {path}")

    def create_memory_with_outbox(
        self, node: ContextNode, ctx: RequestContext, publication: MemoryCreatePublication,
    ) -> None:
        """Only a new memory can publish all node files and a pending event by directory move."""
        event = publication.event
        if (node.context_type != "MEMORY" or node.metadata.get("_expected_version") != 0
                or str(uuid.UUID(event.event_id)) != event.event_id):
            raise ValueError("expected a new memory and its pending UPSERT")
        self._validate_node_write_event(node, event)
        self._write_node(node, ctx, publication=publication)

    def write_node(self, node: ContextNode, ctx: RequestContext) -> None:
        self._write_node(node, ctx)

    def _write_node(
        self, node: ContextNode, ctx: RequestContext, *, publication: MemoryCreatePublication | None = None,
    ) -> None:
        """Write AGFS node files in the order required by RepairJob.

        ① content.md (largest file, write first)
        ② .relations.json
        ③ .abstract.md, .overview.md (parallel safe)
        ④ .meta.json (status=ACTIVE)

        A create with expected version 0 commits on the final directory move.
        With a memory publication, that move publishes the node and its Outbox event
        together. A versioned merge commits by replacing .meta.json before
        the caller registers the event.

        Args:
            node: ContextNode to write
            ctx: RequestContext for access control

        Raises:
            AccessDeniedError: If account_id doesn't match URI prefix
        """
        # Step 0: Access control check
        self._validate_write_access(node.uri, ctx)
        if self.dreaming_enabled and (relations := node.metadata.get("_relations")):
            from fs.agfs_adapter.dreaming import bind_relation_target

            node = replace(node, metadata={**node.metadata, "_relations": [
                bind_relation_target(self, edge, ctx) for edge in relations
            ]})
        recovery = self.active_session_recovery()
        if recovery is not None:
            recovery[0].ensure_owned()
        if self.is_tombstoned(node.uri, ctx):
            raise RuntimeError("cannot write a node while durable deletion is pending")

        expected_version = node.metadata.get(
            "_expected_version", node.metadata.get("expected_version")
        )
        final_node_path = self._uri_to_agfs_path(node.uri)
        create_only = expected_version == 0
        if expected_version is not None and not create_only:
            self._replace_node(final_node_path, node, expected_version)
            if self._on_node_change is not None:
                self._on_node_change(node.uri)
            return

        staging_path = None
        body_error = None
        if create_only:
            final_path = PurePosixPath(final_node_path.rstrip("/"))
            parent_path = str(final_path.parent) + "/"
            self._mkdir_p(parent_path)
            if publication is not None:
                parent_path = publication.lease.outbox_directory + "/"
            staging_path = f"{parent_path}.{final_path.name}.create-{uuid.uuid4().hex}/"
            node_path = staging_path
        else:
            node_path = final_node_path

        try:
            if publication is not None:
                publication.lease.ensure_owned()
                self._client.mkdir(node_path.rstrip("/"))
            else:
                self._mkdir_p(node_path)
            if recovery is not None and node.uri == recovery[0].uri and expected_version is None:
                with self.session_recovery_lock(node.uri, ctx) as lease:
                    self._write_node_files(node_path, node, expected_version, mutation_lease=lease)
            else:
                staged_meta = self._write_node_files(
                    node_path, node, expected_version,
                    create_event_id=publication.event.event_id if publication else None,
                )
            if create_only:
                if publication is not None:
                    from commit.outbox_store import serialize_outbox_event

                    staged = replace(node, metadata=self._context_metadata(staged_meta))
                    event = publication.staged_event(staged)
                    raw = serialize_outbox_event(event)
                    directory = node_path + self.DIR_OUTBOX
                    self._client.mkdir(directory)
                    self._client.write(f"{directory}/{event.event_id}.json", raw)
                    publication.track(event.event_id, raw)
                    publication.lease.ensure_owned()
                try:
                    self._client.mv(
                        node_path.rstrip("/"), final_node_path.rstrip("/")
                    )
                except Exception as exc:
                    if rejection_status(exc) == 409:
                        try:
                            existing = json.loads(self._read_file(final_node_path + self.FILE_META))
                        except (NodeNotFoundError, json.JSONDecodeError):
                            raise exc
                        raise _settled_agfs_rejection(
                            ConcurrentModificationError(node.uri, 0, existing.get("version", 1))
                        ) from exc
                    if publication is None:
                        raise
                    try:
                        outcome = self._inspect_new_node_publish(
                            node, ctx, event, raw,
                        )
                    except Exception as inspect_exc:
                        raise AGFSWriteCompletionUnconfirmedError("memory publication unconfirmed") from inspect_exc
                    if outcome == "ABSENT":
                        raise
                    if outcome != "COMMITTED":
                        raise AGFSWriteCompletionUnconfirmedError("memory publication unconfirmed") from exc
        except BaseException as exc:
            body_error = exc
            raise
        finally:
            if staging_path:
                cleanup_error = self._remove_staging(staging_path, recursive=True)
                _raise_for_unconfirmed_completion(
                    cleanup_error is None, body_error, "AGFS create staging cleanup is unconfirmed",
                    cleanup_error=cleanup_error,
                )
        if self._on_node_change is not None:
            self._on_node_change(node.uri)

    def _replace_node(
        self,
        final_node_path: str,
        node: ContextNode,
        expected_version: int,
        *,
        update_metadata: Callable[[dict], None] | None = None,
    ) -> None:
        """Publish a version-checked replacement through an atomic metadata swap."""

        final_path = PurePosixPath(final_node_path.rstrip("/"))
        parent_path = str(final_path.parent) + "/"
        token = uuid.uuid4().hex
        lock_path = f"{parent_path}.{final_path.name}.update-lock"
        candidate_lock_path = f"{lock_path}-{token}"
        marker_path = lock_path + "/transaction.json"
        temporary_meta_path = final_node_path + f".meta.update-{token}.json"
        marker = {
            "owner_token": token,
            "expected_version": expected_version,
            "temporary_meta_path": temporary_meta_path,
        }
        lock_acquired = False
        rejection = None
        body_error = None
        lease_stop = Event()
        lease_lost = Event()
        lease_thread = None

        try:
            self._client.mkdir(candidate_lock_path)
            self._write_update_marker(candidate_lock_path, marker, token)
            self._write_update_lease(candidate_lock_path, token)
            try:
                self._client.mv(candidate_lock_path, lock_path)
                lock_acquired = True
            except AGFSClientError as exc:
                if rejection_status(exc) != 409:
                    raise
                if not self._recover_update_lock(
                    final_node_path, lock_path, marker_path
                ):
                    rejection = ConcurrentModificationError(node.uri, expected_version, expected_version + 1)
                    raise rejection from exc
                try:
                    self._client.mv(candidate_lock_path, lock_path)
                except AGFSClientError as retry_exc:
                    if rejection_status(retry_exc) != 409:
                        raise
                    rejection = ConcurrentModificationError(node.uri, expected_version, expected_version + 1)
                    raise rejection from retry_exc
                lock_acquired = True

            lease_thread = Thread(
                target=self._bind_lease_worker(self._renew_update_lease),
                args=(lock_path, token, lease_stop, lease_lost),
                daemon=True,
            )
            lease_thread.start()

            expected_created_at = (node_created_at(node.metadata) if update_metadata is not None
                                   else node.metadata.get("_expected_created_at"))
            metadata = self._read_existing_meta(final_node_path)
            actual_version = metadata.get("version", 0)
            if (actual_version != expected_version
                    or (expected_created_at and node_created_at(metadata) != expected_created_at)):
                rejection = ConcurrentModificationError(node.uri, expected_version, actual_version)
                raise rejection

            if update_metadata is None:
                if self.dreaming_enabled:
                    from core.dreaming_access import ACCESS_KEY

                    preserved = dict(node.metadata)
                    preserved.pop(ACCESS_KEY, None)
                    if metadata and ACCESS_KEY in metadata:
                        preserved[ACCESS_KEY] = metadata[ACCESS_KEY]
                    node = replace(node, metadata=preserved)
                if (expected_created_at or self.dreaming_enabled) and metadata.get("status") != NodeStatus.ACTIVE.value:
                    raise ConcurrentModificationError(node.uri, expected_version, actual_version)
                self._write_node_files(
                    final_node_path,
                    node,
                    expected_version,
                    meta_path=temporary_meta_path,
                    existing_meta=metadata,
                )
            else:
                if metadata.get("status") != NodeStatus.ACTIVE.value:
                    raise NodeNotFoundError(node.uri)
                update_metadata(metadata)
                self._write_file(temporary_meta_path, json.dumps(metadata, ensure_ascii=False))
            if lease_lost.is_set() or not self._owns_update_lock(lock_path, token):
                raise AGFSWriteCompletionUnconfirmedError("AGFS update lock ownership is unconfirmed")
            publish_staged_file(self._client, temporary_meta_path, final_node_path + self.FILE_META)
        except BaseException as exc:
            body_error = exc
            raise
        finally:
            lease_stop.set()
            if lease_thread is not None:
                lease_thread.join()
            metadata_error = self._remove_staging(temporary_meta_path)
            candidate_error = self._remove_staging(candidate_lock_path, recursive=True)
            released, release_error = (
                self._release_owned_lock(lock_path, token, self._owns_update_lock)
                if lock_acquired else (True, None)
            )
            cleanup_error = metadata_error or candidate_error or release_error
            settled = cleanup_error is None and released and not lease_lost.is_set()
            if not lock_acquired and body_error is not None and body_error is not rejection:
                settled = settled and confirmed_rejection(body_error)
            _raise_for_unconfirmed_completion(
                settled, body_error, "AGFS update lock completion is unconfirmed", cleanup_error=cleanup_error,
            )
            if settled and rejection is not None:
                _settled_agfs_rejection(rejection)

    def _bind_lease_worker(self, target):
        admission = getattr(self, "_migration_guard", None) or getattr(self._client, "__dict__", {}).get("_migration_guard")
        return admission.bind_operation_worker(target) if admission is not None else target

    def _write_update_marker(
        self,
        lock_path: str,
        marker: dict,
        owner_token: str,
    ) -> None:
        marker_path = lock_path + "/transaction.json"
        temporary_path = lock_path + f"/.transaction-{owner_token}.json"
        self._write_file(temporary_path, json.dumps(marker))
        self._client.mv(temporary_path, marker_path)

    def _write_update_lease(self, lock_path: str, owner_token: str) -> None:
        lease_path = lock_path + f"/lease-{owner_token}.json"
        temporary_path = lock_path + f"/.lease-{owner_token}.json"
        lease = {
            "owner_token": owner_token,
            "lease_updated_at": datetime.now(timezone.utc).isoformat(),
        }
        payload = json.dumps(lease).encode("utf-8")
        self._client.write(temporary_path, payload)
        publish_staged_file(self._client, temporary_path, lease_path, payload)

    def _renew_update_lease(
        self,
        lock_path: str,
        owner_token: str,
        stop: Event,
        lost: Event,
    ) -> None:
        while not stop.wait(_UPDATE_LOCK_RENEW_INTERVAL_SECONDS):
            try:
                if not self._owns_update_lock(lock_path, owner_token):
                    lost.set()
                    return
                self._write_update_lease(lock_path, owner_token)
            except Exception:
                lost.set()
                return

    def _read_update_marker(self, marker_path: str) -> dict | None:
        try:
            marker = json.loads(self._read_file(marker_path))
        except (json.JSONDecodeError, NodeNotFoundError):
            return None
        return marker if isinstance(marker, dict) else None

    def _owns_update_lock(self, lock_path: str, owner_token: str) -> bool:
        marker = self._read_update_marker(lock_path + "/transaction.json")
        return marker is not None and marker.get("owner_token") == owner_token

    def _read_update_lease(
        self, lock_path: str, owner_token: str
    ) -> datetime | None:
        lease = self._read_update_marker(
            lock_path + f"/lease-{owner_token}.json"
        )
        if lease is None or lease.get("owner_token") != owner_token:
            return None
        try:
            renewed_at = datetime.fromisoformat(lease["lease_updated_at"])
        except (KeyError, TypeError, ValueError):
            return None
        return renewed_at if renewed_at.tzinfo is not None else None

    def _read_existing_meta(self, node_path: str) -> dict:
        """Only confirmed absence allows a write to proceed without prior metadata."""
        raw = self._read_optional_raw(node_path + self.FILE_META)
        return {} if raw is None else json.loads(raw.decode("utf-8-sig"))

    def _read_node_version(self, node_path: str) -> int:
        return self._read_existing_meta(node_path).get("version", 0)

    def _recover_update_lock(
        self,
        node_path: str,
        lock_path: str,
        marker_path: str,
    ) -> bool:
        marker = self._read_update_marker(marker_path)
        if marker is None:
            return False
        try:
            owner_token = marker["owner_token"]
            expected_version = int(marker["expected_version"])
        except (KeyError, TypeError, ValueError):
            return False

        if not isinstance(owner_token, str) or not owner_token:
            return False
        lease_updated_at = self._read_update_lease(lock_path, owner_token)
        if lease_updated_at is None:
            return False

        published = self._read_node_version(node_path) > expected_version
        stale = (
            datetime.now(timezone.utc) - lease_updated_at
            > _UPDATE_LOCK_STALE_AFTER
        )
        if not published and not stale:
            return False

        confirmed = self._read_update_marker(marker_path)
        if confirmed is None or confirmed.get("owner_token") != owner_token:
            return False
        confirmed_lease = self._read_update_lease(lock_path, owner_token)
        if confirmed_lease is None:
            return False
        if (
            not published
            and datetime.now(timezone.utc) - confirmed_lease
            <= _UPDATE_LOCK_STALE_AFTER
        ):
            return False

        temporary_meta_path = confirmed.get("temporary_meta_path")
        temporary_prefix = node_path + ".meta.update-"
        if (
            isinstance(temporary_meta_path, str)
            and temporary_meta_path.startswith(temporary_prefix)
            and temporary_meta_path.endswith(".json")
        ):
            # Invalidate the retired writer before freeing the lock. Even if
            # it passed its owner check, it cannot publish without this file.
            paths = ((temporary_meta_path, False), (lock_path, True))
        else:
            paths = ((lock_path, True),)
        for path, recursive in paths:
            try:
                self._client.rm(path, recursive=recursive)
            except AGFSClientError as exc:
                status = rejection_status(exc)
                if status is None:
                    raise
                if status != 404:
                    return False
        return True

    def _release_owned_lock(self, path, token, owns_lock):
        try:
            if not owns_lock(path, token):
                return False, None
            self._client.rm(path, recursive=True)
        except Exception as exc:
            logger.warning("Failed to release AGFS lock: %s", path)
            return False, exc
        return True, None

    def _remove_staging(self, path: str, *, recursive: bool = False) -> Exception | None:
        try:
            if recursive:
                self._client.rm(path.rstrip("/"), recursive=True)
            else:
                self._client.rm(path)
        except Exception as exc:
            if rejection_status(exc) != 404:
                return exc
        return None

    def _remove_tree_if_present(self, path: str) -> None:
        """Best-effort removal for callers that do not require a cleanup receipt."""
        try:
            self._client.rm(path.rstrip("/"), recursive=True)
        except AGFSClientError:
            pass

    def _remove_file_if_present(self, path: str) -> None:
        """Best-effort removal for callers that do not require a cleanup receipt."""
        try:
            self._client.rm(path)
        except AGFSClientError:
            pass

    def _write_node_files(
        self,
        node_path: str,
        node: ContextNode,
        expected_version: int | None,
        *,
        meta_path: str | None = None,
        existing_meta: dict | None = None,
        mutation_lease: _ResourceMutationLease | None = None,
        create_event_id: str | None = None,
    ) -> dict:
        """Write a complete node and return the metadata written to disk."""

        def write_file(path: str, content: str) -> None:
            if mutation_lease is None:
                self._write_file(path, content)
                return
            # Reclaim removes the lease and its publication sources together.
            temporary = (f"{mutation_lease.lock_path}/.publish-{mutation_lease.owner_token}-"
                         f"{uuid.uuid4().hex}-{PurePosixPath(path).name}")
            try:
                self._write_file(temporary, content)
                mutation_lease.ensure_owned()
                self._client.mv(temporary, path)
            except Exception:
                self._remove_file_if_present(temporary)
                raise

        # Prepare file paths
        content_path = node_path + self.FILE_CONTENT
        relations_path = node_path + self.FILE_RELATIONS
        abstract_path = node_path + self.FILE_ABSTRACT
        overview_path = node_path + self.FILE_OVERVIEW
        meta_path = meta_path or node_path + self.FILE_META

        relations = node.metadata.get('_relations', [])
        relations_json = json.dumps(
            [self._relation_edge_to_dict(r) for r in relations], ensure_ascii=False, indent=2,
        )
        layout = self._session_state_layout(node, relations_json)
        reuse_static = False
        stored_meta = existing_meta
        is_session_state = _SESSION_STATE_PATTERN.fullmatch(node.uri)
        memory_rewrite = node.context_type == "MEMORY" and expected_version is None
        if existing_meta is None and (
            memory_rewrite or is_session_state or (self.dreaming_enabled and expected_version != 0)
        ):
            try:
                stored_meta = self._read_existing_meta(node_path)
            except json.JSONDecodeError:
                if memory_rewrite:
                    # A rewrite cannot discard the original creation event ID.
                    raise
                stored_meta = {}
        if is_session_state:
            reuse_static = (layout is not None and mutation_lease is not None
                            and isinstance(stored_meta, dict)
                            and stored_meta.get("status") == NodeStatus.ACTIVE.value
                            and stored_meta.get("uri") == node.uri
                            and stored_meta.get("session_state_layout") == layout)

        # Step ①: Write content.md (largest file, do first)
        # If this fails, no .meta.json exists, node doesn't exist → skip in repair
        write_file(content_path, node.content)

        if not reuse_static:
            if isinstance(stored_meta, dict) and "session_state_layout" in stored_meta:
                # Retire the committed fingerprint before replacing its static files.
                stored_meta.pop("session_state_layout")
                write_file(node_path + self.FILE_META,
                           json.dumps(stored_meta, ensure_ascii=False, indent=2))
            write_file(relations_path, relations_json)
            write_file(abstract_path, node.abstract)
            write_file(overview_path, node.overview)

        # Step ④: Write status=ACTIVE metadata. Versioned updates pass a
        # temporary path and publish it with one atomic file rename.
        meta = self._build_node_metadata(
            node, expected_version, existing_meta=stored_meta if isinstance(stored_meta, dict) else None,
            create_event_id=create_event_id,
        )
        if layout is not None:
            meta["session_state_layout"] = layout
        meta_json = json.dumps(meta, ensure_ascii=False, indent=2)
        write_file(meta_path, meta_json)
        return meta

    @staticmethod
    def _session_state_layout(node: ContextNode, relations_json: str) -> dict | None:
        """Bind reusable session files to their canonical identity and contents."""
        match = _SESSION_STATE_PATTERN.fullmatch(node.uri)
        if (match is None or node.context_type != "RESOURCE" or node.category != "state"
                or node.owner_space != "user:" + str(node.metadata.get("owner_user_id", ""))
                or node.metadata.get("session_id") != match["session_id"]
                or any(not isinstance(node.metadata.get(key), str)
                       for key in ("owner_user_id", "owner_agent_id"))):
            return None
        static = [node.uri, node.context_type, node.category, node.level, node.owner_space,
                  node.metadata["owner_user_id"], node.metadata["owner_agent_id"],
                  node.abstract, node.overview, relations_json]
        encoded = json.dumps(static, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        return {"version": 1, "sha256": hashlib.sha256(encoded).hexdigest()}

    def _build_node_metadata(
        self,
        node: ContextNode,
        expected_version: int | None,
        *,
        created_at: object = None,
        version: object = None,
        existing_meta: dict | None = None,
        create_event_id: str | None = None,
    ) -> dict:
        """Build the committed metadata document for a node write."""

        now = datetime.now(UTC).isoformat()
        # Determine version: increment for merge, default to 1 for create
        if expected_version is not None:
            # Merge operation: increment from expected version
            new_version = expected_version + 1
        elif isinstance(version, int) and not isinstance(version, bool):
            new_version = version
        else:
            # Create operation: use existing version or default to 1
            new_version = node.metadata.get("version", 1)

        meta = {
            "uri": node.uri,
            "context_type": node.context_type,
            "category": node.category,
            "level": node.level,
            "owner_space": node.owner_space,
            "status": NodeStatus.ACTIVE.value,
            "created_at": created_at or node.metadata.get("created_at", now),
            "updated_at": now,
            "version": new_version,
        }
        if self.dreaming_enabled:
            meta["_storage_created_at"] = node_created_at(existing_meta or {}) or now
        elif existing_meta and existing_meta.get("status") == NodeStatus.ACTIVE.value:
            if existing_meta.get("_storage_created_at"):
                meta["_storage_created_at"] = existing_meta["_storage_created_at"]

        key = MemoryCreatePublication.NODE_EVENT_ID
        if create_event_id is not None:
            meta[key] = create_event_id
        elif expected_version != 0 and existing_meta and key in existing_meta:
            meta[key] = existing_meta[key]

        # Add any additional metadata (excluding internal _relations)
        extra_meta = {
            key: value
            for key, value in node.metadata.items()
            if not key.startswith("_") and key not in self._WRITE_RESERVED_META_FIELDS
        }
        meta.update(extra_meta)
        return meta

    def _read_node_snapshot(
        self, uri: str, ctx: RequestContext, read: Callable[[], tuple[ContextNode, str]],
    ) -> ContextNode:
        """Read payload fields from one completed node publication."""
        self._ensure_accessible(uri, ctx)
        node_path = self._uri_to_agfs_path(uri)
        final_path = PurePosixPath(node_path.rstrip("/"))
        lock_path = str(final_path.parent) + f"/.{final_path.name}.update-lock"
        marker_path = lock_path + "/transaction.json"
        deadline = time.monotonic() + _RESOURCE_MUTATION_LOCK_TIMEOUT_SECONDS
        observed_version = 0
        while True:
            marker = _read_with_deadline_check(self._read_update_marker, marker_path)
            expected = marker.get("expected_version") if marker is not None else None
            if (marker is None or type(expected) is int
                    and _read_with_deadline_check(self._read_node_version, node_path) > expected):
                check_deadline()
                node, metadata = read()
                observed_version = node.metadata.get("version", 0)
                if (_read_with_deadline_check(self._read_update_marker, marker_path) == marker
                        and self._read_snapshot_file(node_path + self.FILE_META) == metadata):
                    return node
            check_deadline()
            if time.monotonic() >= deadline:
                version = _read_with_deadline_check(self._read_node_version, node_path)
                raise ConcurrentModificationError(uri, observed_version, version)
            time.sleep(_RESOURCE_MUTATION_LOCK_POLL_SECONDS)

    def read_node(self, uri: str, ctx: RequestContext) -> ContextNode:
        return self._read_node_snapshot(uri, ctx, lambda: self._read_node_once(uri, ctx))

    def _read_snapshot_file(self, path: str) -> str:
        return _read_with_deadline_check(self._read_file, path)

    def _read_blob(self, path: str) -> bytes:
        """Read raw bytes from a storage path already validated by the caller."""
        return _read_with_deadline_check(self._client.read, path)

    def read_nodes(
        self, uris: list[str], ctx: RequestContext,
    ) -> dict[str, ContextNode | Exception]:
        """Read unique nodes with a process-wide concurrency limit."""
        from fs.sql_adapter.session_mutation import active_session_guard

        def read(uri):
            try:
                check_deadline()
                return self.read_node(uri, ctx)
            except Exception as exc:
                return exc

        uris = list(dict.fromkeys(uris))
        if len(uris) <= 1 or active_session_guard() is not None:
            return {uri: read(uri) for uri in uris}
        check_deadline()
        pending = deque((uri, _NODE_READS.submit(copy_context().run, read, uri)) for uri in uris[:4])
        results = {}
        for uri in uris[4:]:
            completed_uri, future = pending.popleft()
            results[completed_uri] = future.result()
            if operation_deadline_expired():
                break
            pending.append((uri, _NODE_READS.submit(copy_context().run, read, uri)))
        results.update((uri, future.result()) for uri, future in pending)
        check_deadline()
        return results

    def _read_node_once(self, uri: str, ctx: RequestContext) -> tuple[ContextNode, str]:
        """Read a node from AGFS.

        Args:
            uri: ContextEngine URI to read
            ctx: RequestContext for access control

        Returns:
            ContextNode with all fields populated

        Raises:
            AccessDeniedError: If account_id doesn't match URI prefix
            NodeNotFoundError: If node doesn't exist or status != ACTIVE
            NodeBrokenError: If node is in BROKEN state
        """
        # Access control check
        self._ensure_accessible(uri, ctx)
        if _read_with_deadline_check(self.is_tombstoned, uri, ctx):
            raise NodeNotFoundError(uri)

        node_path = self._uri_to_agfs_path(uri)
        meta_path = node_path + self.FILE_META

        # Read and parse .meta.json
        try:
            meta_content = self._read_snapshot_file(meta_path)
        except NodeNotFoundError:
            raise NodeNotFoundError(uri)

        meta = json.loads(meta_content)
        status = meta.get("status")

        # Check node status
        if status == NodeStatus.BROKEN.value:
            raise NodeBrokenError(uri)
        if status != NodeStatus.ACTIVE.value:
            raise NodeNotFoundError(uri)

        # Read content files
        content_path = node_path + self.FILE_CONTENT
        abstract_path = node_path + self.FILE_ABSTRACT
        overview_path = node_path + self.FILE_OVERVIEW
        relations_path = node_path + self.FILE_RELATIONS

        if meta.get("ogmemory_managed"):
            content = meta.get("package_skill_md")
            abstract = meta.get("package_description")
            if content is None:
                content = self._read_snapshot_file(content_path)
            if abstract is None:
                abstract = self._read_snapshot_file(abstract_path)
        else:
            content = self._read_snapshot_file(content_path)
            abstract = self._read_snapshot_file(abstract_path)
        overview = self._read_snapshot_file(overview_path)

        # Read relations
        try:
            relations_content = self._read_snapshot_file(relations_path)
            relations_data = json.loads(relations_content) if relations_content else []
            relations = [self._dict_to_relation_edge(r) for r in relations_data]
        except (NodeNotFoundError, json.JSONDecodeError):
            relations = []

        # Build metadata dict
        metadata = self._context_metadata(meta, _relations=relations)

        return ContextNode(
            uri=meta["uri"],
            context_type=meta["context_type"],
            category=meta["category"],
            level=meta["level"],
            owner_space=meta["owner_space"],
            abstract=abstract,
            overview=overview,
            content=content,
            metadata=metadata,
        ), meta_content

    def read_node_fields(self, uri: str, ctx: RequestContext, level: str) -> ContextNode:
        """Read only the MCP-requested detail fields for a node."""

        if level not in {"abstract", "overview", "content", "all"}:
            raise ValueError("level must be one of: abstract, overview, content, all")
        return self._read_node_snapshot(uri, ctx, lambda: self._read_node_fields_once(uri, ctx, level))

    def read_search_node(self, uri: str, ctx: RequestContext, max_field_bytes: int) -> ContextNode:
        """Read an authorized AGFS snapshot with bounded searchable fields."""
        return self._read_node_snapshot(
            uri, ctx, lambda: self._read_node_fields_once(uri, ctx, "all", max_field_bytes=max_field_bytes)
        )

    def _read_node_fields_once(
        self, uri: str, ctx: RequestContext, level: str, *, max_field_bytes: int | None = None,
    ) -> tuple[ContextNode, str]:
        self._ensure_accessible(uri, ctx)
        if self.is_tombstoned(uri, ctx):
            raise NodeNotFoundError(uri)

        node_path = self._uri_to_agfs_path(uri)
        meta_path = node_path + self.FILE_META
        try:
            meta_content = self._read_file(meta_path)
            meta = json.loads(meta_content)
        except NodeNotFoundError:
            raise NodeNotFoundError(uri)

        status = meta.get("status")
        if status == NodeStatus.BROKEN.value:
            raise NodeBrokenError(uri)
        if status != NodeStatus.ACTIVE.value:
            raise NodeNotFoundError(uri)

        truncated = False

        def read_field(filename: str, managed_text: str | None = None) -> str:
            nonlocal truncated
            path = node_path + filename
            if max_field_bytes is None:
                return self._read_file(path) if managed_text is None else managed_text
            try:
                raw = (self._client.read(path, size=max_field_bytes + 1)
                       if managed_text is None else managed_text.encode("utf-8"))
            except AGFSClientError as exc:
                if _is_not_found_error(exc):
                    raise NodeNotFoundError(uri) from exc
                raise
            if len(raw) > max_field_bytes:
                truncated = True
                return codecs.utf_8_decode(raw[:max_field_bytes], "strict", False)[0]
            return raw.decode("utf-8")

        if level in {"abstract", "all"}:
            abstract = meta.get("package_description") if meta.get("ogmemory_managed") else None
            abstract = read_field(self.FILE_ABSTRACT, abstract)
        else:
            abstract = ""
        overview = read_field(self.FILE_OVERVIEW) if level in {"overview", "all"} else ""
        if level in {"content", "all"}:
            content = meta.get("package_skill_md") if meta.get("ogmemory_managed") else None
            content = read_field(self.FILE_CONTENT, content)
        else:
            content = ""

        metadata = self._context_metadata(meta, has_content=True)
        if truncated:
            metadata["_search_truncated"] = True

        return ContextNode(
            uri=meta["uri"],
            context_type=meta["context_type"],
            category=meta["category"],
            level=meta["level"],
            owner_space=meta.get("owner_space", ""),
            abstract=abstract,
            overview=overview,
            content=content,
            metadata=metadata,
        ), meta_content

    def exists(self, uri: str, ctx: RequestContext) -> bool:
        """Check if node exists and is ACTIVE.

        PENDING nodes are NOT visible to upper layers (CLAUDE.md §2).

        Args:
            uri: ContextEngine URI to check
            ctx: RequestContext for access control

        Returns:
            True if node exists and status == ACTIVE, False otherwise
        """
        # Access control check
        if not self._is_accessible(uri, ctx):
            return False

        try:
            if self.is_tombstoned(uri, ctx):
                return False
            node_path = self._uri_to_agfs_path(uri)
            meta_path = node_path + self.FILE_META
            meta_content = self._read_file(meta_path)
            meta = json.loads(meta_content)
            return meta.get("status") == NodeStatus.ACTIVE.value
        except (ValueError, NodeNotFoundError, json.JSONDecodeError):
            return False

    def archived_node_version(self, uri: str, ctx: RequestContext, *, created_at: str | None = None) -> int | None:
        self._ensure_accessible(uri, ctx)
        try:
            meta = json.loads(self._read_file(self._uri_to_agfs_path(uri) + self.FILE_META))
        except NodeNotFoundError:
            if created_at:
                from fs.agfs_adapter.dreaming import retained_archive_version

                return retained_archive_version(self, uri, created_at)
            return None
        except json.JSONDecodeError:
            return None
        if meta.get("status") == NodeStatus.ARCHIVED.value and (
            created_at is None or node_created_at(meta) == created_at
        ):
            return meta.get("version")
        return None

    def list_children(self, uri: str, ctx: RequestContext) -> list[str]:
        """List child URIs under a given URI.

        Args:
            uri: Parent ContextEngine URI
            ctx: RequestContext for access control

        Returns:
            List of child URIs that are ACTIVE

        Raises:
            AccessDeniedError: If account_id doesn't match URI prefix
        """
        # Access control check
        self._ensure_accessible(uri, ctx)

        # Convert URI to AGFS path and list directory
        try:
            parent_path = self._uri_to_agfs_path(uri)
            files = self._client.ls(parent_path)
        except AGFSClientError:
            # Directory doesn't exist
            return []

        # Filter for ACTIVE nodes only
        children = []
        for file_info in files:
            if file_info.get("isDir", False):
                name = file_info["name"]
                # Skip hidden directories (.outbox)
                if name.startswith("."):
                    continue

                # Build child URI by appending child name to parent URI
                # Need to handle the URI structure properly
                if uri.endswith("/"):
                    child_uri = uri + name
                else:
                    child_uri = uri + "/" + name

                # Check if child exists and is ACTIVE
                if self.exists(child_uri, ctx):
                    children.append(child_uri)

        return children

    def list_children_including_inactive(
        self,
        uri: str,
        ctx: RequestContext,
    ) -> list[str]:
        """List physical child nodes for trusted lifecycle cleanup.

        Unlike ``list_children``, this does not hide legacy nodes whose AGFS
        node status was historically overwritten with an archive merge state.
        """
        self._ensure_accessible(uri, ctx)
        try:
            files = self._client.ls(self._uri_to_agfs_path(uri))
        except AGFSClientError as exc:
            if "not found" in str(exc).casefold() or "no such" in str(exc).casefold():
                return []
            raise
        children = []
        for file_info in files:
            if not file_info.get("isDir", False):
                continue
            name = str(file_info.get("name", ""))
            if not name or name.startswith("."):
                continue
            children.append(uri.rstrip("/") + "/" + name)
        return children

    def read_node_metadata_including_inactive(
        self,
        uri: str,
        ctx: RequestContext,
    ) -> dict:
        """Read raw committed metadata without applying ACTIVE visibility."""
        self._ensure_accessible(uri, ctx)
        meta_path = self._uri_to_agfs_path(uri) + self.FILE_META
        try:
            meta = json.loads(self._read_file(meta_path))
        except NodeNotFoundError:
            raise NodeNotFoundError(uri)
        return self._context_metadata(meta)

    def list_node_summaries(self, uri: str, ctx: RequestContext,
                            limit: int = 50) -> list[ContextNode]:
        """List the first stable page of child node summaries."""
        return self.list_node_summaries_page(
            uri, ctx, limit=limit, after_uri=None,
        )

    @staticmethod
    def list_node_order_key(uri: str) -> str:
        """Match the physical directory order used by paged listing."""
        parent, name = uri.rsplit("/", 1)
        return f"{parent}/{unquote(name)}"

    def list_node_summaries_page(
        self,
        uri: str,
        ctx: RequestContext,
        *,
        limit: int,
        after_uri: str | None = None,
        skip_broken: bool = False,
    ) -> list[ContextNode]:
        """List one physical-path-ordered page without reading full content/overview."""

        self._ensure_accessible(uri, ctx)
        if limit <= 0:
            return []

        try:
            parent_path = self._uri_to_agfs_path(uri)
            files = _read_with_deadline_check(self._client.ls, parent_path)
        except AGFSClientError:
            return []

        check_deadline()
        summaries: list[ContextNode] = []
        for file_info in sorted(files, key=lambda item: str(item.get("name", ""))):
            check_deadline()
            if len(summaries) >= limit:
                break
            if not file_info.get("isDir", False):
                continue
            name = file_info["name"]
            if name.startswith("."):
                continue
            child_uri = uri.rstrip("/") + "/" + name
            if after_uri is not None and child_uri <= after_uri:
                continue
            try:
                if _RESOURCE_URI_PATTERN.match(child_uri) and _read_with_deadline_check(self.is_tombstoned, child_uri, ctx):
                    continue
                node_path = self._uri_to_agfs_path(child_uri)
                meta = json.loads(self._read_snapshot_file(node_path + self.FILE_META))
                status = meta.get("status")
                if status == NodeStatus.BROKEN.value:
                    if skip_broken:
                        continue
                    raise NodeBrokenError(child_uri)
                if status != NodeStatus.ACTIVE.value:
                    continue
                abstract = (
                    meta.get("package_description")
                    if meta.get("ogmemory_managed")
                    else None
                )
                if abstract is None:
                    abstract = self._read_snapshot_file(node_path + self.FILE_ABSTRACT)
            except NodeNotFoundError:
                continue
            metadata = self._context_metadata(meta, has_content=True)
            summaries.append(
                ContextNode(
                    uri=meta["uri"],
                    context_type=meta.get("context_type", "MEMORY"),
                    category=meta.get("category", ""),
                    level=meta.get("level", 0),
                    owner_space=meta.get("owner_space", ""),
                    abstract=abstract,
                    overview="",
                    content="",
                    metadata=metadata,
                )
            )

        return summaries

    def list_identity_node_summaries_page(
        self, uri: str, ctx: RequestContext, *, limit: int, after_uri: str | None = None,
    ) -> list[ContextNode]:
        """Scan active identities while leaving broken-node reads strict."""
        return self.list_node_summaries_page(
            uri, ctx, limit=limit, after_uri=after_uri, skip_broken=True,
        )

    def dreaming_candidates(self, node: ContextNode, ctx: RequestContext, limit: int = 8) -> list[ContextNode]:
        from fs.agfs_adapter.dreaming import candidates

        return candidates(self, node, ctx, limit)

    def dreaming_duplicates(self, node: ContextNode, ctx: RequestContext) -> list[ContextNode]:
        return [peer for peer in self.dreaming_candidates(node, ctx) if peer.content == node.content]

    def record_dreaming_review(self, node: ContextNode, ctx: RequestContext, review: dict) -> None:
        self._record_dreaming_metadata(node, ctx, "dreaming_review", review)

    def record_dreaming_access(self, node, ctx, access):
        from core.dreaming_access import ACCESS_KEY

        self._record_dreaming_metadata(node, ctx, ACCESS_KEY, access)

    def _record_dreaming_metadata(self, node, ctx, field, value):
        self._ensure_accessible(node.uri, ctx)
        version = node.metadata["version"]
        previous = node.metadata.get(field)

        def update(metadata):
            if metadata.get(field) != previous:
                raise ConcurrentModificationError(node.uri, version, metadata["version"])
            metadata[field] = value

        self._replace_node(
            self._uri_to_agfs_path(node.uri), node, version, update_metadata=update,
        )

    def apply_dreaming_correction(self, current, prior, ctx, prior_review) -> bool:
        from fs.agfs_adapter.dreaming import apply_correction

        return apply_correction(self, current, prior, ctx, prior_review)

    def demote_dreaming_node(self, node: ContextNode, ctx: RequestContext, archive_event_id: str) -> None:
        from fs.agfs_adapter.dreaming import demote

        demote(self, node, ctx, archive_event_id)

    def merge_dreaming_duplicate(self, canonical, duplicate, ctx, *, event=None, outbox=None, layers=None) -> bool:
        if event is None or outbox is None:
            return False
        from fs.agfs_adapter.dreaming import merge

        return merge(self, canonical, duplicate, ctx, event, outbox, layers=layers)

    def resume_dreaming_merge(self, event, ctx, outbox) -> bool:
        from fs.agfs_adapter.dreaming import resume_merge

        return resume_merge(self, event, ctx, outbox)

    def read_dreaming_alias(self, uri: str, ctx: RequestContext, *, expected_created_at: str | None = None) -> ContextNode:
        from fs.agfs_adapter.dreaming import retained_alias

        original = uri
        parent = uri.rsplit("/", 1)[0]
        visited = set()
        target_created_at = expected_created_at
        while (uri, target_created_at) not in visited:
            visited.add((uri, target_created_at))
            try:
                node = self.read_node(uri, ctx)
            except NodeNotFoundError:
                try:
                    metadata = self.read_node_metadata_including_inactive(uri, ctx)
                except NodeNotFoundError:
                    metadata = {}
                target = metadata.get("dreaming_canonical_uri")
                target_time = metadata.get("dreaming_canonical_created_at")
                if (
                    metadata.get("status") == NodeStatus.ARCHIVED.value
                    and isinstance(target, str) and target.rsplit("/", 1)[0] == parent
                    and target_time and (target_created_at is None or node_created_at(metadata) == target_created_at)
                ):
                    uri, target_created_at = target, target_time
                    continue
            else:
                if target_created_at is None or node_created_at(node.metadata) == target_created_at:
                    return node
            if not target_created_at or not (alias := retained_alias(self, uri, ctx, target_created_at)):
                break
            uri, target_created_at = alias
        raise NodeNotFoundError(original)

    def resolve_dreaming_relation_target(self, uri, ctx, created_at):
        from fs.agfs_adapter.dreaming import retained_alias
        if not _MEMORY_URI_PATTERN.fullmatch(uri):
            return uri
        if created_at and created_at != "legacy":
            try:
                metadata = self.read_node_metadata_including_inactive(uri, ctx)
            except NodeNotFoundError:
                metadata = {}
            if metadata.get("status") == NodeStatus.ACTIVE.value and node_created_at(metadata) == created_at:
                return uri
            return self.read_dreaming_alias(uri, ctx, expected_created_at=created_at).uri
        alias = retained_alias(self, uri, ctx, created_at)
        return self.read_dreaming_alias(alias[0], ctx, expected_created_at=alias[1]).uri if alias else uri

    def iter_dreaming_nodes(self, account_id: str) -> Iterator[tuple[ContextNode, RequestContext]]:
        from fs.agfs_adapter.dreaming import scan_nodes

        return scan_nodes(self, account_id)

    def archive_node(self, uri: str, ctx: RequestContext) -> None:
        """Archive a node from AGFS by marking its metadata status ARCHIVED."""
        self._validate_write_access(uri, ctx)

        node_path = self._uri_to_agfs_path(uri)
        meta_path = node_path + self.FILE_META
        if self.dreaming_enabled:
            self.archive_node_version(self.read_node(uri, ctx), ctx)
            return
        now = datetime.now(UTC).isoformat()

        try:
            meta = json.loads(self._read_file(meta_path))
        except NodeNotFoundError:
            raise _settled_agfs_rejection(NodeNotFoundError(uri))

        if meta.get("status") != NodeStatus.ACTIVE.value:
            raise _settled_agfs_rejection(NodeNotFoundError(uri))

        meta["status"] = NodeStatus.ARCHIVED.value
        meta["archived_at"] = now
        meta["updated_at"] = now
        self._write_file(meta_path, json.dumps(meta, ensure_ascii=False, indent=2))

    @staticmethod
    def _matches_archive_snapshot(node: ContextNode, metadata: Mapping, expected_version: int) -> bool:
        from commit.write_receipts import projection_receipts

        created = node_created_at(node.metadata)
        if created:
            same_instance = node_created_at(metadata) == created
        else:
            # Legacy AGFS nodes can carry a non-ISO business timestamp.
            raw = node.metadata.get("_storage_created_at") or node.metadata.get("created_at")
            current = metadata.get("_storage_created_at") or metadata.get("created_at")
            same_instance = raw is not None and type(current) is type(raw) and current == raw
        return (metadata.get("version") == expected_version
                and same_instance
                and projection_receipts(metadata) == projection_receipts(node.metadata))

    @contextmanager
    def memory_archive_guard(self, node: ContextNode, ctx: RequestContext, outbox):
        """Exclude deletion and projection recovery until registration or rollback."""

        # Even an unbound snapshot may have acquired a receipt since authorization.
        uri = node.uri
        with self.memory_identity_lock(uri.rsplit("/", 1)[0], ctx), (
            outbox.processing_lock(uri, timeout_seconds=5) if outbox is not None else nullcontext()
        ) as lease:
            current = self.read_node(uri, ctx)
            if (not self._matches_archive_snapshot(node, current.metadata, node.metadata["version"])
                    or current.metadata.get("updated_at") != node.metadata.get("updated_at")):
                raise ConcurrentModificationError(uri, node.metadata["version"], current.metadata["version"])

            def rollback():
                if lease is not None:
                    lease.ensure_owned()
                self._rollback_memory_archive(current, ctx)

            yield rollback

    def _rollback_memory_archive(self, node: ContextNode, ctx: RequestContext) -> None:
        """Restore only the original metadata while both archive locks are held."""
        self._validate_write_access(node.uri, ctx)
        path = self._uri_to_agfs_path(node.uri)
        meta = self._read_existing_meta(path)
        version = node.metadata["version"]
        expected = version + int(self.dreaming_enabled)
        if (meta.get("uri") != node.uri or meta.get("context_type") != "MEMORY"
                or meta.get("status") != NodeStatus.ARCHIVED.value
                or not self._matches_archive_snapshot(node, meta, expected)
                or self.is_tombstoned(node.uri, ctx)):
            raise ConcurrentModificationError(node.uri, expected, meta.get("version", 0))
        meta.update(status=NodeStatus.ACTIVE.value, version=version, updated_at=node.metadata["updated_at"])
        meta.pop("archived_at", None)
        self._write_file(path + self.FILE_META, json.dumps(meta, ensure_ascii=False, indent=2))
        if self._on_node_change is not None:
            self._on_node_change(node.uri)

    def archive_node_version(self, node: ContextNode, ctx: RequestContext, **receipt) -> None:
        """Archive the observed node version and publish its operation receipt together."""
        self._ensure_accessible(node.uri, ctx)
        version = node.metadata["version"]
        now = datetime.now(UTC).isoformat()
        self._replace_node(
            self._uri_to_agfs_path(node.uri), node, version,
            update_metadata=lambda metadata: metadata.update({
                **receipt, "status": NodeStatus.ARCHIVED.value,
                "archived_at": now, "updated_at": now, "version": version + 1,
            }),
        )
        if receipt.get("bot_mutation"):
            from fs.agfs_adapter.archive_receipts import retain_receipt

            retain_receipt(self, node.uri, ctx)

    def delete_node(self, uri: str, ctx: RequestContext) -> None:
        """Delete a node from AGFS.

        Args:
            uri: ContextEngine URI to delete
            ctx: RequestContext for access control

        Raises:
            AccessDeniedError: If account_id doesn't match URI prefix
            NodeNotFoundError: If node doesn't exist
        """
        # Access control check
        self._validate_write_access(uri, ctx)

        memory_node = _MEMORY_URI_PATTERN.fullmatch(uri) is not None
        lock = self.memory_identity_lock(uri.rsplit("/", 1)[0], ctx) if memory_node else nullcontext()
        with lock:
            if memory_node:
                from fs.agfs_adapter.archive_receipts import retain_receipt
                from fs.agfs_adapter.dreaming import confirm_archived_receipts

                retain_receipt(self, uri, ctx)
                confirm_archived_receipts(self, uri, ctx, retain_alias=True)
            try:
                self._client.rm(self._uri_to_agfs_path(uri), recursive=True)
            except AGFSClientError as e:
                if rejection_status(e) == 404:
                    raise _settled_agfs_rejection(NodeNotFoundError(uri)) from e
                raise
        if self._on_node_change is not None:
            self._on_node_change(uri, subtree=True)

    def move_node(self, from_uri: str, to_uri: str, ctx: RequestContext) -> None:
        """Move/rename a node in AGFS.

        Args:
            from_uri: Source ContextEngine URI
            to_uri: Destination ContextEngine URI
            ctx: RequestContext for access control

        Raises:
            AccessDeniedError: If either URI account prefix doesn't match
            NodeNotFoundError: If source node doesn't exist
        """
        # Access control check for both URIs
        self._validate_write_access(from_uri, ctx)
        self._validate_write_access(to_uri, ctx)

        from_path = self._uri_to_agfs_path(from_uri)
        to_path = self._uri_to_agfs_path(to_uri)

        # Ensure source exists
        if not self.exists(from_uri, ctx):
            raise _settled_agfs_rejection(NodeNotFoundError(from_uri))

        # Move the directory
        self._client.mv(from_path, to_path)
        if self._on_node_change is not None:
            self._on_node_change(from_uri, subtree=True)
            self._on_node_change(to_uri, subtree=True)
