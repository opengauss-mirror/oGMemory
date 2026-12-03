"""Authorized conversation inputs, material loading and citation registration."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import PurePosixPath

from memorybot.files import parse_text
from memorybot.gateway import WorkPendingError
from memorybot.knowledge_sources import merge_source_views
from memorybot.models import BotError
from memorybot.read_scope import node_uri, with_attached_resources
from memorybot.service import parsed_mime_type
from memorybot.templates import TemplateRegistry

_CITATION_RE = re.compile(r"\[(S[1-9][0-9]*)\]")


class ConversationContext:
    def __init__(self, execution):
        self.execution = execution
        self.attachment_source_versions = {}

    def load(self):
        ctx = self.prepare()
        self.load_context(ctx)
        self.load_documents()

    def prepare(self):
        execution = self.execution
        self.data = execution.task["input"]
        self.session = execution.row("bot_session", {"session_id": execution.task["session_id"]})
        self.excluded = execution.excluded()
        denied_files = {
            ref["file_id"]
            for row in self.excluded
            for ref in row["source_refs"]
            if ref.get("file_id")
        }
        self.selected_files = [
            execution.row("bot_file", {"file_id": file_id})
            for file_id in self.data.get("file_ids", [])
            if file_id not in denied_files
        ]
        self.template_id = self.data.get("template_id")
        self.template = execution.step(
            "retrieve",
            {"template_id": self.template_id},
            lambda value, *_: (
                (
                    execution.worker.templates
                    or execution.gateway.templates(execution.gateway.context(execution.task))
                ).validate(
                    value["template_id"],
                    self.data.get("text", ""),
                    [{"mime_type": parsed_mime_type(file)} for file in self.selected_files],
                    self.data.get("output_format", "markdown"),
                )
                if value["template_id"]
                else {}
            ),
        )
        scope = with_attached_resources(self.session["scope"], self.selected_files)
        execution.active_scope = self.session["scope"]
        # Replay the frozen template with its source permissions rechecked.
        execution.active_template, execution.template_scope = self.template, scope
        ctx = execution.current()
        self.execution_scope = (
            TemplateRegistry.execution_scope(self.template, ctx, scope) if self.template else scope
        )
        return ctx

    def load_context(self, ctx):
        execution = self.execution
        denied_tasks = {
            ref["task_id"]
            for row in self.excluded
            for ref in row["source_refs"]
            if ref.get("task_id")
        }
        with execution.store.transaction(execution.account, execution.user) as tx:
            tx.cursor.execute(
                "SELECT * FROM bot_task WHERE account_id=%s AND user_id=%s "
                "AND session_id=%s AND kind='chat' AND seq<%s ORDER BY seq DESC LIMIT 30",
                (
                    execution.account,
                    execution.user,
                    self.session["session_id"],
                    execution.task["seq"],
                ),
            )
            history = [dict(row) for row in tx.cursor.fetchall()]
        messages = []
        history_citations = {}
        for prior in reversed(history):
            if prior["task_id"] in denied_tasks:
                continue
            messages.append(
                {
                    "role": "user",
                    "content": execution.gateway.filter_text(
                        prior["input"].get("text", ""), self.excluded
                    ),
                }
            )
            if prior.get("result"):
                references = {row["id"]: row for row in prior["result"].get("citations", [])}

                def history_reference(match):
                    reference = references.get(match[1])
                    if reference is None:
                        return ""
                    marker = f"{prior['task_id']}/{match[1]}"
                    history_citations[marker] = reference
                    return f"[{marker}]"

                messages.append(
                    {
                        "role": "assistant",
                        "content": execution.gateway.filter_text(
                            _CITATION_RE.sub(history_reference, prior["result"]["text"]),
                            self.excluded,
                        ),
                    }
                )
        messages.append({"role": "user", "content": self.data.get("text", "")})
        # Tie cached retrieval to the current authorization and forgetting scope.
        authorization_fingerprint = hashlib.sha256(
            json.dumps(
                {
                    "excluded": [
                        {"uri": row["memory_uri"], "source_refs": row["source_refs"]}
                        for row in self.excluded
                    ],
                    "scope": self.execution_scope,
                    "visible_owner_spaces": sorted(ctx.visible_owner_spaces),
                },
                sort_keys=True,
            ).encode()
        ).hexdigest()
        self.retrieved = execution.step(
            "retrieve",
            {
                "messages": messages,
                "scope": self.execution_scope,
                "authorization_fingerprint": authorization_fingerprint,
            },
            lambda value, *_: execution.gateway.retrieve(
                execution.task, value["messages"], value["scope"], self.excluded
            ),
        )
        self.sources, self.sources_by_revision = ([], {})
        self.register_sources(self.retrieved["sources"])

        retrieved_by_uri = {source["uri"]: source for source in self.sources}

        def current_reference(match):
            reference = history_citations.get(match[1])
            if reference is None:
                return match[0]
            source = retrieved_by_uri.get(reference["uri"])
            quote = reference.get("quote")
            if source is not None and quote and quote in source["text"]:
                return f"[{source['citation_id']}]"
            return ""

        # Historical citations use the current labels only while their quoted source remains visible.
        for message in self.retrieved["messages"]:
            if message["role"] == "assistant":
                message["content"] = re.sub(
                    r"\[(t_[A-Za-z0-9_-]+/S[1-9][0-9]*)\]", current_reference, message["content"]
                )

    def register_inventory_entries(self, entries):
        # Older checkpointed pages carry no revision to bind a citation to.
        if not entries or "node_version" not in entries[0]:
            return entries
        by_uri = {entry["uri"]: entry for entry in entries}
        registered = self.register_sources(
            {**entry, "text": entry["summary"], "summary_only": True} for entry in entries
        )
        return [
            {**by_uri[source["uri"]], "citation_id": source["citation_id"]}
            for source in registered
        ]

    def register_sources(self, values):
        execution = self.execution
        denied = {row["memory_uri"] for row in self.excluded}
        quotes = {
            ref["quote"]
            for row in self.excluded
            for ref in row.get("source_refs", ())
            if ref.get("quote")
        }
        registered = []
        for source in values:
            uri = source["uri"]
            if uri in denied:
                continue
            if quotes and any(
                quote in text
                for text in (
                    source["text"],
                    source.get("title") or "",
                    *(ref.get("quote") or "" for ref in source.get("source_refs") or ()),
                )
                for quote in quotes
            ):
                continue
            if not execution.gateway.in_scope(
                source, execution.gateway.context(execution.task), self.execution_scope
            ):
                continue
            # Knowledge-base reads validate document revisions in merge_source_views.
            version = None if source.get("knowledge_base_id") else source.get("node_version", 1)
            key = (uri, version)
            current = self.sources_by_revision.get(key)
            if current is not None and source.get("knowledge_base_id"):
                source = merge_source_views(current, source)
            elif current is not None and not current.get("summary_only"):
                source = current
            self.require_source_version(source, self.attachment_source_versions.get(uri))
            if current is None:
                current = {**source, "citation_id": f"S{len(self.sources) + 1}"}
                self.sources.append(current)
                self.sources_by_revision[key] = current
            elif source is not current:
                citation_id = current["citation_id"]
                current.clear()
                current.update(source, citation_id=citation_id)
            registered.append(current)
        return registered

    @staticmethod
    def require_source_version(source, expected):
        if expected is not None and source.get("node_version") != expected:
            raise BotError("REVISION_CONFLICT", "所选资料的记忆来源已更新，请重新生成资料", 409)

    @staticmethod
    def document_dependencies(file):
        refs = file["metadata"].get("memory_sources", [])
        if file["purpose"] != "artifact":
            return refs
        # An artifact retains every revision it cited. Reopening it validates the
        # newest cited node version while preserving each knowledge-base revision pin.
        latest = {}
        for ref in refs:
            key = (ref["uri"], ref.get("document_revision"))
            if key not in latest or (ref.get("node_version") or 0) > (
                latest[key].get("node_version") or 0
            ):
                latest[key] = ref
        return latest.values()

    @staticmethod
    def _source_revision(source):
        return (source["uri"], source.get("node_version"), source.get("document_revision"))

    def _remap_artifact_citations(self, selected, text, registered):
        refs = selected["metadata"].get("memory_sources", [])
        current_ids = {
            self._source_revision(source): source["citation_id"] for source in registered
        }
        mapping = {}
        if any(ref.get("citation_id") for ref in refs):
            mapping = {
                ref["citation_id"]: current_ids[self._source_revision(ref)]
                for ref in refs
                if ref.get("citation_id") and self._source_revision(ref) in current_ids
            }
        elif refs and current_ids and selected.get("task_id"):
            # Legacy artifacts without saved citation_id fall back to the originating
            # task's citations when each cited URI has a single recorded revision.
            prior = self.execution.store.get(
                self.execution.account,
                "bot_task",
                {"task_id": selected["task_id"]},
                self.execution.user,
            )
            by_uri = {}
            for ref in refs:
                by_uri.setdefault(ref["uri"], []).append(ref)
            for row in (prior.get("result") or {}).get("citations", []) if prior else ():
                uri_refs = by_uri.get(row.get("uri"), ())
                if len(uri_refs) == 1:
                    current_id = current_ids.get(self._source_revision(uri_refs[0]))
                    if current_id and row.get("id"):
                        mapping[row["id"]] = current_id
        return _CITATION_RE.sub(
            lambda match: f"[{mapping[match[1]]}]" if match[1] in mapping else "", text
        )

    def load_documents(self):
        execution = self.execution
        self.documents = []
        self.document_citations = []
        for selected in self.selected_files:
            file_id = selected["file_id"]
            references = []
            for ref in self.document_dependencies(selected):
                source = execution.gateway.read_memory(
                    execution.gateway.context(execution.task), ref["uri"], self.execution_scope
                )
                if not execution.gateway.in_scope(
                    source, execution.gateway.context(execution.task), self.execution_scope
                ):
                    raise BotError("PERMISSION_DENIED", "所选资料来源超出模板当前读取范围", 403)
                version = ref.get("node_version")
                self.require_source_version(source, version)
                if (ref.get("document_revision") is not None
                        and source.get("document_revision") != ref["document_revision"]):
                    raise BotError("REVISION_CONFLICT", "所选成果的知识库来源已更新，请重新生成", 409)
                if version is not None:
                    self.attachment_source_versions[source["uri"]] = version
                references.append(source)
            document = execution.step(
                "retrieve",
                {"file_id": file_id, "scope": self.execution_scope},
                lambda value, *_: self.document(value["file_id"]),
            )
            registered = self.register_sources(references)
            document["text"] = execution.gateway.filter_text(document["text"], self.excluded)
            if selected["purpose"] == "artifact":
                document["text"] = self._remap_artifact_citations(
                    selected, document["text"], registered
                )
            self.documents.append(document)
            self.document_citations.extend(registered)

    def document(self, file_id):
        execution = self.execution
        file = execution.row("bot_file", {"file_id": file_id})
        if file["state"] != "ready":
            raise WorkPendingError("资料正在处理")
        ctx = execution.gateway.context(execution.task)
        resource_owners = self.execution_scope.get("resource_owners")
        resource_uris = self.execution_scope.get("resource_uris")
        if (
            resource_owners is not None
            and ctx.user_space_name() not in resource_owners
            and not any(
                node_uri(ref["uri"]) in (resource_uris or ())
                for ref in file["metadata"].get("memory_sources", [])
            )
        ):
            raise BotError("PERMISSION_DENIED", "所选资料需要模板资料读取授权", 403)
        key = file["storage_key"]
        if file["purpose"] == "source":
            parsed_key = str(PurePosixPath(key).with_name("parsed.json"))
            parsed = json.loads(execution.files.read(execution.account, parsed_key))
        else:
            parsed = parse_text(execution.files.read(execution.account, key), file["name"])
        return {
            "file_id": file_id,
            "name": file["name"],
            "mime_type": parsed.get("mime_type", file["mime_type"]),
            "text": parsed["text"],
            "purpose": file["purpose"],
            "memory_sources": file["metadata"].get("memory_sources", []),
        }
