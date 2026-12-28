"""Archive and summary preparation overlap with owner-thread checkpoints."""

import threading
from copy import deepcopy
from dataclasses import asdict
from datetime import datetime
from time import monotonic, sleep
from types import SimpleNamespace

import pytest

from core.models import RequestContext
from server.memory_service import MemoryService
from service.extraction_checkpoint import ExtractionBatchJournal
from core.model_stage import run_model_call
from session.session_manager import SessionManager
from session.models import ArchiveEntry
from tests.unit.commit.test_memory_identity import MemoryFS
from tests.unit.server.test_extraction_batch_recovery import setup_service, params


class StageModel:
    model = "archive-stage-test"

    def __init__(self):
        self.calls = []

    def complete_json(self, prompt, schema):
        self.calls.append((prompt, threading.get_ident()))
        if "overview" in schema["properties"]:
            return {"overview": "## Main Topics\n- Receiver repair.", "abstract": "Receiver repaired."}
        return {"facts_and_details": "Nora repaired the receiver."}


def stage_setup(*, assistant_text="", user_text="Nora repaired the receiver."):
    ctx = RequestContext("stage-test", "reader", "agent", "stage-session", "trace")
    fs = MemoryFS()
    model = StageModel()
    manager = SessionManager(get_context_fs=lambda: fs, get_llm=lambda: model)
    buffer = manager.get_or_create(ctx.session_id, ctx)
    source = buffer.add("user", user_text, message_id="source-one")
    snapshot = [source]
    if assistant_text:
        snapshot.append(buffer.add("assistant", assistant_text, message_id="assistant-one"))
    messages = [asdict(source)]
    journal = ExtractionBatchJournal(manager, buffer, ctx, snapshot, archive_id="staged-archive",
        messages=messages, session_time=None, session_summary="", tool_stats_text="")
    return ctx, fs, model, manager, source, journal


@pytest.mark.parametrize(("source", "assistant", "facts", "abstract"), [
    ("Nora repaired the receiver.", "I'll record the repair.", "Nora repaired the receiver.", "Receiver repaired."),
    ("Hello!", "Good morning!", "", "Brief greetings."),
], ids=["l0-facts", "empty-l0"])
def test_agent_turn_joint_summary_preserves_archive_and_reuses_stage(source, assistant, facts, abstract):
    from extraction.summary_generator import SUMMARY_SCHEMA
    from session.models import SessionMessage

    ctx, _, model, manager, _, journal = stage_setup(user_text=source, assistant_text=assistant)
    service = MemoryService.__new__(MemoryService)
    service.get_llm = lambda: model
    archive_summary = {"overview": f"## Main Topics\n- {abstract}", "abstract": abstract}
    l0_summary = dict.fromkeys(SUMMARY_SCHEMA["properties"], "")
    l0_summary["facts_and_details"] = facts
    expected_content = f"### Facts\n{facts}" if facts else None

    def complete_json(prompt, schema):
        model.calls.append(prompt)
        if "session_summary" in schema["properties"]:
            return {**archive_summary, "session_summary": l0_summary}
        return archive_summary if "overview" in schema["properties"] else l0_summary

    model.complete_json = complete_json
    api = SimpleNamespace(_write_checkpointed_candidates=lambda *args: [SimpleNamespace(action="create")])
    batch = journal.batch
    snapshot = [SessionMessage(**message) for message in batch["snapshot"]]
    with service._parallel_agent_turn_summaries(ctx, journal, snapshot) as (archive, future):
        with service._parallel_session_summary(batch["messages"], None, ctx, ctx.session_id, api,
                                                journal.checkpoint("summary"), candidate_future=future):
            pass
    assert archive["result"] == archive_summary
    accepted, extracted, filtered = journal.checkpoint("summary").load()
    assert [candidate.content for candidate in accepted] == ([expected_content] if expected_content else [])
    assert (extracted, filtered) == (int(bool(facts)), 0)
    assert manager._resolve_archive_compression(batch["snapshot"], ctx.session_id, ctx, archive, journal) == (
        archive_summary["overview"], archive_summary["abstract"])
    with service._parallel_agent_turn_summaries(ctx, journal, snapshot) as (replay, future):
        assert replay["result"] == archive_summary
        assert getattr(future.result(), "content", None) == expected_content
    assert len(model.calls) == 1
    assert model.calls[0].count(source) == 1
    assert "Use the messages above whose role is not assistant." in model.calls[0]


