"""Request-local recall observations. Only hashes and identities cross the storage boundary."""

from __future__ import annotations

import hashlib
import logging
from collections import Counter
from threading import Lock
from uuid import uuid4

from core.dreaming_evidence import node_created_at
from core.errors import AccessDeniedError
from core.feedback import digest, feedback_scope
from retrieval.identity import canonical_uri, memory_identity, memory_unit_key
from server.feedback import feedback_event

logger = logging.getLogger(__name__)
missing_manifests = Counter()
_missing_lock = Lock()


def _hash(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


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
    for change in reversed(meta.get("agent_memory", {}).get("revisions", [])):
        if change.get("key") != key or change.get("action") == "evidence_extend":
            continue
        if (change.get("action") == "correction" and change.get("before")
                and generation(change["after"]) == item["content_hash"]):
            item["previous_content_hash"] = generation(change["before"])
        break


def _item(source, rank, body, ranges, kind, *, returned=True, rendered=True):
    meta = source.metadata or {}
    return dict(item_id=uuid4().hex, uri=canonical_uri(source.uri), category=source.category,
                owner_space=source.owner_space, unit_key=memory_unit_key(meta),
                node_created_at=node_created_at(meta), unit_revision=meta.get("unit_revision"),
                agent_memory_version=meta.get("agent_memory_version"),
                rank=rank, selected=True, rendered=rendered, returned=returned,
                fragment_hash=_hash(body), ranges=ranges, render_type=kind, exposure="unknown")


def _delivery(source, ctx, rank, body, ranges, kind, **flags):
    item = _item(source, rank, body, ranges, kind, **flags)
    _unit_version(source, item, ctx)
    if item["returned"] and body:
        if kind == "content" and item.get("content_hash"):
            item["exposure"] = "delivered"
        elif kind == "passages":
            item["exposure"] = "partial"
    return item


class RecallObservation:
    """Hold pre-cutoff branches and transient rendered text until the final response."""

    @classmethod
    def start(cls, service, ctx, channel, query, params):
        if getattr(getattr(service, "_cfg", None), "feedback_observation_enabled", False) is True:
            return cls(service, ctx, channel, query, params)
        return None

    def __init__(self, service, ctx, channel, query, params):
        self.service, self.ctx, self.channel = service, ctx, channel
        self.query, self.params = query, params
        self.branches = []
        self.fragments = []
        self.prefetched = {}
        self.failures = []
        self.sources = []
        self.score_gap = set()

    def search(self, result, name, limit):
        self.branches.append((name, limit, result, list(getattr(result, "hits", []) or [])))

    def link_prefetch(self, hit, identity):
        ref = (hit.metadata or {}).get("_prefetch_reference")
        if ref and ref[0] == feedback_scope(self.ctx):
            self.prefetched[identity] = ref[1]

    def failure(self, exc):
        if isinstance(exc, (AccessDeniedError, PermissionError)):
            self.failures.append("access_denied")
        else:
            self.failures.append("timeout" if isinstance(exc, TimeoutError) else "retrieval_failed")

    def _manifest(self):
        params = self.params
        tools = params.get("tool_names") or params.get("toolNames") or []
        return dict(retrieval_id=uuid4().hex, channel=self.channel, session_id=self.ctx.session_id,
                    run_id=params.get("run_id") or params.get("runId") or "",
                    attempt_id=params.get("attempt_id") or params.get("attemptId") or "",
                    task_signature=digest(*sorted(set(tools))) if tools else "",
                    query_hash="" if "access_denied" in self.failures else _hash(self.query),
                    request_ids=[], candidates=[], items=[],
                    partial=bool(self.failures), failures=self.failures, denied_count=0)

    def _candidates(self, manifest):
        diagnostics = {memory_identity(row["uri"], row): row for row in self.sources}
        denied = {key for key, row in diagnostics.items()
                  if row.get("error_kind") in ("AccessDeniedError", "PermissionError")}
        manifest["denied_count"] = len(denied) + self.failures.count("access_denied")
        for branch, limit, result, hits in self.branches:
            request = getattr(result, "request_id", "")
            if request:
                manifest["request_ids"].append(request)
            manifest["partial"] |= bool(getattr(result, "partial", False))
            manifest.setdefault("candidate_limits", {})[branch] = limit
            for rank, hit in enumerate(hits, 1):
                meta = hit.metadata or {}
                key = memory_identity(hit.uri, meta)
                if key in denied:
                    continue
                reason = diagnostics.get(key, {}).get("reason", "")
                if not reason and self.channel == "compose":
                    reason = "score_gap" if key in self.score_gap else "candidate_limit"
                manifest["candidates"].append(dict(
                    uri=key[0], unit_key=key[1], unit_revision=meta.get("unit_revision"),
                    channel=meta.get("retrieval_origin") or branch, rank=rank,
                    score=hit.score, reason=reason, request_id=request,
                ))

    def _compose(self, manifest, response, working_text, budget):
        manifest["budget_chars"] = budget
        evidence = response.get("retrievedEvidence", "")
        for item, body, rendered, ranges in self.fragments:
            source = item["_feedback_source"]
            kind = ("overview" if item.get("_evidence_diagnostic", {}).get("source_field") == "overview"
                    else "content" if body and body == source.content_excerpt and ranges == [[0, len(body)]]
                    else "passages" if ranges else "overview" if body else "title")
            included = rendered in working_text
            row = _delivery(source, self.ctx, len(manifest["items"]) + 1, body, ranges, kind,
                            rendered=included, returned=included and rendered in evidence)
            key = memory_identity(source.uri, source.metadata)
            if key in self.prefetched:
                row["source_retrieval_id"] = self.prefetched[key]
            manifest["items"].append(row)

    def _search(self, manifest, response, public_hits, budget):
        manifest["budget_chars"] = budget
        manifest["truncated"] = response["truncated"]
        candidates = manifest["candidates"]
        for index, candidate in enumerate(candidates):
            candidate["reason"] = "top_k" if public_hits and index > public_hits[-1][0] else "type_filter"
        for rank, (index, hit) in enumerate(public_hits, 1):
            if rank > len(response["hits"]):
                candidates[index]["reason"] = "output_budget"
                continue
            row = response["hits"][rank - 1]
            clipped = any(len(row.get(field) or "") < len(getattr(hit, field) or "")
                          for field in ("abstract", "overview", "content_excerpt"))
            candidates[index]["reason"] = "truncated" if clipped else "returned"
            body = row.get("content_excerpt") or row.get("overview") or row.get("abstract") or ""
            kind = "excerpt" if row.get("content_excerpt") else "overview" if row.get("overview") else "title"
            manifest["items"].append(_item(hit, rank, body, [], kind))

    def _read(self, manifest, response, node, budget, store):
        body = response.get("content", "")
        kind = ("content" if body and body == node.content else "passages" if body
                else "overview" if response.get("overview") else "title")
        item = _delivery(node, self.ctx, 1, body or response.get("overview") or response.get("abstract") or "",
                         [[0, len(body)]] if body else [], kind)
        source_id, item_id = self.params.get("source_retrieval_id"), self.params.get("source_item_id")
        if source_id and item_id:
            origin = store.get_manifest(self.ctx, source_id)
            if (origin and origin.get("channel") == "mcp_search"
                    and origin.get("run_id") == manifest["run_id"]
                    and origin.get("session_id") == manifest["session_id"]
                    and any(i["item_id"] == item_id and i["returned"] and i["uri"] == item["uri"]
                            and i["unit_key"] == item["unit_key"] for i in origin["items"])):
                item.update(source_retrieval_id=source_id, source_item_id=item_id)
        manifest.update(items=[item], budget_chars=budget, truncated=response["truncated"],
                        request_ids=[self.ctx.trace_id])

    def save(self, response, *, budget=0, working_text="", public_hits=(), node=None):
        """Issue references only after durable save. Observation errors cannot affect recall."""
        try:
            store = self.service._get_feedback_store()
            if store is None:
                raise RuntimeError("feedback store unavailable")
            manifest = self._manifest()
            self._candidates(manifest)
            if self.channel == "compose":
                self._compose(manifest, response, working_text, budget)
            elif self.channel == "mcp_search" and response is not None:
                self._search(manifest, response, public_hits, budget)
            elif self.channel == "mcp_read" and response is not None:
                self._read(manifest, response, node, budget, store)
            manifest["empty"] = not any(i["returned"] for i in manifest["items"])
            event = None
            if (manifest["run_id"] and manifest["task_signature"]
                    and any(i["exposure"] == "delivered" for i in manifest["items"])):
                event = feedback_event(self.ctx, "REBUILD_UTILITY", manifest["retrieval_id"])
            store.save_manifest(self.ctx, manifest, event=event)
            if response is not None and (self.params.get("include_feedback_ids") is True
                                         or self.params.get("includeFeedbackIds") is True):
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
            with _missing_lock:
                missing_manifests[self.channel] += 1
            logger.warning("feedback_manifest_missing channel=%s error=%s", self.channel, type(exc).__name__)
            return None
