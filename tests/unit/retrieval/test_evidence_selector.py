from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from core.errors import OperationDeadlineExceededError
from core.models import ContextNode, RequestContext, RetrievedBlock
from providers.token_tracker import UsagePersistenceError
from retrieval.context_reader import ContextReader
from retrieval.evidence_selector import EvidenceLimits, hydrate_evidence, select_evidence


@pytest.mark.parametrize("body_field", ["content", "overview"])
@pytest.mark.parametrize("identity", ["Distinct receiver identity. " * 4, "接收器的识别信息。" * 5])
def test_small_budget_delivers_ranked_prefix_with_source(body_field, identity):
    items = [{"uri": f"ctx://acct/resources/rank-{i:02}", "abstract": identity,
              body_field: f"Receiver {i} operates at {37+i} MHz.", "_evidence_diagnostic": {}}
             for i in range(15)]
    text, stats = select_evidence(items, "37 MHz", 1000)
    delivered = [i for i, item in enumerate(items) if item["uri"] in text]
    assert delivered == list(range(len(delivered)))
    assert "Receiver 0 operates at 37 MHz." in text
    assert len(text) <= 1000
    assert stats["output_chars"] == len(text)


def test_full_fit_keeps_unequal_header_sizes():
    from retrieval.evidence_selector import _heading
    items = [{"uri": "ctx://acct/resources/first", "abstract": "identity " * 40, "content": "Fact A."},
             {"uri": "ctx://acct/resources/second", "content": "Fact B."}]
    budget = sum(len(_heading(i)) + 1 + len(i["content"]) for i in items) + 2
    text, stats = select_evidence(items, "Fact", budget)
    assert all(i["content"] in text for i in items)
    assert len(text) == budget
    assert stats["ranking"] == "full_content"


@pytest.mark.parametrize("body_field", ["content", "overview"])
def test_body_delivery_is_confirmed_when_budget_becomes_available(body_field):
    from retrieval.evidence_selector import _heading
    item = {"uri": "ctx://acct/resources/receiver", "abstract": "Receiver identity",
            body_field: "Receiver operates at 37 MHz. " * 20}
    _, first = select_evidence([item], "frequency", len(_heading(item)) + 1)
    assert first["delivered_uris"] == []
    text, second = select_evidence([item], "frequency", 2000)
    assert item[body_field] in text
    assert second["delivered_uris"] == [item["uri"]]


def test_budget_admits_next_rank_when_first_header_exceeds_capacity():
    items = [{"uri": "ctx://acct/resources/large", "abstract": "A" * 512, "content": "First fact."},
             {"uri": "ctx://acct/resources/small", "content": "Second fact."}]
    text, stats = select_evidence(items, "fact", 200)
    assert "Second fact." in text
    assert len(text) <= 200


def test_ranked_prefix_reserves_passage_heading_and_range_marker():
    from retrieval.evidence_selector import _heading
    items = [{"uri": f"ctx://acct/resources/{i}", "content": "x" * 192,
              "_evidence_diagnostic": {}} for i in range(2)]
    budget = 2 * (len(_heading(items[0])) + 67)
    text, stats = select_evidence(items, "x", budget)
    assert items[0]["_evidence_diagnostic"]["delivered_chars"] > 0
    assert len(text) <= budget


def test_near_fit_cards_keep_evidence_with_entry_separators():
    from retrieval.evidence_selector import _heading
    prefix = "# Receiver\n\n## Data\n- It operates at 37 MHz.\n- "
    items = [{"uri": f"ctx://acct/users/user/memories/entities/{key}", "category": "entity",
              "abstract": "A receiver.", "content": prefix + "x" * (size - len(prefix)),
              "_evidence_diagnostic": {}}
             for key, size in (("aaaa", 459), ("bbbb", 458))]
    budget = 2 * (len(_heading(items[0])) + 460)

    text, stats = select_evidence(items, "37 MHz", budget)

    assert text.count("37 MHz") == 2
    assert len(text) <= budget
    assert all(item["_evidence_diagnostic"]["delivered_chars"] > 0 for item in items)
    assert stats["passage_count"] <= EvidenceLimits().max_blocks