@pytest.mark.parametrize("background", [False, True])
def test_after_turn_overlaps_archive_summary_and_main_with_owner_writes(background):
    ctx = RequestContext("overlap-test", "reader", "agent", "overlap-session", "trace")
    fs = MemoryFS()
    service, writer, manager = setup_service(fs, ctx)
    del service._generate_summary_candidate
    manager.commit_snapshot = SessionManager.commit_snapshot.__get__(manager)
    manager._get_archive_store = lambda: None
    manager._get_agfs = lambda: None
    started = {name: threading.Event() for name in ("archive", "summary", "main")}
    observations, saves, archives, frozen = [], [], [], []
    model = StageModel()
    complete = model.complete_json

    def compute(prompt, schema):
        stage = "archive" if "overview" in schema["properties"] else "summary"
        observations.append((stage, threading.get_ident()))
        started[stage].set()
        assert started["main"].wait(5)
        return complete(prompt, schema)

    model.complete_json = compute
    service.get_llm = lambda: model
    manager._get_llm = lambda: model
    original_extract = writer._pipeline.extract

    def extract(*args, **kwargs):
        observations.append(("main", threading.get_ident()))
        started["main"].set()
        assert started["archive"].wait(5)
        assert started["summary"].wait(5)
        return original_extract(*args, **kwargs)

    writer._pipeline.extract = extract
    original_inputs = manager._archive_compression_inputs

    def inputs(messages, *args):
        frozen.append(deepcopy(messages))
        return original_inputs(messages, *args)

    manager._archive_compression_inputs = inputs
    original_write = fs.write_node

    def write(node, request):
        saves.append(threading.get_ident())
        return original_write(node, request)

    fs.write_node = write

    def archive(session_id, archive_id, overview, abstract, messages, request, metadata=None):
        archives.append((overview, abstract, deepcopy(messages), threading.get_ident()))
        return {"success": True, "uri": "memory://archive", "archive_id": archive_id}

    manager._write_archive = archive
    request = params(ctx, request="" if background else "parallel")
    request["wait"] = not background
    result = service.after_turn(request)
    if background:
        deadline = monotonic() + 5
        while manager.get_or_create(ctx.session_id).extraction_active_count and monotonic() < deadline:
            sleep(.01)
        assert result["status"] == "processing"
    else:
        assert result["status"] == "completed"
    stages = dict(observations)
    owner = stages["main"]
    assert stages["archive"] != owner
    assert stages["summary"] != owner
    assert archives == [("## Main Topics\n- Receiver repair.", "Receiver repaired.", frozen[0], owner)]
    assert frozen[0] == frozen[-1]
    assert len(model.calls) == 2
    assert manager.get_or_create(ctx.session_id).extraction_active_count == 0
    assert all(ident == owner for ident in saves[-3:])
    assert len([node for node in fs.nodes.values() if node.category == "session_summary"]) == 1


def test_prepared_archive_restores_and_owner_persists_completed_stage():
    ctx, fs, model, manager, source, journal = stage_setup()
    owner = threading.get_ident()
    writes = []
    original_write = fs.write_node

    def save(node, request):
        writes.append((node.category, threading.get_ident()))
        return original_write(node, request)

    fs.write_node = save
    with manager.parallel_archive_compression([source], ctx.session_id, ctx, journal) as prepared:
        run_model_call(lambda: sleep(.15))
        assert journal.load_stage("history_archive", prepared["inputs"]) == {
            "overview": "## Main Topics\n- Receiver repair.", "abstract": "Receiver repaired."}
    restored = SessionManager(get_context_fs=lambda: fs, get_llm=lambda: model)
    restored.get_or_create(ctx.session_id, ctx)
    restored.enable_extraction_recovery(ctx.session_id, ctx, fs)
    recovered = ExtractionBatchJournal.resume(restored, restored.get_or_create(ctx.session_id, ctx), ctx)
    with restored.parallel_archive_compression([source], ctx.session_id, ctx, recovered) as replay:
        assert replay["result"] == prepared["result"]
    assert len(model.calls) == 1
    assert all(ident == owner for _, ident in writes)
    assert any(category == "stage_result" for category, _ in writes)


def test_archive_dependency_refresh_recomputes_its_summary():
    ctx, fs, model, manager, source, journal = stage_setup()
    previous = ["Original overview", "Original abstract"]
    manager._get_latest_archive_context = lambda *args: tuple(previous)
    with manager.parallel_archive_compression([source], ctx.session_id, ctx, journal) as first:
        pass
    previous[:] = ["Updated overview", "Updated abstract"]
    result = manager._resolve_archive_compression([asdict(source)], ctx.session_id, ctx, first, journal)
    refreshed = manager._archive_compression_inputs(
        [asdict(source)], ctx.session_id, ctx, model, journal.batch["archive_id"])
    assert journal.load_stage("history_archive", refreshed) == {"overview": result[0], "abstract": result[1]}
    assert len(model.calls) == 2
    assert "Previous overview:\nUpdated overview" in model.calls[-1][0]
    assert "Previous abstract: Updated abstract" in model.calls[-1][0]
    with manager.parallel_archive_compression([source], ctx.session_id, ctx, journal) as replay:
        assert replay["result"] == {"overview": result[0], "abstract": result[1]}
    assert len(model.calls) == 2


def test_completed_summary_stage_restores_before_acceptance():
    ctx, fs, model, manager, source, journal = stage_setup()
    service = MemoryService.__new__(MemoryService)
    service.get_llm = lambda: model
    api = SimpleNamespace(_write_checkpointed_candidates=lambda *args: [SimpleNamespace(action="create")])
    messages, session_time = [asdict(source)], datetime(2026, 10, 27)
    with service._parallel_session_summary(messages, session_time, ctx, ctx.session_id,
                                            api, journal.checkpoint("summary")):
        run_model_call(lambda: sleep(.15))
        snapshot = deepcopy(fs.nodes)
    recovered_fs = MemoryFS()
    recovered_fs.nodes = snapshot
    restored = SessionManager(get_context_fs=lambda: recovered_fs)
    restored.get_or_create(ctx.session_id, ctx)
    restored.enable_extraction_recovery(ctx.session_id, ctx, recovered_fs)
    recovered = ExtractionBatchJournal.resume(restored, restored.get_or_create(ctx.session_id, ctx), ctx)
    with service._parallel_session_summary(messages, session_time, ctx, ctx.session_id,
                                            api, recovered.checkpoint("summary")):
        pass
    accepted, extracted, filtered = recovered.checkpoint("summary").load()
    assert (extracted, filtered) == (1, 0)
    assert accepted[0].content == "### Facts\nNora repaired the receiver."
    assert len(model.calls) == 1


