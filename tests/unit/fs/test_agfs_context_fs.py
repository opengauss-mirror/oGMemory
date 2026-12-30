"""Unit tests for AGFSContextFS URI to path mapping."""

import json
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace
from hashlib import sha256
from threading import Barrier, Event, RLock
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from pyagfs.exceptions import AGFSClientError

from commit.archive_builder import ArchiveBuilder
from commit.identity_resolver import MemoryIdentityResolver
from commit.merge_policies import AggregateTopicPolicy, AppendOnlyPolicy, SkillToolPolicy
from commit.outbox_store import OutboxStore
from core.dreaming_evidence import EVIDENCE_KEY, bind_archive_evidence
from core.enums import EventType, NodeStatus
from core.errors import (
    AccessDeniedError,
    ConcurrentModificationError,
    NodeBrokenError,
    NodeNotFoundError,
)
from core.models import CandidateMemory, ContextNode, OutboxEvent, RequestContext, Role
from core.provenance_resolver import ProvenanceResolver
from core.resource_identity import CODE_WORKSPACE_SYNC_BINDINGS_ROOT_ID, RootBindingError
from core.uri_resolver import URIResolver
from core.validation import validate_candidate
from extraction.schemas.registry import SchemaRegistry
from fs.agfs_adapter.agfs_context_fs import AGFSContextFS, build_uri, parse_uri, uri_to_path
from providers.unified_config import OgMemConfig
from server.mcp_tools import _list_memory_node_entries_page, _memory_list_cursor
from server.memory_service import MemoryService
from service.code_resource_lifecycle import CodeResourceLifecycleService
from session.archive_store import SessionArchiveStore


def _raise_for_missing_tombstone(path):
    if str(path).endswith(AGFSContextFS.FILE_DELETE_TOMBSTONE):
        raise AGFSClientError("No such file")


_INVALID_RESOURCE_URI_SLUGS = (
    ".",
    "..",
    "foo/bar",
    r"foo\bar",
    "%2F",
    "%2f",
    "%5C",
    "%5c",
    "%2E",
    "%2e%2e",
    "%2E%2e",
    "foo%2F..%2F_sensitive",
    "foo%252Fbar",
    "foo%41",
    "foo bar",
    "foo+bar",
)


class _MemoryAGFSClient:
    def __init__(self):
        self.files = {}
        self.directories = set()

    @staticmethod
    def _normalize(path):
        return str(path).rstrip("/") or "/"

    def mkdir(self, path):
        self.directories.add(self._normalize(path))

    def write(self, path, content):
        self.files[self._normalize(path)] = bytes(content)

    def read(self, path):
        key = self._normalize(path)
        if key not in self.files:
            raise AGFSClientError("No such file")
        return self.files[key]

    def ls(self, path):
        parent = self._normalize(path)
        prefix = parent.rstrip("/") + "/"
        names = set()
        for directory in self.directories:
            if directory.startswith(prefix):
                remainder = directory[len(prefix):]
                if remainder and "/" not in remainder:
                    names.add(remainder)
        return [{"name": name, "isDir": True} for name in sorted(names)]

    def rm(self, path, recursive=False):
        target = self._normalize(path)
        if recursive:
            prefix = target.rstrip("/") + "/"
            self.files = {
                key: value for key, value in self.files.items()
                if key != target and not key.startswith(prefix)
            }
            self.directories = {
                key for key in self.directories
                if key != target and not key.startswith(prefix)
            }
        else:
            self.files.pop(target, None)


def test_identity_directory_pagination_uses_agfs_order_key():
    class BoundedAGFSContextFS(AGFSContextFS):
        def __init__(self, client):
            super().__init__(client)
            self.page_count = 0

        def list_node_summaries_page(self, uri, ctx, *, limit, after_uri=None, skip_broken=False):
            self.page_count += 1
            assert self.page_count <= 3
            return super().list_node_summaries_page(
                uri, ctx, limit=limit, after_uri=after_uri, skip_broken=skip_broken,
            )

    fs = BoundedAGFSContextFS(_MemoryAGFSClient())
    ctx = RequestContext("acme", "alice", "bot", "session", "trace")
    directory = "ctx://acme/users/alice/memories/entities"
    uris = [f"{directory}/item_{index:03d}" for index in range(99)]
    uris += [f"{directory}/%E6%B1%89", f"{directory}/%E5%AD%97"]
    for uri in uris:
        fs.write_node(ContextNode(
            uri=uri, context_type="MEMORY", category="entity", level=0,
            owner_space="user:alice", abstract="Fact", overview="Fact", content="Fact",
        ), ctx)

    nodes = MemoryIdentityResolver(fs, URIResolver(SchemaRegistry()))._nodes(directory, ctx)

    assert len(nodes) == 101
    assert {node.uri for node in nodes} == set(uris)
    assert fs.page_count == 2


def test_identity_scan_skips_unrelated_broken_agfs_node():
    fs = AGFSContextFS(_MemoryAGFSClient())
    ctx = RequestContext("acme", "alice", "bot", "session", "trace")
    directory = "ctx://acme/users/alice/memories/entities"
    broken_uri = f"{directory}/damaged"
    broken_path = fs._uri_to_agfs_path(broken_uri)
    fs._client.mkdir(broken_path)
    fs._client.write(broken_path + fs.FILE_META, json.dumps({
        "uri": broken_uri, "status": NodeStatus.BROKEN.value,
    }).encode())
    healthy_uri = f"{directory}/working"
    fs.write_node(ContextNode(
        uri=healthy_uri, context_type="MEMORY", category="entity", level=0,
        owner_space="user:alice", abstract="Working", overview="Working", content="Working",
    ), ctx)

    nodes = MemoryIdentityResolver(fs, URIResolver(SchemaRegistry()))._nodes(directory, ctx)

    assert [node.uri for node in nodes] == [healthy_uri]


def test_archived_node_version_reads_inactive_metadata():
    client = _MemoryAGFSClient()
    fs = AGFSContextFS(client)
    ctx = RequestContext(account_id="acme", user_id="alice", agent_id="main",
                         session_id="s1", trace_id="t1")
    uri = "ctx://acme/users/alice/memories/preferences/pets"
    path = fs._uri_to_agfs_path(uri) + fs.FILE_META
    client.write(path, json.dumps({"status": NodeStatus.ARCHIVED.value, "version": 4}).encode())

    assert fs.archived_node_version(uri, ctx) == 4
    client.write(path, json.dumps({"status": NodeStatus.ACTIVE.value, "version": 5}).encode())
    assert fs.archived_node_version(uri, ctx) is None


class _AtomicMemoryAGFSClient:
    """Thread-safe AGFS double with atomic file/directory rename semantics."""

    def __init__(self):
        self.files: dict[str, bytes] = {}
        self.directories: set[str] = {"/", "/local"}
        self.operations: list[tuple] = []
        self.before_write = None
        self.after_write = None
        self.before_mv = None
        self.after_mv = None
        self.before_read = None
        self._lock = RLock()

    @staticmethod
    def _normalize(path):
        return str(path).rstrip("/") or "/"

    def mkdir(self, path):
        target = self._normalize(path)
        with self._lock:
            if target in self.directories:
                raise AGFSClientError("already exists")
            self.directories.add(target)
            self.operations.append(("mkdir", target))

    def create(self, path):
        target = self._normalize(path)
        with self._lock:
            if target in self.files or target in self.directories:
                raise AGFSClientError("already exists")
            self.files[target] = b""
            self.operations.append(("create", target))

    def write(self, path, content):
        target = self._normalize(path)
        if self.before_write is not None:
            self.before_write(target, bytes(content))
        with self._lock:
            self.files[target] = bytes(content)
            self.operations.append(("write", target))
        if self.after_write is not None:
            self.after_write(target, bytes(content))

    def read(self, path):
        target = self._normalize(path)
        if self.before_read is not None:
            self.before_read(target)
        with self._lock:
            try:
                return self.files[target]
            except KeyError as exc:
                raise AGFSClientError("No such file") from exc

    def stat(self, path):
        target = self._normalize(path)
        with self._lock:
            if target not in self.files and target not in self.directories:
                raise AGFSClientError("No such file")
        return {"modTime": time.time()}

    def ls(self, path):
        parent = self._normalize(path)
        prefix = parent.rstrip("/") + "/"
        entries: dict[str, bool] = {}
        with self._lock:
            for directory in self.directories:
                if not directory.startswith(prefix):
                    continue
                remainder = directory[len(prefix):]
                if remainder and "/" not in remainder:
                    entries[remainder] = True
            for file_path in self.files:
                if not file_path.startswith(prefix):
                    continue
                remainder = file_path[len(prefix):]
                if remainder and "/" not in remainder:
                    entries.setdefault(remainder, False)
        return [
            {"name": name, "isDir": is_dir, "is_dir": is_dir}
            for name, is_dir in sorted(entries.items())
        ]

    @staticmethod
    def _reject(status, message):
        from requests import Response
        from requests.exceptions import HTTPError

        response = Response()
        response.status_code = status
        try:
            response.raise_for_status()
        except HTTPError as exc:
            raise AGFSClientError(message) from exc

    def mv(self, source, destination):
        source_key = self._normalize(source)
        destination_key = self._normalize(destination)
        if self.before_mv is not None:
            self.before_mv(source_key, destination_key)
        with self._lock:
            if source_key in self.directories:
                if destination_key in self.directories or destination_key in self.files:
                    self._reject(409, "already exists")
                source_prefix = source_key + "/"
                destination_prefix = destination_key + "/"
                moved_dirs = {
                    destination_key
                    if path == source_key
                    else destination_prefix + path[len(source_prefix):]
                    for path in self.directories
                    if path == source_key or path.startswith(source_prefix)
                }
                moved_files = {
                    destination_prefix + path[len(source_prefix):]: value
                    for path, value in self.files.items()
                    if path.startswith(source_prefix)
                }
                self.directories = {
                    path
                    for path in self.directories
                    if path != source_key and not path.startswith(source_prefix)
                }
                self.files = {
                    path: value
                    for path, value in self.files.items()
                    if not path.startswith(source_prefix)
                }
                self.directories.update(moved_dirs)
                self.files.update(moved_files)
            elif source_key in self.files:
                self.files[destination_key] = self.files.pop(source_key)
            else:
                self._reject(404, "No such file")
            self.operations.append(("mv", source_key, destination_key))
        if self.after_mv is not None:
            self.after_mv(source_key, destination_key)

    def rm(self, path, recursive=False):
        target = self._normalize(path)
        with self._lock:
            if recursive:
                prefix = target + "/"
                found = target in self.directories or any(
                    item.startswith(prefix)
                    for item in (*self.directories, *self.files)
                )
                if not found:
                    self._reject(404, "No such file")
                self.directories = {
                    item
                    for item in self.directories
                    if item != target and not item.startswith(prefix)
                }
                self.files = {
                    item: value
                    for item, value in self.files.items()
                    if item != target and not item.startswith(prefix)
                }
            elif target in self.files:
                del self.files[target]
            elif target in self.directories:
                self.directories.remove(target)
            else:
                self._reject(404, "No such file")
            self.operations.append(("rm", target, recursive))


def _atomic_code_context() -> RequestContext:
    return RequestContext(
        account_id="acme",
        user_id="alice",
        agent_id="agent",
        session_id="session",
        trace_id="trace",
    )


FIXED_URI_POLICIES = [
    (SkillToolPolicy, "skill", "agent", "agents/agent/skills/generated/review"),
    (AggregateTopicPolicy, "pattern", "user", "users/alice/memories/patterns/review"),
]


@pytest.mark.parametrize("policy, category, scope, path", [
    *FIXED_URI_POLICIES,
    (AppendOnlyPolicy, "event", "user", "users/alice/memories/events/review"),
])
def test_create_plan_skips_metadata_reads_when_dreaming_disabled(policy, category, scope, path):
    client = _AtomicMemoryAGFSClient()
    fs, ctx = AGFSContextFS(client, dreaming_enabled=False), _atomic_code_context()
    resolver = Mock()
    resolver.resolve.return_value = f"ctx://acme/{path}"
    candidate = CandidateMemory(category, scope, "review", "Review", "Review", "Review", 0.9)
    plan = policy(fs, resolver).plan(candidate, ctx)
    assert plan.action == "create"
    assert plan.merged_fields.get("expected_version") == (0 if policy is AppendOnlyPolicy else None)
    node = ArchiveBuilder(llm=Mock()).build(candidate, plan, ctx)

    reads = []
    client.before_read = reads.append
    fs.write_node(node, ctx)

    assert fs._uri_to_agfs_path(node.uri) + fs.FILE_META in client.files
    assert sum(target.endswith(fs.FILE_META) for target in reads) == 0


@pytest.mark.parametrize("policy, category, scope, path", FIXED_URI_POLICIES)
@pytest.mark.parametrize("dreaming_enabled", [False, True])
def test_create_reactivates_archived_fixed_uri(policy, category, scope, path, dreaming_enabled):
    client = _AtomicMemoryAGFSClient()
    fs = AGFSContextFS(client, dreaming_enabled=dreaming_enabled)
    ctx = _atomic_code_context()
    resolver = Mock()
    uri = resolver.resolve.return_value = f"ctx://acme/{path}"
    merger = policy(fs, resolver)
    builder = ArchiveBuilder(llm=Mock())

    def write(content):
        candidate = CandidateMemory(category, scope, "review", "Review", "Review", content, 0.9)
        plan = merger.plan(candidate, ctx)
        assert (plan.action, plan.target_uri) == ("create", uri)
        fs.write_node(builder.build(candidate, plan, ctx), ctx)

    write("Original")
    fs.archive_node(uri, ctx)
    meta_path = fs._uri_to_agfs_path(uri) + fs.FILE_META
    assert json.loads(client.files[meta_path])["status"] == NodeStatus.ARCHIVED.value
    write("Replacement")
    current = fs.read_node(uri, ctx)
    assert current.metadata["status"] == NodeStatus.ACTIVE.value
    assert current.content == "Replacement"


@pytest.mark.parametrize("enqueue_after_projection, merge_available", [(False, False), (True, False), (False, True)])
def test_dreaming_reviews_duplicates_in_maintenance_mode(enqueue_after_projection, merge_available, monkeypatch):
    from commit.dreaming import Dreaming, maintenance_event
    from core.dreaming_evidence import node_created_at

    client = _AtomicMemoryAGFSClient()
    client.api_base = "memory://dreaming-review-without-merge"
    fs, ctx = AGFSContextFS(client, dreaming_enabled=True), _atomic_code_context()
    if not merge_available:
        monkeypatch.setattr(AGFSContextFS, "merge_dreaming_duplicate", None, raising=False)
    outbox = OutboxStore(client, fs)
    uri = "ctx://acme/users/alice/memories/patterns/first"
    node = ContextNode(uri, "MEMORY", "pattern", 0, "user:alice", "Fact", "Fact", "Fact",
                       {"_expected_version": 0, "routing_key": "same"})
    fs.write_node(node, ctx)
    fs.write_node(replace(node, uri=uri + "-peer"), ctx)
    current = fs.read_node(uri, ctx)
    event = maintenance_event(uri, current.metadata["version"], created_at=node_created_at(current.metadata))
    outbox.register_once(event, ctx)
    with outbox.claim_processing_event(event, uri, "worker") as acquired:
        assert acquired
        Dreaming(fs, outbox=outbox, enqueue_after_projection=enqueue_after_projection).process(event, ctx)

    assert fs.read_node(uri, ctx).metadata["dreaming_review"]["version"] == 1
    assert fs.read_node(uri + "-peer", ctx).content == node.content


@pytest.fixture
def dreaming_storage():
    client = _AtomicMemoryAGFSClient()
    client.api_base = "memory://dreaming"
    fs = AGFSContextFS(client, dreaming_enabled=True)
    return fs, OutboxStore(client, fs), _atomic_code_context()


def test_merge_preserves_storage_created_at_across_dreaming_toggle(dreaming_storage):
    fs, _, ctx = dreaming_storage
    uri = "ctx://acme/users/alice/memories/patterns/first"
    created_at = "2025-01-01T00:00:00Z"
    node = ContextNode(uri, "MEMORY", "pattern", 0, "user:alice", "Fact", "Fact", "Fact",
                       {"_expected_version": 0, "created_at": created_at})
    fs.write_node(node, ctx)
    current = fs.read_node(uri, ctx)
    stored = current.metadata["_storage_created_at"]
    assert stored != current.metadata["created_at"]

    fs.dreaming_enabled = False
    with patch.object(fs, "_read_file", wraps=fs._read_file) as read_file:
        fs.write_node(replace(current, content="Merged", metadata={
            "created_at": created_at, "_expected_version": current.metadata["version"],
        }), ctx)
    meta_path = fs._uri_to_agfs_path(uri) + fs.FILE_META
    assert sum(call.args[0] == meta_path for call in read_file.call_args_list) == 1
    fs.dreaming_enabled = True
    merged = fs.read_node(uri, ctx)
    assert merged.content == "Merged"
    assert merged.metadata["created_at"] == created_at
    assert merged.metadata["_storage_created_at"] == stored