def _ctx():
    return RequestContext(
        account_id="acct", user_id="user", agent_id="agent", session_id="session",
        trace_id="trace", visible_owner_spaces=("user:user", "agent:agent"),
    )


def _node(uri, *, context_type="MEMORY"):
    return ContextNode(
        uri=uri, context_type=context_type, category="entity", level=2,
        owner_space="user:user", abstract="Canonical identity",
        overview="Short overview", content="# Card\n\nExact L2 fact.\n",
        metadata={"when": "2026-10-02", "source_uri": "ctx://acct/sessions/source"},
    )


def test_context_reader_returns_canonical_levels_and_metadata():
    uri = "ctx://acct/users/user/memories/entities/reference"
    node = _node(uri)
    fs = SimpleNamespace(read_node=Mock(return_value=node))
    ctx = _ctx()

    block = ContextReader(fs=fs, storage_backend="sql").read(uri + "/content.md", ctx)

    fs.read_node.assert_called_once_with(uri, ctx)
    assert block.abstract == node.abstract
    assert block.overview == node.overview
    assert block.content_excerpt == node.content
    assert block.metadata == node.metadata
    assert block.has_content is True
    block.metadata["when"] = "2026-10-03"
    assert node.metadata["when"] == "2026-10-02"


def test_context_reader_reads_account_resource_with_visible_owner_spaces():
    uri = "ctx://acct/resources/reference"
    node = _node(uri, context_type="RESOURCE")
    fs = SimpleNamespace(read_node=Mock(return_value=node))
    ctx = _ctx()

    block = ContextReader(fs=fs, storage_backend="sql").read(uri, ctx)

    assert block.content_excerpt == node.content
    fs.read_node.assert_called_once_with(uri, ctx)


def test_hydration_deduplicates_and_preserves_search_and_node_metadata():
    uri = "ctx://acct/users/user/memories/entities/reference"
    read = Mock(return_value=RetrievedBlock(
        uri=uri, abstract="Canonical identity", content_excerpt="Full source text",
        metadata={"when": "2026-10-02"},
    ))
    ctx = _ctx()

    items, stats = hydrate_evidence([
        {"uri": uri + "/content.md", "abstract": "Index prefix", "metadata": {"source": "prefetch"}},
        {"uri": uri},
    ], read, ctx)

    read.assert_called_once_with(uri, ctx)
    assert len(items) == 1
    assert items[0]["content"] == "Full source text"
    assert items[0]["abstract"] == "Canonical identity"
    assert items[0]["metadata"] == {"source": "prefetch", "when": "2026-10-02"}
    assert stats["sources"][0]["content_chars"] == len("Full source text")


def test_structured_cards_are_delivered_whole_with_provenance():
    content = "# Reference\n\n## Facts\n- Color: amber\n- Value: 17\n\n## Source\nExact wording.\n"
    items = [
        {"uri": f"ctx://acct/resources/{index}", "abstract": f"Card {index}",
         "content": content, "overview": "overview", "metadata": {"when": "2026-10-02"}}
        for index in range(2)
    ]

    text, stats = select_evidence(items, "color", 1800)

    assert text.count(content) == 2
    assert "Card 0" in text and "Card 1" in text
    assert "when: 2026-10-02" in text
    assert stats["ranking"] == "full_content"
    assert stats["output_bytes"] <= 1800


def test_long_content_selects_late_semantic_fact_with_heading_and_positions():
    content = "# Laboratory\n" + "Routine equipment inventory and maintenance records.\n" * 350
    content += "\n## Experiment result\nThe sample changed to turquoise under ultraviolet light.\n"
    diagnostic = {}
    embedder = SimpleNamespace(embed_texts=Mock(side_effect=lambda texts: [
        [1.0, 0.0] if index == 0 or "turquoise" in text else [0.0, 1.0]
        for index, text in enumerate(texts)
    ]))

    text, stats = select_evidence([
        {"uri": "ctx://acct/resources/lab", "abstract": "Lab record", "content": content,
         "_evidence_diagnostic": diagnostic},
        {"uri": "ctx://acct/resources/other", "abstract": "Related card", "content": "Observer: technician."},
    ], "样本在紫外线下变成什么颜色？", 2000, embedder_factory=lambda: embedder)

    assert "The sample changed to turquoise under ultraviolet light." in text
    assert "## Experiment result" in text
    assert "Observer: technician." in text
    assert any("turquoise" in content[start:end] for start, end in diagnostic["selected_ranges"])
    assert stats["ranking"] == "semantic"
    assert stats["embedding_text_count"] <= 97
    assert stats["embedding_input_bytes"] <= 64 * 1024
    assert stats["output_bytes"] <= 2000