def test_written_archive_reuses_its_prepared_predecessor_on_resume():
    ctx, fs, model, manager, source, journal = stage_setup()
    entries = [ArchiveEntry("predecessor", ctx.session_id, "Previous overview", "Previous abstract", [],
                            created_at="2026-10-26T00:00:00+00:00")]
    manager._get_archive_store = lambda: SimpleNamespace(list_archives=lambda *args: list(entries))
    with manager.parallel_archive_compression([source], ctx.session_id, ctx, journal) as prepared:
        pass
    entries.append(ArchiveEntry(journal.batch["archive_id"], ctx.session_id,
        prepared["result"]["overview"], prepared["result"]["abstract"], [asdict(source)],
        created_at="2026-10-27T00:00:00+00:00"))
    resumed = ExtractionBatchJournal.resume(manager, manager.get_or_create(ctx.session_id, ctx), ctx)
    with manager.parallel_archive_compression([source], ctx.session_id, ctx, resumed) as restored:
        assert restored["result"] == prepared["result"]
        assert restored["inputs"]["prev_overview"] == "Previous overview"
        assert restored["inputs"]["prev_abstract"] == "Previous abstract"
    assert len(model.calls) == 1


def _fast_agfs_agent_service(monkeypatch, *, timeout_seconds=0.05, poll_seconds=0.01):
    import fs.agfs_adapter.agfs_context_fs as agfs_module
    from commit.outbox_store import OutboxStore
    from fs.agfs_adapter.agfs_context_fs import AGFSContextFS
    from providers.embedder.mock_embedder import MockEmbedder
    from providers.unified_config import OgMemConfig
    from providers.vector_index.in_memory_index import InMemoryVectorIndex
    from session.archive_store import SessionArchiveStore
    from session.session_state import SessionState
    from tests.unit.fs.test_agfs_context_fs import _AtomicMemoryAGFSClient

    monkeypatch.setattr(agfs_module, "_RESOURCE_MUTATION_LOCK_POLL_SECONDS", poll_seconds)
    original_lock = AGFSContextFS.session_recovery_lock

    def fast_session_recovery_lock(self, uri, ctx, *, timeout_seconds=timeout_seconds):
        return original_lock(self, uri, ctx, timeout_seconds=timeout_seconds)

    monkeypatch.setattr(AGFSContextFS, "session_recovery_lock", fast_session_recovery_lock)
    client = _AtomicMemoryAGFSClient()
    client.api_base = "http://memory-agfs"
    fs = AGFSContextFS(client)
    contender_fs = AGFSContextFS(client)
    store = SessionArchiveStore(fs)
    outbox = OutboxStore(client, fs)
    index = InMemoryVectorIndex(dimension=16)
    embedder = MockEmbedder(16)
    service = MemoryService(config=OgMemConfig(
        storage_backend="agfs",
        extraction_mode="fast",
        after_turn_threshold=1,
        session_state_bridge_enabled=False,
        directory_summary_enabled=False,
        rolling_compress_enabled=False,
        index_workers=0,
        embedding_provider="mock",
    ))
    service._get_context_fs = lambda: fs
    service._get_archive_store = lambda: store
    service._get_outbox_store = lambda _fs: outbox
    service._vector_index = service._projection_index = index
    service._embedder = embedder
    service._extraction_retry.wake = lambda *_args, **_kwargs: None
    manager = service.get_session_manager()
    manager._get_context_fs = lambda: fs
    manager._get_archive_store = lambda: store
    manager._archive_store_required = True
    ctx = RequestContext("fast-lock-test", "caroline", "agent", "sample0-session-1", "trace-lock")
    state_uri = SessionState.state_uri(ctx.account_id, ctx.session_id)
    return service, fs, contender_fs, store, manager, ctx, state_uri


