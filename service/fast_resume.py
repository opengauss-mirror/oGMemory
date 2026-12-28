"""Recovery receipts for interrupted, directly submitted Fast batches."""

import json
from threading import RLock
from uuid import uuid4

from core.errors import ExtractionIncompleteError, NodeNotFoundError
from core.model_stage import stage_digest
from core.models import ContextNode
from core.operation_deadline import write_outcome_confirmation
from service.extraction_checkpoint import recovery_owner
from session.session_state import SessionState

_local_lock = RLock()


def accumulate_commit_writes(total, result):
    for key in ("candidates_extracted", "candidates_filtered", "writes_completed", "writes_skipped", "writes_failed"):
        total[key] += result.get(key, 0)
    total["plans"].extend(result.get("plans", []))


class FastCommitInterrupted(ExtractionIncompleteError):
    def __init__(self, message, receipt):
        self.progress = receipt.status()
        super().__init__(f"{message} (Fast resume_id={receipt.id}, completed_parts={receipt.next_part})")


class FastPartRejected(Exception):
    def __init__(self, message, completed_plans):
        super().__init__(message)
        self.completed_plans = completed_plans
        self.pending = None


class FastCommitReceipt:
    def __init__(self, fs, ctx, resume_id=None):
        self.fs, self.ctx = fs, ctx
        self.id = resume_id or uuid4().hex
        self.owner = recovery_owner(ctx)
        digest = stage_digest(["direct_fast_commit", self.owner, self.id])
        self.uri = f"ctx://{ctx.account_id}/sessions/{ctx.session_id}/stage_results/{digest}"
        self.deferred_part = None
        self.journal = False
        self.cursor_recovered = False
        self.replacement = None
        self.next_part = 0
        self.state = "ready"
        self.bounds = self.signature = self.result = self.session_time = self.pending = None

    def lock(self):
        for name in ("session_recovery_lock", "session_mutation_lock"):
            if callable(getattr(type(self.fs), name, None)):
                state = SessionState.state_uri(self.ctx.account_id, self.ctx.session_id)
                return getattr(self.fs, name)(state, self.ctx)
        return _local_lock

    def load(self):
        data = json.loads(self.fs.read_node(self.uri, self.ctx).content)
        if data["owner"] != self.owner or data["resume_id"] != self.id:
            raise ValueError("Fast recovery receipt owner or identity changed")
        self.journal = data.get("journal_version") == 2
        base = self._read("base") if self.journal else data
        self.bounds, self.signature, self.result = base["bounds"], base["signature"], base["result"]
        self.next_part = base["completed_parts"]
        self.deferred_part = data.get("deferred_part")
        while self.next_part < data["completed_parts"]:
            last = self.next_part + 1 == data["completed_parts"]
            part = self.deferred_part if last and self.deferred_part else self._read(self.next_part)
            self._restore_part(part)
        self.session_time = base.get("session_time")
        self.state, self.pending = data["status"], data.get("pending")
        self.replacement = data.get("replacement")
        if self.replacement:
            self.bounds[self.next_part:self.next_part + 1] = self.replacement
        if self.journal and self.state == "publishing":
            # The part can be durable before its cursor update is acknowledged.
            try:
                committed = self._read(self.next_part)
            except NodeNotFoundError:
                return
            self._restore_part(committed, apply_bounds=False)
            self.cursor_recovered = True
        if self.next_part == len(self.bounds):
            self._finish_result()
            self.state = "completed"

    def _artifact_uri(self, key):
        digest = stage_digest([self.uri, key])
        return self.uri.rsplit("/", 1)[0] + "/" + digest

    def _read(self, key):
        return json.loads(self.fs.read_node(self._artifact_uri(key), self.ctx).content)

    def _restore_part(self, part, *, apply_bounds=True):
        if apply_bounds and part.get("replacement"):
            self.bounds[self.next_part:self.next_part + 1] = part["replacement"]
        self._accumulate(part["result"])
        self.next_part += 1
        self.pending = self.replacement = None
        self.state = "ready"

    def status(self):
        return {"resume_id": self.id, "completed_parts": self.next_part, "total_parts": len(self.bounds),
                "status": self.state, "retryable": self.state == "ready", "result": self.result}

    def _base(self):
        return {**self.status(), "owner": self.owner, "bounds": self.bounds, "signature": self.signature,
                "session_time": self.session_time, "pending": self.pending}

    def _publish(self, data):
        self._write(self.uri, data, {"fast_resume_id": self.id, "fast_status": self.state})

    def start(self):
        self._publish(self._base())

    def _begin_journal(self):
        if not self.journal:
            self._write(self._artifact_uri("base"), self._base())
            self.journal = True

    def save(self, state):
        self._begin_journal()
        if self.deferred_part:
            self._write(self._artifact_uri(self.next_part - 1), self.deferred_part)
            self.deferred_part = None
        self._save_cursor(state)

    def _save_cursor(self, state):
        self.state = state
        self._publish({"journal_version": 2, "owner": self.owner, "resume_id": self.id,
                       "completed_parts": self.next_part, "status": state,
                       "replacement": self.replacement, "pending": self.pending, "deferred_part": self.deferred_part})

    def refine(self, children):
        self._begin_journal()
        self.bounds[self.next_part:self.next_part + 1] = children
        self.replacement = children + (self.replacement or [])[1:]
        self.save("ready")

    def _accumulate(self, result):
        combined = self.result
        accumulate_commit_writes(combined, result)
        for key in ("failed_nodes", "deferred_items"):
            if result.get(key):
                combined.setdefault(key, []).extend(result[key])
        if graph := result.get("graph"):
            totals = combined.setdefault("graph", {})
            for key in ("native_relation_accepted", "relation_persisted"):
                totals[key] = totals.get(key, 0) + graph.get(key, 0)
            totals.setdefault("native_relation_rejections", []).extend(graph["native_relation_rejections"])
            if "persistence_error" in graph:
                totals.update(status=graph["status"], persistence_error=graph["persistence_error"])

    def complete_part(self, result):
        self._begin_journal()
        part = {"replacement": self.replacement, "result": result}
        interrupted = None
        try:
            self._write(self._artifact_uri(self.next_part), part)
        except FastCommitInterrupted as exc:
            # Keep the confirmed result on the cursor until its journal entry is durable.
            interrupted = exc
            self.deferred_part = part
        self._restore_part(part, apply_bounds=False)
        if self.next_part == len(self.bounds):
            self._finish_result()
            self._save_cursor("completed")
        else:
            self._save_cursor("ready")
            if interrupted:
                raise FastCommitInterrupted("Fast result retained in recovery cursor", self) from interrupted

    def _finish_result(self):
        if self.result.get("failed_nodes"):
            self.result.update(degraded=True, fast_partial=self.result["writes_completed"] > 0,
                               recovery_mode="partial", reason="fast extraction partial candidate degradation")

    def _write(self, uri, data, metadata=None):
        node = ContextNode(
            uri=uri, context_type="RESOURCE", category="stage_result", level=0,
            owner_space=self.ctx.user_space_name(), abstract="Fast commit progress", overview="",
            content=json.dumps(data, ensure_ascii=False, separators=(",", ":")),
            metadata={"session_id": self.ctx.session_id, "owner_user_id": self.ctx.user_id,
                      "owner_agent_id": self.ctx.agent_id, **(metadata or {})})
        try:
            with write_outcome_confirmation():
                self.fs.write_node(node, self.ctx)
        except Exception as exc:
            self.state = "unconfirmed"
            raise FastCommitInterrupted(f"Fast receipt persistence was not confirmed: {exc}", self) from exc
