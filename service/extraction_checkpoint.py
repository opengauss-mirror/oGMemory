# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# oGMemory is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Durable source batches and accepted candidates for extraction recovery."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import threading
import time
from contextlib import ExitStack, contextmanager, nullcontext
from copy import deepcopy
from dataclasses import asdict, replace

from commit.outbox_scope import current_outbox_events, restore_outbox_events
from commit.write_receipts import operation_digest
from core.models import CandidateMemory, ContextNode
from core.model_stage import stage_digest
from core.write_contract import OUTCOMES_KEY, merge_source_outcome, store_outcome
from extraction.incremental_edit import INCREMENTAL_REPLAY_KEY
from service.extraction_receipts import compact_plans

EXTENSION_KEY = "memory_extraction_recovery"
AGENT_TURN_PROJECTION_BARRIER = "agent_turn_projection_barrier"
logger = logging.getLogger(__name__)


class RecoveryNeedsConfirmationError(RuntimeError):
    """No durable evidence distinguishes an uncommitted write from deletion."""


class RecoveryPersistenceError(RuntimeError):
    """A checkpoint was not durably acknowledged; no new write is allowed."""


def recovery_owner(ctx):
    return {"account_id": ctx.account_id, "user_id": ctx.user_id,
            "agent_id": ctx.agent_id, "session_id": ctx.session_id}


def request_message_id(ctx, request_id, index):
    payload = {"owner": recovery_owner(ctx), "request_id": request_id, "index": index}
    return "msg_request_" + hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def frozen_extraction_config(batch):
    return batch.get("extraction_config", {"engine": "llm"})


def checkpoint_extraction_config(checkpoint):
    return frozen_extraction_config(checkpoint.journal.batch)


def _replay_digest(candidate):
    steps = (candidate.metadata or {}).get(INCREMENTAL_REPLAY_KEY)
    return stage_digest(steps) if steps is not None else None