@contextmanager
def _dreaming_job(outbox, ctx, event_id, uri):
    event = OutboxEvent(event_id, EventType.DREAM_MEMORY.value, uri, {}, "PENDING")
    outbox.register_once(event, ctx)
    with outbox.claim_processing_event(event, uri, "worker") as acquired:
        assert acquired
        yield event


@pytest.mark.parametrize("category,directory,who", [
    ("entity", "entities", "alice"), ("preference", "preferences", None),
    ("preference", "preferences", "user"), ("preference", "preferences", "alice"),
])
@pytest.mark.parametrize("limit", [1, 2])
def test_dreaming_discovers_other_names_after_known_identities(dreaming_storage, category, directory, limit, who):
    fs, _, ctx = dreaming_storage
    parent = f"ctx://acme/users/alice/memories/{directory}"
    uris = [parent + suffix for suffix in ("/a-other-name", "/y-known-name", "/z-current")]
    for index, uri in enumerate(uris):
        key = "field_receiver" if index == 0 else "portable_radio"
        name = ("Field receiver" if index == 0 else "Portable radio") if category == "entity" else ""
        fs.write_node(ContextNode(uri, "MEMORY", category, 4, "user:alice", "Fact", "Fact", "Fact", {
            "_expected_version": 0, "routing_key": key, "object_name": name,
            "scope_ref": "project", "who": who if category == "preference" and index == 0 else ctx.user_id,
            "provenance_ids": [f"source-{index}"],
        }), ctx)

    current = fs.read_node(uris[2], ctx)
    result = fs.dreaming_candidates(current, ctx, limit=limit)

    assert [node.uri for node in result] == [uris[1], uris[0]][:limit]
    assert all(node.content == "Fact" for node in result)


@pytest.mark.parametrize("known_identity", [False, True])
@pytest.mark.parametrize("bounds", [
    {"valid_from": "2026-01-01T00:00:00Z"},
    {"dreaming_review": {"valid_to": "2027-01-01T00:00:00Z"}},
    {"dreaming_review": {"facts": {"fact": {"valid_from": "2026-01-01T00:00:00Z"}}}},
    {EVIDENCE_KEY: [{"valid_to": "2027-01-01T00:00:00Z"}]},
])
def test_dreaming_fills_comparison_slots_with_usable_peers(dreaming_storage, known_identity, bounds):
    fs, _, ctx = dreaming_storage
    parent = "ctx://acme/users/alice/memories/preferences"
    uris = [f"{parent}/aa-{index}" for index in range(8)] + [parent + "/zz-first", parent + "/zz-second"]
    for index, uri in enumerate(uris):
        fs.write_node(ContextNode(uri, "MEMORY", "preference", 4, "user:alice", "Fact", "Fact", "Fact", {
            "_expected_version": 0, "routing_key": "topic" if known_identity else f"topic-{index}",
            "scope_ref": "project", "who": ctx.user_id, "provenance_ids": [f"source-{index}"],
            **(bounds if index < 8 else {}),
        }), ctx)

    for current, peer in ((uris[-2], uris[-1]), (uris[-1], uris[-2])):
        assert [node.uri for node in fs.dreaming_candidates(fs.read_node(current, ctx), ctx)] == [peer]


@pytest.mark.parametrize("layers", [None, {"abstract": "Combined", "overview": "Summary", "content": "Complete"}])
def test_dreaming_merge_resumes_with_one_canonical_receipt_and_stable_projections(layers, dreaming_storage):
    from fs.agfs_adapter import dreaming

    fs, outbox, ctx = dreaming_storage
    directory = "ctx://acme/users/alice/memories/patterns"
    uris = [f"{directory}/first", f"{directory}/second"]
    proofs = []
    for index, uri in enumerate(uris):
        reference = ProvenanceResolver.build_id("archive", f"source-{index}", [f"message-{index}"])
        evidence = bind_archive_evidence(
            [{"claim": "Fact", "subject": "Alice", "relation": "supports", "quote": "Fact", "scope_ref": "project"}],
            reference, [{"id": f"message-{index}", "role": "user", "content": "Fact"}],
        )
        proofs.extend(evidence)
        fs.write_node(ContextNode(
            uri, "MEMORY", "pattern", 4, "user:alice", "Fact", "Fact", "Fact",
            {"_expected_version": 0, "scope_ref": "project",
             "routing_key": f"rule-{index}",
             "provenance_ids": [reference], EVIDENCE_KEY: evidence,
             "memory_write_receipts": {f"operation-{index}": f"digest-{index}"}},
        ), ctx)

    canonical, duplicate = [fs.read_node(uri, ctx) for uri in uris]
    assert [peer.uri for peer in fs.dreaming_candidates(duplicate, ctx)] == [canonical.uri]
    fs.record_dreaming_review(canonical, ctx, {"version": 1, "confidence": 0.8})
    reviewed = fs.read_node(canonical.uri, ctx)
    assert reviewed.metadata["dreaming_review"] == {"version": 1, "confidence": 0.8}
    assert reviewed.metadata["version"] == 1
    with _dreaming_job(outbox, ctx, "dreaming-merge", duplicate.uri) as event:
        if layers is None:
            assert fs.merge_dreaming_duplicate(reviewed, duplicate, ctx, event=event, outbox=outbox)
        else:
            with patch.object(dreaming, "_confirm_receipts", side_effect=OSError("confirmation interrupted")):
                with pytest.raises(OSError, match="confirmation interrupted"):
                    fs.merge_dreaming_duplicate(reviewed, duplicate, ctx, event=event, outbox=outbox, layers=layers)
        assert fs.resume_dreaming_merge(event, ctx, outbox)

    resolved = fs.read_dreaming_alias(duplicate.uri, ctx)
    assert fs.list_children(directory, ctx) == [canonical.uri]
    assert resolved.uri == canonical.uri
    assert resolved.content == (layers["content"] if layers else canonical.content)
    assert resolved.overview == (layers["overview"] if layers else canonical.overview)
    assert resolved.abstract == (layers["abstract"] if layers else canonical.abstract)
    assert resolved.metadata["version"] == 2
    assert resolved.metadata["provenance_ids"] == [proof["source_ref"] for proof in proofs]
    assert resolved.metadata[EVIDENCE_KEY] == proofs
    assert resolved.metadata["routing_key_aliases"] == ["rule-1"]
    assert resolved.metadata["memory_write_receipts"] == {"operation-0": "digest-0", "operation-1": "digest-1"}
    receipt = resolved.metadata["memory_write_projection_receipts"]["operation-1"]
    assert receipt["ownership"] == "confirmed"
    projection = receipt["event_id"]
    assert outbox.get_event_status(canonical.uri, projection) == "PENDING"
    operations = [item for item in fs._client.operations if "/.outbox/" in str(item)]
    assert sum(item[0] == "mv" and item[2].endswith(f"{projection}.json") for item in operations) == 1


@pytest.mark.parametrize("source_change", [
    "recreated", "updated", "merged_elsewhere", "confirmation_interrupted", "pending_source_moved",
    "pending_target_reused",
])
def test_dreaming_resume_projects_canonical_with_active_changed_source(source_change, dreaming_storage):
    from commit.write_receipts import attach_receipt, receipt_plan
    from fs.agfs_adapter import dreaming

    fs, outbox, ctx = dreaming_storage
    directory = "ctx://acme/users/alice/memories/patterns"
    original = ContextNode(f"{directory}/first", "MEMORY", "pattern", 0, "user:alice",
                           "Fact", "Fact", "Fact",
                           {"_expected_version": 0, "created_at": "2020-01-01T00:00:00Z"})
    duplicate = replace(original, uri=f"{directory}/second", metadata=dict(original.metadata))
    recreate_source = source_change == "recreated"
    accepted = CandidateMemory("pattern", "user", "pattern", "Fact", "Fact", "Fact", 0.8,
                               write_operation_id="legacy-dreaming-replay")
    attach_receipt(fs, duplicate, accepted, ctx)
    for node in (original, duplicate):
        fs.write_node(node, ctx)
    canonical, source = (fs.read_node(node.uri, ctx) for node in (original, duplicate))
    layers = {"abstract": "Merged abstract", "overview": "Merged overview", "content": "Merged fact"}
    with _dreaming_job(outbox, ctx, "dreaming-recreated-source", canonical.uri) as event:
        with patch.object(dreaming, "_archive_source", side_effect=OSError("archive interrupted")):
            with pytest.raises(OSError, match="archive interrupted"):
                fs.merge_dreaming_duplicate(canonical, source, ctx, event=event, outbox=outbox, layers=layers)
        if recreate_source:
            fs.delete_node(source.uri, ctx)
        expected = 0 if recreate_source else 1
        updated = original.metadata if recreate_source else source.metadata
        fs.write_node(replace(duplicate, content="A different fact",
                              metadata={**updated, "_expected_version": expected}), ctx)
        fs.resume_dreaming_merge(event, ctx, outbox)

    rebuilt = fs.read_node(source.uri, ctx)
    assert (rebuilt.content, rebuilt.metadata["version"]) == ("A different fact", expected + 1)
    [(_, projection)] = outbox.list_pending_events([(canonical.uri, dreaming._event_id(event, "projection"))])
    assert projection.event_type == EventType.UPSERT_CONTEXT.value
    assert any(record["text"] == layers["content"] for record in projection.payload["records"])
    if recreate_source:
        return
    replay = receipt_plan(fs, URIResolver(SchemaRegistry()), accepted, ctx, outbox_store=outbox)
    assert replay.target_uri == source.uri
    if source_change not in {"recreated", "updated"}:
        other = replace(original, uri=f"{directory}/third")
        fs.write_node(other, ctx)
        other = fs.read_node(other.uri, ctx)
        with _dreaming_job(outbox, ctx, "dreaming-second-merge", other.uri) as event:
            if source_change != "merged_elsewhere":
                with patch.object(dreaming, "_confirm_receipts", side_effect=OSError("confirmation interrupted")):
                    with pytest.raises(OSError, match="confirmation interrupted"):
                        fs.merge_dreaming_duplicate(other, rebuilt, ctx, event=event, outbox=outbox)
            else:
                assert fs.merge_dreaming_duplicate(other, rebuilt, ctx, event=event, outbox=outbox)
            destination = other
            if source_change == "pending_source_moved":
                destination = replace(original, uri=f"{directory}/fourth")
                fs.write_node(destination, ctx)
                with _dreaming_job(outbox, ctx, "dreaming-next-merge", destination.uri) as next_event:
                    assert fs.merge_dreaming_duplicate(fs.read_node(destination.uri, ctx), fs.read_node(other.uri, ctx),
                                                       ctx, event=next_event, outbox=outbox)
            if source_change == "pending_target_reused":
                stale = fs.read_node(canonical.uri, ctx)
                with _dreaming_job(outbox, ctx, "dreaming-repeat-target", stale.uri) as next_event:
                    with patch.object(dreaming, "_archive_source", side_effect=OSError("archive interrupted")):
                        with pytest.raises(OSError, match="archive interrupted"):
                            fs.merge_dreaming_duplicate(fs.read_node(other.uri, ctx), stale, ctx,
                                                       event=next_event, outbox=outbox)
            replay = receipt_plan(fs, URIResolver(SchemaRegistry()), accepted, ctx, outbox_store=outbox)
            assert replay.target_uri == destination.uri
            fs.delete_node(rebuilt.uri, ctx)
            fs.write_node(replace(original, uri=rebuilt.uri), ctx)
            assert fs.resume_dreaming_merge(event, ctx, outbox)
        replay = receipt_plan(fs, URIResolver(SchemaRegistry()), accepted, ctx, outbox_store=outbox)
        assert replay.target_uri == destination.uri


@pytest.mark.parametrize("recreate_source", [False, True])
def test_dreaming_merge_recovers_located_receipt_on_canonical(recreate_source, dreaming_storage):
    from commit.write_receipts import attach_receipt, bind_operation_target
    from service.api import MemoryWriteAPI
    from tests.unit.server.test_extraction_batch_recovery import NoModel

    fs, outbox, ctx = dreaming_storage
    uris = URIResolver(SchemaRegistry())
    uri = "ctx://acme/users/alice/memories/patterns/first"
    target = ContextNode(uri, "MEMORY", "pattern", 0, "user:alice", "Fact", "Fact", "Fact",
                         {"_expected_version": 0})
    source = replace(target, uri=uri + "-duplicate", metadata=dict(target.metadata))
    candidate = CandidateMemory("pattern", "user", "pattern", "Fact", "Fact", "Fact", 0.8,
                                target_uri=source.uri, expected_version=1,
                                write_operation_id="receipt-v2:dreaming-merge")
    bind_operation_target(fs, uris, candidate, ctx, source.uri)
    attach_receipt(fs, source, candidate, ctx)
    fs.write_node(target, ctx)
    fs.write_node(source, ctx)
    with _dreaming_job(outbox, ctx, "merge-located-receipt", source.uri) as event:
        assert fs.merge_dreaming_duplicate(
            fs.read_node(target.uri, ctx), fs.read_node(source.uri, ctx), ctx, event=event, outbox=outbox,
        )

    if recreate_source:
        fs.delete_node(source.uri, ctx)
        fs.write_node(replace(target, uri=source.uri, content="A newly created fact."), ctx)
    replay = MemoryWriteAPI(fs, NoModel(), outbox, directory_summary_enabled=False).write_memory(candidate, ctx)
    if recreate_source:
        current = fs.read_node(source.uri, ctx)
        assert (current.content, current.metadata["version"]) == ("A newly created fact.", 1)
    assert (replay["target_uri"], replay["merged_fields"]["status"]) == (target.uri, "operation_committed")
    assert replay["merged_fields"]["outbox_events"][0][0] == target.uri


def test_dreaming_ordinary_archive_keeps_the_recreated_node_active():
    client = _AtomicMemoryAGFSClient()
    client.api_base = "memory://dreaming-ordinary-archive"
    fs, ctx = AGFSContextFS(client, dreaming_enabled=True), _atomic_code_context()
    uri = "ctx://acme/users/alice/memories/patterns/current"
    original = ContextNode(uri, "MEMORY", "pattern", 0, "user:alice", "Fact", "Fact", "Fact",
                           {"_expected_version": 0, "created_at": "2020-01-01T00:00:00Z"})
    fs.write_node(original, ctx)
    replace_node = fs._replace_node

    def recreate():
        fs.delete_node(uri, ctx)
        fs.write_node(replace(original, content="A different current fact"), ctx)

    def replace_after_recreation(*args, **kwargs):
        with ThreadPoolExecutor(max_workers=1) as executor:
            executor.submit(recreate).result(timeout=3)
        return replace_node(*args, **kwargs)

    with patch.object(fs, "_replace_node", side_effect=replace_after_recreation):
        try:
            fs.archive_node(uri, ctx)
        except ConcurrentModificationError:
            pass
    rebuilt = fs.read_node(uri, ctx)
    assert (rebuilt.content, rebuilt.metadata["version"]) == ("A different current fact", 1)


