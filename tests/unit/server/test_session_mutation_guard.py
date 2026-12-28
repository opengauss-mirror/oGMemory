"""Declarative session mutation guard tests across public MemoryService entrypoints."""

from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from core.errors import ValidationError
from core.models import RequestContext, Role
from providers.unified_config import OgMemConfig
from server.memory_service import MemoryService
from service import extraction_retry


class _FakeLockFS:
    def __init__(self, *, post_commit_drain: bool = False, guard=None):
        self.lock_calls = 0
        self._guard = guard if guard is not None else SimpleNamespace(post_commit_drain=post_commit_drain, ensure_owned=Mock())

    def exists(self, _uri, _ctx) -> bool:
        return False

    @contextmanager
    def session_mutation_lock(self, _uri, _ctx):
        self.lock_calls += 1
        yield self._guard


def _guarded_service(session_id: str, *, post_commit_drain: bool = False, role: Role = Role.MEMBER, guard=None):
    service = MemoryService(config=OgMemConfig(code_retrieval_enabled=False, session_state_bridge_enabled=False), defer_start=True)
    fs, mgr = _FakeLockFS(post_commit_drain=post_commit_drain, guard=guard), service.get_session_manager()
    service._get_context_fs, mgr._get_context_fs = (lambda: fs), (lambda: fs)
    mgr.save_session_state, service._load_extraction_recovery_before_accumulation = Mock(return_value=True), Mock()
    return SimpleNamespace(service=service, fs=fs, mgr=mgr, ctx=RequestContext("acct", "user", "agent", session_id, "trace", role=role))


@pytest.mark.parametrize("method_name,args,check", [
    ("compose", ({"session_id": "sess-skip", "code_memory_only": True, "messages": []},), lambda r, a: r["stats"]["code_memory_only"]["effective"] is True and "sessionId" not in a[0]),
    ("after_turn", ({"session_id": "sess-skip", "messages": []},), lambda r, _a: r["ok"] is True),
    ("ingest", ({"session_id": "sess-skip", "messages": []},), lambda r, _a: r["ingested"] is True),
    ("govern_first_view_tool_result", ({"sessionId": "sess-skip", "content": []},), lambda r, _a: r["reason"] == "externalization_disabled"),
    ("dispose", (), lambda r, _a: r["reason"] == "no_session_id"),
    ("dispose", (None,), lambda r, _a: r["reason"] == "no_session_id"),
])
def test_guarded_public_skip_when_policies_bypass_lock(method_name, args, check):
    fx = _guarded_service("sess-skip")
    result = getattr(fx.service, method_name)(*args)
    assert type(result) is dict and check(result, args) and fx.fs.lock_calls == 0 and fx.mgr.save_session_state.call_count == 0


def test_compose_code_memory_only_invalid_type_fails_before_guard():
    fx = _guarded_service("sess-code-invalid")
    with pytest.raises(ValidationError, match="code_memory_only"):
        fx.service.compose({"code_memory_only": "yes", "messages": []})
    assert fx.fs.lock_calls == 0 and fx.mgr.save_session_state.call_count == 0


@pytest.mark.parametrize("method_name", [
    "add_session_message", "delete_session", "govern_first_view_tool_result", "compact", "prepare_compaction",
])
def test_guarded_public_methods_require_params_before_lock(method_name):
    fx = _guarded_service("sess-missing-params")
    with pytest.raises(TypeError):
        getattr(fx.service, method_name)()
    assert fx.fs.lock_calls == 0 and fx.mgr.save_session_state.call_count == 0


def test_add_session_message_guard_saves_and_drains():
    fx = _guarded_service("sess-add", post_commit_drain=True)
    fx.service.drain_outbox_sync = Mock(return_value={"processed": 1, "succeeded": 1, "failed": 0})
    result = fx.service.add_session_message({"sessionId": "sess-add", "role": "user", "content": "hi", "_ctx": fx.ctx})
    assert type(result) is dict and result["ok"] is True and bool(result["message_id"])
    assert fx.fs.lock_calls == 1 and fx.mgr.save_session_state.call_count == 1 and fx.service.drain_outbox_sync.call_count == 1
    assert fx.service._load_extraction_recovery_before_accumulation.call_args_list.count(call("sess-add", fx.ctx, force_reload=True)) == 1