@pytest.mark.parametrize("scenario", ["brief_conflict", "five_conflicts_until_model_returns", "post_model_accept_conflict"])
def test_fast_agent_turn_reuses_single_llm_call_across_agfs_archive_lock_conflicts(monkeypatch, scenario):
    from concurrent.futures import ThreadPoolExecutor
    from fs.sql_adapter.session_mutation import SessionMutationBusyError
    from service.extraction_recovery_discovery import AGENT_TURN_TASK
    from service.extraction_checkpoint import EXTENSION_KEY

    service, fs, contender_fs, archive_store, manager, ctx, state_uri = _fast_agfs_agent_service(
        monkeypatch, timeout_seconds=0.05, poll_seconds=0.01,
    )
    source_messages = [
        {"id": "m1", "role": "user", "content": "Caroline went to the LGBTQ support group on May 7, 2023."},
        {"id": "m2", "role": "assistant", "content": "Thanks for sharing that update about Caroline."},
    ]
    model_entered = threading.Event()
    release_model = threading.Event()
    lock_held = threading.Event()
    release_lock = threading.Event()
    lock_rejections = []
    llm_calls = []

    class FastLLM:
        model = "fast-test-model"

        def complete_with_tools(self, **kwargs):
            llm_calls.append(kwargs)
            model_entered.set()
            if scenario in {"brief_conflict", "five_conflicts_until_model_returns"}:
                assert release_model.wait(5)
            return [
                {
                    "tool": "extract_entity",
                    "input": {
                        "object_name": "Caroline",
                        "scope_ref": "",
                        "routing_key": "caroline",
                        "abstract": "Caroline attended an LGBTQ support group on May 7, 2023.",
                        "overview": "- Attended an LGBTQ support group on May 7, 2023.",
                        "content": "# Caroline\n\n## Activities\n- Attended an LGBTQ support group on May 7, 2023.",
                        "confidence": 0.96,
                    },
                },
            ]

    service.get_llm = lambda: FastLLM()
    from fs.agfs_adapter.agfs_context_fs import AGFSContextFS

    original_recovery_lock = AGFSContextFS.session_recovery_lock

    def counting_lock(self, uri, request_ctx, **kwargs):
        from contextlib import contextmanager

        @contextmanager
        def tracked():
            try:
                with original_recovery_lock(self, uri, request_ctx, **kwargs) as lease:
                    yield lease
            except SessionMutationBusyError as exc:
                if self is fs:
                    lock_rejections.append(getattr(exc, "agfs_rejection_settled", False))
                    if scenario == "brief_conflict" and len(lock_rejections) == 1:
                        release_lock.set()
                        release_model.set()
                    elif scenario == "five_conflicts_until_model_returns":
                        if len(lock_rejections) == 2:
                            release_model.set()
                        if len(lock_rejections) == 5:
                            release_lock.set()
                    elif scenario == "post_model_accept_conflict" and len(lock_rejections) == 2:
                        release_lock.set()
                raise

        return tracked()

    monkeypatch.setattr(AGFSContextFS, "session_recovery_lock", counting_lock)

    def hold_lock():
        assert model_entered.wait(5)
        if scenario == "post_model_accept_conflict":
            # Let the fast archive stage save cleanly before grabbing the lock for accept().
            deadline = monotonic() + 5
            while monotonic() < deadline:
                batch = manager.get_or_create(ctx.session_id, ctx).runtime_extensions.get(EXTENSION_KEY, {}).get("batch", {})
                if batch.get("stage_results", {}).get("history_archive"):
                    break
                sleep(0.005)
        with contender_fs.session_recovery_lock(state_uri, ctx, timeout_seconds=5):
            lock_held.set()
            assert release_lock.wait(10)

    if scenario == "post_model_accept_conflict":
        original_accept = service.get_write_api()._pipeline._validate_candidates

        def pause_before_accept(*args, **kwargs):
            result = original_accept(*args, **kwargs)
            assert lock_held.wait(5)
            return result

        service.get_write_api()._pipeline._validate_candidates = pause_before_accept

    accepted = service.after_turn({
        "_ctx": ctx,
        "sessionId": ctx.session_id,
        "clientRequestId": f"req-{scenario}",
        "wait": False,
        "forceExtract": True,
        "messages": source_messages,
    })
    assert accepted["accepted"] is True

    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            holder = pool.submit(hold_lock)
            if scenario in {"brief_conflict", "five_conflicts_until_model_returns"}:
                # Ensure contender acquires the lock before save_stage runs on the owner thread.
                original_save_stage = ExtractionBatchJournal.save_stage

                def wait_for_holder(self, name, inputs, result):
                    if name == "history_archive":
                        assert lock_held.wait(5)
                    return original_save_stage(self, name, inputs, result)

                monkeypatch.setattr(ExtractionBatchJournal, "save_stage", wait_for_holder)

            delay = service._extraction_retry.run_once(ctx, AGENT_TURN_TASK)
            holder.result(timeout=10)
    finally:
        release_model.set()
        release_lock.set()
        service.shutdown(join_timeout=5)

    assert delay == 0
    assert len(llm_calls) == 1
    expected_conflicts = {"brief_conflict": 1, "five_conflicts_until_model_returns": 5, "post_model_accept_conflict": 2}[scenario]
    assert len(lock_rejections) == expected_conflicts
    assert all(settled is True for settled in lock_rejections)

    archives = archive_store.list_archives(ctx.session_id, ctx)
    assert len(archives) == 1
    archive = archive_store.read_archive(ctx.session_id, archives[0].archive_id, ctx)
    assert [(m["role"], m["content"]) for m in archive.messages] == [(m["role"], m["content"]) for m in source_messages]

    entity_uri = f"ctx://{ctx.account_id}/users/{ctx.user_id}/memories/entities/caroline"
    entity_node = fs.read_node(entity_uri, ctx)
    assert "LGBTQ support group" in entity_node.content
    assert manager.get_or_create(ctx.session_id, ctx).messages == []

    status = service.get_write_request_status({
        "_ctx": ctx, "sessionId": ctx.session_id, "clientRequestId": f"req-{scenario}",
    })
    assert status["source_status"] == "ARCHIVED"
    assert status["semantic_status"] == "COMPLETE"
    assert status["writes_completed"] == 2