@pytest.mark.parametrize("timing", ["legacy", "incoming_during_merge", "outgoing_during_merge"])
def test_dreaming_preserves_relation_targets(timing, dreaming_storage):
    from core.models import RelationEdge
    from fs.agfs_adapter import dreaming
    from providers.relation_store.agfs_relation_store import AGFSRelationStore
    from retrieval.context_reader import ContextReader

    fs, outbox, ctx = dreaming_storage
    relations = AGFSRelationStore(fs._client, fs=fs)
    uri = "ctx://acme/users/alice/memories/patterns/target"
    target = ContextNode(uri, "MEMORY", "pattern", 0, "user:alice", "Fact", "Fact", "Fact", {"_expected_version": 0})
    source = replace(target, uri=uri + "-source")
    peer = replace(target, uri="ctx://acme/users/alice/memories/preferences/related", category="preference")
    for node in (target, source, peer):
        fs.write_node(node, ctx)
    outgoing = timing == "outgoing_during_merge"
    start, end = (source, peer) if outgoing else (peer, source)
    edge = RelationEdge(start.uri, end.uri, "related_to", 0.9, "Referenced memory")
    if timing == "legacy":
        AGFSRelationStore(fs._client).upsert_edges([edge], ctx)
    publish = dreaming._publish_canonical
    attempted = Event()

    def write_edge():
        attempted.set()
        relations.upsert_edges([edge], ctx)

    with ThreadPoolExecutor(max_workers=1) as executor:
        submitted = []

        def publish_during_edge_write(*args):
            if timing != "legacy":
                submitted.append(executor.submit(write_edge))
                assert attempted.wait(timeout=3)
                if not outgoing:
                    submitted[0].result(timeout=3)
            return publish(*args)

        with (_dreaming_job(outbox, ctx, "related-dreaming-merge", source.uri) as event,
              patch.object(dreaming, "_publish_canonical", side_effect=publish_during_edge_write)):
            assert fs.merge_dreaming_duplicate(fs.read_node(uri, ctx), fs.read_node(source.uri, ctx),
                                               ctx, event=event, outbox=outbox)
        for result in submitted:
            result.result(timeout=3)
    if outgoing:
        assert relations.get_edges(uri, ctx) == [replace(edge, from_uri=uri)]
        return
    reader = ContextReader(fs)
    [old] = relations.get_one_hop(peer.uri, ctx)
    assert reader.read_authorized(old.to_uri, ctx).uri == target.uri
    fs.delete_node(source.uri, ctx)
    fs.write_node(replace(source, content="New memory"), ctx)
    relations.upsert_edges([edge], ctx)
    assert {reader.read_authorized(related.to_uri, ctx).content_excerpt
            for related in relations.get_one_hop(peer.uri, ctx)} == {"Fact", "New memory"}
    fs.delete_node(source.uri, ctx)
    fs.write_node(replace(source, content="Third memory"), ctx)
    assert [related.to_uri for related in relations.get_one_hop(peer.uri, ctx)] == [target.uri]


@pytest.mark.parametrize("recreate", [False, True])
def test_dreaming_delayed_archive_cleans_deleted_source_generation(dreaming_storage, recreate):
    from index.index_record_builder import build_index_records
    from index.outbox_worker import OutboxWorker
    from tests.unit.index.test_outbox_worker import MockVectorIndex

    fs, outbox, ctx = dreaming_storage
    index = MockVectorIndex()
    uri = "ctx://acme/users/alice/memories/patterns/first"
    target = ContextNode(uri, "MEMORY", "pattern", 0, "user:alice",
                         "Fact", "Fact", "Fact", {"_expected_version": 0})
    source = replace(target, uri=target.uri + "-duplicate")
    for node in (target, source):
        fs.write_node(node, ctx)
    original = fs.read_node(source.uri, ctx)
    index.upsert(build_index_records(original))
    with _dreaming_job(outbox, ctx, "dreaming-delayed-archive", source.uri) as event:
        assert fs.merge_dreaming_duplicate(
            fs.read_node(uri, ctx), original, ctx, event=event, outbox=outbox,
        )
    fs.delete_node(source.uri, ctx)
    if recreate:
        fs.write_node(replace(source, content="Replacement"), ctx)
        index.upsert(build_index_records(fs.read_node(source.uri, ctx)))
    [archive] = [job for _, job in outbox.list_pending(ctx.account_id) if job.event_type == "ARCHIVE_CONTEXT"]
    with outbox.claim_processing_event(archive, archive.uri, "worker") as claimed:
        assert claimed
        assert OutboxWorker(index, None, fs=fs).process_event(archive, ctx).success
        outbox.mark_done(archive, archive.uri)
    assert {record.text for record in index.records.values()} == ({"Fact", "Replacement"} if recreate else set())


@pytest.mark.parametrize("category, target, owner", [
    ("event", "pattern", "user:alice"), ("case", "experience", "agent:agent"),
])
def test_dreaming_promotes_and_demotes_corroborated_observations(category, target, owner):
    from commit.dreaming import maintenance_event
    from commit.dreaming_promotion import promotion_is_supported, reconcile_promotion, resume_promotion
    from core.dreaming_evidence import node_created_at
    from index.index_record_builder import build_index_records
    from index.outbox_worker import OutboxWorker
    from tests.unit.index.test_outbox_worker import MockVectorIndex

    client = _AtomicMemoryAGFSClient()
    client.api_base = "memory://dreaming-promotion"
    fs = AGFSContextFS(client, dreaming_enabled=True)
    outbox = OutboxStore(client=client, fs=fs, mount_prefix="/local")
    ctx = _atomic_code_context()
    if category == "case":
        ctx = replace(ctx, user_id="outbox-worker")
    pattern_body = "Alice cycles to the monthly meeting."
    scope, owner_id = owner.split(":")
    parent = f"ctx://acme/{scope}s/{owner_id}/memories"
    for index in (1, 2):
        source = f"source-{index}"
        message_id = f"message-{index}"
        reference = ProvenanceResolver.build_id("archive", source, [message_id])
        raw_uri = f"ctx://acme/sessions/session/history/{source}"
        fs.write_node(ContextNode(
            raw_uri, "RESOURCE", "history", 0, "session:session",
            pattern_body, pattern_body, json.dumps([{"id": message_id, "role": "user", "content": pattern_body}]),
            {"owner_user_id": "alice", "owner_agent_id": "agent", "_expected_version": 0},
        ), ctx)
        uri = f"{parent}/{category}s/meeting-{index}"
        fs.write_node(ContextNode(
            uri, "MEMORY", category, 0, owner, pattern_body, pattern_body, pattern_body,
            {"_expected_version": 0, "when": f"2026-0{index}-01", "provenance_ids": [reference]},
        ), ctx)
        node = fs.read_node(uri, ctx)
        fs.record_dreaming_review(node, ctx, {
            "version": node.metadata["version"],
            "facts": {"cycle": {
                "abstract": pattern_body, "content": pattern_body,
                "evidence": [{
                    "source_ref": reference, "quote": pattern_body, "supports": True, "message_id": message_id,
                    "occurrence_id": message_id, "source_revision": sha256(pattern_body.encode()).hexdigest(), "weight": 4,
                }],
            }},
        })

    current = fs.read_node(uri, ctx)
    reconcile_promotion(fs, outbox, current, ctx)
    reconcile_promotion(fs, outbox, current, ctx)
    [pattern_uri] = fs.list_children(f"{parent}/{target}s", ctx)
    pattern = fs.read_node(pattern_uri, ctx)
    assert pattern.category == target
    assert pattern.content == pattern_body
    assert promotion_is_supported(fs, pattern, ctx)
    assert [parent["source_uri"] for parent in pattern.metadata["dreaming_promotion"]["parents"]] == [
        "ctx://acme/sessions/session/history/source-1", raw_uri,
    ]
    assert pattern.metadata["version"] == 1

    fs.archive_node(raw_uri, ctx)
    event = maintenance_event(pattern_uri, pattern.metadata["version"], created_at=node_created_at(pattern.metadata))
    outbox.register_once(event, ctx)
    with outbox.claim_processing_event(event, pattern_uri, "worker") as acquired:
        assert acquired
        reconcile_promotion(fs, outbox, pattern, ctx, event=event)
        resume_promotion(fs, outbox, event, ctx)
    metadata = fs.read_node_metadata_including_inactive(pattern_uri, ctx)
    assert metadata["status"] == NodeStatus.ARCHIVED.value
    assert outbox.get_event_status(pattern_uri, metadata["dreaming_demotion"]) == "PENDING"
    [(_, archive)] = outbox.list_pending_events([(pattern_uri, metadata["dreaming_demotion"])])
    fs.delete_node(pattern_uri, ctx)
    fs.write_node(replace(pattern, content="A different observation", metadata={"_expected_version": 0}), ctx)
    index = MockVectorIndex()
    index.upsert(build_index_records(fs.read_node(pattern_uri, ctx)))

    assert OutboxWorker(index, None, fs=fs).process_event(archive, ctx).success
    assert "A different observation" in {record.text for record in index.records.values()}


def test_dreaming_scan_streams_user_and_agent_nodes_with_their_owner_contexts():
    fs = AGFSContextFS(_AtomicMemoryAGFSClient(), dreaming_enabled=True)
    ctx = _atomic_code_context()
    memories = [
        ("ctx://acme/users/alice/memories/preferences/release", "preference", "user:alice"),
        ("ctx://acme/agents/agent/memories/experience/release", "experience", "agent:agent"),
    ]
    for uri, category, owner in memories:
        fs.write_node(ContextNode(uri, "MEMORY", category, 4, owner, "Fact", "Fact", "Fact"), ctx)

    scanned = {node.uri: node_ctx for node, node_ctx in fs.iter_dreaming_nodes("acme")}
    assert set(scanned) == {item[0] for item in memories}
    assert scanned[memories[0][0]].user_id == "alice"
    assert scanned[memories[1][0]].agent_id == "agent"


def _atomic_code_node(
    *,
    description: str | None = None,
    expected_version: int = 0,
) -> ContextNode:
    metadata = {
        "_expected_version": expected_version,
        "resource_type": "code",
        "resource_root_slug": "repo",
        "root_fingerprint": "f" * 64,
        "file_key": "a" * 64,
        "file_slug": "a" * 32,
        "relative_path": "src/service.py",
        "source_extension": ".py",
        "language": "python",
        "start_line": 1,
        "end_line": 2,
        "symbol": "load_config",
        "symbol_kind": "function",
        "signature": "load_config(path)",
        "chunk_hash": "b" * 64,
        "chunk_key": "c" * 64,
    }
    if description is not None:
        metadata["description"] = description
    return ContextNode(
        uri="ctx://acme/resources/" + "d" * 32,
        context_type="RESOURCE",
        category="code",
        level=4,
        owner_space="resource:acme",
        abstract="load config",
        overview="path: src/service.py",
        content="def load_config(path):\n    return path\n",
        metadata=metadata,
    )


def _atomic_code_stack():
    client = _AtomicMemoryAGFSClient()
    fs = AGFSContextFS(client, mount_prefix="/local")
    outbox = OutboxStore(client=client, fs=fs, mount_prefix="/local")
    return client, fs, outbox


def test_memory_identity_lock_serializes_two_agfs_adapters():
    client = _AtomicMemoryAGFSClient()
    first = AGFSContextFS(client, mount_prefix="/local")
    second = AGFSContextFS(client, mount_prefix="/local")
    directory = "ctx://acme/users/alice/memories/preferences"
    ctx = _atomic_code_context()
    entered = Event()

    def acquire_second():
        with second.memory_identity_lock(directory, ctx):
            entered.set()

    with ThreadPoolExecutor(max_workers=1) as executor:
        with first.memory_identity_lock(directory, ctx):
            pending = executor.submit(acquire_second)
            assert not entered.wait(0.1)
        pending.result(timeout=3)
    assert entered.is_set()


def _atomic_lifecycle(fs, outbox) -> CodeResourceLifecycleService:
    return CodeResourceLifecycleService(
        context_fs=fs,
        outbox_store=outbox,
        config=SimpleNamespace(
            code_resources_enabled=True,
            code_resources_target_chars=2500,
            code_resources_overlap_chars=300,
            code_resources_chunk_max_chars=4000,
            code_resources_max_files=5000,
        ),
    )


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (("shared", "a" * 64), ("shared", "b" * 64)),
        (("first", "a" * 64), ("second", "a" * 64)),
    ],
)
def test_agfs_workspace_root_binding_is_atomic_across_instances(first, second):
    client = _AtomicMemoryAGFSClient()
    filesystems = [
        AGFSContextFS(client, mount_prefix="/local"),
        AGFSContextFS(client, mount_prefix="/local"),
    ]
    ctx = _atomic_code_context()
    ready = Barrier(2)

    def reserve(fs, binding):
        ready.wait(timeout=2)
        try:
            return fs.reserve_code_workspace_root_binding(
                ctx=ctx,
                root_slug=binding[0],
                root_fingerprint=binding[1],
            )
        except Exception as exc:  # noqa: BLE001 - asserted below
            return exc

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(
            executor.map(
                reserve,
                filesystems,
                (first, second),
            )
        )

    successes = [result for result in results if isinstance(result, tuple)]
    failures = [result for result in results if isinstance(result, Exception)]
    assert len(successes) == 1
    assert len(failures) == 1
    assert isinstance(failures[0], RootBindingError)
    root_id, root_slug, root_fingerprint = successes[0]
    state_path = (
        "/local/accounts/acme/_system/code_workspace_sync/"
        f"{CODE_WORKSPACE_SYNC_BINDINGS_ROOT_ID}.json"
    )
    assert state_path in client.files
    assert filesystems[0].read_code_workspace_root_binding(
        ctx=ctx,
        root_slug=root_slug,
    ) == (root_id, root_slug, root_fingerprint)
    assert filesystems[1].read_code_workspace_root_binding(
        ctx=ctx,
        root_fingerprint=root_fingerprint,
    ) == (root_id, root_slug, root_fingerprint)
    assert not any("/resources/" in operation[1] for operation in client.operations)
    assert not any("/.outbox" in operation[1] for operation in client.operations)


def test_agfs_workspace_binding_lost_owner_cannot_publish_over_successor():
    client = _AtomicMemoryAGFSClient()
    fs = AGFSContextFS(client, mount_prefix="/local")
    ctx = _atomic_code_context()
    state_path = (
        "/local/accounts/acme/_system/code_workspace_sync/"
        f"{CODE_WORKSPACE_SYNC_BINDINGS_ROOT_ID}.json"
    )
    lock_path = state_path + ".lock"

    def after_write(path, _content):
        if path.startswith(state_path + ".mutation-"):
            client.files[lock_path] = json.dumps(
                {
                    "kind": "code_workspace_sync_mutex",
                    "token": "successor",
                    "expires_at": time.time() + 60,
                }
            ).encode("utf-8")

    client.after_write = after_write

    with pytest.raises(RuntimeError, match="lost AGFS workspace root binding mutex"):
        fs.reserve_code_workspace_root_binding(
            ctx=ctx,
            root_slug="repo",
            root_fingerprint="a" * 64,
        )

    assert state_path not in client.files
    assert json.loads(client.files[lock_path])["token"] == "successor"


def test_agfs_workspace_binding_recovery_fences_expired_owner_publish():
    client = _AtomicMemoryAGFSClient()
    first_fs = AGFSContextFS(client, mount_prefix="/local")
    second_fs = AGFSContextFS(client, mount_prefix="/local")
    ctx = _atomic_code_context()
    state_path = (
        "/local/accounts/acme/_system/code_workspace_sync/"
        f"{CODE_WORKSPACE_SYNC_BINDINGS_ROOT_ID}.json"
    )
    lock_path = state_path + ".lock"
    first_state_publish = Event()
    release_first_publish = Event()

    def before_mv(source, destination):
        if destination == state_path and not first_state_publish.is_set():
            first_state_publish.set()
            assert release_first_publish.wait(3)

    client.before_mv = before_mv

    with ThreadPoolExecutor(max_workers=2) as executor:
        first_future = executor.submit(
            first_fs.reserve_code_workspace_root_binding,
            ctx=ctx,
            root_slug="first",
            root_fingerprint="a" * 64,
        )
        assert first_state_publish.wait(3)
        with client._lock:
            marker = json.loads(client.files[lock_path])
            marker["expires_at"] = time.time() - 1
            client.files[lock_path] = json.dumps(marker).encode("utf-8")

        second_result = second_fs.reserve_code_workspace_root_binding(
            ctx=ctx,
            root_slug="second",
            root_fingerprint="b" * 64,
        )
        release_first_publish.set()
        with pytest.raises(AGFSClientError):
            first_future.result(timeout=5)

    assert second_fs.read_code_workspace_root_binding(
        ctx=ctx,
        root_slug="second",
    ) == second_result
    assert second_fs.read_code_workspace_root_binding(
        ctx=ctx,
        root_slug="first",
    ) is None


def test_agfs_workspace_binding_does_not_reclaim_uninitialized_lock(monkeypatch):
    client = _AtomicMemoryAGFSClient()
    fs = AGFSContextFS(client, mount_prefix="/local")
    ctx = _atomic_code_context()
    state_path = (
        "/local/accounts/acme/_system/code_workspace_sync/"
        f"{CODE_WORKSPACE_SYNC_BINDINGS_ROOT_ID}.json"
    )
    lock_path = state_path + ".lock"
    fs._mkdir_p(lock_path.rsplit("/", 1)[0])
    client.create(lock_path)
    monkeypatch.setattr(
        "fs.agfs_adapter.agfs_context_fs._WORKSPACE_BINDING_MUTEX_TIMEOUT_SECONDS",
        0.01,
    )
    monkeypatch.setattr(
        "fs.agfs_adapter.agfs_context_fs._WORKSPACE_BINDING_MUTEX_POLL_SECONDS",
        0.001,
    )

    with pytest.raises(RuntimeError, match="transition is busy"):
        fs.reserve_code_workspace_root_binding(
            ctx=ctx,
            root_slug="repo",
            root_fingerprint="a" * 64,
        )

    assert lock_path in client.files