def test_different_sized_nodes_share_available_full_content_budget():
    contents = ["First factual sentence.\n" * 240, "Small factual sentence.\n" * 10]
    items = [{"uri": f"ctx://acct/resources/{index}", "content": content}
             for index, content in enumerate(contents)]

    text, stats = select_evidence(items, "factual sentence", 7000)

    assert all(content in text for content in contents)
    assert stats["ranking"] == "full_content"
    assert stats["output_chars"] <= 7000


def test_evidence_limits_report_admitted_bytes_and_candidates():
    limits = EvidenceLimits(max_candidates=3, max_node_bytes=10, max_total_bytes=12)
    read = Mock(side_effect=lambda uri, ctx: RetrievedBlock(uri=uri, content_excerpt="abcdef"))
    items, stats = hydrate_evidence([
        {"uri": f"ctx://acct/resources/{index}", "abstract": "Identity"}
        for index in range(5)
    ], read, _ctx(), limits)

    assert len(items) == 3
    assert stats["read_count"] == 3
    assert stats["admitted_content_bytes"] == 12
    assert stats["candidate_limit_skipped"] == 2
    assert stats["sources"][2]["reason"] == "total_byte_limit"


@pytest.mark.parametrize(
    "metadata", [{}, None, [], {"when": "", "who": " "}, {"when": "current", "who": "Alice"}]
)
@pytest.mark.parametrize("context_type,scene", [("SKILL", True), ("MEMORY", False), ("", True)])
@pytest.mark.parametrize("stored_scene", [False, None])
def test_hydration_authority_and_scene(metadata, context_type, scene, stored_scene):
    from copy import deepcopy

    source = {"when": "stale", "who": "old", "unit_key": "K", "scene_expanded": scene}
    original = {"uri": "ctx://acct/resources/card", "metadata": source, "context_type": "RESOURCE"}
    stored = dict(metadata, scene_expanded=stored_scene) if isinstance(metadata, dict) else metadata
    before = deepcopy((original, stored))
    block = SimpleNamespace(content_excerpt="Full text", metadata=stored, context_type=context_type)
    hydrated, _ = hydrate_evidence([original], lambda *a, **kw: block, _ctx())
    fields = stored if isinstance(stored, dict) else {}
    expected = {"unit_key": "K", "scene_expanded": scene, **fields}
    if scene:
        expected["scene_expanded"] = True
    assert hydrated[0]["metadata"] == expected
    assert hydrated[0]["context_type"] == (context_type or "RESOURCE")
    assert (original, stored) == before


LONG_TEXT = "甲" + "a" * 61 + "b" * 512 + "z" * 64
TWO_BLOCK_LIMITS = EvidenceLimits(max_block_bytes=64, max_blocks=2)


def hydrated_sources(rows):
    items = [{"uri": uri, "metadata": {"unit_key": key}} for uri, key in rows]

    def read(uri, ctx, *, unit_key=""):
        category, content, overview = rows[uri, unit_key]
        return SimpleNamespace(abstract="A", category=category, content_excerpt=content, overview=overview)

    items, stats = hydrate_evidence(items, read, None)
    return items, {(s["uri"], s.get("unit_key", "")): s for s in stats["sources"]}


TOUCHING = "".join(
    c * (n - 1) + "\n" for c, n in zip("aaaazaaa", [62, 64, 64, 32, 64, 64, 64, 64], strict=True)
)