@pytest.mark.parametrize(
    "mode",
    ["lease_expired", "lease_stolen", "worker_shutdown", "worker_shutdown_during_retry_acquire"],
)
def test_fast_agent_turn_lock_retry_stops_on_lease_loss_expiry_or_shutdown(monkeypatch, mode):
    import json
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import contextmanager
    import service.extraction_retry as retry_module
    from fs.agfs_adapter.agfs_context_fs import AGFSContextFS
    from fs.sql_adapter.session_mutation import SessionMutationBusyError
    from service.extraction_checkpoint import EXTENSION_KEY
    from service.extraction_recovery_discovery import AGENT_TURN_TASK

    service, fs, contender_fs, archive_store, manager, ctx, state_uri = _fast_agfs_agent_service(
        monkeypatch, timeout_seconds=0.05, poll_seconds=0.01,
    )
    if mode == "lease_expired":
        monkeypatch.setattr(retry_module, "AGENT_LEASE_SECONDS", 0.25)
    lock_held = threading.Event()
    release_lock = threading.Event()
    model_entered = threading.Event()
    in_save_stage = threading.Event()
    conflict_count = 0
    save_stage_attempts = 0
    retry_acquired = False

    class FastLLM:
        model = "fast-stop-model"

        def complete_with_tools(self, **kwargs):
            model_entered.set()
            assert lock_held.wait(5)
            return [{
                "tool": "summarize_session",
                "input": {
                    "events_with_dates": "", "facts_and_details": "Caroline attended a support group.",
                    "preferences": "", "plans_and_intentions": "",
                },
            }]

    service.get_llm = lambda: FastLLM()
    original_save_stage = ExtractionBatchJournal.save_stage

    def wait_for_holder(self, name, inputs, result):
        if name == "history_archive":
            assert lock_held.wait(5)
            in_save_stage.set()
        try:
            return original_save_stage(self, name, inputs, result)
        finally:
            if name == "history_archive":
                in_save_stage.clear()

    monkeypatch.setattr(ExtractionBatchJournal, "save_stage", wait_for_holder)
    original_lock = AGFSContextFS.session_recovery_lock

    def track_lock(self, uri, request_ctx, **kwargs):
        @contextmanager
        def wrapped():
            nonlocal conflict_count, save_stage_attempts, retry_acquired
            call_kwargs = dict(kwargs)
            attempt_no = 0
            if self is fs and in_save_stage.is_set():
                save_stage_attempts += 1
                attempt_no = save_stage_attempts
                if mode == "worker_shutdown_during_retry_acquire" and attempt_no == 2:
                    call_kwargs["timeout_seconds"] = 1.0

                    def stop_then_release():
                        sleep(0.01)
                        service._extraction_retry._stop.set()
                        sleep(0.01)
                        release_lock.set()

                    threading.Thread(target=stop_then_release, daemon=True).start()
            try:
                with original_lock(self, uri, request_ctx, **call_kwargs) as lease:
                    if attempt_no == 2:
                        retry_acquired = True
                    yield lease
            except SessionMutationBusyError as exc:
                if self is fs and getattr(exc, "agfs_rejection_settled", False) is True:
                    conflict_count += 1
                    if mode == "worker_shutdown" and conflict_count == 1:
                        service._extraction_retry._stop.set()
                raise

        return wrapped()

    monkeypatch.setattr(AGFSContextFS, "session_recovery_lock", track_lock)

    accepted = service.after_turn({
        "_ctx": ctx,
        "sessionId": ctx.session_id,
        "clientRequestId": f"req-{mode}",
        "wait": False,
        "forceExtract": True,
        "messages": [{"id": "m1", "role": "user", "content": "Caroline attended a support group."}],
    })
    assert accepted["accepted"] is True

    def hold_lock():
        assert model_entered.wait(5)
        with contender_fs.session_recovery_lock(state_uri, ctx, timeout_seconds=5):
            lock_held.set()
            if mode == "lease_stolen":
                sleep(0.08)
                node = contender_fs.read_node(state_uri, ctx)
                payload = json.loads(node.content)
                payload["runtime_extensions"][EXTENSION_KEY]["batch"]["retry_task"]["lease_token"] = "other-worker"
                node.content = json.dumps(payload)
                contender_fs.write_node(node, ctx)
                return
            assert release_lock.wait(10)

    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            holder = pool.submit(hold_lock)
            started = monotonic()
            delay = service._extraction_retry.run_once(ctx, AGENT_TURN_TASK)
            elapsed = monotonic() - started
            release_lock.set()
            holder.result(timeout=5)
    finally:
        release_lock.set()
        service.shutdown(join_timeout=5)

    assert delay == 1
    assert elapsed < 3.0
    assert conflict_count >= 1
    assert archive_store.list_archives(ctx.session_id, ctx) == []
    assert manager.get_or_create(ctx.session_id, ctx).messages != []
    if mode == "worker_shutdown_during_retry_acquire":
        assert retry_acquired is True
        saved = json.loads(fs.read_node(state_uri, ctx).content)
        batch = saved["runtime_extensions"][EXTENSION_KEY]["batch"]
        assert batch.get("stage_results", {}) == {}
        assert batch["retry_task"]["status"] == "queued"
        assert batch["retry_task"]["attempts"] == 0
        assert "lease_token" not in batch["retry_task"]