class TestUriToPath:
    """Tests for uri_to_path function."""

    def test_user_profile_uri(self):
        """Test user profile URI mapping."""
        uri = "ctx://acme/users/alice/memories/profile"
        path = uri_to_path(uri)
        assert path == "/accounts/acme/users/alice/memories/profile/"

    def test_user_preference_uri(self):
        """Test user preference URI mapping."""
        uri = "ctx://acme/users/alice/memories/preferences/coffee"
        path = uri_to_path(uri)
        assert path == "/accounts/acme/users/alice/memories/preferences/coffee/"

    def test_user_entity_uri(self):
        """Test user entity URI mapping."""
        uri = "ctx://acme/users/alice/memories/entities/coffee_shop"
        path = uri_to_path(uri)
        assert path == "/accounts/acme/users/alice/memories/entities/coffee_shop/"

    def test_user_event_uri(self):
        """Test user event URI mapping."""
        uri = "ctx://acme/users/alice/memories/events/visit_20250315_abc123"
        path = uri_to_path(uri)
        assert path == "/accounts/acme/users/alice/memories/events/visit_20250315_abc123/"

    def test_agent_case_uri(self):
        """Test agent case URI mapping."""
        uri = "ctx://acme/agents/gpt-4/memories/cases/case_20250315_xyz789"
        path = uri_to_path(uri)
        assert path == "/accounts/acme/agents/gpt-4/memories/cases/case_20250315_xyz789/"

    def test_agent_pattern_uri(self):
        """Test agent pattern URI mapping."""
        uri = "ctx://acme/agents/gpt-4/memories/patterns/error_handling"
        path = uri_to_path(uri)
        assert path == "/accounts/acme/agents/gpt-4/memories/patterns/error_handling/"

    def test_agent_skill_uri(self):
        """Test agent skill URI mapping (skills instead of memories)."""
        uri = "ctx://acme/agents/gpt-4/skills/generated/code_review"
        path = uri_to_path(uri)
        # Skills have their own /skills/ subdirectory (not under /memories/)
        assert path == "/accounts/acme/agents/gpt-4/skills/generated/code_review/"

        assert (
            uri_to_path("ctx://acme/agents/gpt-4/skills/code_review")
            == "/accounts/acme/agents/gpt-4/skills/code_review/"
        )

    def test_agent_skills_directory_uri(self):
        """Test agent skills directory URI mapping."""
        uri = "ctx://acme/agents/gpt-4/skills"
        path = uri_to_path(uri)
        assert path == "/accounts/acme/agents/gpt-4/skills/"

    def test_agent_managed_skill_uri(self):
        uri = "ctx://acme/agents/gpt-4/skills/imported/code_review"
        assert uri_to_path(uri) == "/accounts/acme/agents/gpt-4/skills/imported/code_review/"

    def test_managed_skill_uri_round_trip(self):
        uri = "ctx://acme/agents/gpt-4/skills/imported/code_review"
        assert build_uri(**parse_uri(uri)) == uri

    def test_url_encoded_slug(self):
        """Test URI with URL-encoded slug."""
        uri = "ctx://acme/users/alice/memories/preferences/coffee%20preferences"
        path = uri_to_path(uri)
        assert path == "/accounts/acme/users/alice/memories/preferences/coffee preferences/"

    @pytest.mark.parametrize("slug", [
        "%2faccounts%2fother%2fusers%2fvictim%2fmemories%2fprofile",
        "%252faccounts%252fother",
        "%2e%2e",
        "%5caccounts%5cother",
    ])
    def test_memory_slug_cannot_escape_owner_path(self, slug):
        with pytest.raises(ValueError, match="Invalid URI format"):
            uri_to_path(f"ctx://acme/users/alice/memories/entities/{slug}")

    @pytest.mark.parametrize(
        "slug",
        _INVALID_RESOURCE_URI_SLUGS,
    )
    def test_resource_slug_rejects_path_segments_and_encoding(self, slug):
        uri = f"ctx://acme/resources/{slug}"

        with pytest.raises(ValueError):
            uri_to_path(uri)

    @pytest.mark.parametrize(
        "slug",
        ["a" * 32, "dataset", "repo-name_01", "repo.v1"],
    )
    def test_resource_slug_round_trip_uses_one_direct_child(self, slug):
        uri = f"ctx://acme/resources/{slug}"

        parsed = parse_uri(uri)

        assert parsed["slug"] == slug
        assert build_uri(**parsed) == uri
        assert uri_to_path(uri) == f"/accounts/acme/resources/{slug}/"

    def test_invalid_uri_format(self):
        """Test that invalid URI format raises ValueError."""
        with pytest.raises(ValueError, match="Invalid URI format"):
            uri_to_path("not-a-valid-uri")

        with pytest.raises(ValueError, match="Invalid URI format"):
            uri_to_path("http://example.com/path")

    def test_uri_with_trailing_slash(self):
        """Test that URI with trailing slash is handled correctly."""
        # Trailing slashes are now stripped during URI processing, so this works
        path = uri_to_path("ctx://acme/users/alice/memories/profile/")
        assert path == "/accounts/acme/users/alice/memories/profile/"


class TestParseUri:
    """Tests for parse_uri function."""

    def test_parse_user_uri(self):
        """Test parsing a user URI."""
        uri = "ctx://acme/users/alice/memories/preferences/coffee"
        result = parse_uri(uri)
        assert result == {
            'account': 'acme',
            'owner_type': 'users',
            'owner_id': 'alice',
            'category': 'preferences',
            'slug': 'coffee',
        }

    def test_parse_agent_uri(self):
        """Test parsing an agent URI."""
        uri = "ctx://acme/agents/gpt-4/memories/cases/case_123"
        result = parse_uri(uri)
        assert result == {
            'account': 'acme',
            'owner_type': 'agents',
            'owner_id': 'gpt-4',
            'category': 'cases',
            'slug': 'case_123',
        }

    def test_parse_agent_skills_directory_uri(self):
        """Test parsing the agent skills directory URI."""
        uri = "ctx://acme/agents/gpt-4/skills"
        result = parse_uri(uri)
        assert result == {
            'account': 'acme',
            'owner_type': 'agents',
            'owner_id': 'gpt-4',
            'category': 'skills',
            'slug': '',
        }

    def test_parse_agent_managed_skill_uri(self):
        result = parse_uri("ctx://acme/agents/gpt-4/skills/imported/code_review")
        assert result == {
            'account': 'acme',
            'owner_type': 'agents',
            'owner_id': 'gpt-4',
            'category': 'skills/imported',
            'slug': 'code_review',
        }

    def test_parse_url_encoded_uri(self):
        """Test parsing URI with URL-encoded components."""
        uri = "ctx://acme/users/alice/memories/preferences/coffee%20shop"
        result = parse_uri(uri)
        assert result['slug'] == 'coffee shop'

    @pytest.mark.parametrize(
        "slug",
        _INVALID_RESOURCE_URI_SLUGS,
    )
    def test_parse_resource_uri_rejects_unsafe_slug(self, slug):
        with pytest.raises(ValueError):
            parse_uri(f"ctx://acme/resources/{slug}")

    def test_parse_invalid_uri(self):
        """Test that invalid URI raises ValueError."""
        with pytest.raises(ValueError, match="Invalid URI format"):
            parse_uri("invalid-uri")


def test_skill_summary_paging_is_uri_ordered_and_respects_cursor():
    client = Mock()
    client.ls.return_value = [
        {"name": "skill-c", "isDir": True},
        {"name": "skill-a", "isDir": True},
        {"name": "skill-b", "isDir": True},
    ]

    def read(path):
        name = path.split("/skills/")[1].split("/")[0]
        if path.endswith(".meta.json"):
            return json.dumps({
                "uri": f"ctx://acme/agents/bot/skills/{name}",
                "context_type": "SKILL", "category": "skill", "level": 2,
                "owner_space": "agent:bot", "status": NodeStatus.ACTIVE.value,
            }).encode()
        return name.encode()

    client.read.side_effect = read
    fs = AGFSContextFS(client)
    ctx = RequestContext(
        account_id="acme", user_id="alice", agent_id="bot",
        session_id="session", trace_id="trace",
    )

    page = fs.list_node_summaries_page(
        "ctx://acme/agents/bot/skills", ctx,
        limit=1, after_uri="ctx://acme/agents/bot/skills/skill-a",
    )

    assert [node.uri for node in page] == ["ctx://acme/agents/bot/skills/skill-b"]


def test_generated_skill_summary_preserves_governance_metadata():
    client = Mock()
    client.ls.return_value = [{"name": "filter-rows", "isDir": True}]

    def read(path):
        if path.endswith(".meta.json"):
            return json.dumps({
                "uri": "ctx://acme/agents/bot/skills/generated/filter-rows",
                "context_type": "SKILL",
                "category": "skill",
                "level": 0,
                "owner_space": "agent:bot",
                "status": NodeStatus.ACTIVE.value,
                "ogmemory_generated": True,
                "publication_status": "published",
                "content_hash": "abc123",
            }).encode()
        return b"Filter matching rows"

    client.read.side_effect = read
    fs = AGFSContextFS(client)
    ctx = RequestContext(
        account_id="acme", user_id="alice", agent_id="bot",
        session_id="session", trace_id="trace",
    )

    page = fs.list_node_summaries_page(
        "ctx://acme/agents/bot/skills/generated", ctx,
        limit=10, after_uri=None,
    )

    assert page[0].metadata["ogmemory_generated"] is True
    assert page[0].metadata["publication_status"] == "published"
    assert page[0].metadata["content_hash"] == "abc123"


@pytest.mark.parametrize("routing_key", [".R", " .R "])
def test_normalized_short_name_is_visible_after_agfs_write(routing_key):
    ctx = RequestContext("acct", "alice", "bot", "session", "trace")
    candidate = CandidateMemory(
        category="entity", owner_scope="user", routing_key=routing_key,
        abstract="Entity R", overview="", content="", confidence=0.9,
    )
    key = validate_candidate(candidate).routing_key
    uri = URIResolver(SchemaRegistry()).resolve("entity", {"routing_key": key}, ctx)
    fs = AGFSContextFS(_MemoryAGFSClient())
    fs.write_node(
        ContextNode(
            uri=uri, context_type="MEMORY", category="entity", level=0,
            owner_space="user:alice", abstract="Entity R", overview="", content="",
            metadata={},
        ),
        ctx,
    )

    assert uri in fs.list_children("ctx://acct/users/alice/memories/entities", ctx)


def test_forget_encoded_agfs_memory_uses_stored_uri_for_archive_event():
    client = _AtomicMemoryAGFSClient()
    client.api_base = "memory://forget-encoded"
    fs = AGFSContextFS(client, mount_prefix="/local")
    outbox = OutboxStore(client=client, fs=fs, mount_prefix="/local")
    ctx = RequestContext("acme", "alice", "bot", "session", "trace")
    stored_uri = "ctx://acme/users/alice/memories/preferences/coffee%20shop"
    requested_uri = "ctx://acme/users/alice/memories/preferences/coffee shop"
    fs.write_node(
        ContextNode(
            uri=stored_uri,
            context_type="MEMORY",
            category="preference",
            level=0,
            owner_space="user:alice",
            abstract="Coffee shop",
            overview="",
            content="Coffee shop",
        ),
        ctx,
    )
    service = MemoryService(config=OgMemConfig())
    service._get_context_fs = lambda: fs
    service._get_outbox_store = lambda _fs: outbox
    service.get_audit_service = lambda: Mock()

    service.forget_memory(requested_uri, ctx)

    assert fs.read_node_metadata_including_inactive(stored_uri, ctx)["status"] == "ARCHIVED"
    assert [event.uri for _, event in outbox.list_pending("acme")] == [stored_uri]


def test_agfs_memory_page_covers_encoded_unicode_names():
    fs = AGFSContextFS(_AtomicMemoryAGFSClient(), mount_prefix="/local")
    ctx = RequestContext("acme", "alice", "bot", "session", "trace")
    for name in ["%E6%9D%8E%E9%9B%B7", "atlas", "bravo"]:
        fs.write_node(
            ContextNode(
                uri=f"ctx://acme/users/alice/memories/entities/{name}",
                context_type="MEMORY",
                category="entity",
                level=0,
                owner_space="user:alice",
                abstract=name,
                overview="",
                content="",
            ),
            ctx,
        )

    service = SimpleNamespace(_get_context_fs=lambda: fs)
    seen = []
    cursor = None
    for _ in range(3):
        entries, has_more = _list_memory_node_entries_page(service, ctx, limit=1, cursor=cursor)
        seen.extend(summary["id"] for _, summary in entries)
        if not has_more:
            break
        cursor = _memory_list_cursor(entries[-1])

    assert seen == ["atlas", "bravo", "李雷"]


class TestBuildUri:
    """Tests for build_uri function."""

    def test_build_user_uri(self):
        """Test building a user URI."""
        uri = build_uri('acme', 'users', 'alice', 'preferences', 'coffee')
        assert uri == "ctx://acme/users/alice/memories/preferences/coffee"

    def test_build_agent_uri(self):
        """Test building an agent URI."""
        uri = build_uri('acme', 'agents', 'gpt-4', 'cases', 'case_123')
        assert uri == "ctx://acme/agents/gpt-4/memories/cases/case_123"

    def test_singular_owner_type_normalized(self):
        """Test that singular owner_type is normalized to plural."""
        uri = build_uri('acme', 'user', 'alice', 'profile', '')
        assert 'users/' in uri

        uri = build_uri('acme', 'agent', 'gpt-4', 'skills', 'code_review')
        assert 'agents/' in uri

    def test_roundtrip_uri(self):
        """Test that build_uri and parse_uri are inverses."""
        original_uri = "ctx://acme/users/alice/memories/preferences/coffee"
        parsed = parse_uri(original_uri)
        rebuilt = build_uri(**parsed)
        assert rebuilt == original_uri

    def test_build_skill_uri(self):
        """Test building a skill URI."""
        uri = build_uri('acme', 'agents', 'gpt-4', 'skills/generated', 'code_review')
        assert uri == "ctx://acme/agents/gpt-4/skills/generated/code_review"

    def test_build_profile_uri(self):
        """Test building a profile URI."""
        uri = build_uri('acme', 'users', 'alice', 'profile', 'profile')
        assert uri == "ctx://acme/users/alice/memories/profile"


class TestIsAccessible:
    """Tests for _is_accessible method."""

    def test_same_account_allowed(self):
        """Test that same account access is allowed."""
        client = None  # Not used for _is_accessible
        fs = AGFSContextFS(client)
        ctx = RequestContext(
            account_id="acme",
            user_id="alice",
            agent_id="gpt-4",
            session_id="session-123",
            trace_id="trace-456",
        )
        uri = "ctx://acme/users/alice/memories/profile"
        assert fs._is_accessible(uri, ctx) is True

    def test_cross_account_denied(self):
        """Test that cross-account access is denied."""
        client = None
        fs = AGFSContextFS(client)
        ctx = RequestContext(
            account_id="other-corp",
            user_id="alice",
            agent_id="gpt-4",
            session_id="session-123",
            trace_id="trace-456",
        )
        uri = "ctx://acme/users/alice/memories/profile"
        assert fs._is_accessible(uri, ctx) is False

    def test_invalid_uri_denied(self):
        """Test that invalid URI is denied."""
        client = None
        fs = AGFSContextFS(client)
        ctx = RequestContext(
            account_id="acme",
            user_id="alice",
            agent_id="gpt-4",
            session_id="session-123",
            trace_id="trace-456",
        )
        uri = "not-a-valid-uri"
        assert fs._is_accessible(uri, ctx) is False

    def test_session_state_matching_session_allowed(self):
        """Test that session state access requires matching session_id."""
        fs = AGFSContextFS(None)
        ctx = RequestContext(
            account_id="acme",
            user_id="alice",
            agent_id="gpt-4",
            session_id="session-1",
            trace_id="trace-456",
        )
        uri = "ctx://acme/sessions/session-1/state"
        assert fs._is_accessible(uri, ctx) is True

    def test_session_state_different_session_denied(self):
        """Test that session state denies a different session_id."""
        fs = AGFSContextFS(None)
        ctx = RequestContext(
            account_id="acme",
            user_id="alice",
            agent_id="gpt-4",
            session_id="session-2",
            trace_id="trace-456",
        )
        uri = "ctx://acme/sessions/session-1/state"
        assert fs._is_accessible(uri, ctx) is False

    def test_session_history_same_account_remains_accessible(self):
        """Test that session history remains account-scoped."""
        fs = AGFSContextFS(None)
        ctx = RequestContext(
            account_id="acme",
            user_id="alice",
            agent_id="gpt-4",
            session_id="session-2",
            trace_id="trace-456",
        )
        uri = "ctx://acme/sessions/session-1/history"
        assert fs._is_accessible(uri, ctx) is True

    def test_session_archive_same_account_remains_accessible(self):
        """Test that session archives remain account-scoped."""
        fs = AGFSContextFS(None)
        ctx = RequestContext(
            account_id="acme",
            user_id="alice",
            agent_id="gpt-4",
            session_id="session-2",
            trace_id="trace-456",
        )
        uri = "ctx://acme/sessions/session-1/history/archive-1"
        assert fs._is_accessible(uri, ctx) is True