@pytest.mark.parametrize("content, budget, ranges, query, prefix", [
    pytest.param(LONG_TEXT, 318, [[0, 142], [494, 638]], "zz", "", id="318-both-expanded-exact-fit"),
    pytest.param(LONG_TEXT, 317, [[0, 62], [494, 638]], "zz", "", id="317-one-short-shrink-second-window"),
    pytest.param(LONG_TEXT, 237, [[0, 62], [494, 638]], "zz", "", id="237-shrunk-block-plus-separator-exact-fit"),
    pytest.param(LONG_TEXT, 236, [[494, 638]], "zz", "", id="236-one-short-drop-second-block"),
    pytest.param(LONG_TEXT.replace("b" * 512, "b" * 128), 237, [[110, 254]], "zz", "", id="237-reject-overlapping-expansion-before-shrinking"),
    pytest.param(LONG_TEXT, 74, [], "zz", "", id="74-one-short-no-block-fits"),
    pytest.param(LONG_TEXT, 75, [[0, 62]], "zz", "", id="75-skip-oversized-hit-fit-first-block"),
    pytest.param(LONG_TEXT, 80, [[0, 62]], "xx", "", id="80-tied-scores-prefer-source-order"),
    pytest.param(TOUCHING, 398, [[0, 142], [142, 366]], "zz", "", id="398-touching-windows-both-fit"),
    pytest.param("# H\n" + "a" * 200, 20, [[0, 4]], "xx", "# H\n", id="20-heading-prefix-exact-fit"),
    pytest.param("# H\n" + "a" * 200, 19, [], "xx", "# H\n", id="19-one-short-heading-prefix-does-not-fit"),
])
def test_native_passage_budget_and_order(content, budget, ranges, query, prefix):
    items, sources = hydrated_sources({("mem://u", ""): ("memory", content, "")})
    header = "- [memory] A\n  URI: mem://u"
    limit = len(header) + 1 + budget
    text, stats = select_evidence(items, query, limit, limits=TWO_BLOCK_LIMITS)
    body = "\n\n".join(f"{prefix}[chars {a}:{b}]\n{content[a:b]}" for a, b in ranges)
    assert text == header + ("\n" + body if body else "")
    assert (stats["output_chars"], stats["output_bytes"]) == (len(text), len(text.encode()))
    assert stats["ranking"] == "lexical"
    assert stats["delivered_uris"] == (["mem://u"] if ranges else [])
    source = sources["mem://u", ""]
    assert source["selected_ranges"] == ranges
    assert source["reason"] == ("selected_passages" if ranges else "output_budget")
    assert source["delivered_chars"] == sum(b - a for a, b in ranges)
    assert source["delivered_bytes"] == len(body.encode())


@pytest.mark.parametrize("error", [OperationDeadlineExceededError, UsagePersistenceError])
def test_native_embedding_propagates_fatal_error(error):
    items, _ = hydrated_sources({("mem://u", ""): ("memory", LONG_TEXT, "")})
    embedder = Mock()
    failure = error("failed")
    embedder.embed_texts.side_effect = failure
    with pytest.raises(error) as caught:
        select_evidence(items, "zz", 318, embedder_factory=lambda: embedder, limits=TWO_BLOCK_LIMITS)
    assert caught.value is failure


