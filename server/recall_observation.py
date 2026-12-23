"""Request-local recall observations. Only hashes and identities cross the storage boundary."""

from __future__ import annotations

import hashlib
import json
import logging
from collections import Counter
from datetime import UTC, datetime
from threading import Lock
from uuid import uuid4

from core.dreaming_evidence import node_created_at
from core.errors import AccessDeniedError
from core.feedback import digest, feedback_scope
from retrieval.evidence_selector import RenderedFragment
from retrieval.identity import canonical_uri, memory_identity, memory_unit_key
from server.feedback import current_host

logger = logging.getLogger(__name__)
missing_manifests = Counter()
_missing_lock = Lock()


def _hash(text):
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def _unit_version(source, item, ctx):
    """Derive generation only from a canonical, individually projected Agent unit."""
    meta = source.metadata or {}
    key = item["unit_key"]
    if (meta.get("agent_memory_version") != 1 or source.category not in ("tool", "experience")
            or source.owner_space != ctx.agent_space_name() or not key or not item["node_created_at"]
            or not item["unit_revision"]):
        return
    fields = meta.get("structured_fields") or {}
    units = fields.get("units", []) if source.category == "tool" else [fields]
    if len(units) != 1 or units[0].get("key") != key:
        return

    def generation(unit):
        return digest(fields.get("tool_name"), {k: v for k, v in unit.items() if k != "grounding"})

    item["content_hash"] = generation(units[0])
    # The last content-changing revision separates A -> B -> A, unlike a hash alone.
    changes = (change for change in reversed(meta.get("agent_memory", {}).get("revisions", []))
               if change.get("key") == key and change.get("action") != "evidence_extend")
    current = next(changes, None)
    if current is None:
        item["content_generation"] = "initial"
    elif (current.get("after") and current.get("revision")
          and generation(current["after"]) == item["content_hash"]):
        item["content_generation"] = str(current["revision"])
        if current["action"] == "correction" and current.get("before"):
            previous = next(changes, None)
            item["previous_content_hash"] = generation(current["before"])
            item["previous_generation"] = str(previous["revision"]) if previous else "initial"
            item["change_type"] = "correction"


def _item(source, rank, body, ranges, kind, *, returned=True, rendered=True):
    meta = source.metadata or {}
    return dict(item_id=uuid4().hex, uri=canonical_uri(source.uri), category=source.category,
                owner_space=source.owner_space, unit_key=memory_unit_key(meta),
                node_created_at=node_created_at(meta), unit_revision=meta.get("unit_revision"),
                agent_memory_version=meta.get("agent_memory_version"),
                rank=rank, selected=True, rendered=rendered, returned=returned,
                body_chars=len(body), fragment_hash=_hash(body), ranges=ranges, render_type=kind, exposure="unknown")


def _delivery(source, ctx, rank, body, ranges, kind, **flags):
    item = _item(source, rank, body, ranges, kind, **flags)
    _unit_version(source, item, ctx)
    if item["returned"] and body:
        if kind == "full_content" and item.get("content_generation"):
            item["exposure"] = "delivered"
        elif kind == "passages":
            item["exposure"] = "partial"
    return item