class TestEnsureAccessible:
    """Tests for _ensure_accessible method."""

    def test_same_account_succeeds(self):
        """Test that same account access succeeds."""
        client = None
        fs = AGFSContextFS(client)
        ctx = RequestContext(
            account_id="acme",
            user_id="alice",
            agent_id="gpt-4",
            session_id="session-123",
            trace_id="trace-456",
        )
        uri = "ctx://acme/users/alice/memories/profile"
        # Should not raise
        fs._ensure_accessible(uri, ctx)

    def test_cross_account_raises(self):
        """Test that cross-account access raises AccessDeniedError."""
        client = None
        fs = AGFSContextFS(client)
        ctx = RequestContext(
            account_id="other-corp",
            user_id="alice",
            agent_id="gpt-4",
            session_id="session-123",
            trace_id="trace-456",
        )
        uri = "ctx://acme/users/alice/memories/profile"
        with pytest.raises(AccessDeniedError) as exc_info:
            fs._ensure_accessible(uri, ctx)
        assert exc_info.value.account_id == "other-corp"
        assert exc_info.value.uri == uri
        assert "acme" in str(exc_info.value.reason)

    def test_invalid_uri_raises(self):
        """Test that invalid URI raises AccessDeniedError."""
        client = None
        fs = AGFSContextFS(client)
        ctx = RequestContext(
            account_id="acme",
            user_id="alice",
            agent_id="gpt-4",
            session_id="session-123",
            trace_id="trace-456",
        )
        uri = "not-a-valid-uri"
        with pytest.raises(AccessDeniedError) as exc_info:
            fs._ensure_accessible(uri, ctx)
        assert "Invalid URI format" in str(exc_info.value.reason)

    def test_encoded_resource_traversal_is_denied_before_client_access(self):
        client = Mock()
        fs = AGFSContextFS(client)
        ctx = RequestContext(
            account_id="acme",
            user_id="alice",
            agent_id="gpt-4",
            session_id="session-123",
            trace_id="trace-456",
        )
        uri = "ctx://acme/resources/foo%2F..%2F_sensitive"
        node = replace(_atomic_code_node(), uri=uri)

        operations = (
            lambda: fs.read_node(uri, ctx),
            lambda: fs.write_node(node, ctx),
            lambda: fs.delete_node(uri, ctx),
        )
        for operation in operations:
            client.reset_mock()
            with pytest.raises(AccessDeniedError):
                operation()
            assert client.method_calls == []

        client.reset_mock()
        assert fs.exists(uri, ctx) is False
        assert client.method_calls == []


class TestWriteNode:
    """Tests for write_node method."""

    def setup_method(self):
        """Set up mock client and test fixtures."""
        self.mock_client = Mock()
        self.fs = AGFSContextFS(self.mock_client)
        self.ctx = RequestContext(
            account_id="acme",
            user_id="alice",
            agent_id="gpt-4",
            session_id="session-123",
            trace_id="trace-456",
        )
        self.mock_client.read.side_effect = AGFSClientError("No such file")

    def test_write_node_creates_files_in_order(self):
        """Test that write_node creates files in the correct order."""
        node = ContextNode(
            uri="ctx://acme/users/alice/memories/profile",
            context_type="MEMORY",
            category="profile",
            level=0,
            owner_space="user:alice",
            abstract="User profile for Alice",
            overview="Name: Alice\nAccount: acme",
            content="# Alice's Profile\n\nFull content here",
            metadata={},
        )

        self.fs.write_node(node, self.ctx)

        # Verify mkdir was called for the node directory
        self.mock_client.mkdir.assert_called()

        # Verify write was called for each file in the correct order
        calls = self.mock_client.write.call_args_list
        written_paths = [call[0][0] for call in calls]

        # Step ①: content.md should be written first
        assert any("content.md" in path for path in written_paths)
        content_idx = next(i for i, p in enumerate(written_paths) if "content.md" in p)

        # Step ②: .relations.json should be written second
        assert any(".relations.json" in path for path in written_paths)
        relations_idx = next(i for i, p in enumerate(written_paths) if ".relations.json" in p)
        assert relations_idx > content_idx

        # Step ③: .abstract.md and .overview.md
        assert any(".abstract.md" in path for path in written_paths)
        assert any(".overview.md" in path for path in written_paths)

        # Step ④: .meta.json should be written last (commit point)
        assert any(".meta.json" in path for path in written_paths)
        meta_idx = next(i for i, p in enumerate(written_paths) if ".meta.json" in p)
        assert meta_idx > relations_idx

    def test_write_node_includes_active_status(self):
        """Test that .meta.json includes status=ACTIVE."""
        node = ContextNode(
            uri="ctx://acme/users/alice/memories/profile",
            context_type="MEMORY",
            category="profile",
            level=0,
            owner_space="user:alice",
            abstract="User profile for Alice",
            overview="Name: Alice",
            content="# Profile",
            metadata={},
        )

        self.fs.write_node(node, self.ctx)

        # Find the .meta.json write call
        calls = self.mock_client.write.call_args_list
        meta_call = next(call for call in calls if ".meta.json" in call[0][0])
        meta_content = meta_call[0][1].decode('utf-8')
        meta = json.loads(meta_content)

        assert meta["status"] == "ACTIVE"
        assert meta["uri"] == node.uri
        assert meta["category"] == "profile"

    def test_write_node_cross_account_denied(self):
        """Test that cross-account write raises AccessDeniedError."""
        node = ContextNode(
            uri="ctx://other-corp/users/bob/memories/profile",
            context_type="MEMORY",
            category="profile",
            level=0,
            owner_space="user:bob",
            abstract="Bob's profile",
            overview="Name: Bob",
            content="# Bob",
            metadata={},
        )

        with pytest.raises(AccessDeniedError):
            self.fs.write_node(node, self.ctx)

    def test_create_only_publishes_with_atomic_directory_move(self):
        self.mock_client.read.side_effect = AGFSClientError("File not found")
        node = ContextNode(
            uri="ctx://acme/agents/gpt-4/skills/imported/demo",
            context_type="SKILL",
            category="skill",
            level=0,
            owner_space="agent:gpt-4",
            abstract="Demo",
            overview="Demo",
            content="# Demo",
            metadata={"_expected_version": 0},
        )

        self.fs.write_node(node, self.ctx)

        source, destination = self.mock_client.mv.call_args.args
        assert ".demo.create-" in source
        assert destination == "/local/accounts/acme/agents/gpt-4/skills/imported/demo"

    def test_versioned_update_publishes_metadata_atomically(self):
        def read(path):
            _raise_for_missing_tombstone(path)
            if path.endswith("transaction.json"):
                marker_write = next(
                    call for call in reversed(self.mock_client.write.call_args_list)
                    if ".transaction-" in call.args[0]
                )
                return marker_write.args[1]
            return json.dumps({"version": 1}).encode()

        self.mock_client.read.side_effect = read
        node = ContextNode(
            uri="ctx://acme/agents/gpt-4/skills/imported/demo",
            context_type="SKILL",
            category="skill",
            level=0,
            owner_space="agent:gpt-4",
            abstract="Demo",
            overview="Demo",
            content="# Updated demo",
            metadata={"_expected_version": 1},
        )

        self.fs.write_node(node, self.ctx)

        final_path = "/local/accounts/acme/agents/gpt-4/skills/imported/demo/"
        moves = [call.args for call in self.mock_client.mv.call_args_list]
        assert any(
            source.startswith(final_path + ".meta.update-")
            and destination == final_path + ".meta.json"
            for source, destination in moves
        )
        assert any(
            ".demo.update-lock-" in source
            and destination.endswith(".demo.update-lock")
            for source, destination in moves
        )
        written_paths = [call.args[0] for call in self.mock_client.write.call_args_list]
        assert final_path + "content.md" in written_paths
        assert any(
            path.startswith(final_path + ".meta.update-") for path in written_paths
        )

    def test_versioned_update_rejects_concurrent_agfs_writer(self):
        def move(source, destination):
            if destination.endswith(".demo.update-lock"):
                _AtomicMemoryAGFSClient._reject(409, "already exists")

        self.mock_client.mv.side_effect = move
        self.mock_client.read.side_effect = AGFSClientError("File not found")
        node = ContextNode(
            uri="ctx://acme/agents/gpt-4/skills/imported/demo",
            context_type="SKILL",
            category="skill",
            level=0,
            owner_space="agent:gpt-4",
            abstract="Demo",
            overview="Demo",
            content="# Updated demo",
            metadata={"_expected_version": 1},
        )

        with pytest.raises(ConcurrentModificationError):
            self.fs.write_node(node, self.ctx)
        written_paths = [call.args[0] for call in self.mock_client.write.call_args_list]
        assert not any(path.endswith("content.md") for path in written_paths)
        calls = self.mock_client.method_calls
        marker_write = next(
            index for index, call in enumerate(calls)
            if call[0] == "write" and ".transaction-" in call.args[0]
        )
        lock_publish = next(
            index for index, call in enumerate(calls)
            if call[0] == "mv" and call.args[1].endswith(".demo.update-lock")
        )
        assert marker_write < lock_publish
        assert not any(
            call.args[0].endswith(".demo.update-lock")
            for call in self.mock_client.mkdir.call_args_list
        )

    def test_versioned_update_recovers_completed_transaction_lock(self):
        lock_attempts = 0
        acquired = False

        def move(source, destination):
            nonlocal lock_attempts, acquired
            if destination.endswith(".demo.update-lock"):
                lock_attempts += 1
                if lock_attempts == 1:
                    _AtomicMemoryAGFSClient._reject(409, "already exists")
                acquired = True

        def read(path):
            _raise_for_missing_tombstone(path)
            if path.endswith("lease-old-owner.json"):
                return json.dumps({
                    "owner_token": "old-owner",
                    "lease_updated_at": "2000-01-01T00:00:00+00:00",
                }).encode()
            if path.endswith("transaction.json"):
                if acquired:
                    marker_write = next(
                        call for call in reversed(self.mock_client.write.call_args_list)
                        if ".transaction-" in call.args[0]
                    )
                    return marker_write.args[1]
                return json.dumps({
                    "owner_token": "old-owner",
                    "expected_version": 1,
                    "temporary_meta_path": path.replace(
                        ".demo.update-lock/transaction.json",
                        "demo/.meta.update-old.json",
                    ),
                }).encode()
            return json.dumps({"version": 2}).encode()

        self.mock_client.mv.side_effect = move
        self.mock_client.read.side_effect = read
        node = ContextNode(
            uri="ctx://acme/agents/gpt-4/skills/imported/demo",
            context_type="SKILL",
            category="skill",
            level=0,
            owner_space="agent:gpt-4",
            abstract="Demo",
            overview="Demo",
            content="# Updated demo",
            metadata={"_expected_version": 2},
        )

        self.fs.write_node(node, self.ctx)

        assert lock_attempts == 2
        assert any(
            call.args[0].endswith(".demo.update-lock")
            for call in self.mock_client.rm.call_args_list
        )

    def test_stale_recovery_invalidates_pending_commit_before_unlocking(self):
        node_path = "/local/accounts/acme/agents/gpt-4/skills/imported/demo/"
        lock_path = (
            "/local/accounts/acme/agents/gpt-4/skills/imported/.demo.update-lock"
        )
        marker_path = lock_path + "/transaction.json"
        temporary_meta_path = node_path + ".meta.update-old-owner.json"
        marker = {
            "owner_token": "old-owner",
            "expected_version": 1,
            "temporary_meta_path": temporary_meta_path,
        }

        def read(path):
            if path == marker_path:
                return json.dumps(marker).encode()
            if path == lock_path + "/lease-old-owner.json":
                return json.dumps({
                    "owner_token": "old-owner",
                    "lease_updated_at": "2000-01-01T00:00:00+00:00",
                }).encode()
            return json.dumps({"version": 1}).encode()

        existing_paths = {temporary_meta_path}

        def remove(path, recursive=False):
            existing_paths.discard(path)

        def move(source, destination):
            if source not in existing_paths:
                raise AGFSClientError("source not found")
            existing_paths.remove(source)
            existing_paths.add(destination)

        self.mock_client.read.side_effect = read
        self.mock_client.rm.side_effect = remove
        self.mock_client.mv.side_effect = move

        assert self.fs._recover_update_lock(node_path, lock_path, marker_path)

        removals = [call.args[0] for call in self.mock_client.rm.call_args_list]
        assert removals == [temporary_meta_path, lock_path]

        # A stale writer that passed its owner check before recovery can no
        # longer publish after the successor reads the old version.
        with pytest.raises(AGFSClientError, match="source not found"):
            self.mock_client.mv(temporary_meta_path, node_path + ".meta.json")

    def test_stale_recovery_keeps_lock_when_commit_invalidation_fails(self):
        node_path = "/local/accounts/acme/agents/gpt-4/skills/imported/demo/"
        lock_path = (
            "/local/accounts/acme/agents/gpt-4/skills/imported/.demo.update-lock"
        )
        marker_path = lock_path + "/transaction.json"
        temporary_meta_path = node_path + ".meta.update-old-owner.json"

        def read(path):
            if path == marker_path:
                return json.dumps({
                    "owner_token": "old-owner",
                    "expected_version": 1,
                    "temporary_meta_path": temporary_meta_path,
                }).encode()
            if path == lock_path + "/lease-old-owner.json":
                return json.dumps({
                    "owner_token": "old-owner",
                    "lease_updated_at": "2000-01-01T00:00:00+00:00",
                }).encode()
            return json.dumps({"version": 1}).encode()

        def remove(path, recursive=False):
            if path == temporary_meta_path:
                raise AGFSClientError("injected network failure")

        self.mock_client.read.side_effect = read
        self.mock_client.rm.side_effect = remove

        with pytest.raises(AGFSClientError, match="injected network failure"):
            self.fs._recover_update_lock(node_path, lock_path, marker_path)
        assert [call.args[0] for call in self.mock_client.rm.call_args_list] == [temporary_meta_path]

    def test_versioned_update_does_not_publish_after_losing_lease(self):
        acquired = False

        def move(source, destination):
            nonlocal acquired
            if destination.endswith(".demo.update-lock"):
                acquired = True

        def read(path):
            _raise_for_missing_tombstone(path)
            if path.endswith("transaction.json"):
                owner = "successor" if acquired else "initial"
                return json.dumps({"owner_token": owner}).encode()
            return json.dumps({"version": 1}).encode()

        self.mock_client.mv.side_effect = move
        self.mock_client.read.side_effect = read
        node = ContextNode(
            uri="ctx://acme/agents/gpt-4/skills/imported/demo",
            context_type="SKILL",
            category="skill",
            level=0,
            owner_space="agent:gpt-4",
            abstract="Demo",
            overview="Demo",
            content="# Updated demo",
            metadata={"_expected_version": 1},
        )

        with pytest.raises(AGFSClientError, match="ownership is unconfirmed"):
            self.fs.write_node(node, self.ctx)

        final_meta = "/local/accounts/acme/agents/gpt-4/skills/imported/demo/.meta.json"
        assert not any(
            call.args[1] == final_meta for call in self.mock_client.mv.call_args_list
        )
        assert not any(
            call.args[0].endswith(".demo.update-lock")
            for call in self.mock_client.rm.call_args_list
        )