@pytest.mark.parametrize("error", [None, ValueError])
def test_native_unit_receipts_and_embedding_fallback(error):
    uri = "mem://u"
    items, sources = hydrated_sources({
        (uri, "K1"): ("memory", LONG_TEXT, ""),
        (uri, "K2"): ("memory", "k", ""),
        (uri, ""): ("memory", "w", ""),
        ("mem://s", ""): ("skill", "hidden", "s"),
        ("mem://o", ""): ("memory", "", "o"),
        ("mem://b", ""): ("memory", "b", ""),
        ("mem://h", ""): ("memory", "", ""),
    })
    embedder = Mock()
    embedder.embed_texts.side_effect = error("failed") if error else None
    embedder.embed_texts.return_value = [[1], [-1], [1]]
    text, stats = select_evidence(items, "zz", 861, embedder_factory=lambda: embedder, limits=TWO_BLOCK_LIMITS)
    embedder.embed_texts.assert_called_once_with(["zz", "\n" + "z" * 63, "\n甲" + "a" * 60])
    assert (stats["embedding_text_count"], stats["embedding_input_bytes"]) == (3, 130)
    assert stats["ranking"] == ("lexical" if error else "semantic")
    assert stats["delivered_uris"] == [uri, uri, uri, "mem://s", "mem://o", "mem://b", "mem://h"]
    assert stats["delivered_units"] == [{"uri": uri, "unit_key": k} for k in ("K1", "K2")]
    start, end = (574, 638) if error else (0, 62)
    span = f"[chars {start}:{end}]\n{LONG_TEXT[start:end]}"
    assert text == "\n\n".join([
        f"- [memory] A\n  URI: mem://u\n  unit_key: K1\n{span}",
        "- [memory] A\n  URI: mem://u\n  unit_key: K2\nk",
        "- [memory] A\n  URI: mem://u\nw",
        "- [skill] A\n  URI: mem://s\ns",
        "- [memory] A\n  URI: mem://o\no",
        "- [memory] A\n  URI: mem://b\nb",
        "- [memory] A\n  URI: mem://h",
    ])
    assert (stats["output_chars"], stats["output_bytes"]) == (len(text), len(text.encode("utf-8")))
    assert len(sources) == 7
    assert sources["mem://s", ""]["source_field"] == "overview"
    for identity, source in sources.items():
        expected = ("full_content", [[0, 1]], 1, 1)
        if identity == (uri, "K1"):
            expected = ("selected_passages", [[start, end]], end - start, len(span.encode()))
        elif identity[0] in ("mem://o", "mem://h"):
            expected = ("summary_only", [], 0, int(identity[0] == "mem://o"))
        assert (source["reason"], source["selected_ranges"], source["delivered_chars"],
                source["delivered_bytes"]) == expected


def _hydrate_native(entries, limits=EvidenceLimits()):
    read = Mock(side_effect=[
        RetrievedBlock(
            item["uri"], category=item.get("category", "memory"), abstract=item.get("abstract"),
            overview=item.get("overview"), content_excerpt=item.get("content", ""),
            metadata=item.get("metadata") or {},
        )
        for item in entries
    ])
    items, reads = hydrate_evidence(entries, read, _ctx(), limits)
    return items, {(s["uri"], s.get("unit_key", "")): s for s in reads["sources"]}


@pytest.mark.parametrize("delta", [-1, 0, 1])
@pytest.mark.parametrize("prefix, budget, expected_prefix", [
    pytest.param([], 198, "", id="single"),
    pytest.param([{"uri": "ctx://b", "abstract": "P" * 374}], 600, "P" * 374, id="pair"),
])
def test_heading_only_exact_budget(prefix, budget, expected_prefix, delta):
    title = "T" * 172
    items, sources = _hydrate_native([*prefix, {"uri": "ctx://c", "abstract": title}])
    # The title header costs 198 chars; the optional first entry costs 400 plus a 2-char separator.
    text, stats = select_evidence(items, "", budget + delta)
    assert (title in text) == ("ctx://c" in stats["delivered_uris"]) == (delta >= 0)
    assert sources["ctx://c", ""]["delivery_reason"] == ("heading_only" if delta >= 0 else "output_budget")
    assert expected_prefix in text


def test_native_lexical_scoring_precedes_block_limit():
    items, sources = _hydrate_native([
        {"uri": "ctx://a", "content": "a" * 900},
        {"uri": "ctx://b", "content": "b" * 900},
        {"uri": "ctx://c", "content": "c" * 800 + "\nneedle"},
    ])
    text, stats = select_evidence(items, "needle", 540, limits=EvidenceLimits(max_blocks=2))
    assert stats["passage_count"] == 2
    assert "needle" in text
    assert stats["delivered_uris"] == ["ctx://a", "ctx://c"]
    assert sources["ctx://b", ""]["native_ranking"] == "lexical"


