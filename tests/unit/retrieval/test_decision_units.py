import pytest

from retrieval.decision_units import EvidencePassage, source_units


@pytest.mark.parametrize("missing", ["line_start", "line_end"])
def test_passage_requires_both_line_numbers(missing):
    lines = {"line_start": 1, "line_end": 1}
    del lines[missing]
    with pytest.raises(TypeError, match=missing):
        EvidencePassage(0, 1, "", **lines)


def test_source_id_cannot_be_swapped_with_content():
    with pytest.raises(TypeError):
        source_units("N01", "Markdown body")


def test_coarse_markdown_preserves_atomic_ranges_heading_path_and_lines():
    text = "# 标题\r\nFirst.\r\nSecond.\r\n\r\nMore.\r\n## Sub\r\n"
    atoms = ["- item one\n\n  continued\n- item two\n", "| a | b |\n|---|---|\n| 1 | 2 |\n",
             "~~~~py\n# literal\n~~~\n" + "中" * 1800 + "\n~~~~\n"]
    text += "\n".join(atoms)
    units = source_units(text, source_id="N04", snapshot_id="s42")
    assert [text[b.start:b.end] for b in units] == ["First.\r\nSecond.\r\n\r\nMore.\r\n", *atoms]
    assert [(b.line_start, b.line_end) for b in units] == [(2, 5), (7, 10), (12, 14), (16, 20)]
    assert all(b.snapshot_id == "s42" for b in units)
    assert units[-1].heading == "# 标题\n## Sub" and units[-1].unit_id == "N04:U003"


@pytest.mark.parametrize(
    ("following", "expected", "heading", "lines"),
    [
        ("# Linux | Windows\nDetails.\n", "Details.\n", "# Linux | Windows", (5, 5)),
        ("\nLinux | Windows\n====\nDetails.\n", "Details.\n", "Linux | Windows\n====", (7, 7)),
        ("\nLinux | Windows\n----\nDetails.\n", "Details.\n", "Linux | Windows\n----", (7, 7)),
        ("> Linux | Windows\n> Mac\n", "> Linux | Windows\n> Mac\n", "", (4, 5)),
        ("```shell|log\na|b\n```\n", "```shell|log\na|b\n```\n", "", (4, 6)),
        ("- Linux | Windows\n- Mac\n", "- Linux | Windows\n- Mac\n", "", (4, 5)),
    ],
)
def test_table_stops_at_adjacent_top_level_block(following, expected, heading, lines):
    table = "| Flag | Value |\n| --- | --- |\n| retry | 2 |\n"
    text = table + following
    first, second = source_units(text, source_id="N00")
    assert (first.start, first.end, first.line_start, first.line_end) == (0, len(table), 1, 3)
    assert text[second.start : second.end] == expected
    assert (second.heading, second.line_start, second.line_end) == (heading, *lines)


@pytest.mark.parametrize("text", ["", "   ", "---\n"])
def test_no_body(text):
    assert source_units(text, source_id="N01") == []


@pytest.mark.parametrize(
    ("tail", "byte_count", "merged"),
    [("x", 1536, True), ("xx", 1537, False), ("a\n\nb", 1539, False)],
)
def test_group_limit_uses_utf8_bytes_and_offsets_use_characters(tail, byte_count, merged):
    first = "中" * 511 + "\n"
    text = first + "\n" + tail
    units = source_units(text, source_id="N03")
    assert len(text.encode("utf-8")) == byte_count
    expected = [text] if merged else [first, tail]
    assert [text[u.start:u.end] for u in units] == expected
    assert [u.context_start for u in units] == [0] + [u.end for u in units[:-1]]
    assert [u.unit_id for u in units] == ["N03:U000", "N03:U001"][:len(expected)]