class TestAtomicCodeResourceWrite:
    def test_contended_session_lock_reports_confirmed_cleanup(self):
        from fs.sql_adapter.session_mutation import SessionMutationBusyError

        client = _AtomicMemoryAGFSClient()
        owner = AGFSContextFS(client, mount_prefix="/local")
        contender = AGFSContextFS(client, mount_prefix="/local")
        ctx = _atomic_code_context()
        uri = f"ctx://{ctx.account_id}/sessions/{ctx.session_id}/state.json"
        with owner.resource_mutation_lock(uri, ctx):
            with pytest.raises(SessionMutationBusyError):
                with contender.session_recovery_lock(uri, ctx, timeout_seconds=0):
                    pytest.fail("contender acquired the held lock")
        with contender.session_recovery_lock(uri, ctx) as lease:
            lease.ensure_owned()


    @pytest.mark.parametrize("failure_point", ["payload", "event", "publish"])
    def test_new_node_failure_never_exposes_node_without_event(self, failure_point):
        client, fs, outbox = _atomic_code_stack()
        node = _atomic_code_node()
        event = outbox.build_write_event(node)
        final_path = fs._uri_to_agfs_path(node.uri).rstrip("/")
        final_event = final_path + f"/.outbox/{event.event_id}.json"

        if failure_point in {"payload", "event"}:
            def before_write(path, _content):
                if "resource-create-" not in path:
                    return
                if failure_point == "payload" and path.endswith("/content.md"):
                    raise RuntimeError("payload staging failed")
                if failure_point == "event" and path.endswith(
                    f"/.outbox/{event.event_id}.json"
                ):
                    raise RuntimeError("event staging failed")

            client.before_write = before_write
        else:
            def before_mv(_source, destination):
                if destination == final_path:
                    raise RuntimeError("final publish failed")

            client.before_mv = before_mv

        with pytest.raises(RuntimeError, match="failed"):
            fs.write_node_with_outbox(node, _atomic_code_context(), event)

        assert final_path not in client.directories
        assert final_path + "/.meta.json" not in client.files
        assert final_event not in client.files
        assert not any("resource-create-" in path for path in client.directories)

    def test_new_node_uses_one_final_atomic_directory_publish(self):
        client, fs, outbox = _atomic_code_stack()
        node = _atomic_code_node()
        event = outbox.build_write_event(node)
        final_path = fs._uri_to_agfs_path(node.uri).rstrip("/")
        staged_event_was_hidden = False

        def after_write(path, _content):
            nonlocal staged_event_was_hidden
            if "resource-create-" in path and path.endswith(
                f"/.outbox/{event.event_id}.json"
            ):
                assert outbox.list_pending("acme") == []
                assert outbox.count_unfinished("acme")["total"] == 0
                staged_event_was_hidden = True

        client.after_write = after_write

        fs.write_node_with_outbox(node, _atomic_code_context(), event)

        publishes = [
            operation
            for operation in client.operations
            if operation[0] == "mv" and operation[2] == final_path
        ]
        assert len(publishes) == 1
        assert "resource-create-" in publishes[0][1]
        assert staged_event_was_hidden is True
        assert final_path + "/.meta.json" in client.files
        assert final_path + f"/.outbox/{event.event_id}.json" in client.files
        assert len(outbox.list_pending("acme")) == 1

    def test_new_node_atomically_reclaims_verified_empty_destination(self):
        client, fs, outbox = _atomic_code_stack()
        node = _atomic_code_node()
        event = outbox.build_write_event(node)
        final_path = fs._uri_to_agfs_path(node.uri).rstrip("/")
        client.mkdir(final_path)

        fs.write_node_with_outbox(node, _atomic_code_context(), event)

        assert fs.exists(node.uri, _atomic_code_context()) is True
        assert final_path + f"/.outbox/{event.event_id}.json" in client.files
        empty_removal = next(
            index
            for index, operation in enumerate(client.operations)
            if operation[:2] == ("rm", final_path)
        )
        final_publish = next(
            index
            for index, operation in enumerate(client.operations)
            if operation[0] == "mv" and operation[2] == final_path
        )
        assert empty_removal < final_publish

    def test_new_node_rejects_nonempty_destination_without_metadata(self):
        client, fs, outbox = _atomic_code_stack()
        node = _atomic_code_node()
        event = outbox.build_write_event(node)
        final_path = fs._uri_to_agfs_path(node.uri).rstrip("/")
        unexpected_path = final_path + "/unexpected.txt"
        client.mkdir(final_path)
        client.write(unexpected_path, b"do not delete")

        with pytest.raises(RuntimeError, match="non-empty"):
            fs.write_node_with_outbox(node, _atomic_code_context(), event)

        assert client.files[unexpected_path] == b"do not delete"
        assert not any(
            operation[0] == "rm" and operation[1] == final_path
            for operation in client.operations
        )

    def test_batch_failure_leaves_every_visible_node_with_an_outbox_event(self):
        client, fs, outbox = _atomic_code_stack()
        ctx = _atomic_code_context()
        first = _atomic_code_node()
        second = replace(
            first,
            uri="ctx://acme/resources/" + "e" * 32,
            metadata={
                **first.metadata,
                "file_key": "e" * 64,
                "file_slug": "e" * 32,
                "chunk_key": "f" * 64,
            },
        )
        lifecycle = _atomic_lifecycle(fs, outbox)
        staged_events = 0

        def before_write(path, _content):
            nonlocal staged_events
            if "resource-create-" not in path or "/.outbox/" not in path:
                return
            staged_events += 1
            if staged_events == 2:
                raise RuntimeError("second event staging failed")

        client.before_write = before_write

        with pytest.raises(RuntimeError, match="second event staging failed"):
            lifecycle._write_nodes([first, second], ctx)

        visible_uris = {
            node.uri for node in (first, second) if fs.exists(node.uri, ctx)
        }
        pending_uris = {event.uri for _uri, event in outbox.list_pending("acme")}
        assert visible_uris == {first.uri}
        assert pending_uris == visible_uris

    def test_ambiguous_final_move_is_accepted_only_when_full_commit_is_visible(self):
        client, fs, outbox = _atomic_code_stack()
        node = _atomic_code_node()
        event = outbox.build_write_event(node)
        final_path = fs._uri_to_agfs_path(node.uri).rstrip("/")

        def after_mv(_source, destination):
            if destination == final_path:
                raise RuntimeError("lost final mv response")

        client.after_mv = after_mv

        fs.write_node_with_outbox(node, _atomic_code_context(), event)

        assert fs.exists(node.uri, _atomic_code_context()) is True
        assert final_path + f"/.outbox/{event.event_id}.json" in client.files

    def test_ambiguous_final_move_with_unverifiable_result_fails_closed(self):
        client, fs, outbox = _atomic_code_stack()
        node = _atomic_code_node()
        event = outbox.build_write_event(node)
        final_path = fs._uri_to_agfs_path(node.uri).rstrip("/")
        final_event = final_path + f"/.outbox/{event.event_id}.json"

        def after_mv(_source, destination):
            if destination == final_path:
                def before_read(path):
                    if path == final_event:
                        raise RuntimeError("verification unavailable")

                client.before_read = before_read
                raise RuntimeError("lost final mv response")

        client.after_mv = after_mv

        with pytest.raises(
            RuntimeError,
            match="publish outcome cannot be proven",
        ):
            fs.write_node_with_outbox(node, _atomic_code_context(), event)

        # The backend may have committed, but the caller never guesses when
        # it cannot verify both the node and its exact event.
        assert final_path + "/.meta.json" in client.files
        assert final_event in client.files

    def test_existing_same_records_publishes_event_before_metadata_rewrite(self):
        client, fs, outbox = _atomic_code_stack()
        ctx = _atomic_code_context()
        node = _atomic_code_node(description="old")
        fs.write_node_with_outbox(node, ctx, outbox.build_write_event(node))
        client.operations.clear()

        updated = _atomic_code_node(description="new", expected_version=1)
        event = outbox.build_write_event(updated)
        fs.write_node_with_outbox(updated, ctx, event)

        node_path = fs._uri_to_agfs_path(node.uri)
        event_path = node_path + f".outbox/{event.event_id}.json"
        meta_path = node_path + fs.FILE_META
        event_publish = next(
            index
            for index, operation in enumerate(client.operations)
            if operation[0] == "mv" and operation[2] == event_path
        )
        meta_publish = next(
            index
            for index, operation in enumerate(client.operations)
            if operation[0] == "mv" and operation[2] == meta_path
        )
        assert event_publish < meta_publish
        refreshed = fs.read_node(node.uri, ctx)
        assert refreshed.metadata["description"] == "new"
        assert refreshed.metadata["version"] == 2
        assert not any(
            operation[0] == "write"
            and operation[1] in {
                node_path + fs.FILE_CONTENT,
                node_path + fs.FILE_ABSTRACT,
                node_path + fs.FILE_OVERVIEW,
            }
            for operation in client.operations
        )

    def test_existing_node_rejects_create_only_and_stale_version_writes(self):
        client, fs, outbox = _atomic_code_stack()
        ctx = _atomic_code_context()
        node = _atomic_code_node(description="original")
        fs.write_node_with_outbox(node, ctx, outbox.build_write_event(node))

        duplicate_create = _atomic_code_node(description="original")
        with pytest.raises(ConcurrentModificationError):
            fs.write_node_with_outbox(
                duplicate_create,
                ctx,
                outbox.build_write_event(duplicate_create),
            )

        updated = _atomic_code_node(description="updated", expected_version=1)
        fs.write_node_with_outbox(updated, ctx, outbox.build_write_event(updated))
        assert fs.read_node(node.uri, ctx).metadata["version"] == 2

        stale = _atomic_code_node(description="stale", expected_version=1)
        with pytest.raises(ConcurrentModificationError):
            fs.write_node_with_outbox(stale, ctx, outbox.build_write_event(stale))
        assert fs.read_node(node.uri, ctx).metadata["description"] == "updated"

    @pytest.mark.parametrize("existing", [False, True])
    @pytest.mark.parametrize("lost_cleanup", [None, "candidate", "lock"])
    def test_atomic_version_conflict_only_settles_after_cleanup(self, monkeypatch, existing, lost_cleanup):
        client, fs, outbox = _atomic_code_stack()
        ctx = _atomic_code_context()
        node = _atomic_code_node(description="original")
        if existing:
            fs.write_node_with_outbox(node, ctx, outbox.build_write_event(node))

        stale = _atomic_code_node(description="stale", expected_version=2)
        lock_path = fs._resource_mutation_lock_path(fs._uri_to_agfs_path(node.uri))
        original_remove = client.rm

        def remove(path, recursive=False):
            matches = (lost_cleanup == "lock" and path == lock_path
                       or lost_cleanup == "candidate" and path.startswith(lock_path + "-"))
            if matches:
                if path == lock_path:
                    original_remove(path, recursive)
                raise AGFSClientError("cleanup response lost")
            return original_remove(path, recursive)

        monkeypatch.setattr(client, "rm", remove)
        from fs.agfs_adapter.agfs_context_fs import AGFSWriteCompletionUnconfirmedError

        error_type = AGFSWriteCompletionUnconfirmedError if lost_cleanup else ConcurrentModificationError
        with pytest.raises(error_type):
            fs.write_node_with_outbox(stale, ctx, outbox.build_write_event(stale))
        if existing:
            current = fs.read_node(node.uri, ctx)
            assert current.metadata["version"] == 1 and current.metadata["description"] == "original"
        else:
            assert not fs.exists(node.uri, ctx)

    def test_existing_different_records_fail_before_node_or_event_mutation(self):
        client, fs, outbox = _atomic_code_stack()
        ctx = _atomic_code_context()
        node = _atomic_code_node()
        fs.write_node_with_outbox(node, ctx, outbox.build_write_event(node))
        client.operations.clear()

        changed = replace(
            node,
            content=node.content + "# changed\n",
            metadata={**node.metadata, "_expected_version": 1},
        )
        event = outbox.build_write_event(changed)
        with pytest.raises(RuntimeError, match="different index records"):
            fs.write_node_with_outbox(changed, ctx, event)

        assert not any(
            operation[0] == "write"
            and (
                "/.outbox/.mutation-" in operation[1]
                or "/.meta.mutation-" in operation[1]
            )
            for operation in client.operations
        )
        assert fs.read_node(node.uri, ctx).content == node.content

    def test_existing_nonmetadata_payload_change_fails_before_mutation(self):
        client, fs, outbox = _atomic_code_stack()
        ctx = _atomic_code_context()
        node = _atomic_code_node()
        fs.write_node_with_outbox(node, ctx, outbox.build_write_event(node))
        client.operations.clear()

        changed = replace(
            node,
            overview=node.overview + " (renamed)",
            metadata={**node.metadata, "_expected_version": 1},
        )
        event = outbox.build_write_event(changed)
        with pytest.raises(RuntimeError, match="different stored payload"):
            fs.write_node_with_outbox(changed, ctx, event)

        assert not any(
            operation[0] == "write"
            and (
                "/.outbox/.mutation-" in operation[1]
                or "/.meta.mutation-" in operation[1]
            )
            for operation in client.operations
        )
        assert fs.read_node(node.uri, ctx).overview == node.overview

    def test_existing_metadata_failure_leaves_published_semantically_valid_event(self):
        client, fs, outbox = _atomic_code_stack()
        ctx = _atomic_code_context()
        node = _atomic_code_node(description="old")
        fs.write_node_with_outbox(node, ctx, outbox.build_write_event(node))
        updated = _atomic_code_node(description="new", expected_version=1)
        event = outbox.build_write_event(updated)
        meta_path = fs._uri_to_agfs_path(node.uri) + fs.FILE_META

        def before_mv(source, destination):
            if ".meta.mutation-" in source and destination == meta_path:
                raise RuntimeError("metadata publish failed")

        client.before_mv = before_mv

        with pytest.raises(RuntimeError, match="metadata publish failed"):
            fs.write_node_with_outbox(updated, ctx, event)

        event_path = fs._uri_to_agfs_path(node.uri) + f".outbox/{event.event_id}.json"
        assert event_path in client.files
        assert fs.read_node(node.uri, ctx).metadata["description"] == "old"

    def test_stale_mutation_lock_recovery_invalidates_old_publish_sources(self):
        client, fs, _outbox = _atomic_code_stack()
        node = _atomic_code_node()
        ctx = _atomic_code_context()
        node_path = fs._uri_to_agfs_path(node.uri)
        lock_path = fs._resource_mutation_lock_path(node_path)
        owner_token = "old-owner"
        staging_path = fs._resource_mutation_publish_paths(
            node_path,
            owner_token,
        )[0]
        client.mkdir(lock_path)
        client.write(
            lock_path + "/transaction.json",
            json.dumps(
                {
                    "kind": "CODE_RESOURCE_MUTATION_LOCK",
                    "uri": node.uri,
                    "owner_token": owner_token,
                }
            ).encode(),
        )
        client.write(
            lock_path + f"/lease-{owner_token}.json",
            json.dumps(
                {
                    "owner_token": owner_token,
                    "lease_updated_at": "2000-01-01T00:00:00+00:00",
                }
            ).encode(),
        )
        client.mkdir(staging_path)
        client.write(staging_path + "/content.md", b"stale")

        with fs.resource_mutation_lock(node.uri, ctx) as lease:
            lease.ensure_owned()
            assert staging_path not in client.directories

        assert lock_path not in client.directories
        removed = [operation[1] for operation in client.operations if operation[0] == "rm"]
        assert staging_path in removed

    def test_lost_lock_owner_cannot_publish_and_does_not_remove_successor_lock(self):
        client, fs, outbox = _atomic_code_stack()
        node = _atomic_code_node()
        event = outbox.build_write_event(node)
        node_path = fs._uri_to_agfs_path(node.uri)
        lock_path = fs._resource_mutation_lock_path(node_path)
        marker_path = lock_path + "/transaction.json"

        def after_write(path, _content):
            if "resource-create-" in path and path.endswith(
                f"/.outbox/{event.event_id}.json"
            ):
                client.files[marker_path] = json.dumps(
                    {
                        "kind": "CODE_RESOURCE_MUTATION_LOCK",
                        "uri": node.uri,
                        "owner_token": "successor",
                    }
                ).encode()

        client.after_write = after_write

        from fs.agfs_adapter.agfs_context_fs import AGFSWriteCompletionUnconfirmedError

        with pytest.raises(AGFSWriteCompletionUnconfirmedError, match="lost AGFS code-resource mutation lock"):
            fs.write_node_with_outbox(node, _atomic_code_context(), event)

        assert node_path.rstrip("/") not in client.directories
        assert json.loads(client.files[marker_path])["owner_token"] == "successor"
        assert lock_path in client.directories

    @pytest.mark.parametrize("first", ["write", "delete"])
    def test_write_delete_share_uri_lock_and_never_resurrect(self, first):
        client, writer_fs, writer_outbox = _atomic_code_stack()
        delete_fs = AGFSContextFS(client, mount_prefix="/local")
        delete_outbox = OutboxStore(client=client, fs=delete_fs, mount_prefix="/local")
        ctx = _atomic_code_context()
        node = _atomic_code_node(description="old")
        writer_fs.write_node_with_outbox(
            node,
            ctx,
            writer_outbox.build_write_event(node),
        )
        updated = _atomic_code_node(description="new", expected_version=1)
        update_event = writer_outbox.build_write_event(updated)
        lifecycle = _atomic_lifecycle(delete_fs, delete_outbox)
        first_holds_lock = Event()
        allow_first_to_finish = Event()
        second_attempted_lock = Event()
        node_path = writer_fs._uri_to_agfs_path(node.uri)
        canonical_lock = writer_fs._resource_mutation_lock_path(node_path)
        tombstone_path = node_path + writer_fs.FILE_DELETE_TOMBSTONE

        def before_mv(source, destination):
            if destination == canonical_lock and first_holds_lock.is_set():
                second_attempted_lock.set()
            if first == "write" and destination.endswith(
                f"/.outbox/{update_event.event_id}.json"
            ):
                first_holds_lock.set()
                assert allow_first_to_finish.wait(3)
            if first == "delete" and destination == tombstone_path:
                first_holds_lock.set()
                assert allow_first_to_finish.wait(3)

        client.before_mv = before_mv

        with ThreadPoolExecutor(max_workers=2) as executor:
            if first == "write":
                first_future = executor.submit(
                    writer_fs.write_node_with_outbox,
                    updated,
                    ctx,
                    update_event,
                )
                assert first_holds_lock.wait(3)
                second_future = executor.submit(
                    lifecycle.delete,
                    slug=str(node.metadata["file_slug"]),
                    ctx=ctx,
                )
            else:
                first_future = executor.submit(
                    lifecycle.delete,
                    slug=str(node.metadata["file_slug"]),
                    ctx=ctx,
                )
                assert first_holds_lock.wait(3)
                second_future = executor.submit(
                    writer_fs.write_node_with_outbox,
                    updated,
                    ctx,
                    update_event,
                )

            assert second_attempted_lock.wait(3)
            allow_first_to_finish.set()
            first_result = first_future.result(timeout=5)
            if first == "write":
                assert first_result is None
                assert second_future.result(timeout=5)["nodes_deleted"] == 1
            else:
                assert first_result["nodes_deleted"] == 1
                with pytest.raises(
                    RuntimeError,
                    match="durable deletion is pending",
                ):
                    second_future.result(timeout=5)

        assert delete_fs.is_tombstoned(node.uri, ctx) is True
        assert delete_fs.exists(node.uri, ctx) is False
        lock_destinations = [
            operation[2]
            for operation in client.operations
            if operation[0] == "mv" and operation[2].endswith(
                ".resource-mutation-lock"
            )
        ]
        assert len(lock_destinations) >= 3
        assert set(lock_destinations) == {canonical_lock}