@pytest.mark.parametrize("cut", ["zero", "header", "window", "no_room"])
def test_reused_delivery_clears_previous_spans(cut):
    header = "- [memory] \n  URI: ctx://a"
    items, sources = _hydrate_native([{"uri": "ctx://a", "content": "🙂中"}])
    source = sources["ctx://a", ""]
    assert select_evidence(items, "", 500)[0] == header + "\n🙂中"
    assert source["selected_ranges"] == [[0, 2]] and source["delivered_bytes"] == 7
    if cut == "no_room":
        items[0]["content"] = ""
        prefix, _ = _hydrate_native([{"uri": "ctx://b"}])
        items = prefix + items
    budget = {"zero": 0, "header": len(header), "window": 500, "no_room": 2 * len(header) + 1}[cut]
    limits = EvidenceLimits(max_candidates=0 if cut == "window" else 2)
    text, stats = select_evidence(items, "", budget, limits=limits)
    assert source["delivery_reason"] == ("candidate_limit" if cut == "window" else "output_budget")
    assert "ctx://a" not in text and "ctx://a" not in stats["delivered_uris"]
    assert source["selected_ranges"] == []
    assert source["delivered_chars"] == source["delivered_bytes"] == 0


@pytest.mark.parametrize("reason", ["node_byte_limit", "total_byte_limit", None])
@pytest.mark.parametrize("overview", ["", "概览"])
def test_restore_read_reason_after_zero_budget(reason, overview):
    limits = EvidenceLimits(max_node_bytes=1) if reason == "node_byte_limit" else EvidenceLimits(max_total_bytes=1)
    items, sources = _hydrate_native([{"uri": "ctx://a", "content": "hidden" if reason else "",
                                       "overview": overview}], limits)
    source = sources["ctx://a", ""]
    assert items[0]["content"] == "" and source["reason"] == (reason or "summary_only")
    if not reason:
        del source["reason"]  # Simulate a snapshot without a read reason.
    assert select_evidence(items, "", 0)[0] == ""
    assert source["reason"] == "output_budget"
    assert source["read_reason"] == reason
    for _ in range(2):
        text, stats = select_evidence(items, "", 500)
        assert source["delivery_reason"] == ("summary_only" if overview else "heading_only")
        assert text == "- [memory] \n  URI: ctx://a" + ("\n" + overview if overview else "")
        assert stats["delivered_uris"] == ["ctx://a"]
        assert source["reason"] == reason if reason else "reason" not in source
        assert source["delivered_chars"] == 0 and source["delivered_bytes"] == len(overview.encode())


@pytest.mark.parametrize("failure", [False, True])
@pytest.mark.parametrize("limits,selected", [(EvidenceLimits(max_embedding_blocks=1), "a"),
                                             (EvidenceLimits(max_embedding_bytes=100), "b")])
def test_native_scoring_tracks_only_actual_subset(limits, selected, failure):
    items, sources = _hydrate_native([{"uri": "ctx://a", "content": "a" * 900},
                                      {"uri": "ctx://b", "content": "needle " + "b" * 900}])
    embed = Mock(side_effect=ValueError if failure else None, return_value=[[1], [1]])
    _, stats = select_evidence(items, "needle", 360, limits=limits,
                               embedder_factory=lambda: SimpleNamespace(embed_texts=embed))
    texts, = embed.call_args.args
    assert len(texts) == stats["embedding_text_count"] == 2
    assert texts[0] == "needle" and selected * 10 in texts[1]
    assert ("needle" in texts[1]) == (selected == "b")
    assert stats["embedding_input_bytes"] == sum(len(text.encode()) for text in texts)
    assert stats["ranking"] == ("lexical" if failure else "semantic")
    path = "semantic_fallback" if failure else "semantic"
    for c in "ab":
        assert sources[f"ctx://{c}", ""]["native_ranking"] == (path if c == selected else "lexical")