class RecallObservation:
    """Hold pre-cutoff branches and transient rendered text until the final response."""

    @staticmethod
    def _missing(channel, exc):
        with _missing_lock:
            missing_manifests[channel] += 1
        logger.warning("feedback_manifest_missing channel=%s error=%s", channel, type(exc).__name__)

    @classmethod
    def start(cls, service, ctx, channel, query, params):
        if getattr(getattr(service, "_cfg", None), "feedback_observation_enabled", False) is not True:
            return None
        try:
            store = service._get_feedback_store()
            if store is None:
                raise RuntimeError("feedback store unavailable")
            return cls(store, ctx, channel, query, params)
        except Exception as exc:
            cls._missing(channel, exc)
            return None

    def __init__(self, store, ctx, channel, query, params):
        self.store, self.ctx, self.channel = store, ctx, channel
        self.generation = store.begin_observation(ctx)
        self.query, self.params = query, params
        self.branches = []
        self.search_exclusions = {}
        self.clipped_hits = set()
        self.fragments: list[RenderedFragment] = []
        self.prefetched = {}
        self.failures = []
        self.sources = []
        self.score_gap = set()
        self.code_entries = []
        self.message_input = self.message_text = None
        self.working_text = ""
        self.budget = 0
        self.budget_dropped = False
        self.replay = {"snapshot_available": False, "missing_reason": "no_retained_snapshot"}
        self.reads = []
        self.decision_input = []
        self.decision_output = []

    def hydrated(self, lane, items, hydrated, stats):
        # Selection overwrites the reason on the shared diagnostics.
        self.sources.extend(stats["sources"])
        self.reads.append((lane, items, hydrated, [dict(row) for row in stats["sources"]]))

    def _read_history(self):
        from dataclasses import asdict

        from retrieval.evidence_selector import LIMITS

        self.replay["limits"] = asdict(LIMITS)
        for lane, items, hydrated, entries in self.reads:
            slots = {memory_identity(e["uri"], e): (i, e) for i, e in enumerate(entries, 1)}
            blocks = {memory_identity(i["uri"], i["metadata"]): i["_feedback_source"]
                      for i in hydrated if "_feedback_source" in i}
            history = self.replay[lane] = []
            seen = set()
            for item in items:
                if item.get("category") == "code":
                    continue
                key = memory_identity(item["uri"], item.get("metadata"))
                slot, entry = slots.pop(key, (None, {}))
                row = dict(uri=key[0], unit_key=key[1], slot=slot,
                           reason=entry.get("reason", "duplicate" if key in seen else "candidate_limit"),
                           content_bytes=entry.get("content_bytes"))
                seen.add(key)
                block = blocks.get(key)
                if block and slot:
                    row.update(unit_revision=(block.metadata or {}).get("unit_revision"),
                               body_hash=_hash(block.content_excerpt or ""))
                history.append(row)

        def order(items):
            return [dict(uri=i["uri"], unit_key=memory_unit_key(i.get("metadata")),
                         input_hash=digest(i.get("abstract"), i.get("overview"), i.get("content")))
                    for i in items]
        self.replay.update(decision_input=order(self.decision_input), decision_output=order(self.decision_output))

    def search(self, result, name, limit):
        denied = getattr(result, "_feedback_denied", 0)
        if isinstance(denied, int) and denied > 0:
            self.failures.extend(["access_denied"] * denied)
        self.branches.append((name, limit, result, list(getattr(result, "hits", []) or [])))

    @property
    def prefetch_scope(self):
        return digest(feedback_scope(self.ctx), self.generation)

    def link_prefetch(self, hit, identity):
        ref = (hit.metadata or {}).get("_prefetch_reference")
        if isinstance(ref, (list, tuple)) and len(ref) == 2 and ref[0] == self.prefetch_scope:
            self.prefetched[identity] = ref[1]

    def failure(self, exc, *, default="retrieval_failed"):
        if isinstance(exc, (AccessDeniedError, PermissionError)):
            self.failures.append("access_denied")
        else:
            self.failures.append("timeout" if isinstance(exc, TimeoutError) else default)

    def _manifest(self):
        params = self.params
        return dict(retrieval_id=uuid4().hex, channel=self.channel, session_id=self.ctx.session_id,
                    run_id=params.get("run_id") or params.get("runId") or "",
                    attempt_id=params.get("attempt_id") or params.get("attemptId") or "",
                    task_signature="", replay=self.replay,
                    query_hash="" if "access_denied" in self.failures else _hash(self.query),
                    request_ids=[], candidates=[], items=[], truncated=False,
                    partial=bool(self.failures), failures=self.failures, denied_count=0)

    def _candidates(self, manifest):
        diagnostics = {memory_identity(row["uri"], row): row for row in self.sources}
        denied = {memory_identity(row["uri"], row) for row in self.sources
                  if row.get("error_kind") in ("AccessDeniedError", "PermissionError")}
        manifest["denied_count"] = len(denied) + self.failures.count("access_denied")
        if manifest["denied_count"]:
            manifest.update(query_hash="", replay={}, partial=True, failures=[])
            return
        if self.channel == "compose":
            self._read_history()
        for branch, limit, result, hits in self.branches:
            request = getattr(result, "request_id", "")
            if request:
                manifest["request_ids"].append(request)
            manifest["partial"] |= bool(getattr(result, "partial", False))
            manifest.setdefault("candidate_limits", {})[branch] = limit
            for rank, hit in enumerate(hits, 1):
                meta = hit.metadata or {}
                key = memory_identity(hit.uri, meta)
                source = diagnostics.get(key, {})
                reason = source.get("reason", "")
                if not reason and self.channel == "compose":
                    reason = "score_gap" if key in self.score_gap else "candidate_limit"
                manifest["candidates"].append(dict(
                    uri=key[0], unit_key=key[1], unit_revision=meta.get("unit_revision"),
                    channel=meta.get("retrieval_origin") or branch, rank=rank,
                    score=hit.score, reason=reason, request_id=request,
                    **{k: source[k] for k in ("content_bytes", "selected_ranges", "delivered_bytes") if k in source},
                ))

    def _compose(self, manifest, response, working_text, budget):
        manifest["budget_chars"] = budget
        evidence = response.get("retrievedEvidence", "")
        response_matches = self.replay.get("working_set") != "failed" and evidence == working_text
        rendered = bool(working_text) and self.replay.get("working_set") != "failed"
        returned = rendered and response_matches
        transient = 0
        for rank, (entry, original, body, kind) in enumerate(self.code_entries, 1):
            if returned and body != original:
                manifest["truncated"] = True
            if not entry.get("persisted", True):
                transient += 1
                manifest["partial"] = True
                continue
            meta = entry.get("metadata") or {}
            generation = meta.get("chunk_key") or meta.get("resource_version") or meta.get("version")
            chunk_hash = meta.get("chunk_hash")
            content_hash = f"sha256:{chunk_hash}" if chunk_hash else ""
            if not content_hash and entry.get("content"):
                content_hash = _hash(original)
            manifest["items"].append(dict(
                item_id=uuid4().hex, uri=entry["uri"], category="code", unit_key="",
                rank=rank, selected=True, rendered=rendered, returned=returned,
                content_generation=str(generation or chunk_hash or ""),
                content_hash=content_hash, fragment_hash=_hash(body), body_chars=len(body),
                ranges=[[0, len(body)]] if body else [], budget_chars=budget, exposure="unknown",
                render_type=kind))
        if transient or any(not item.get("persisted", True) for item in self.decision_input):
            # Decision and graph snapshots may contain transient code identities.
            replay = manifest["replay"]
            replay.pop("decision_input", None)
            replay.pop("decision_output", None)
            if "decision" in replay:
                stats = replay["decision"]
                summary = {k: stats[k] for k in ("request_count", "candidate_count", "fallback",
                                                 "error_type", "status_code")
                           if k in stats and stats[k] is not None}
                if stats.get("skipped") or (stats.get("request_count") == 0 and not stats.get("fallback")):
                    summary["skipped"] = True
                else:
                    summary.update(recomputable=False, missing_reason="transient_code")
                replay["decision"] = summary
            if "graph_supplement" in replay:
                replay["graph_supplement"] = dict(recomputable=False, missing_reason="transient_code")
            if not manifest["denied_count"]:
                replay["transient_code_returned"] = transient if returned else 0
        cursor = 0
        for rank, fragment in enumerate(self.fragments, len(self.code_entries) + 1):
            source, body, ranges = fragment.source, fragment.body, fragment.ranges
            kind = ("overview" if fragment.overview
                    else "full_content" if body and body == source.content_excerpt and ranges == [[0, len(body)]]
                    else "passages" if ranges else "overview" if body else "title")
            offset = working_text.find(fragment.rendered, cursor)
            included = offset >= 0
            if included:
                cursor = offset + len(fragment.rendered)
            row = _delivery(source, self.ctx, rank, body,
                            [[0, len(body)]] if body else [], kind,
                            rendered=included, returned=included and response_matches)
            if response_matches and (
                fragment.byte_truncated or fragment.output_truncated or (working_text and not included)
            ):
                manifest["truncated"] = True
            row["budget_chars"] = fragment.budget_chars
            key = memory_identity(source.uri, source.metadata)
            if key in self.prefetched:
                row["source_retrieval_id"] = self.prefetched[key]
            manifest["items"].append(row)
        if response_matches and (
            self.budget_dropped
            or any(row.get("byte_limit_reason") or row.get("output_truncated") for row in self.sources)
        ):
            manifest["truncated"] = True
        message = self.replay.get("message", {})
        delivered = bool(message.get("joined") and self.message_text and evidence == working_text)
        if delivered:
            if message["shortened_count"] or message["budget_skipped_count"]:
                manifest["truncated"] = True
            message.update(returned=True, delivered_count=message["rendered_count"],
                           delivery_hash=_hash(self.message_text))
        if evidence == working_text and (
            message.get("budget_skipped_count")
            or message.get("render_skip_reason") == "character_budget"
            or message.get("join_skip_reason") == "character_budget"
        ):
            manifest["truncated"] = True
        return delivered or (bool(transient) and returned)

    def _search(self, manifest, response, public_hits, budget):
        manifest["budget_chars"] = budget
        manifest["truncated"] = response["truncated"]
        candidates = manifest["candidates"]
        message = response.get("message_evidence") or {}
        units = message.get("evidence") or []
        if not manifest["denied_count"]:
            if message or any(getattr(result, "message_evidence", None) for _, _, result, _ in self.branches):
                stage = manifest["replay"]["message"] = dict(
                    returned=bool(units), delivered_count=len(units),
                    recomputable=False, missing_reason="no_message_snapshot",
                )
                if units:
                    stage["delivery_hash"] = digest(message)
            manifest["replay"]["before_clip"] = [
                [len(getattr(hit, field) or "") for field in ("abstract", "overview", "content_excerpt")]
                for _, hit in public_hits
            ]
            for index, reason in self.search_exclusions.items():
                candidates[index]["reason"] = reason
        for rank, (index, hit) in enumerate(public_hits, 1):
            if rank > len(response["hits"]):
                if candidates:
                    candidates[index]["reason"] = "output_budget"
                continue
            row = response["hits"][rank - 1]
            if candidates:
                candidates[index]["reason"] = "truncated" if rank - 1 in self.clipped_hits else "returned"
            body = row.get("content_excerpt") or row.get("overview") or row.get("abstract") or ""
            kind = ("excerpt" if row.get("content_excerpt") else "overview" if row.get("overview")
                    else "abstract" if row.get("abstract") else "title")
            item = _item(hit, rank, body, [], kind)
            item["budget_chars"] = budget
            manifest["items"].append(item)
        return bool(units)

    def _read(self, manifest, response, node, budget):
        manifest["replay"]["before_clip"] = [len(getattr(node, k) or "") for k in ("abstract", "overview", "content")]
        body = response.get("content", "")
        kind = ("full_content" if body and body == node.content else "passages" if body
                else "overview" if response.get("overview") else "abstract" if response.get("abstract") else "title")
        item = _delivery(node, self.ctx, 1, body or response.get("overview") or response.get("abstract") or "",
                         [[0, len(body)]] if body else [], kind)
        item["budget_chars"] = budget
        source_id, item_id = self.params.get("source_retrieval_id"), self.params.get("source_item_id")
        if source_id and item_id:
            try:
                origin = self.store.get_manifest(self.ctx, source_id)
            except AccessDeniedError:
                origin = None
            if (origin and origin.get("channel") == "mcp_search"
                    and origin.get("run_id") == manifest["run_id"]
                    and origin.get("session_id") == manifest["session_id"]
                    and any(i["item_id"] == item_id and i["returned"] and i["uri"] == item["uri"]
                            and i["unit_key"] == item["unit_key"] for i in origin["items"])):
                item.update(source_retrieval_id=source_id, source_item_id=item_id)
        manifest.update(items=[item], budget_chars=budget, truncated=response["truncated"],
                        request_ids=[self.ctx.trace_id])

    def include_feedback_ids(self) -> bool:
        return self.params.get("include_feedback_ids") is True or self.params.get("includeFeedbackIds") is True

    def feedback_id_overhead(self, *, hit_count: int = 0) -> int:
        """Exact serialized character overhead reserved when optional feedback IDs will be appended."""
        if not self.include_feedback_ids():
            return 0
        extra = {"retrieval_id": "0" * 32}
        if self.channel == "mcp_read":
            extra["request_id"] = self.ctx.trace_id
            extra["item_id"] = "0" * 32
        overhead = len(json.dumps(extra, ensure_ascii=False))
        if self.channel == "mcp_search" and hit_count > 0:
            overhead += hit_count * len(json.dumps({"item_id": "0" * 32}, ensure_ascii=False))
        return overhead

    def save(self, response, *, budget=0, public_hits=(), node=None, emit_ids=True):
        """Issue references only after durable save. Observation errors cannot affect recall."""
        try:
            manifest = self._manifest()
            for field in ("run_id", "attempt_id"):
                value = manifest[field]
                if not isinstance(value, str) or len(value) > 128 or value != value.strip() or "\x00" in value:
                    raise ValueError("Invalid task reference")
            self._candidates(manifest)
            other_returned = False
            if self.channel == "compose":
                other_returned = self._compose(manifest, response, self.working_text, self.budget)
            elif self.channel == "mcp_search" and response is not None:
                other_returned = self._search(manifest, response, public_hits, budget)
            elif self.channel == "mcp_read" and response is not None:
                self._read(manifest, response, node, budget)
            manifest["empty"] = not (other_returned or any(i["returned"] for i in manifest["items"]))
            if response is not None:
                # A transport cannot confirm a response it cannot encode.
                json.dumps(response, ensure_ascii=False, allow_nan=False).encode("utf-8")
            host = current_host(self.store, self.ctx, manifest["run_id"])
            if host and not manifest["denied_count"]:
                run, next_sequence, snapshot = host
                manifest.update({k: snapshot[k] for k in ("release_view", "index_generation", "statistics_version")
                                 if k in snapshot})
                if snapshot.get("snapshot_ref"):
                    self.replay.update(snapshot_available=True, snapshot_ref=snapshot["snapshot_ref"])
                    self.replay.pop("missing_reason")
                    message = self.replay.get("message")
                    if message and self.message_input is not None:
                        # Bind ordered offsets to the retained input, never copy message text.
                        message.update(snapshot_ref=snapshot["snapshot_ref"],
                                       input_hash=digest(self.message_input.to_dict()),
                                       result_order=[digest(u) for u in self.message_input.evidence])
                        if self.message_text is not None:
                            message["output_hash"] = _hash(self.message_text)
                        for stage in ("input", "output"):
                            ref = snapshot.get(f"message_{stage}_ref")
                            expected = snapshot.get(f"message_{stage}_hash")
                            if (isinstance(ref, str) and ref.strip() and expected
                                    and expected == message.get(stage + "_hash")):
                                message[stage + "_ref"] = ref
                        if "input_ref" in message and "output_ref" in message:
                            message.update(recomputable=True)
                            message.pop("missing_reason")
                manifest.update({k: run[k] for k in ("client_id", "task_signature", "signature_method",
                                                     "signature_version", "signature_input_ref")})
                if response is not None and self.channel != "prefetch":
                    manifest.update(completed_seq=next_sequence(), completed_at=datetime.now(UTC).isoformat(),
                                    delivery_ref=manifest["retrieval_id"])
            self.store.save_manifest(self.ctx, manifest, generation=self.generation)
            if response is not None and emit_ids and self.include_feedback_ids():
                response["retrieval_id"] = manifest["retrieval_id"]
                if self.channel == "compose":
                    response["items"] = [{k: item[k] for k in ("item_id", "uri", "unit_key", "fragment_hash")}
                                         for item in manifest["items"] if item["returned"]]
                elif self.channel == "mcp_search":
                    for row, item in zip(response["hits"], manifest["items"]):
                        row["item_id"] = item["item_id"]
                elif self.channel == "mcp_read":
                    response["request_id"] = self.ctx.trace_id
                    response["item_id"] = manifest["items"][0]["item_id"]
            return manifest["retrieval_id"]
        except Exception as exc:
            self._missing(self.channel, exc)
            return None