class ExtractionBatchJournal:
    @classmethod
    def resume(cls, manager, buffer, ctx):
        extension = buffer.runtime_extensions.get(EXTENSION_KEY, {})
        batch = extension.get("batch")
        if (extension.get("version") != 1 or not isinstance(batch, dict)
                or batch.get("owner") != recovery_owner(ctx)):
            raise RecoveryNeedsConfirmationError("invalid pending extraction owner or format")
        journal = cls.__new__(cls)
        journal.manager, journal.buffer, journal.ctx = manager, buffer, ctx
        journal._archive_id = batch["archive_id"]
        restore_outbox_events(batch, ctx.account_id)
        journal._stage_owner = threading.get_ident()
        journal._verified_stage_results = set()
        journal.publication_scope = nullcontext
        journal._publication_local = threading.local()
        return journal

    def __init__(self, manager, buffer, ctx, snapshot, *, archive_id,
                 messages, session_time, session_summary, tool_stats_text, client_request_id="",
                 request_messages=None, lifecycle=None, request_source_ids=None, extraction_config=None,
                 agent_async=False, ready_at_ms=None):
        self.manager, self.buffer, self.ctx = manager, buffer, ctx
        self._stage_owner = threading.get_ident()
        self._verified_stage_results = set()
        self.publication_scope = nullcontext
        self._publication_local = threading.local()
        extension = buffer.runtime_extensions.get(EXTENSION_KEY, {})
        batch = extension.get("batch")
        if batch is not None:
            if (extension.get("version") != 1 or not isinstance(batch, dict)
                    or batch.get("owner") != recovery_owner(ctx)):
                raise RecoveryNeedsConfirmationError("pending extraction batch has a different owner or format")
            actual = [asdict(message) for message in snapshot]
            if actual != batch.get("snapshot"):
                raise RecoveryNeedsConfirmationError("pending extraction source snapshot changed")
            stored_lifecycle = batch.get("lifecycle")
            if ("lifecycle" in batch and (not isinstance(stored_lifecycle, dict)
                    or stored_lifecycle.get("kind") not in {"compaction", "dispose"})):
                raise RecoveryNeedsConfirmationError("pending extraction lifecycle is invalid")
            if ((stored_lifecycle or {}).get("kind") != (lifecycle or {}).get("kind")):
                raise RecoveryNeedsConfirmationError("pending extraction batch belongs to another lifecycle")
        else:
            batch = {"owner": recovery_owner(ctx), "archive_id": archive_id,
                     "client_request_id": client_request_id,
                     "request_messages": deepcopy(request_messages or []),
                     "request_source_ids": list(request_source_ids) if request_source_ids is not None else [message.id for message in snapshot],
                     "message_ids": [message.id for message in snapshot],
                     "snapshot": [asdict(message) for message in snapshot],
                     "messages": deepcopy(messages),
                     "session_time": session_time.isoformat() if hasattr(session_time, "isoformat") else session_time,
                     "session_summary": session_summary, "tool_stats_text": tool_stats_text,
                     "chunks": None, "slots": {}, "outbox_tracking_version": 1,
                     "outbox_events": []}
            if extraction_config is not None:
                batch["extraction_config"] = deepcopy(extraction_config)
                if extraction_config.get("engine") == "deterministic":
                    from service.evidence_store import snapshot_messages
                    batch["messages"] = snapshot_messages(snapshot, ctx, manager._get_context_fs())
            if lifecycle is not None:
                batch["lifecycle"] = deepcopy(lifecycle)
            if agent_async:
                batch["agent_async"] = True
                if ready_at_ms is not None:
                    batch["ready_at_ms"] = ready_at_ms
            self._replace(batch)
        self._archive_id = batch["archive_id"]
        restore_outbox_events(batch, ctx.account_id)

    @property
    def extraction_engine(self):
        return frozen_extraction_config(self.batch).get("engine", "llm")

    @property
    def fast_extraction(self):
        config = frozen_extraction_config(self.batch)
        return config.get("engine") == "llm" and config.get("mode") == "fast"

    @property
    def batch(self):
        batch = self.buffer.runtime_extensions.get(EXTENSION_KEY, {}).get("batch")
        if (not isinstance(batch, dict) or batch.get("archive_id") != self._archive_id
                or batch.get("owner") != recovery_owner(self.ctx)):
            raise RecoveryNeedsConfirmationError("pending extraction batch changed or completed")
        return batch

    def _replace(self, batch, *, capture_events=True):
        with self.buffer.session_state_save_lock:
            if batch is not None and capture_events:
                batch = dict(batch)
                references = [tuple(item) for item in batch.get("outbox_events", [])]
                current = current_outbox_events(self.ctx.account_id)
                if current is None:
                    batch.pop("outbox_tracking_version", None)
                references.extend(current or [])
                batch["outbox_events"] = [list(item) for item in dict.fromkeys(references)]
            with self.buffer.extraction_lock:
                prior = self.buffer.runtime_extensions.get(EXTENSION_KEY)
                if batch is None:
                    self.buffer.runtime_extensions.pop(EXTENSION_KEY, None)
                else:
                    self.buffer.runtime_extensions[EXTENSION_KEY] = {"version": 1, "batch": deepcopy(batch)}
            if not self.manager.save_session_state(self.buffer.session_id, self.ctx):
                with self.buffer.extraction_lock:
                    if prior is None:
                        self.buffer.runtime_extensions.pop(EXTENSION_KEY, None)
                    else:
                        self.buffer.runtime_extensions[EXTENSION_KEY] = prior
                raise RecoveryPersistenceError("extraction checkpoint could not be saved")

    def _active_lease_remaining(self, *, lease_token=None):
        with self.buffer.session_state_save_lock:
            try:
                task = self.batch.get("retry_task")
            except RecoveryNeedsConfirmationError:
                return 0.0
            if not isinstance(task, dict) or task.get("status") != "running":
                return 0.0
            current_token = task.get("lease_token")
            if not isinstance(current_token, str) or not current_token:
                return 0.0
            if lease_token is not None and current_token != lease_token:
                return 0.0
            lease_until = task.get("lease_until")
            if type(lease_until) not in (int, float) or not math.isfinite(lease_until):
                return 0.0
            return max(0.0, lease_until - time.time())

    @contextmanager
    def acquire_publication_scope(self, scope=None, *, lease_token=None, stop_event=None):
        """Enter the publication lock, retrying settled AGFS conflicts while the lease holds."""
        target = self.publication_scope if scope is None else scope
        if scope is None and getattr(target, "_retries_settled_agfs_lock", False):
            with target():
                yield
            return
        from core.operation_deadline import current_deadline
        from fs.sql_adapter.session_mutation import SessionMutationBusyError

        if getattr(self._publication_local, "active", False):
            with target():
                yield
            return

        def stopped():
            return stop_event is not None and stop_event.is_set()

        def retry_budget():
            if stopped():
                return 0.0
            remaining = self._active_lease_remaining(lease_token=lease_token)
            if remaining <= 0:
                return 0.0
            deadline = current_deadline()
            return remaining if deadline is None else min(remaining, max(0.0, deadline - time.monotonic()))

        attempts = 0
        while True:
            if stopped():
                raise SessionMutationBusyError("publication lock aborted because worker is stopping")
            started = time.monotonic()
            with ExitStack() as stack:
                try:
                    stack.enter_context(target())
                except SessionMutationBusyError as exc:
                    if getattr(exc, "agfs_rejection_settled", False) is not True:
                        raise
                    budget = retry_budget()
                    if budget <= 0:
                        raise
                    attempts += 1
                    logger.debug(
                        "Retrying publication lock after settled AGFS conflict "
                        "session=%s archive=%s attempt=%d budget_s=%.2f",
                        self.ctx.session_id, self._archive_id, attempts, budget,
                    )
                    pause = min(max(0.0, 0.05 - (time.monotonic() - started)), budget)
                    if pause > 0:
                        if stop_event is not None:
                            if stop_event.wait(pause):
                                raise
                        else:
                            time.sleep(pause)
                    if retry_budget() <= 0:
                        raise
                    continue
                if stopped():
                    raise SessionMutationBusyError("publication lock aborted because worker is stopping")
                if attempts and retry_budget() <= 0:
                    raise SessionMutationBusyError("publication lock retry expired before publication")
                self._publication_local.active = True
                try:
                    yield
                finally:
                    self._publication_local.active = False
                return

    def mutate(self, update, *, capture_events=True):
        with self.acquire_publication_scope():
            with self.buffer.session_state_save_lock:
                batch = deepcopy(self.batch)
                update(batch)
                self._replace(batch, capture_events=capture_events)

    def chunks(self, factory):
        chunks = self.batch.get("chunks")
        if chunks is None:
            chunks = factory()
            self.mutate(lambda batch: batch.update(chunks=deepcopy(chunks)))
        return deepcopy(chunks)

    def checkpoint(self, slot):
        return CandidateCheckpoint(self, str(slot))

    def _stage_fs(self):
        if threading.get_ident() != self._stage_owner:
            raise RecoveryPersistenceError("stage persistence requires its owning thread")
        fs = self.manager._get_context_fs()
        self.manager._require_sql_mutation(self.ctx, fs)
        return fs

    def _stage_uri(self, name, input_digest, output_digest):
        identity = stage_digest({"owner": recovery_owner(self.ctx), "archive_id": self._archive_id,
                                 "stage": name, "input": input_digest, "output": output_digest})
        return f"ctx://{self.ctx.account_id}/sessions/{self.ctx.session_id}/stage_results/{identity}"

    def load_stage(self, name, inputs):
        input_digest = stage_digest(inputs)
        if input_digest not in self.batch.get("stage_results", {}).get(name, {}):
            return None
        from core.errors import NodeNotFoundError
        with self.acquire_publication_scope():
            record = self.batch.get("stage_results", {}).get(name, {}).get(input_digest)
            if record is None:
                return None
            if (record.get("version") != 1 or record.get("status") != "complete"
                    or record.get("input_sha256") != input_digest
                    or record.get("uri") != self._stage_uri(name, input_digest, record.get("output_sha256"))):
                raise RecoveryNeedsConfirmationError("model stage reference requires verification")
            try:
                node = self._stage_fs().read_node(record["uri"], self.ctx)
            except (NodeNotFoundError, FileNotFoundError):
                self._verified_stage_results.discard((name, input_digest, record["output_sha256"]))
                return None
        try:
            saved = json.loads(node.content)
            if (saved["version"] != 1 or saved["owner"] != recovery_owner(self.ctx)
                    or saved["archive_id"] != self._archive_id or saved["stage"] != name
                    or saved["input_sha256"] != input_digest
                    or stage_digest(saved["result"]) != record["output_sha256"]):
                raise ValueError("stage identity changed")
            self._verified_stage_results.add((name, input_digest, record["output_sha256"]))
            return saved["result"]
        except (KeyError, TypeError, ValueError) as exc:
            raise RecoveryNeedsConfirmationError("model stage result requires verification") from exc

    def has_stage(self, name):
        return bool(self.batch.get("stage_results", {}).get(name))

    def save_stage(self, name, inputs, result):
        """Persist one immutable result and keep a compact reference in the batch."""
        input_digest, output_digest = stage_digest(inputs), stage_digest(result)
        identity = (name, input_digest, output_digest)
        if threading.get_ident() != self._stage_owner:
            raise RecoveryPersistenceError("stage persistence requires its owning thread")
        if identity in self._verified_stage_results:
            return
        uri = self._stage_uri(name, input_digest, output_digest)
        saved = {"version": 1, "owner": recovery_owner(self.ctx), "archive_id": self._archive_id,
                 "stage": name, "input_sha256": input_digest, "result": result}
        node = ContextNode(uri=uri, context_type="RESOURCE", category="stage_result", level=0,
                           owner_space=f"user:{self.ctx.user_id}", abstract="Prepared model stage",
                           overview="Prepared model stage", content=json.dumps(saved, ensure_ascii=False,
                                                                              separators=(",", ":")),
                           metadata={"session_id": self.ctx.session_id, "owner_user_id": self.ctx.user_id,
                                     "owner_agent_id": self.ctx.agent_id, "archive_id": self._archive_id})
        def update(batch):
            batch.setdefault("stage_results", {}).setdefault(name, {})[input_digest] = {
                "version": 1, "status": "complete", "input_sha256": input_digest,
                "output_sha256": output_digest, "uri": uri}
            uris = batch.setdefault("stage_result_uris", [])
            if uri not in uris:
                uris.append(uri)
        with self.acquire_publication_scope():
            self._stage_fs().write_node(node, self.ctx)
            self.mutate(update)
        self._verified_stage_results.add(identity)

    def _release_stage_results(self, uris):
        from core.errors import NodeNotFoundError
        if not uris:
            return
        fs = self._stage_fs()
        prefix = f"ctx://{self.ctx.account_id}/sessions/{self.ctx.session_id}/stage_results/"
        for uri in uris:
            if (not isinstance(uri, str) or not uri.startswith(prefix)
                    or len(uri[len(prefix):]) != 64
                    or any(char not in "0123456789abcdef" for char in uri[len(prefix):])):
                logger.warning("stage cleanup requires an owned artifact reference")
                continue
            try:
                fs.delete_node(uri, self.ctx)
            except (NodeNotFoundError, FileNotFoundError):
                pass
            except Exception as exc:
                logger.warning("completed stage cleanup deferred: uri=%s error=%s", uri, type(exc).__name__)

    def has_retryable_write_failure(self):
        with self.buffer.session_state_save_lock:
            statuses = {operation.get("status")
                        for slot in self.batch["slots"].values()
                        for operation in slot["operations"].values()}
            return ("rejected_before_write" in statuses
                    and statuses <= {"complete", "rejected_before_write"})

    def unresolved_node_failures(self):
        pending = {}
        for record in self.batch["slots"].values():
            parent = record.get("partial_parent")
            if parent is not None and parent not in self.batch["slots"]:
                pending[parent] = record["node_failures"]
        result = []
        for slot, failures in pending.items():
            drafts = self.checkpoint(slot).load_drafts() or []
            for failure in failures:
                result.append({"slot": slot, **deepcopy(failure), "drafts": [
                    {"id": index, "category": drafts[index].category,
                     "routing_key": drafts[index].routing_key, "object_name": drafts[index].object_name}
                    for index in failure["draft_ids"] if 0 <= index < len(drafts)]})
        return result

    def finish(self, *, reset_window_state=False, outcome=None, resolve_outcome=None,
               current_request_id="", current_source_ids=()):
        """Clear source claim, pending drafts and request ID in one durable state."""
        with self.buffer.session_state_save_lock:
            with self.buffer.extraction_lock:
                batch = self.batch
                stage_uris = list(batch.get("stage_result_uris", []))
                rollback = self.buffer.capture_rollback_state()
                old_completed = list(self.buffer.completed_request_ids)
                old_extension = self.buffer.runtime_extensions[EXTENSION_KEY]
                old_outcomes = deepcopy(self.buffer.runtime_extensions.get(OUTCOMES_KEY))
                old_barrier = self.buffer.runtime_extensions.get(AGENT_TURN_PROJECTION_BARRIER)
                client_request_id = batch.get("client_request_id", "")
                receipt = deepcopy(outcome or {})
                receipt["plans"] = compact_plans(
                    operation["plan"] for name, slot in batch["slots"].items()
                    if not name.startswith("raw:")
                    for operation in slot.get("operations", {}).values()
                    if operation.get("status") == "complete" and operation.get("plan"))
                references = [tuple(item) for item in batch.get("outbox_events", [])]
                references.extend(current_outbox_events(self.ctx.account_id) or [])
                receipt.update(request_id=client_request_id, archive_id=batch["archive_id"],
                               source_sha256=stage_digest(batch["messages"]),
                               outbox_events=[list(item) for item in dict.fromkeys(references)],
                               outbox_tracking_complete=batch.get("outbox_tracking_version") == 1)
                if batch.get("agent_async") and (receipt["outbox_events"] or not receipt["outbox_tracking_complete"]):
                    self.buffer.runtime_extensions[AGENT_TURN_PROJECTION_BARRIER] = {
                        "archive_id": batch["archive_id"],
                        "event_refs": receipt["outbox_events"],
                        "outbox_tracking_complete": receipt["outbox_tracking_complete"],
                    }
                receipt.setdefault("source_status", "ARCHIVED")
                if batch.get("lifecycle", {}).get("source_digest"):
                    receipt["source_snapshot_sha256"] = batch["lifecycle"]["source_digest"]
                receipt.setdefault("semantic_status", "UNKNOWN")
                receipt.setdefault("projection_status", "UNKNOWN")
                receipt.setdefault("request_status", "PROJECTING")
                batch_ids = set(batch["message_ids"])
                self.buffer.remove_messages_by_id(batch_ids)
                if (batch.get("lifecycle", {}).get("kind") == "compaction"
                        and self.buffer.compaction_prepare_archive_id == batch["archive_id"]):
                    self.buffer.compaction_prepare_archive_id = ""
                if reset_window_state and not self.buffer.messages:
                    from session.models import SessionWindowState
                    self.buffer.window_state = SessionWindowState()
                if client_request_id:
                    self.buffer.mark_request_completed(client_request_id)
                pending_receipts = dict(self.buffer.runtime_extensions.get(OUTCOMES_KEY, {}).get("entries", {}))
                batch_receipt = receipt
                if client_request_id not in pending_receipts and client_request_id:
                    pending_receipts[client_request_id] = {"source_status": "BUFFERED",
                        "source_message_ids": batch.get("request_source_ids", batch["message_ids"])}
                if (current_request_id and current_request_id not in pending_receipts
                        and not batch_ids.isdisjoint(current_source_ids)):
                    pending_receipts[current_request_id] = {"source_status": "BUFFERED",
                        "source_message_ids": sorted(current_source_ids)}
                for request_id, pending_receipt in pending_receipts.items():
                    source_ids = set(pending_receipt.get("source_message_ids", []))
                    if (pending_receipt.get("source_status") == "BUFFERED" and source_ids
                            and not batch_ids.isdisjoint(source_ids)) or request_id == client_request_id:
                        merged = merge_source_outcome(pending_receipt, {**batch_receipt, "request_id": request_id}, batch["message_ids"])
                        merged["plans"] = compact_plans(pending_receipt.get("plans", []) + batch_receipt["plans"])
                        if request_id == current_request_id and request_id != client_request_id:
                            self.buffer.mark_request_completed(request_id)
                        merged = store_outcome(self.buffer, request_id, merged,
                                               resolve_outcome=resolve_outcome)
                        if request_id == client_request_id:
                            receipt = merged
                self.buffer.runtime_extensions.pop(EXTENSION_KEY)
            if not self.manager.save_session_state(self.buffer.session_id, self.ctx):
                with self.buffer.extraction_lock:
                    self.buffer.restore_rollback_state(rollback)
                    self.buffer.completed_request_ids = old_completed
                    self.buffer.runtime_extensions[EXTENSION_KEY] = old_extension
                    if old_outcomes is None:
                        self.buffer.runtime_extensions.pop(OUTCOMES_KEY, None)
                    else:
                        self.buffer.runtime_extensions[OUTCOMES_KEY] = old_outcomes
                    if old_barrier is None:
                        self.buffer.runtime_extensions.pop(AGENT_TURN_PROJECTION_BARRIER, None)
                    else:
                        self.buffer.runtime_extensions[AGENT_TURN_PROJECTION_BARRIER] = old_barrier
                raise RecoveryPersistenceError("completed extraction checkpoint could not be saved")
            self._release_stage_results(stage_uris)
            return receipt


