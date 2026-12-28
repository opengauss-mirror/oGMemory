from types import SimpleNamespace

from memorybot.conversation_context import ConversationContext


def _context(sources_by_uri, documents_by_id, *, prior_tasks=None, initial_sources=(), excluded=()):
    prior_tasks = prior_tasks or {}

    class Store:
        def get(self, account, table, filters, user=None):
            if table == "bot_task":
                return prior_tasks.get(filters["task_id"])
            return None

    class Gateway:
        def context(self, task):
            return SimpleNamespace(account_id="acc", user_id="u")

        def read_memory(self, ctx, uri, scope):
            return dict(sources_by_uri[uri])

        def in_scope(self, source, ctx, scope):
            return True

        def filter_text(self, text, denied):
            return text

    execution = SimpleNamespace(
        account="acc",
        user="u",
        task={"task_id": "t_now"},
        store=Store(),
        gateway=Gateway(),
        step=lambda kind, value, fn: dict(documents_by_id[value["file_id"]]),
    )
    ctx = ConversationContext(execution)
    ctx.excluded = list(excluded)
    ctx.execution_scope = {}
    ctx.sources, ctx.sources_by_revision = [], {}
    ctx.register_sources(initial_sources)
    return ctx


def test_reopened_artifact_remaps_versions_swaps_and_drops_unmapped():
    uri_a = "ctx://acc/users/u/memories/entities/a"
    uri_b = "ctx://acc/users/u/memories/entities/b"
    uri_kb = "ctx://acc/resources/doc-1"
    ctx = _context(
        {
            uri_a: {"uri": uri_a, "node_version": 2, "text": "周三验收"},
            uri_b: {"uri": uri_b, "node_version": 1, "text": "负责人林悦"},
            uri_kb: {
                "uri": uri_kb,
                "knowledge_base_id": "kb1",
                "node_version": 1,
                "document_revision": "rev-1",
                "text": "知识库规范",
            },
        },
        {
            "f_art": {
                "file_id": "f_art",
                "name": "report.md",
                "purpose": "artifact",
                "text": "旧：周一验收 [S1]。新：周三验收 [S2]。人：林悦 [S3]。规：知识库 [S4]。悬空 [S9]。",
            }
        },
        # Pre-seed uri_b as S1 so S2/S3 swap relative to the original artifact.
        initial_sources=[{"uri": uri_b, "node_version": 1, "text": "负责人林悦"}],
    )
    ctx.selected_files = [
        {
            "file_id": "f_art",
            "purpose": "artifact",
            "task_id": "t_prev",
            "metadata": {
                "memory_sources": [
                    {"citation_id": "S1", "uri": uri_a, "node_version": 1},
                    {"citation_id": "S2", "uri": uri_a, "node_version": 2},
                    {"citation_id": "S3", "uri": uri_b, "node_version": 1},
                    {
                        "citation_id": "S4",
                        "uri": uri_kb,
                        "node_version": 1,
                        "document_revision": "rev-1",
                    },
                ]
            },
        }
    ]
    ctx.load_documents()
    by_id = {s["citation_id"]: s for s in ctx.sources}
    assert ctx.documents[0]["text"] == (
        "旧：周一验收 。新：周三验收 [S2]。人：林悦 [S1]。规：知识库 [S3]。悬空 。"
    )
    assert by_id["S1"]["text"] == "负责人林悦"
    assert by_id["S2"]["text"] == "周三验收"
    assert by_id["S3"]["text"] == "知识库规范"


def test_legacy_artifact_remaps_unique_uri_and_strips_ambiguous_or_excluded():
    uri_ok = "ctx://acc/users/u/memories/entities/ok"
    uri_multi = "ctx://acc/users/u/memories/entities/multi"
    uri_denied = "ctx://acc/users/u/memories/entities/denied"
    ctx = _context(
        {
            uri_ok: {"uri": uri_ok, "node_version": 1, "text": "有效来源"},
            uri_multi: {"uri": uri_multi, "node_version": 2, "text": "周三验收"},
            uri_denied: {"uri": uri_denied, "node_version": 1, "text": "已遗忘"},
        },
        {
            "f_legacy": {
                "file_id": "f_legacy",
                "name": "legacy.md",
                "purpose": "artifact",
                "text": "有效 [S5]。旧多版 [S1] [S2]。遗忘 [S3]。",
            },
            "f_src": {
                "file_id": "f_src",
                "name": "upload.md",
                "purpose": "source",
                "text": "用户原文保留标记 [S1] 与 [S5]。",
            },
        },
        prior_tasks={
            "t_old": {
                "result": {
                    "citations": [
                        {"id": "S1", "uri": uri_multi, "quote": "周一验收"},
                        {"id": "S2", "uri": uri_multi, "quote": "周三验收"},
                        {"id": "S3", "uri": uri_denied, "quote": "已遗忘"},
                        {"id": "S5", "uri": uri_ok, "quote": "有效来源"},
                    ]
                }
            }
        },
        excluded=[{"memory_uri": uri_denied, "source_refs": []}],
    )
    ctx.selected_files = [
        {
            "file_id": "f_legacy",
            "purpose": "artifact",
            "task_id": "t_old",
            "metadata": {
                "memory_sources": [
                    {"uri": uri_multi, "node_version": 1},
                    {"uri": uri_multi, "node_version": 2},
                    {"uri": uri_denied, "node_version": 1},
                    {"uri": uri_ok, "node_version": 1},
                ]
            },
        },
        {
            "file_id": "f_src",
            "purpose": "source",
            "task_id": "t_upload",
            "metadata": {"memory_sources": []},
        },
    ]
    ctx.load_documents()
    ok_id = next(s["citation_id"] for s in ctx.sources if s["uri"] == uri_ok)
    assert ctx.documents[0]["text"] == f"有效 [{ok_id}]。旧多版  。遗忘 。"
    assert ctx.documents[1]["text"] == "用户原文保留标记 [S1] 与 [S5]。"