def test_fast_agent_turn_partial_degradation_isolates_failed_candidate_and_surfaces_deferred(monkeypatch):
    from core.models import ContextNode
    from service.extraction_recovery_discovery import AGENT_TURN_TASK

    service, fs, _contender_fs, archive_store, manager, ctx, _state_uri = _fast_agfs_agent_service(
        monkeypatch, timeout_seconds=0.05, poll_seconds=0.01,
    )
    service._cfg.card_format_enabled = True
    melanie_uri = f"ctx://{ctx.account_id}/users/{ctx.user_id}/memories/entities/melanie"
    fs.write_node(ContextNode(
        melanie_uri, "MEMORY", "entity", 0, ctx.user_space_name(),
        "Melanie paints.", "- Paints landscapes.", "# Melanie\n\n## Art\n- Paints landscapes.",
        {"version": 1, "routing_key": "melanie", "object_name": "Melanie", "scope_ref": ""},
    ), ctx)
    source_messages = [
        {"id": "m1", "role": "user", "content": "Caroline went to the LGBTQ support group on May 7, 2023. Melanie might visit Spain."},
        {"id": "m2", "role": "assistant", "content": "Got it, thanks for sharing."},
    ]
    llm_calls = []

    class FastLLM:
        model = "fast-partial-model"

        def complete_with_tools(self, **kwargs):
            llm_calls.append(kwargs)
            return [
                {
                    "tool": "extract_entity",
                    "input": {
                        "object_name": "Caroline",
                        "scope_ref": "",
                        "routing_key": "entity",
                        "abstract": "Caroline attended an LGBTQ support group.\n" + ("X" * 220),
                        "overview": "Attended an LGBTQ support group on May 7, 2023.",
                        "content": "## Activities\n* Attended an LGBTQ support group on May 7, 2023.",
                        "confidence": 0.96,
                    },
                },
                {
                    "tool": "edit_memory",
                    "input": {
                        "target_uri": melanie_uri,
                        "expected_version": 1,
                        "search": "- Paints landscapes.",
                        "replacement": "- Moved to Madrid permanently.",
                        "abstract": "Melanie moved to Madrid.",
                        "overview": "- Moved to Madrid.",
                        "evidence_quote": "Melanie bought a house in Madrid.",
                        "confidence": 0.95,
                    },
                },
                {
                    "tool": "defer_memory",
                    "input": {
                        "reason": "tentative travel plan",
                        "subject": "Melanie",
                        "fact": "might visit Spain",
                    },
                },
            ]

    service.get_llm = lambda: FastLLM()
    write_api = service.get_write_api()
    melanie_node = fs.read_node(melanie_uri, ctx)
    from extraction.prefetch import PrefetchResult
    write_api._pipeline._extractors[0]._prefetcher = type("P", (), {
        "prefetch_for_span": lambda self, *a, **kw: PrefetchResult(
            messages=[f"URI: {melanie_uri}\nVersion: 1\n{melanie_node.content}"],
            read_nodes={melanie_uri: melanie_node}, read_versions={melanie_uri: 1},
        ),
    })()

    accepted = service.after_turn({
        "_ctx": ctx,
        "sessionId": ctx.session_id,
        "clientRequestId": "req-fast-partial",
        "wait": False,
        "forceExtract": True,
        "messages": source_messages,
    })
    assert accepted["accepted"] is True

    try:
        delay = service._extraction_retry.run_once(ctx, AGENT_TURN_TASK)
    finally:
        service.shutdown(join_timeout=5)

    assert delay == 0
    assert len(llm_calls) == 1
    assert len(archive_store.list_archives(ctx.session_id, ctx)) == 1
    assert manager.get_or_create(ctx.session_id, ctx).messages == []

    # Melanie was NOT mutated by the rejected edit_memory; Caroline + deterministic summary WERE written.
    assert fs.read_node(melanie_uri, ctx).metadata["version"] == 1
    status = service.get_write_request_status({
        "_ctx": ctx, "sessionId": ctx.session_id, "clientRequestId": "req-fast-partial",
    })
    assert status["source_status"] == "ARCHIVED"
    assert status["semantic_status"] == "PARTIAL"
    assert status["recovery_mode"] == "partial"
    assert status["writes_completed"] == 2
    assert status["ok"] is True
    assert len(status["failed_nodes"]) == 1
    assert status["failed_nodes"][0]["tool"] == "edit_memory"
    assert status["failed_nodes"][0]["status"] == "degraded"
    assert len(status["deferred_items"]) == 1
    assert status["deferred_items"][0]["subject"] == "Melanie"
    assert status["deferred_items"][0]["reason"] == "tentative travel plan"

    service.drain_outbox_sync(account_id=ctx.account_id)
    settled = service.get_write_request_status({
        "_ctx": ctx, "sessionId": ctx.session_id, "clientRequestId": "req-fast-partial",
    })
    assert settled["semantic_status"] == "PARTIAL"
    assert settled["request_status"] == "SUCCEEDED"
    assert settled["projection_status"] == "DONE"
    assert settled["ok"] is True
    assert settled["terminal"] is True
    assert settled["retry_action"] == "none"