@pytest.mark.parametrize("kind", ["summary", "skill", "body"])
def test_native_heading_boundaries(kind):
    category = "skill" if kind == "skill" else "memory"
    header = f"- [{category}] same\n  URI: ctx://a"
    item = {"uri": "ctx://a", "category": category, "abstract": "same",
            "overview": "needle", "content": "x" * 800 + "\nneedle" if kind == "body" else ""}
    for extra, reason in [(0, "output_budget"), (1, "heading_only_budget"), (260, None)]:
        items, sources = _hydrate_native([item])
        text, stats = select_evidence(items, "needle", len(header) + extra)
        source = sources["ctx://a", ""]
        assert stats["delivered_uris"] == ([] if reason else ["ctx://a"])
        assert "selection_source" not in source
        if reason:
            assert text == (header if extra else "")
            assert source["delivery_reason"] == reason
            assert source["reason"] == ("summary_only" if extra and kind == "summary" else "output_budget")
        else:
            assert "needle" in text
            assert source["native_ranking"] == ("lexical" if kind == "body" else "unscored")
            assert source["delivered_bytes"] == len(text[len(header) + 1:].encode())
            if kind != "body":
                assert source["selected_ranges"] == ([[0, 6]] if kind == "skill" else [])
                assert source["delivered_chars"] == (6 if kind == "skill" else 0)


def test_native_scoring_after_oversized_header():
    items, sources = _hydrate_native([
        {"uri": "ctx://b", "abstract": "x" * 512},
        {"uri": "ctx://a", "content": "x" * 800 + "\nneedle"},
    ])
    text, stats = select_evidence(items, "needle", 280)
    assert "needle" in text and stats["delivered_uris"] == ["ctx://a"]
    source = sources["ctx://a", ""]
    assert source["input_index"] == 1 and source["native_ranking"] == "lexical"
    assert source["delivery_reason"] == "selected_passages"


def test_native_receipts_keep_input_positions_and_multiplicity():
    items, sources = _hydrate_native([
        {"uri": "ctx://b", "abstract": "x" * 512},
        {"uri": "ctx://a/content.md", "abstract": "same", "category": "skill",
         "metadata": {"unit_key": "a"}, "content": "private", "overview": "🙂中"},
        {"uri": "ctx://a", "abstract": "same", "content": "x\n\ny"},
    ])
    text, stats = select_evidence(items, "", 200)
    assert text == ("- [skill] same\n  URI: ctx://a\n  unit_key: a\n🙂中\n\n"
                    "- [memory] same\n  URI: ctx://a\nx\n\ny")
    assert stats["output_chars"] == len(text) and stats["output_bytes"] == len(text.encode())
    assert stats["delivered_uris"] == ["ctx://a", "ctx://a"]
    assert stats["delivered_units"] == [{"uri": "ctx://a", "unit_key": "a"}]
    assert sources["ctx://a", "a"]["source_field"] == "overview"
    assert sources["ctx://a", ""]["native_ranking"] == "unscored"
    keys = [("ctx://b", ""), ("ctx://a", "a"), ("ctx://a", "")]
    assert [sources[key]["input_index"] for key in keys] == [0, 1, 2]


def test_unhydrated_overview_recovers_after_zero_budget():
    items = [{"uri": "ctx://a/content.md", "overview": "概览"}]
    text, stats = select_evidence(items, "", 0)
    assert text == "" and stats["delivered_uris"] == []
    text, stats = select_evidence(items, "", 500)
    assert text == "- [memory] \n  URI: ctx://a/content.md\n概览"
    assert stats["delivered_uris"] == ["ctx://a"]


@pytest.mark.parametrize("size, path", [(100, "unscored"), (896, "lexical")])
def test_native_ranking_after_budget_prunes_tail(size, path):
    items, sources = _hydrate_native([{"uri": "ctx://a", "content": "a" * size},
                                       {"uri": "ctx://b", "content": "b" * 896}])
    text, stats = select_evidence(items, "query", 180)
    assert stats["delivered_uris"] == ["ctx://a"] and "ctx://b" not in text
    assert sources["ctx://b", ""]["native_ranking"] == "unscored"
    assert sources["ctx://b", ""]["selected_ranges"] == []
    assert sources["ctx://a", ""]["native_ranking"] == path
    assert sources["ctx://a", ""]["reason"] == ("full_content" if size == 100 else "selected_passages")


def test_long_overview_without_content_is_unscored():
    items, sources = _hydrate_native([{"uri": "ctx://a", "content": "", "overview": "a" * 300}])
    _, stats = select_evidence(items, "a", 180)
    assert stats["passage_count"] == 0
    assert sources["ctx://a", ""]["native_ranking"] == "unscored"