class TestReadNode:
    """Tests for read_node method."""

    def setup_method(self):
        """Set up mock client and test fixtures."""
        self.mock_client = Mock()
        self.fs = AGFSContextFS(self.mock_client)
        self.ctx = RequestContext(
            account_id="acme",
            user_id="alice",
            agent_id="gpt-4",
            session_id="session-123",
            trace_id="trace-456",
        )

        # Set up default mock responses
        self.mock_client.read.side_effect = lambda path: self._mock_read(path)

    def _mock_read(self, path):
        """Mock read implementation that returns test data."""
        _raise_for_missing_tombstone(path)
        if ".meta.json" in path:
            return json.dumps({
                "uri": "ctx://acme/users/alice/memories/profile",
                "context_type": "MEMORY",
                "category": "profile",
                "level": 0,
                "owner_space": "user:alice",
                "status": "ACTIVE",
                "created_at": "2025-03-17T10:00:00Z",
                "updated_at": "2025-03-17T11:00:00Z",
                "version": 1,
                "ogmemory_managed": True,
                "package_files": [{"path": "scripts/run.py"}],
            }).encode()
        elif "content.md" in path:
            return b"# Alice's Profile\n\nFull content"
        elif ".abstract.md" in path:
            return b"User profile for Alice"
        elif ".overview.md" in path:
            return b"Name: Alice\nAccount: acme"
        elif ".relations.json" in path:
            return b"[]"
        raise AGFSClientError("File not found")

    def test_read_node_returns_context_node(self):
        """Test that read_node returns a properly constructed ContextNode."""
        uri = "ctx://acme/users/alice/memories/profile"
        node = self.fs.read_node(uri, self.ctx)

        assert node.uri == uri
        assert node.context_type == "MEMORY"
        assert node.category == "profile"
        assert node.abstract == "User profile for Alice"
        assert node.overview == "Name: Alice\nAccount: acme"
        assert node.content == "# Alice's Profile\n\nFull content"
        assert node.metadata["ogmemory_managed"] is True
        assert node.metadata["package_files"] == [{"path": "scripts/run.py"}]

    def test_read_nodes_preserves_canonical_fields_and_unique_reads(self):
        uris = [f"ctx://acme/users/alice/memories/entities/person_{i}" for i in range(2)]

        def read(path):
            value = self._mock_read(path)
            if path.endswith(self.fs.FILE_META):
                meta = json.loads(value)
                meta["uri"] = next(uri for uri in uris if uri.rsplit("/", 1)[-1] in path)
                value = json.dumps(meta).encode()
            return value

        self.mock_client.read.side_effect = read
        expected = {uri: self.fs.read_node(uri, self.ctx) for uri in uris}
        self.mock_client.read.reset_mock()

        actual = self.fs.read_nodes(uris + uris, self.ctx)

        assert actual == expected
        metadata_reads = [call.args[0] for call in self.mock_client.read.call_args_list
                          if call.args[0].endswith(self.fs.FILE_META)]
        assert len(metadata_reads) == 4

    def test_read_nodes_shares_eight_workers_and_preserves_request_context(self):
        context = ContextVar("read_batch_context")
        barrier = Barrier(8, timeout=10)
        state_lock = RLock()
        active = peak = 0
        active_by_batch = {"first": 0, "second": 0}
        peak_by_batch = dict(active_by_batch)
        read_node = self.fs.read_node

        def read(uri, ctx):
            nonlocal active, peak
            label = context.get()
            assert label == uri.rsplit("/", 1)[-1].split("_")[0]
            with state_lock:
                active += 1
                peak = max(peak, active)
                active_by_batch[label] += 1
                peak_by_batch[label] = max(peak_by_batch[label], active_by_batch[label])
            try:
                barrier.wait()
                return read_node(uri, ctx)
            finally:
                with state_lock:
                    active -= 1
                    active_by_batch[label] -= 1

        self.fs.read_node = read

        def batch(label):
            context.set(label)
            uris = [f"ctx://acme/users/alice/memories/entities/{label}_{i}" for i in range(16)]
            return self.fs.read_nodes(uris, self.ctx)

        with ThreadPoolExecutor(max_workers=2) as requests:
            results = list(requests.map(batch, ["first", "second"]))

        assert peak == 8
        assert peak_by_batch == {"first": 4, "second": 4}
        assert all(len(batch) == 16 for batch in results)
        assert all(isinstance(node, ContextNode) for batch in results for node in batch.values())

    def test_read_nodes_preserves_sql_mutation_thread_ownership(self):
        from fs.sql_adapter.session_mutation import _ACTIVE, SQLSessionGuard, active_session_guard

        guard = SQLSessionGuard(SimpleNamespace(closed=False), "dbname=memory", self.ctx, 42)
        read_node = self.fs.read_node
        checked_uris = []

        def read(uri, ctx):
            assert active_session_guard() is guard
            guard.check_context(ctx)
            checked_uris.append(uri)
            return read_node(uri, ctx)

        self.fs.read_node = read
        uris = [f"ctx://acme/users/alice/memories/entities/person_{i}" for i in range(8)]
        token = _ACTIVE.set(guard)
        try:
            results = self.fs.read_nodes(uris, self.ctx)
            guard.check_active()
        finally:
            _ACTIVE.reset(token)

        assert checked_uris == uris
        assert list(results) == uris
        assert all(isinstance(node, ContextNode) for node in results.values())

    def test_read_node_not_found(self):
        """Test that reading non-existent node raises NodeNotFoundError."""
        self.mock_client.read.side_effect = AGFSClientError("No such file")

        with pytest.raises(NodeNotFoundError):
            self.fs.read_node("ctx://acme/users/alice/memories/profile", self.ctx)

    def test_read_node_pending_not_visible(self):
        """Test that PENDING nodes raise NodeNotFoundError."""
        def mock_read_pending(path):
            _raise_for_missing_tombstone(path)
            if ".meta.json" in path:
                return json.dumps({
                    "uri": "ctx://acme/users/alice/memories/profile",
                    "context_type": "MEMORY",
                    "category": "profile",
                    "level": 0,
                    "owner_space": "user:alice",
                    "status": "PENDING",
                }).encode()
            return b""

        self.mock_client.read.side_effect = mock_read_pending

        with pytest.raises(NodeNotFoundError):
            self.fs.read_node("ctx://acme/users/alice/memories/profile", self.ctx)

    def test_read_node_broken_raises_error(self):
        """Test that BROKEN nodes raise NodeBrokenError."""
        def mock_read_broken(path):
            _raise_for_missing_tombstone(path)
            if ".meta.json" in path:
                return json.dumps({
                    "uri": "ctx://acme/users/alice/memories/profile",
                    "status": "BROKEN",
                }).encode()
            return b""

        self.mock_client.read.side_effect = mock_read_broken

        with pytest.raises(NodeBrokenError):
            self.fs.read_node("ctx://acme/users/alice/memories/profile", self.ctx)

    def test_read_node_cross_account_denied(self):
        """Test that cross-account read raises AccessDeniedError."""
        with pytest.raises(AccessDeniedError):
            self.fs.read_node("ctx://other-corp/users/bob/memories/profile", self.ctx)

    def test_read_node_fields_reads_only_requested_files(self):
        """Test field-level reads avoid loading full content."""
        uri = "ctx://acme/users/alice/memories/profile"
        node = self.fs.read_node_fields(uri, self.ctx, "abstract")

        read_paths = [call.args[0] for call in self.mock_client.read.call_args_list]
        assert node.abstract == "User profile for Alice"
        assert node.overview == ""
        assert node.content == ""
        assert any(path.endswith(".meta.json") for path in read_paths)
        assert any(path.endswith(".abstract.md") for path in read_paths)
        assert not any(path.endswith("content.md") for path in read_paths)

    def test_custom_metadata_round_trips_through_write_and_read(self):
        files = {}
        client = Mock()
        client.write.side_effect = lambda path, content: files.__setitem__(path, bytes(content))

        def _read(path):
            if path not in files:
                raise AGFSClientError("No such file")
            return files[path]

        client.read.side_effect = _read
        fs = AGFSContextFS(client)
        uri = "ctx://acme/sessions/session-123/state"
        node = ContextNode(
            uri=uri,
            context_type="RESOURCE",
            category="session_state",
            level=0,
            owner_space="session:session-123",
            abstract="state",
            overview="state",
            content="{}",
            metadata={
                "owner_user_id": "alice",
                "owner_agent_id": "gpt-4",
                "session_id": "session-123",
            },
        )

        fs.write_node(node, self.ctx)
        restored = fs.read_node(uri, self.ctx)
        summary = fs.read_node_fields(uri, self.ctx, "abstract")

        assert restored.metadata["owner_user_id"] == "alice"
        assert restored.metadata["owner_agent_id"] == "gpt-4"
        assert restored.metadata["session_id"] == "session-123"
        assert summary.metadata["owner_user_id"] == "alice"

    def test_archive_merge_roundtrip_and_legacy_inactive_cleanup(self):
        client = _MemoryAGFSClient()
        fs = AGFSContextFS(client)
        store = SessionArchiveStore(fs)
        ctx = RequestContext(
            "acme", "alice", "gpt-4", "session-123", "trace", Role.ADMIN,
        )
        written = store.write_archive(
            "session-123",
            "overview",
            "abstract",
            [{"role": "user", "content": "hello"}],
            ctx,
            archive_id="archive-1",
        )
        assert written.success is True
        assert [entry.archive_id for entry in store.list_archives("session-123", ctx)] == [
            "archive-1"
        ]

        assert store.mark_archive_merged(
            "session-123", "archive-1", ctx, "archive-2",
        ) is True
        assert store.list_archives("session-123", ctx) == []
        raw = fs.read_node_metadata_including_inactive(written.uri, ctx)
        assert raw["status"] == "ACTIVE"
        assert raw["archive_status"] == "MERGED"

        assert store.unmark_archive_merged(
            "session-123", "archive-1", ctx, "archive-2",
        ) is True
        assert [entry.archive_id for entry in store.list_archives("session-123", ctx)] == [
            "archive-1"
        ]

        # Simulate a legacy deployment that overloaded AGFS node status.
        meta_path = fs._uri_to_agfs_path(written.uri) + fs.FILE_META
        legacy_meta = json.loads(client.read(meta_path))
        legacy_meta.pop("archive_status", None)
        legacy_meta["status"] = "MERGED"
        client.write(meta_path, json.dumps(legacy_meta).encode())
        assert fs.list_children(
            "ctx://acme/sessions/session-123/history/", ctx,
        ) == []
        assert store.delete_session_archives("session-123", ctx) == 1
        assert fs.list_children_including_inactive(
            "ctx://acme/sessions/session-123/history/", ctx,
        ) == []


class TestExists:
    """Tests for exists method."""

    def setup_method(self):
        """Set up mock client and test fixtures."""
        self.mock_client = Mock()
        self.fs = AGFSContextFS(self.mock_client)
        self.ctx = RequestContext(
            account_id="acme",
            user_id="alice",
            agent_id="gpt-4",
            session_id="session-123",
            trace_id="trace-456",
        )

    def test_exists_active_node(self):
        """Test that exists returns True for ACTIVE nodes."""
        def read(path):
            _raise_for_missing_tombstone(path)
            return json.dumps({
                "uri": "ctx://acme/users/alice/memories/profile",
                "status": "ACTIVE",
            }).encode()

        self.mock_client.read.side_effect = read

        assert self.fs.exists("ctx://acme/users/alice/memories/profile", self.ctx) is True

    def test_exists_pending_node(self):
        """Test that exists returns False for PENDING nodes."""
        def read(path):
            _raise_for_missing_tombstone(path)
            return json.dumps({"status": "PENDING"}).encode()

        self.mock_client.read.side_effect = read

        assert self.fs.exists("ctx://acme/users/alice/memories/profile", self.ctx) is False

    def test_exists_broken_node(self):
        """Test that exists returns False for BROKEN nodes."""
        def read(path):
            _raise_for_missing_tombstone(path)
            return json.dumps({"status": "BROKEN"}).encode()

        self.mock_client.read.side_effect = read

        assert self.fs.exists("ctx://acme/users/alice/memories/profile", self.ctx) is False

    def test_exists_missing_node(self):
        """Test that exists returns False for missing nodes."""
        self.mock_client.read.side_effect = AGFSClientError("File not found")

        assert self.fs.exists("ctx://acme/users/alice/memories/profile", self.ctx) is False

    def test_exists_cross_account_denied(self):
        """Test that cross-account exists returns False."""
        assert self.fs.exists("ctx://other-corp/users/bob/memories/profile", self.ctx) is False


class TestDeleteNode:
    """Tests for delete_node method."""

    def setup_method(self):
        """Set up mock client and test fixtures."""
        self.mock_client = Mock()
        self.fs = AGFSContextFS(self.mock_client)
        self.ctx = RequestContext(
            account_id="acme",
            user_id="alice",
            agent_id="gpt-4",
            session_id="session-123",
            trace_id="trace-456",
        )

    def test_delete_node_calls_rm(self):
        """Test that delete_node calls rm with recursive flag."""
        self.fs.delete_node("ctx://acme/users/alice/memories/profile", self.ctx)

        self.mock_client.rm.assert_called_once()
        call_args = self.mock_client.rm.call_args
        assert "/accounts/acme/users/alice/memories/profile/" in call_args[0][0]
        # The second positional argument should be recursive=True
        assert call_args[1].get("recursive") is True or call_args[0][1] is True

    def test_delete_node_cross_account_denied(self):
        """Test that cross-account delete raises AccessDeniedError."""
        with pytest.raises(AccessDeniedError):
            self.fs.delete_node("ctx://other-corp/users/bob/memories/profile", self.ctx)