def test_fast_agent_turn_write_time_version_conflict_replays_and_isolates(monkeypatch):
    from core.models import ContextNode
    from extraction.prefetch import PrefetchResult
    from service.extraction_recovery_discovery import AGENT_TURN_TASK

    service, fs, contender_fs, _archive_store, _manager, ctx, _state_uri = _fast_agfs_agent_service(
        monkeypatch, timeout_seconds=0.05, poll_seconds=0.01,
    )
    service._cfg.card_format_enabled = True
    nate_uri = f"ctx://{ctx.account_id}/users/{ctx.user_id}/memories/entities/nate"
    melanie_uri = f"ctx://{ctx.account_id}/users/{ctx.user_id}/memories/entities/melanie"
    fs.write_node(ContextNode(
        nate_uri, "MEMORY", "entity", 0, ctx.user_space_name(),
        "Nate lives in Denver.", "- Lives in Denver.\n- Works at Acme.",
        "# Nate\n\n## Details\n- Lives in Denver.\n- Works at Acme.",
        {"version": 1, "routing_key": "nate", "object_name": "Nate", "scope_ref": ""},
    ), ctx)
    fs.write_node(ContextNode(
        melanie_uri, "MEMORY", "entity", 0, ctx.user_space_name(),
        "Melanie paints.", "- Paints landscapes.", "# Melanie\n\n## Art\n- Paints landscapes.",
        {"version": 1, "routing_key": "melanie", "object_name": "Melanie", "scope_ref": ""},
    ), ctx)
    nate_v1 = fs.read_node(nate_uri, ctx)
    melanie_v1 = fs.read_node(melanie_uri, ctx)
    source = "Nate moved to Boston and Melanie started sculpting."
    llm_calls = []

    class FastLLM:
        model = "fast-conflict-model"

        def complete_with_tools(self, **kwargs):
            llm_calls.append(kwargs)
            # Concurrently modify BOTH nodes while LLM is running:
            # Nate gets a non-conflicting append (replayable!), Melanie overwrites the searched line (conflicting!).
            n = contender_fs.read_node(nate_uri, ctx)
            contender_fs.write_node(ContextNode(
                nate_uri, "MEMORY", "entity", 0, ctx.user_space_name(),
                n.abstract, n.overview, n.content + "\n- Plays chess.",
                {**n.metadata, "expected_version": 1},
            ), ctx)
            m = contender_fs.read_node(melanie_uri, ctx)
            contender_fs.write_node(ContextNode(
                melanie_uri, "MEMORY", "entity", 0, ctx.user_space_name(),
                m.abstract, m.overview, m.content.replace("- Paints landscapes.", "- Paints portraits."),
                {**m.metadata, "expected_version": 1},
            ), ctx)
            return [
                {
                    "tool": "edit_memory",
                    "input": {
                        "target_uri": nate_uri, "expected_version": 1,
                        "search": "- Lives in Denver.", "replacement": "- Lives in Boston.",
                        "abstract": "Nate lives in Boston.", "overview": "- Lives in Boston.",
                        "evidence_quote": "Nate moved to Boston", "confidence": 0.96,
                    },
                },
                {
                    "tool": "edit_memory",
                    "input": {
                        "target_uri": melanie_uri, "expected_version": 1,
                        "search": "- Paints landscapes.", "replacement": "- Sculpting clay.",
                        "abstract": "Melanie sculpts.", "overview": "- Sculpting clay.",
                        "evidence_quote": "Melanie started sculpting.", "confidence": 0.96,
                    },
                },
            ]

    service.get_llm = lambda: FastLLM()
    write_api = service.get_write_api()
    write_api._pipeline._extractors[0]._prefetcher = type("P", (), {
        "prefetch_for_span": lambda self, *a, **kw: PrefetchResult(
            messages=[
                f"URI: {nate_uri}\nVersion: 1\n{nate_v1.content}",
                f"URI: {melanie_uri}\nVersion: 1\n{melanie_v1.content}",
            ],
            read_nodes={nate_uri: nate_v1, melanie_uri: melanie_v1},
            read_versions={nate_uri: 1, melanie_uri: 1},
        ),
    })()

    accepted = service.after_turn({
        "_ctx": ctx,
        "sessionId": ctx.session_id,
        "clientRequestId": "req-fast-conflict",
        "wait": False,
        "forceExtract": True,
        "messages": [{"id": "m1", "role": "user", "content": source}],
    })
    assert accepted["accepted"] is True

    try:
        delay = service._extraction_retry.run_once(ctx, AGENT_TURN_TASK)
    finally:
        service.shutdown(join_timeout=5)

    assert delay == 0
    assert len(llm_calls) == 1
    nate_final = fs.read_node(nate_uri, ctx)
    assert nate_final.metadata["version"] == 3
    assert "- Lives in Boston." in nate_final.content
    assert "- Plays chess." in nate_final.content
    melanie_final = fs.read_node(melanie_uri, ctx)
    assert melanie_final.metadata["version"] == 2
    assert "- Paints portraits." in melanie_final.content

    service.drain_outbox_sync(account_id=ctx.account_id)
    settled = service.get_write_request_status({
        "_ctx": ctx, "sessionId": ctx.session_id, "clientRequestId": "req-fast-conflict",
    })
    assert settled["semantic_status"] == "PARTIAL"
    assert settled["request_status"] == "SUCCEEDED"
    assert settled["writes_completed"] == 2  # replayed Nate + deterministic summary
    assert len(settled["failed_nodes"]) == 1
    assert settled["failed_nodes"][0]["target_uri"] == melanie_uri
    assert settled["failed_nodes"][0]["status"] == "degraded"


