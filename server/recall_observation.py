"""Request-local recall observations. Only hashes and identities cross the storage boundary."""

from __future__ import annotations

import hashlib
import json
import logging
from collections import Counter
from dataclasses import asdict
from datetime import UTC, datetime
from threading import Lock
from uuid import uuid4

from core.dreaming_evidence import node_created_at
from core.errors import AccessDeniedError
from core.feedback import digest, feedback_scope, is_clean_text
from retrieval.evidence_selector import LIMITS, RenderedFragment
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


def _base_item(uri, category, rank, body, ranges, kind, *, unit_key="", returned=True, rendered=True, **extra):
    return dict(item_id=uuid4().hex, uri=uri, category=category, unit_key=unit_key, rank=rank, selected=True,
                rendered=rendered, returned=returned, body_chars=len(body), fragment_hash=_hash(body),
                ranges=ranges, render_type=kind, exposure="unknown", **extra)


def _item(source, rank, body, ranges, kind, *, returned=True, rendered=True):
    meta = source.metadata or {}
    return _base_item(
        canonical_uri(source.uri), source.category, rank, body, ranges, kind,
        unit_key=memory_unit_key(meta), returned=returned, rendered=rendered,
        owner_space=source.owner_space, node_created_at=node_created_at(meta),
        unit_revision=meta.get("unit_revision"), agent_memory_version=meta.get("agent_memory_version"),
    )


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
        self.branches, self.failures, self.sources, self.reads = [], [], [], []
        self.code_entries, self.decision_input, self.decision_output = [], [], []
        self.fragments: list[RenderedFragment] = []
        self.search_exclusions, self.prefetched = {}, {}
        self.score_gap = set()
        self.message_input = self.message_text = None
        self.working_text, self.budget, self.budget_dropped = "", 0, False
        self._message: dict | None = None
        self.replay = {"snapshot_available": False, "missing_reason": "no_retained_snapshot"}

    def record_graph_supplement(self, search_stats):
        if "graph_supplement_delivery" not in search_stats:
            return
        graph = search_stats["graph_supplement_delivery"]
        selection = (search_stats.get("graph_expansion") or {}).get("two_hop_supplement") or {}
        rejected = graph.get("rejected_additions", ())
        if ("whole_node_exceeds_unused_budget" in rejected
                or ("no_unused_native_budget" in rejected and bool(selection.get("selected")))):
            self.budget_dropped = True
        for stage in (selection, graph):
            for reason, count in stage.get("read_failures", {}).items():
                self.failures.extend([reason] * count)
        if "access_denied" not in self.failures:
            self.replay["graph_supplement"] = graph
            self.replay["graph_selected"] = [
                {k: row[k] for k in ("uri", "revision", "body_sha256", "hop", "path") if k in row}
                for row in selection.get("selected", [])
            ]

    def start_message(self, available_tokens, has_working_set):
        self._message = self.replay["message"] = dict(
            budget=available_tokens, has_working_set=has_working_set,
            retrieval="skipped", render="skipped", used_tokens=0, joined=False, returned=False,
            renderer="message-context-v1", recomputable=False, missing_reason="no_message_snapshot")

    def record_message_retrieval(self, message_evidence, *, status=None, error=None):
        if self._message is None:
            return
        if status is not None:
            self._message["retrieval"] = status
        if error is not None:
            self.failure(error)
        if message_evidence is not None:
            self.message_input = message_evidence
            self._message["retrieval"] = "found" if message_evidence.evidence else "empty"

    def record_message_budget(self, max_chars, heading):
        if self._message is None:
            return
        self._message.update(max_chars=max_chars, heading=heading)
        if max_chars <= 0:
            self._message["render_skip_reason"] = "character_budget"

    def record_message_render(self, context, *, used_tokens=0):
        if self._message is None:
            return
        self._message.update(
            render="rendered" if context.text else "empty",
            rendered_count=len(context.blocks),
            shortened_count=len(context.diagnostics["shortened_unit_ids"]),
            budget_skipped_count=sum(g["reason"] == "character_budget" for g in context.diagnostics["skipped_groups"]),
        )
        if used_tokens:
            self._message["used_tokens"] = used_tokens
        self.message_text = context.text

    def record_message_render_failed(self, exc=None):
        if self._message is not None:
            self._message["render"] = "failed"
        if exc is not None:
            self.failure(exc)

    def record_message_join(self, *, joined: bool):
        if self._message is None:
            return
        if joined:
            self._message["joined"] = True
        else:
            self._message["join_skip_reason"] = "character_budget"

    def record_working_set(self, working_set_msg, delivery_stats):
        self.replay["working_set"] = "rendered" if working_set_msg else "empty"
        self.replay["selection"] = {
            k: delivery_stats[k] for k in (
                "ranking", "embedding_error", "embedding_input_bytes",
                "passage_count", "output_budget_chars", "output_chars",
            ) if k in delivery_stats
        }

    def record_working_set_failed(self, exc):
        self.replay["working_set"] = "failed"
        self.failure(exc)

    def finish_compose(self, working_set_msg):
        self.working_text = working_set_msg
        self.replay["assembly"] = "fallback"

    def hydrated(self, lane, items, hydrated, stats):
        # Selection overwrites the reason on the shared diagnostics.
        self.sources.extend(stats["sources"])
        self.reads.append((lane, items, hydrated, [dict(row) for row in stats["sources"]]))

    def _read_history(self):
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
        for name in ("decision_input", "decision_output"):
            self.replay[name] = [
                dict(uri=i["uri"], unit_key=memory_unit_key(i.get("metadata")),
                     input_hash=digest(i.get("abstract"), i.get("overview"), i.get("content")))
                for i in getattr(self, name)
            ]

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

    def _compose(self, manifest, response):
        working_text, budget = self.working_text, self.budget
        manifest["budget_chars"] = budget
        evidence_matches = response.get("retrievedEvidence", "") == working_text
        ws_ok = self.replay.get("working_set") != "failed"
        response_matches = ws_ok and evidence_matches
        rendered = bool(working_text) and ws_ok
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
            content_hash = f"sha256:{chunk_hash}" if chunk_hash else (_hash(original) if entry.get("content") else "")
            manifest["items"].append(_base_item(
                entry["uri"], "code", rank, body, [[0, len(body)]] if body else [], kind,
                rendered=rendered, returned=returned, budget_chars=budget,
                content_generation=str(generation or chunk_hash or ""), content_hash=content_hash,
            ))
        if transient or any(not item.get("persisted", True) for item in self.decision_input):
            # Decision and graph snapshots may contain transient code identities.
            replay = manifest["replay"]
            for key in ("decision_input", "decision_output"):
                replay.pop(key, None)
            if "decision" in replay:
                stats = replay["decision"]
                summary = {k: stats[k] for k in ("request_count", "candidate_count", "fallback", "error_type", "status_code")
                           if stats.get(k) is not None}
                summary.update({"skipped": True} if stats.get("skipped") or (stats.get("request_count") == 0 and not stats.get("fallback"))
                               else {"recomputable": False, "missing_reason": "transient_code"})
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
            row = _delivery(source, self.ctx, rank, body, [[0, len(body)]] if body else [], kind,
                            rendered=included, returned=included and response_matches)
            if response_matches and (fragment.byte_truncated or fragment.output_truncated or (working_text and not included)):
                manifest["truncated"] = True
            row["budget_chars"] = fragment.budget_chars
            if (key := memory_identity(source.uri, source.metadata)) in self.prefetched:
                row["source_retrieval_id"] = self.prefetched[key]
            manifest["items"].append(row)
        message = self.replay.get("message", {})
        delivered = bool(message.get("joined") and self.message_text and evidence_matches)
        if delivered:
            message.update(returned=True, delivered_count=message["rendered_count"], delivery_hash=_hash(self.message_text))
        if (
            (response_matches and (self.budget_dropped or any(r.get("byte_limit_reason") or r.get("output_truncated") for r in self.sources)))
            or (evidence_matches and (
                (delivered and message["shortened_count"])
                or message.get("budget_skipped_count")
                or "character_budget" in (message.get("render_skip_reason"), message.get("join_skip_reason"))
            ))
        ):
            manifest["truncated"] = True
        return delivered or (bool(transient) and returned)

    def _search(self, manifest, response, public_hits, budget, clipped_hits=()):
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
                candidates[index]["reason"] = "truncated" if rank - 1 in clipped_hits else "returned"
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

    def _attach_mcp_feedback_ids(self, target, retrieval_id, item_ids):
        target["retrieval_id"] = retrieval_id
        if self.channel == "mcp_search":
            for row, item_id in zip(target["hits"], item_ids):
                row["item_id"] = item_id
        elif self.channel == "mcp_read":
            target["request_id"] = self.ctx.trace_id
            target["item_id"] = item_ids[0]

    def with_placeholder_feedback_ids(self, response):
        """Assemble a candidate MCP response with equal-length placeholder IDs for budget sizing."""
        placeholder = "0" * 32
        candidate = dict(response)
        if self.channel == "mcp_search":
            candidate["hits"] = [dict(row) for row in response["hits"]]
            item_ids = [placeholder] * len(candidate["hits"])
        else:
            item_ids = [placeholder]
        self._attach_mcp_feedback_ids(candidate, placeholder, item_ids)
        return candidate

    def _bind_host(self, manifest, response):
        host = current_host(self.store, self.ctx, manifest["run_id"])
        if not host or manifest["denied_count"]:
            return
        run, next_sequence, snapshot = host
        manifest.update({k: snapshot[k] for k in ("release_view", "index_generation", "statistics_version") if k in snapshot})
        if snapshot.get("snapshot_ref"):
            self.replay.update(snapshot_available=True, snapshot_ref=snapshot["snapshot_ref"])
            self.replay.pop("missing_reason")
            message = self.replay.get("message")
            if message and self.message_input is not None:
                # Bind ordered offsets to the retained input, never copy message text.
                message.update(snapshot_ref=snapshot["snapshot_ref"], input_hash=digest(self.message_input.to_dict()),
                               result_order=[digest(u) for u in self.message_input.evidence])
                if self.message_text is not None:
                    message["output_hash"] = _hash(self.message_text)
                for stage in ("input", "output"):
                    ref, expected = snapshot.get(f"message_{stage}_ref"), snapshot.get(f"message_{stage}_hash")
                    if isinstance(ref, str) and ref.strip() and expected and expected == message.get(f"{stage}_hash"):
                        message[f"{stage}_ref"] = ref
                if "input_ref" in message and "output_ref" in message:
                    message["recomputable"] = True
                    message.pop("missing_reason")
        manifest.update({k: run[k] for k in ("client_id", "task_signature", "signature_method",
                                             "signature_version", "signature_input_ref")})
        if response is not None and self.channel != "prefetch":
            manifest.update(completed_seq=next_sequence(), completed_at=datetime.now(UTC).isoformat(),
                            delivery_ref=manifest["retrieval_id"])

    def save(self, response, *, budget=0, public_hits=(), clipped_hits=(), node=None, emit_ids=True):
        """Issue references only after durable save. Observation errors cannot affect recall."""
        try:
            manifest = self._manifest()
            if any(not is_clean_text(manifest[f]) for f in ("run_id", "attempt_id")):
                raise ValueError("Invalid task reference")
            self._candidates(manifest)
            other_returned = False
            if self.channel == "compose":
                other_returned = self._compose(manifest, response)
            elif self.channel == "mcp_search" and response is not None:
                other_returned = self._search(manifest, response, public_hits, budget, clipped_hits)
            elif self.channel == "mcp_read" and response is not None:
                self._read(manifest, response, node, budget)
            manifest["empty"] = not (other_returned or any(i["returned"] for i in manifest["items"]))
            if response is not None:
                # A transport cannot confirm a response it cannot encode.
                json.dumps(response, ensure_ascii=False, allow_nan=False).encode("utf-8")
            self._bind_host(manifest, response)
            self.store.save_manifest(self.ctx, manifest, generation=self.generation)
            if response is not None and emit_ids and self.include_feedback_ids():
                if self.channel == "compose":
                    response["retrieval_id"] = manifest["retrieval_id"]
                    response["items"] = [{k: item[k] for k in ("item_id", "uri", "unit_key", "fragment_hash")}
                                         for item in manifest["items"] if item["returned"]]
                else:
                    self._attach_mcp_feedback_ids(
                        response, manifest["retrieval_id"], [item["item_id"] for item in manifest["items"]],
                    )
            return manifest["retrieval_id"]
        except Exception as exc:
            self._missing(self.channel, exc)
            return None