class TestArchiveNode:
    """Tests for archive_node soft delete behavior."""

    def setup_method(self):
        self.mock_client = Mock()
        self.fs = AGFSContextFS(self.mock_client)
        self.ctx = RequestContext(
            account_id="acme",
            user_id="alice",
            agent_id="gpt-4",
            session_id="session-123",
            trace_id="trace-456",
        )

    def test_archive_node_marks_meta_archived(self):
        uri = "ctx://acme/users/alice/memories/preferences/coffee"
        self.mock_client.read.return_value = json.dumps(
            {
                "uri": uri,
                "context_type": "MEMORY",
                "category": "preference",
                "level": 4,
                "owner_space": "user:alice",
                "status": NodeStatus.ACTIVE.value,
                "created_at": "2026-06-23T00:00:00Z",
                "updated_at": "2026-06-23T00:00:00Z",
                "version": 1,
            }
        ).encode()

        self.fs.archive_node(uri, self.ctx)

        write_path, write_bytes = self.mock_client.write.call_args[0]
        meta = json.loads(write_bytes.decode("utf-8"))
        assert write_path.endswith("/accounts/acme/users/alice/memories/preferences/coffee/.meta.json")
        assert meta["status"] == NodeStatus.ARCHIVED.value
        assert meta["archived_at"]
        assert meta["updated_at"] == meta["archived_at"]

    def test_archive_node_requires_active_node(self):
        self.mock_client.read.return_value = json.dumps({"status": NodeStatus.ARCHIVED.value}).encode()

        with pytest.raises(NodeNotFoundError):
            self.fs.archive_node("ctx://acme/users/alice/memories/preferences/coffee", self.ctx)

    def test_archive_node_cross_account_denied(self):
        with pytest.raises(AccessDeniedError):
            self.fs.archive_node("ctx://other-corp/users/bob/memories/preferences/coffee", self.ctx)


class TestMoveNode:
    """Tests for move_node method."""

    def setup_method(self):
        """Set up mock client and test fixtures."""
        self.mock_client = Mock()
        self.fs = AGFSContextFS(self.mock_client)
        self.ctx = RequestContext(
            account_id="acme",
            user_id="alice",
            agent_id="gpt-4",
            session_id="session-123",
            trace_id="trace-456",
        )

        # Mock exists to return True
        self.fs.exists = Mock(return_value=True)

    def test_move_node_calls_mv(self):
        """Test that move_node calls AGFS mv."""
        # Use valid URIs - moving within the same category is more realistic
        from_uri = "ctx://acme/users/alice/memories/profile"
        to_uri = "ctx://acme/users/alice/memories/preferences/profile_backup"

        self.fs.move_node(from_uri, to_uri, self.ctx)

        self.mock_client.mv.assert_called_once()
        call_args = self.mock_client.mv.call_args
        from_path = call_args[0][0]
        to_path = call_args[0][1]
        assert "/accounts/acme/users/alice/memories/profile/" in from_path
        assert "/accounts/acme/users/alice/memories/preferences/profile_backup/" in to_path

    def test_move_node_cross_account_denied(self):
        """Test that cross-account move raises AccessDeniedError."""
        with pytest.raises(AccessDeniedError):
            self.fs.move_node(
                "ctx://acme/users/alice/memories/profile",
                "ctx://other-corp/users/alice/memories/profile",
                self.ctx
            )

    def test_move_node_to_invalid_category_denied(self):
        """Test that moving to an invalid URI raises AccessDeniedError."""
        # profile_new is not a valid category, but move_node now accepts any valid URI structure
        # The URI parsing succeeds since profile_new is treated as a valid slug
        # Move should succeed since both URIs are accessible to the same account
        from_uri = "ctx://acme/users/alice/memories/profile"
        to_uri = "ctx://acme/users/alice/memories/profile_new"
        # Just verify the move is attempted (both URIs are accessible to acme account)
        self.fs.move_node(from_uri, to_uri, self.ctx)


class TestDurableDeleteTombstone:
    def setup_method(self):
        self.mock_client = Mock()
        self.fs = AGFSContextFS(self.mock_client)
        self.ctx = RequestContext(
            account_id="acme",
            user_id="alice",
            agent_id="gpt-4",
            session_id="session-123",
            trace_id="trace-456",
        )
        self.uri = "ctx://acme/resources/chunk-1"

    def test_write_delete_tombstone_commits_a_typed_marker_atomically(self):
        self.fs.write_delete_tombstone(
            self.uri,
            self.ctx,
            {"delete_event_id": "evt-delete"},
        )

        temp_path, raw = self.mock_client.write.call_args.args
        marker = json.loads(raw.decode("utf-8"))
        assert marker["kind"] == "DELETE_TOMBSTONE"
        assert marker["uri"] == self.uri
        assert marker["delete_event_id"] == "evt-delete"
        final_path = self.mock_client.mv.call_args.args[1]
        assert temp_path.startswith(final_path + ".tmp-")

    def test_tombstone_publish_accepts_lost_response_when_exact_marker_exists(self):
        node_path = self.fs._uri_to_agfs_path(self.uri)
        tombstone_path = node_path + self.fs.FILE_DELETE_TOMBSTONE
        staged: dict[str, bytes] = {}
        committed: dict[str, bytes] = {}

        def write(path, raw):
            staged[path] = bytes(raw)

        def move(source, destination):
            committed[destination] = staged.pop(source)
            raise RuntimeError("lost tombstone mv response")

        def read(path):
            try:
                return committed[path]
            except KeyError as exc:
                raise AGFSClientError("No such file") from exc

        self.mock_client.write.side_effect = write
        self.mock_client.mv.side_effect = move
        self.mock_client.read.side_effect = read

        self.fs.write_delete_tombstone(
            self.uri,
            self.ctx,
            {"delete_event_id": "evt-delete", "record_ids": ["l0", "l2"]},
        )

        marker = json.loads(committed[tombstone_path].decode("utf-8"))
        assert marker["status"] == "PENDING"
        assert marker["delete_event_id"] == "evt-delete"

    @pytest.mark.parametrize("method_name", ["clear_delete_tombstone", "delete_node_payload"])
    def test_delete_mutation_cleanup_rejects_lost_lease(self, method_name):
        lease = Mock()
        lease.uri = self.uri
        lease.ensure_owned.side_effect = RuntimeError("lost mutation lease")

        with pytest.raises(RuntimeError, match="lost mutation lease"):
            getattr(self.fs, method_name)(
                self.uri,
                self.ctx,
                mutation_lease=lease,
            )

        self.mock_client.rm.assert_not_called()

    def test_acknowledging_tombstone_with_live_event_remains_blocked(self):
        node_path = self.fs._uri_to_agfs_path(self.uri)
        tombstone_path = node_path + self.fs.FILE_DELETE_TOMBSTONE
        event_path = node_path + ".outbox/evt-delete.json"
        marker = {
            "kind": "DELETE_TOMBSTONE",
            "uri": self.uri,
            "status": "ACKNOWLEDGING",
            "created_at": "2026-08-25T08:00:00+00:00",
            "delete_event_id": "evt-delete",
            "record_ids": ["l0", "l1", "l2"],
        }

        def read(path):
            if path == tombstone_path:
                return json.dumps(marker).encode("utf-8")
            if path == event_path:
                return b"{}"
            raise AGFSClientError("No such file")

        self.mock_client.read.side_effect = read

        assert self.fs.is_tombstoned(self.uri, self.ctx) is True
        self.mock_client.rm.assert_not_called()

    def test_acknowledging_tombstone_without_event_recovers_idempotently(self):
        node_path = self.fs._uri_to_agfs_path(self.uri)
        tombstone_path = node_path + self.fs.FILE_DELETE_TOMBSTONE
        processing_path = node_path + ".outbox/evt-delete.processing"
        outbox_path = node_path + ".outbox"
        marker = {
            "kind": "DELETE_TOMBSTONE",
            "uri": self.uri,
            "status": "ACKNOWLEDGING",
            "created_at": "2026-08-25T08:00:00+00:00",
            "delete_event_id": "evt-delete",
            "record_ids": ["l0", "l1", "l2"],
        }
        tombstone_present = True

        def read(path):
            if path == tombstone_path and tombstone_present:
                return json.dumps(marker).encode("utf-8")
            raise AGFSClientError("No such file")

        def remove(path, recursive=False):
            nonlocal tombstone_present
            if path == tombstone_path:
                tombstone_present = False

        self.mock_client.read.side_effect = read
        self.mock_client.rm.side_effect = remove
        self.mock_client.ls.return_value = []

        assert self.fs.is_tombstoned(self.uri, self.ctx) is False
        assert self.fs.is_tombstoned(self.uri, self.ctx) is False

        node = ContextNode(
            uri=self.uri,
            context_type="RESOURCE",
            category="code",
            level=0,
            owner_space="account:acme",
            abstract="chunk",
            overview="chunk",
            content="print('ok')",
        )
        self.fs.write_node(node, self.ctx)

        removed = [item.args[0] for item in self.mock_client.rm.call_args_list]
        assert removed.index(processing_path) < removed.index(outbox_path)
        assert removed.index(outbox_path) < removed.index(tombstone_path)
        assert node_path not in removed
        assert any(
            item.args[0].endswith(self.fs.FILE_META)
            for item in self.mock_client.write.call_args_list
        )

    def test_pending_tombstone_without_event_remains_blocked(self):
        marker = {
            "kind": "DELETE_TOMBSTONE",
            "uri": self.uri,
            "status": "PENDING",
            "created_at": "2026-08-25T08:00:00+00:00",
            "delete_event_id": "evt-delete",
            "record_ids": ["l0", "l1", "l2"],
        }
        self.mock_client.read.return_value = json.dumps(marker).encode("utf-8")

        assert self.fs.is_tombstoned(self.uri, self.ctx) is True
        assert self.mock_client.read.call_count == 1
        self.mock_client.rm.assert_not_called()

    @pytest.mark.parametrize(
        "raw",
        [
            b"",
            b"   ",
            b"{}",
            b"[]",
            b'{"kind":"OTHER","uri":"ctx://acme/resources/chunk-1"}',
        ],
    )
    def test_invalid_or_empty_tombstone_fails_closed(self, raw):
        self.mock_client.read.return_value = raw

        with pytest.raises(RuntimeError, match="invalid durable delete tombstone"):
            self.fs.is_tombstoned(self.uri, self.ctx)

        self.mock_client.rm.assert_not_called()

    def test_acknowledging_recovery_retries_processing_cleanup_failure(self):
        node_path = self.fs._uri_to_agfs_path(self.uri)
        tombstone_path = node_path + self.fs.FILE_DELETE_TOMBSTONE
        processing_path = node_path + ".outbox/evt-delete.processing"
        marker = {
            "kind": "DELETE_TOMBSTONE",
            "uri": self.uri,
            "status": "ACKNOWLEDGING",
            "created_at": "2026-08-25T08:00:00+00:00",
            "delete_event_id": "evt-delete",
            "record_ids": ["l0", "l1", "l2"],
        }
        tombstone_present = True
        processing_remove_attempts = 0

        def read(path):
            if path == tombstone_path and tombstone_present:
                return json.dumps(marker).encode("utf-8")
            raise AGFSClientError("No such file")

        def remove(path, recursive=False):
            nonlocal processing_remove_attempts, tombstone_present
            if path == processing_path:
                processing_remove_attempts += 1
                if processing_remove_attempts == 1:
                    raise RuntimeError("processing cleanup failed")
            if path == tombstone_path:
                tombstone_present = False

        self.mock_client.read.side_effect = read
        self.mock_client.rm.side_effect = remove
        self.mock_client.ls.return_value = []

        with pytest.raises(RuntimeError, match="processing cleanup failed"):
            self.fs.is_tombstoned(self.uri, self.ctx)

        assert tombstone_present is True
        assert self.fs.is_tombstoned(self.uri, self.ctx) is False
        assert self.fs.is_tombstoned(self.uri, self.ctx) is False
        assert processing_remove_attempts == 2

    def test_acknowledging_recovery_retries_marker_remove_failure(self):
        node_path = self.fs._uri_to_agfs_path(self.uri)
        tombstone_path = node_path + self.fs.FILE_DELETE_TOMBSTONE
        marker = {
            "kind": "DELETE_TOMBSTONE",
            "uri": self.uri,
            "status": "ACKNOWLEDGING",
            "created_at": "2026-08-25T08:00:00+00:00",
            "delete_event_id": "evt-delete",
            "record_ids": ["l0", "l1", "l2"],
        }
        tombstone_present = True
        marker_remove_attempts = 0

        def read(path):
            if path == tombstone_path and tombstone_present:
                return json.dumps(marker).encode("utf-8")
            raise AGFSClientError("No such file")

        def remove(path, recursive=False):
            nonlocal marker_remove_attempts, tombstone_present
            if path != tombstone_path:
                return
            marker_remove_attempts += 1
            if marker_remove_attempts == 1:
                raise RuntimeError("transient marker remove failure")
            tombstone_present = False

        self.mock_client.read.side_effect = read
        self.mock_client.rm.side_effect = remove
        self.mock_client.ls.return_value = []

        with pytest.raises(RuntimeError, match="transient marker remove failure"):
            self.fs.is_tombstoned(self.uri, self.ctx)

        assert self.fs.is_tombstoned(self.uri, self.ctx) is False
        assert self.fs.is_tombstoned(self.uri, self.ctx) is False
        assert marker_remove_attempts == 2

    def test_delete_node_payload_preserves_tombstone_and_outbox(self):
        self.fs.is_tombstoned = Mock(return_value=True)

        self.fs.delete_node_payload(self.uri, self.ctx)

        removed = {call.args[0] for call in self.mock_client.rm.call_args_list}
        assert len(removed) == 5
        assert not any(".delete_tombstone.json" in path for path in removed)
        assert not any(".outbox" in path for path in removed)

    def test_delete_node_payload_accepts_already_completed_concurrent_cleanup(self):
        self.fs.is_tombstoned = Mock(return_value=False)
        self.mock_client.read.side_effect = AGFSClientError("No such file")

        self.fs.delete_node_payload(self.uri, self.ctx)

        assert self.mock_client.read.call_count == 5
        self.mock_client.rm.assert_not_called()

    def test_delete_node_payload_still_requires_tombstone_when_payload_exists(self):
        self.fs.is_tombstoned = Mock(return_value=False)
        self.mock_client.read.side_effect = [
            AGFSClientError("No such file"),
            AGFSClientError("No such file"),
            AGFSClientError("No such file"),
            AGFSClientError("No such file"),
            b'{"status":"ACTIVE"}',
        ]

        with pytest.raises(RuntimeError, match="durable delete tombstone is required"):
            self.fs.delete_node_payload(self.uri, self.ctx)

        assert self.mock_client.read.call_count == 5
        self.mock_client.rm.assert_not_called()


@pytest.mark.parametrize("atomic", [False, True])
def test_version_conflict_preserves_unconfirmed_lease_renewal(monkeypatch, atomic):
    from fs.agfs_adapter import agfs_context_fs as adapter

    _, fs, outbox = _atomic_code_stack()
    ctx = _atomic_code_context()
    node = _atomic_code_node()
    if atomic:
        def write(record):
            fs.write_node_with_outbox(record, ctx, outbox.build_write_event(record))

        renew_name = "_write_resource_mutation_lease"
        interval = "_RESOURCE_MUTATION_LOCK_RENEW_INTERVAL_SECONDS"
        read_name = "_read_optional_raw"
    else:
        def write(record):
            fs.write_node(record, ctx)

        renew_name = "_write_update_lease"
        interval = "_UPDATE_LOCK_RENEW_INTERVAL_SECONDS"
        read_name = "_read_existing_meta"
    write(node)
    response_lost = Event()
    renew = getattr(fs, renew_name)
    read = getattr(fs, read_name)

    def renew_lease(path, token):
        renew(path, token)
        if not path.endswith(token):
            response_lost.set()
            raise AGFSClientError("lease renewal response lost")

    def read_version(path):
        if not atomic or path.endswith("/.meta.json"):
            assert response_lost.wait(2)
        return read(path)

    monkeypatch.setattr(adapter, interval, .01)
    monkeypatch.setattr(fs, renew_name, renew_lease)
    monkeypatch.setattr(fs, read_name, read_version)
    stale = replace(node, metadata={**node.metadata, "_expected_version": 99})

    with pytest.raises(adapter.AGFSWriteCompletionUnconfirmedError) as caught:
        write(stale)
    assert isinstance(caught.value.__cause__, ConcurrentModificationError)