def test_commit_session_buffer_guard_forces_wait_without_drain():
    fx = _guarded_service("sess-commit")
    fx.service.drain_outbox_sync = Mock(return_value={"processed": 1, "succeeded": 1, "failed": 0})
    fx.mgr.commit = Mock(return_value={"ok": True, "committed": True})
    result = fx.service.commit_session_buffer({"sessionId": "sess-commit", "wait": False, "_ctx": fx.ctx})
    assert type(result) is dict and result["ok"] is True and result["committed"] is True
    assert fx.mgr.commit.call_args.kwargs["wait"] is True and fx.fs.lock_calls == 1
    assert fx.mgr.save_session_state.call_count == 1 and fx.service.drain_outbox_sync.call_count == 0
    assert fx.service._load_extraction_recovery_before_accumulation.call_args_list.count(call("sess-commit", fx.ctx, force_reload=True)) == 1


def test_delete_session_guard_skips_refresh_and_save(monkeypatch):
    fx = _guarded_service("sess-delete", role=Role.ADMIN)
    monkeypatch.setattr("service.evidence_lifecycle.EvidenceLifecycle.delete_session", lambda self, _ctx: {"deleted": 0})
    fx.service.drain_outbox_sync, fx.service._get_outbox_store = Mock(), Mock(return_value=None)
    fx.service._get_tool_result_cleanup_store = Mock(return_value=Mock(delete_session_artifacts=Mock(return_value=0)))
    fx.mgr.durable_session_owner = Mock(return_value=None)
    fx.mgr.delete_session_archives, fx.mgr.delete_persisted_session_state = Mock(return_value=0), Mock(return_value=0)
    result = fx.service.delete_session({"sessionId": "sess-delete", "_ctx": fx.ctx})
    assert type(result) is dict and result["ok"] is True and fx.mgr.delete_persisted_session_state.call_count == 1
    assert fx.fs.lock_calls == 1 and fx.service._load_extraction_recovery_before_accumulation.call_count == 0
    assert fx.mgr.save_session_state.call_count == 0 and fx.service.drain_outbox_sync.call_count == 0


def test_dispose_guard_refreshes_without_saving_state():
    fx = _guarded_service("sess-dispose")
    fx.service.drain_outbox_sync = Mock()
    result = fx.service.dispose({"session_id": "sess-dispose", "_ctx": fx.ctx})
    assert type(result) is dict and result["disposed"] is True and fx.fs.lock_calls == 1
    assert fx.mgr.save_session_state.call_count == 0 and fx.service.drain_outbox_sync.call_count == 0
    assert fx.service._load_extraction_recovery_before_accumulation.call_args_list.count(call("sess-dispose", fx.ctx, force_reload=True)) == 1


@pytest.mark.parametrize("params,retry_running,expected_wait", [
    ({"messages": [{}], "clientRequestId": "request"}, False, True),
    ({"messages": [{}], "wait": True}, False, True),
    ({"messages": [{}]}, False, False),
    ({"messages": [{}], "clientRequestId": "request"}, True, False),
])
def test_synchronous_after_turn_waits_for_identity_lock_but_retry_worker_does_not(monkeypatch, params, retry_running, expected_wait):
    guard = Mock(wait_for_identity_lock=False, post_commit_drain=False, identity_lock=Mock())
    fx, observed = _guarded_service("session", guard=guard), []
    monkeypatch.setattr(extraction_retry, "background_retry_running", lambda: retry_running)
    fx.service._after_turn = Mock(side_effect=lambda _p: observed.append(guard.wait_for_identity_lock) or {"ok": True})
    result = fx.service.after_turn({**params, "sessionId": fx.ctx.session_id, "_ctx": fx.ctx})
    assert result["ok"] is True and observed == [expected_wait] and guard.wait_for_identity_lock is expected_wait