@pytest.mark.parametrize("separator", ["\u2028", "\u2029", "\x85", "\v", "\f"])
def test_unicode_separator_does_not_create_a_heading(separator):
    text = f"正文{separator}# 出生地：瑞典\n附注\n"
    unit, = source_units(text, source_id="N01")
    assert (unit.start, unit.end, unit.line_end, unit.heading) == (0, len(text), 2, "")


@pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"])
def test_quoted_heading_does_not_swallow_setext_title(newline):
    text = newline.join(["> # quote", "出生地：瑞典", "---", "正文"])
    quote, body = source_units(text, source_id="N02")
    assert text[quote.start:quote.end] == "> # quote" + newline
    assert text[body.start:body.end] == "正文"
    assert body.heading == "出生地：瑞典" + newline + "---"
    assert [text[a:b] for a, b in body.heading_ranges] == [body.heading + newline]


def test_ten_digit_number_belongs_to_setext_heading():
    text = "Country\n0000000001. Sweden\n---\nDetails"
    body, = source_units(text, source_id="N01")
    assert body.heading == "Country\n0000000001. Sweden\n---"
    assert text[body.start:body.end] == "Details"


def test_heading_only_facts_keep_source_order_and_parent():
    text = "# Patient\n## Country: Sweden\n## Year: 2020\n"
    units = source_units(text, source_id="N01")
    assert [text[u.start:u.end] for u in units] == text.splitlines(keepends=True)
    assert [u.heading for u in units] == ["", "# Patient", "# Patient"]


def test_unseparated_table_row_is_not_a_setext_heading():
    text = "| key | value |\n| --- | --- |\nLinux | Windows\n---\nDetails"
    table, body = source_units(text, source_id="N01")
    assert text[table.start:table.end].endswith("Linux | Windows\n")
    assert body.heading == "" and text[body.start:body.end] == "Details"


def test_thematic_break_separates_paragraphs():
    text = "First\n\n---\n\nSecond"
    assert [text[u.start:u.end] for u in source_units(text, source_id="N01")] == ["First\n", "Second"]


def test_list_continuation_stays_with_list_before_next_section():
    items = "- first\ncontinued\n"
    text = items + "\n# Next\nbody"
    listing, body = source_units(text, source_id="N01")
    assert text[listing.start:listing.end] == items
    assert (body.context_start, body.heading, text[body.start:body.end]) == (len(items), "# Next", "body")


@pytest.mark.parametrize("text", [
    "~~~\na|b\n\t", "~~~python\nx = 1\n\n", "- ~~~\n  x\n    \n", "1. ~~~\n   x\n\n",
    "<pre>\nline\n\n", "- <pre>\n  line\n  \n",
    "- " * 11 + "# Inner\noutside\n", "- " * 10 + "item\n\n",
    "# Plan\n" + "> " * 20 + "nested\n\n# Next\nbody",
])
def test_raw_blocks_and_nesting_limit_preserve_full_source(text):
    block, = source_units(text, source_id="N01")
    assert (block.start, block.end, block.line_start, block.line_end) == (0, len(text), 1, len(text.splitlines()))
    assert not block.heading and not block.heading_ranges


@pytest.mark.parametrize("separator", ["", "\n"])
def test_link_definitions_keep_their_own_ranges(separator):
    first = "[a]: /" + "a" * 800 + "\n"
    second = "[b]: /" + "b" * 800 + "\n"
    text = first + separator + second
    assert [text[u.start:u.end] for u in source_units(text, source_id="N01")] == [first, second]


@pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"])
@pytest.mark.parametrize("terminated", [False, True])
def test_quoted_table_ending_with_empty_quote_preserves_source(newline, terminated):
    text = newline.join(["> | A | B |", "> | --- | --- |", "> | 1 | 2 |", ">"])
    if terminated:
        text += newline
    block, = source_units(text, source_id="N01")
    assert (block.start, block.end, text[block.start:block.end]) == (0, len(text), text)
    assert (block.line_start, block.line_end) == (1, 4)