class CandidateCheckpoint:
    def __init__(self, journal, slot):
        self.journal, self.slot = journal, slot

    def load_stage(self, name, inputs):
        return self.journal.load_stage(f"slot:{self.slot}/{name}", inputs)

    def has_stage(self, name):
        return self.journal.has_stage(f"slot:{self.slot}/{name}")

    def save_stage(self, name, inputs, result):
        return self.journal.save_stage(f"slot:{self.slot}/{name}", inputs, result)

    def invalidate_unaccepted_preparation(self):
        """Prepare this slot again after its generated identity needs correction."""
        partial = bool(self.partial_checkpoints())
        prefix = f"slot:{self.slot}/" + ("node_processing" if partial else "")

        def invalidate(batch):
            if self.slot in batch["slots"]:
                raise RecoveryNeedsConfirmationError("identity correction requires an unaccepted slot")
            stages = batch.get("stage_results", {})
            for name in list(stages):
                if name.startswith(prefix):
                    del stages[name]
            if not partial:
                batch.get("node_drafts", {}).pop(self.slot, None)

        self.journal.mutate(invalidate)
        self.journal._verified_stage_results = {
            identity for identity in self.journal._verified_stage_results
            if not identity[0].startswith(prefix)}

    @property
    def record(self):
        return self.journal.batch["slots"].get(self.slot)

    def load(self):
        record = self.record
        if record is None:
            return None
        try:
            candidates = [CandidateMemory(**value) for value in record["candidates"]]
            replay_digests = record.get("replay_digests")
            if "replay_digests" in record and (
                not isinstance(replay_digests, list) or len(replay_digests) != len(candidates)
            ):
                raise ValueError("accepted replay checksums are invalid")
            for index, candidate in enumerate(candidates):
                revision = record.get("revisions", {}).get(str(index), 0)
                suffix = f":revision:{revision}" if revision else ""
                expected = hashlib.sha256(
                    f"{self.journal.batch['archive_id']}:{self.slot}:{index}{suffix}".encode()).hexdigest()
                identity_version = record.get("operation_id_versions", {}).get(
                    str(index), record.get("operation_id_version", 1))
                if identity_version == 2:
                    expected = "receipt-v2:" + expected
                elif identity_version != 1:
                    raise ValueError("operation identity version is unsupported")
                if candidate.write_operation_id != expected:
                    raise ValueError("operation identity changed")
                if operation_digest(candidate, self.journal.ctx) != record["candidate_digests"][index]:
                    raise ValueError("accepted operation payload changed")
                if replay_digests is None:
                    if INCREMENTAL_REPLAY_KEY in (candidate.metadata or {}):
                        metadata = dict(candidate.metadata)
                        metadata.pop(INCREMENTAL_REPLAY_KEY)
                        candidates[index] = replace(candidate, metadata=metadata)
                elif _replay_digest(candidate) != replay_digests[index]:
                    raise ValueError("accepted replay payload changed")
            return candidates, record["extracted"], record["filtered"]
        except (IndexError, KeyError, TypeError, ValueError) as exc:
            raise RecoveryNeedsConfirmationError("accepted extraction checkpoint is invalid") from exc

    def accept(self, candidates, extracted, filtered, *, partial_parent=None,
               node_failures=(), deferred_items=(), others_complete=False):
        if self.record is not None:
            raise RecoveryNeedsConfirmationError("accepted extraction candidates cannot be replaced")
        batch = self.journal.batch
        accepted = [replace(candidate, write_operation_id="receipt-v2:" + hashlib.sha256(
            f"{batch['archive_id']}:{self.slot}:{index}".encode()).hexdigest())
                    for index, candidate in enumerate(candidates)]
        record = {"candidates": [asdict(candidate) for candidate in accepted],
                  "candidate_digests": [operation_digest(candidate, self.journal.ctx) for candidate in accepted],
                  "replay_digests": [_replay_digest(candidate) for candidate in accepted],
                  "extracted": extracted, "filtered": filtered, "operations": {},
                  "operation_id_version": 2, "relation_tracking": True}
        if node_failures or partial_parent is not None:
            record["node_failures"] = deepcopy(node_failures)
        if deferred_items:
            record["deferred_items"] = deepcopy(deferred_items)
        if partial_parent is not None:
            record.update(partial_parent=partial_parent, others_complete=others_complete)
        self.journal.mutate(lambda value: value["slots"].update({self.slot: record}))
        return accepted

    def partial_checkpoints(self):
        return [self.journal.checkpoint(slot) for slot, record in self.journal.batch["slots"].items()
                if record.get("partial_parent") == self.slot]

    def accept_partial(self, candidates, extracted, filtered, failures, *, others_complete):
        previous = self.partial_checkpoints()
        checkpoint = self.journal.checkpoint(f"{self.slot}/partial:{len(previous)}")
        checkpoint.accept(candidates, 0 if previous else extracted, 0 if previous else filtered,
                          partial_parent=self.slot, node_failures=failures,
                          others_complete=others_complete)
        return checkpoint

    def restore_relation_tracking(self):
        record = self.record
        if ("relation_tracking" not in record and record["operations"]
                and len(record["operations"]) == len(record["candidates"])
                and self.journal.batch.get("outbox_tracking_version") == 1):
            self.journal.mutate(lambda batch: batch.update(outbox_tracking_version=0))

    def begin_relation_write(self):
        if self.journal.batch.get("outbox_tracking_version") != 1:
            return False
        self.journal.mutate(lambda batch: batch.update(outbox_tracking_version=0))
        return True

    def complete_relation_write(self):
        self.journal.mutate(lambda batch: batch.update(outbox_tracking_version=1))

    def load_drafts(self):
        slot = (self.record or {}).get("partial_parent", self.slot)
        record = self.journal.batch.get("node_drafts", {}).get(slot)
        return [CandidateMemory(**c) for c in record["candidates"]] if record else None

    def draft_source(self):
        slot = (self.record or {}).get("partial_parent", self.slot)
        return self.journal.batch.get("node_drafts", {}).get(slot, {}).get("messages", [])

    def save_drafts(self, candidates, messages):
        record = {"candidates": [asdict(c) for c in candidates], "messages": messages}
        self.journal.mutate(lambda batch: batch.setdefault("node_drafts", {}).update({self.slot: record}))

    def reprocessing_drafts(self, candidate):
        """Replay the contributing source spans against a refreshed target snapshot."""
        if not candidate.node_draft_indices:
            return [replace(candidate, target_uri="", expected_version=None, write_operation_id="")]
        saved = self.load_drafts() or []
        if any(type(i) is not int or not 0 <= i < len(saved) for i in candidate.node_draft_indices):
            raise RecoveryNeedsConfirmationError("node draft checkpoint references are invalid")
        return [replace(saved[i], target_uri=candidate.target_uri, expected_version=None,
                        verified_routing_aliases=list(dict.fromkeys([
                            *saved[i].verified_routing_aliases, *candidate.verified_routing_aliases])),
                        verified_object_aliases=list(dict.fromkeys([
                            *saved[i].verified_object_aliases, *candidate.verified_object_aliases])))
                for i in candidate.node_draft_indices]

    def revise_unwritten(self, index, candidate):
        if self._operation(index).get("status") != "rejected_before_write":
            raise RecoveryNeedsConfirmationError("node revision requires confirmed pre-write rejection")
        revision = self.record.get("revisions", {}).get(str(index), 0) + 1
        identity = f"{self.journal.batch['archive_id']}:{self.slot}:{index}:revision:{revision}"
        candidate = replace(candidate, write_operation_id="receipt-v2:" + hashlib.sha256(identity.encode()).hexdigest())
        def revise(batch):
            record = batch["slots"][self.slot]
            record.setdefault("revision_history", []).append({"index": index,
                "candidate": record["candidates"][index], "operation": record["operations"][str(index)]})
            record.setdefault("revisions", {})[str(index)] = revision
            record.setdefault("operation_id_versions", {})[str(index)] = 2
            record["candidates"][index] = asdict(candidate)
            record["candidate_digests"][index] = operation_digest(candidate, self.journal.ctx)
            if "replay_digests" in record:
                record["replay_digests"][index] = _replay_digest(candidate)
            record["operations"].pop(str(index))
        self.journal.mutate(revise)
        return candidate

    def _operation(self, index):
        return self.record["operations"].get(str(index), {})

    def completed(self, index):
        operation = self._operation(index)
        return deepcopy(operation["plan"]) if operation.get("status") == "complete" else None

    def outcome_uncertain(self, index):
        return self._operation(index).get("status") == "writing"

    def _set_operation(self, index, operation):
        self.journal.mutate(lambda batch: batch["slots"][self.slot]["operations"].update(
            {str(index): operation}))

    def begin(self, index):
        self._set_operation(index, {"status": "writing"})

    def reject(self, index, error):
        self._set_operation(index, {"status": "rejected_before_write", "error": error})

    def complete(self, index, plan):
        # Recovery needs the acknowledged action and target, not another copy of
        # full memory bodies and accumulated identity metadata in session state.
        saved = {"action": plan.action, "target_uri": plan.target_uri,
                 "merged_fields": {key: deepcopy(plan.merged_fields[key])
                                   for key in ("status", "outbox_events", "projection_evidence_known", "fast_failure")
                                   if key in plan.merged_fields}, "relation_edges": []}
        if plan.merged_fields.get("projection_evidence_known") is False:
            self.journal.mutate(lambda batch: batch.update(outbox_tracking_version=0))
        self._set_operation(index, {"status": "complete", "plan": saved})