def test_fast_agent_turn_scope_change_reconciles_under_lock_without_blocking_batch(monkeypatch):
    from core.models import ContextNode
    from extraction.prefetch import PrefetchResult
    from service.extraction_recovery_discovery import AGENT_TURN_TASK

    service, fs, contender_fs, _archive_store, _manager, ctx, _state_uri = _fast_agfs_agent_service(
        monkeypatch, timeout_seconds=0.05, poll_seconds=0.01,
    )
    atlas_uri = f"ctx://{ctx.account_id}/users/{ctx.user_id}/memories/entities/atlas"
    nate_uri = f"ctx://{ctx.account_id}/users/{ctx.user_id}/memories/entities/nate"
    fs.write_node(ContextNode(
        atlas_uri, "MEMORY", "entity", 0, ctx.user_space_name(),
        "Atlas in Project A.", "- Status: alpha",
        "# Atlas\n\n## Details\n- Status: alpha\n- Owner: Alice",
        {"version": 1, "routing_key": "atlas", "object_name": "Atlas", "scope_ref": "Project A"},
    ), ctx)
    fs.write_node(ContextNode(
        nate_uri, "MEMORY", "entity", 0, ctx.user_space_name(),
        "Nate lives in Denver.", "- Lives in Denver.",
        "# Nate\n\n## Details\n- Lives in Denver.\n- Works at Acme.",
        {"version": 1, "routing_key": "nate", "object_name": "Nate", "scope_ref": ""},
    ), ctx)
    atlas_v1 = fs.read_node(atlas_uri, ctx)
    nate_v1 = fs.read_node(nate_uri, ctx)
    source = "Atlas status changed to beta and Nate moved to Boston."
    llm_calls = []

    class FastLLM:
        model = "fast-scope-change-model"

        def complete_with_tools(self, **kwargs):
            llm_calls.append(kwargs)
            a = contender_fs.read_node(atlas_uri, ctx)
            contender_fs.write_node(ContextNode(
                atlas_uri, "MEMORY", "entity", 0, ctx.user_space_name(),
                "Atlas in Project B.", "- Status: alpha",
                "# Atlas\n\n## Details\n- Status: alpha\n- Owner: Bob",
                {**a.metadata, "scope_ref": "Project B", "expected_version": 1},
            ), ctx)
            n = contender_fs.read_node(nate_uri, ctx)
            contender_fs.write_node(ContextNode(
                nate_uri, "MEMORY", "entity", 0, ctx.user_space_name(),
                n.abstract, n.overview, n.content + "\n- Plays chess.",
                {**n.metadata, "expected_version": 1},
            ), ctx)
            return [
                {
                    "tool": "edit_memory",
                    "input": {
                        "target_uri": atlas_uri, "expected_version": 1,
                        "search": "- Status: alpha", "replacement": "- Status: beta",
                        "abstract": "Atlas is beta.", "overview": "- Status: beta",
                        "evidence_quote": "Atlas status changed to beta", "confidence": 0.96,
                    },
                },
                {
                    "tool": "edit_memory",
                    "input": {
                        "target_uri": nate_uri, "expected_version": 1,
                        "search": "- Lives in Denver.", "replacement": "- Lives in Boston.",
                        "abstract": "Nate moved to Boston.", "overview": "- Lives in Boston.",
                        "evidence_quote": "Nate moved to Boston.", "confidence": 0.96,
                    },
                },
                {
                    "tool": "summarize_session",
                    "input": {
                        "events_with_dates": "", "facts_and_details": source,
                        "preferences": "", "plans_and_intentions": "",
                    },
                },
            ]

    service.get_llm = lambda: FastLLM()
    write_api = service.get_write_api()
    write_api._pipeline._extractors[0]._prefetcher = type("P", (), {
        "prefetch_for_span": lambda self, *a, **kw: PrefetchResult(
            messages=[
                f"URI: {atlas_uri}\nVersion: 1\n{atlas_v1.content}",
                f"URI: {nate_uri}\nVersion: 1\n{nate_v1.content}",
            ],
            read_nodes={atlas_uri: atlas_v1, nate_uri: nate_v1},
            read_versions={atlas_uri: 1, nate_uri: 1},
        ),
    })()

    accepted = service.after_turn({
        "_ctx": ctx, "sessionId": ctx.session_id, "clientRequestId": "req-fast-scope-change",
        "wait": False, "forceExtract": True,
        "messages": [{"id": "m1", "role": "user", "content": source}],
    })
    assert accepted["accepted"] is True

    try:
        delay = service._extraction_retry.run_once(ctx, AGENT_TURN_TASK)
    finally:
        service.shutdown(join_timeout=5)

    assert delay == 0
    assert len(llm_calls) == 1
    nate_final = fs.read_node(nate_uri, ctx)
    assert nate_final.metadata["version"] == 3
    assert "- Lives in Boston." in nate_final.content
    assert "- Plays chess." in nate_final.content
    atlas_final = fs.read_node(atlas_uri, ctx)
    assert atlas_final.metadata["version"] == 2
    assert atlas_final.metadata["scope_ref"] == "Project B"
    assert "- Status: alpha" in atlas_final.content

    service.drain_outbox_sync(account_id=ctx.account_id)
    settled = service.get_write_request_status({
        "_ctx": ctx, "sessionId": ctx.session_id, "clientRequestId": "req-fast-scope-change",
    })
    assert settled["semantic_status"] == "PARTIAL"
    assert settled["request_status"] == "SUCCEEDED"
    assert settled["writes_completed"] == 2
    assert len(settled["failed_nodes"]) == 1
    assert settled["failed_nodes"][0]["target_uri"] == atlas_uri
    assert settled["failed_nodes"][0]["status"] == "degraded"
