"""Tests for rootcoz.jira_markup shared parser and dual renderers (wiki + ADF)."""

from __future__ import annotations

import re
import time
from typing import Any

import pytest

from rootcoz.jira_markup import text_to_adf, text_to_jira_wiki

_NON_EMPTY_CONTAINERS = frozenset(
    {
        "blockquote",
        "bulletList",
        "orderedList",
        "listItem",
        "table",
        "tableRow",
        "tableHeader",
        "tableCell",
    }
)
_VALID_BLOCKQUOTE_CHILDREN = frozenset(
    {"paragraph", "bulletList", "orderedList", "codeBlock"}
)
_CODE_INCOMPATIBLE_MARKS = frozenset({"strong", "em", "strike"})


def _assert_valid_adf(doc: dict[str, Any]) -> None:
    """Recursively verify ADF v1 schema invariants across the whole document."""
    assert doc["type"] == "doc"
    assert doc["version"] == 1
    assert isinstance(doc["content"], list)

    def _walk(node: dict[str, Any]) -> None:
        node_type = node["type"]
        if node_type == "text":
            assert isinstance(node.get("text"), str)
            assert len(node["text"]) >= 1, f"Empty text node found: {node}"
            marks = node.get("marks", [])
            mark_types = [m["type"] for m in marks]
            assert len(mark_types) == len(set(mark_types)), (
                f"Duplicate marks on text node: {node}"
            )
            if "code" in mark_types:
                assert not (set(mark_types) & _CODE_INCOMPATIBLE_MARKS), (
                    f"Incompatible marks combined with code mark: {node}"
                )
            for mark in marks:
                if mark["type"] == "link":
                    href = mark["attrs"]["href"]
                    assert href.startswith(("http://", "https://")), (
                        f"Unsafe href in ADF link mark: {href}"
                    )
            return

        if node_type in _NON_EMPTY_CONTAINERS:
            children = node.get("content")
            assert isinstance(children, list) and len(children) >= 1, (
                f"Container {node_type} must have non-empty content: {node}"
            )

        if node_type == "blockquote":
            for child in node["content"]:
                assert child["type"] in _VALID_BLOCKQUOTE_CHILDREN, (
                    f"Invalid blockquote child {child['type']}: {child}"
                )

        if node_type == "table":
            row_lengths = [len(row["content"]) for row in node["content"]]
            assert len(set(row_lengths)) == 1, f"Ragged ADF table rows: {row_lengths}"

        for child in node.get("content", []):
            _walk(child)

    for top in doc["content"]:
        _walk(top)


def _adf_text_nodes(node: dict[str, Any]) -> list[dict[str, Any]]:
    """Collect all ADF text leaf nodes in document order."""
    out: list[dict[str, Any]] = []
    if node.get("type") == "text":
        out.append(node)
    for child in node.get("content", []):
        out.extend(_adf_text_nodes(child))
    return out


class TestHeadings:
    def test_markdown_atx_headings_levels_1_to_6(self) -> None:
        md = "\n\n".join(f"{'#' * lvl} Level {lvl}" for lvl in range(1, 7))
        wiki = text_to_jira_wiki(md)
        for lvl in range(1, 7):
            assert f"h{lvl}. Level {lvl}" in wiki
        assert "#" not in wiki

        adf = text_to_adf(md)
        _assert_valid_adf(adf)
        assert [
            (n["type"], n["attrs"]["level"], n["content"][0]["text"])
            for n in adf["content"]
        ] == [("heading", lvl, f"Level {lvl}") for lvl in range(1, 7)]

    def test_markdown_heading_trailing_hashes_and_c_sharp(self) -> None:
        md = "## Environment ##\n\n## C#"
        wiki = text_to_jira_wiki(md)
        assert wiki == "h2. Environment\n\nh2. C#"

        adf = text_to_adf(md)
        _assert_valid_adf(adf)
        assert [n["content"][0]["text"] for n in adf["content"]] == [
            "Environment",
            "C#",
        ]

    def test_hash_without_space_stays_plain_text(self) -> None:
        text = "#685 is tracked here"
        assert text_to_jira_wiki(text) == "#685 is tracked here"
        adf = text_to_adf(text)
        _assert_valid_adf(adf)
        assert adf["content"][0]["type"] == "paragraph"
        assert adf["content"][0]["content"][0]["text"] == "#685 is tracked here"

    @pytest.mark.parametrize("raw", ["##   ", "## ###", "h2.   "])
    def test_empty_headings_fall_back_to_plain_paragraph(self, raw: str) -> None:
        adf = text_to_adf(raw)
        _assert_valid_adf(adf)
        assert all(n["type"] != "heading" for n in adf["content"])
        assert adf["content"][0]["type"] == "paragraph"
        assert text_to_jira_wiki(raw) == raw

    def test_wiki_headings_preserved_without_double_conversion(self) -> None:
        wiki_in = "h2. Test Failure\nh3. Details"
        assert text_to_jira_wiki(wiki_in) == "h2. Test Failure\n\nh3. Details"
        adf = text_to_adf(wiki_in)
        _assert_valid_adf(adf)
        assert [n["attrs"]["level"] for n in adf["content"]] == [2, 3]


class TestCodeBlocks:
    def test_fenced_json_block_preserves_braces_verbatim(self) -> None:
        md = '```json\n{"group": "v1", "nested": {"k": 1}}\n```'
        wiki = text_to_jira_wiki(md)
        assert wiki == '{code:json}\n{"group": "v1", "nested": {"k": 1}}\n{code}'
        assert "```" not in wiki

        adf = text_to_adf(md)
        _assert_valid_adf(adf)
        cb = adf["content"][0]
        assert cb == {
            "type": "codeBlock",
            "attrs": {"language": "json"},
            "content": [
                {"type": "text", "text": '{"group": "v1", "nested": {"k": 1}}'}
            ],
        }

    def test_tilde_and_longer_backtick_fences(self) -> None:
        md = "~~~py\nprint('hi')\n~~~\n\n````yaml\nfoo: ```bar```\n````"
        wiki = text_to_jira_wiki(md)
        assert "{code:python}\nprint('hi')\n{code}" in wiki
        assert "{code:yaml}\nfoo: ```bar```\n{code}" in wiki

        adf = text_to_adf(md)
        _assert_valid_adf(adf)
        assert adf["content"][0]["attrs"] == {"language": "python"}
        assert adf["content"][1]["attrs"] == {"language": "yaml"}
        assert adf["content"][1]["content"][0]["text"] == "foo: ```bar```"

    @pytest.mark.parametrize(
        ("info", "expected"),
        [
            ("py", "python"),
            ("js", "javascript"),
            ("ts", "typescript"),
            ("yml", "yaml"),
            ("sh", "bash"),
            ("shell", "bash"),
            ("dockerfile", "docker"),
            ("text", "none"),
            ("plaintext", "none"),
            ("C++", "c++"),
            ("C#", "c#"),
        ],
    )
    def test_language_aliases_and_normalization(self, info: str, expected: str) -> None:
        md = f"```{info}\nx\n```"
        assert text_to_jira_wiki(md) == f"{{code:{expected}}}\nx\n{{code}}"
        adf = text_to_adf(md)
        _assert_valid_adf(adf)
        assert adf["content"][0]["attrs"] == {"language": expected}

    @pytest.mark.parametrize(
        "bad_info",
        [
            "python}evil",
            "python|title=x",
            "python:bad",
            "python=bad",
            "a" * 33,
        ],
    )
    def test_language_injection_is_dropped(self, bad_info: str) -> None:
        md = f"```{bad_info}\nx = 1\n```"
        wiki = text_to_jira_wiki(md)
        assert wiki == "{code}\nx = 1\n{code}"
        assert bad_info not in wiki

        adf = text_to_adf(md)
        _assert_valid_adf(adf)
        assert "attrs" not in adf["content"][0]

    def test_wiki_code_params_and_noformat(self) -> None:
        text = (
            "{code:language=py|linenumbers=true}\nx = 1\n{code}\n\n"
            "{code:yml|title=Config}\na: 1\n{code}\n\n"
            "{NOFORMAT}\nraw **text**\n{NOFORMAT}"
        )
        wiki = text_to_jira_wiki(text)
        assert "{code:python}\nx = 1\n{code}" in wiki
        assert "{code:yaml}\na: 1\n{code}" in wiki
        assert "{noformat}\nraw **text**\n{noformat}" in wiki

        adf = text_to_adf(text)
        _assert_valid_adf(adf)
        assert adf["content"][0]["attrs"] == {"language": "python"}
        assert adf["content"][1]["attrs"] == {"language": "yaml"}
        assert "attrs" not in adf["content"][2]
        assert adf["content"][2]["content"][0]["text"] == "raw **text**"

    def test_unterminated_fences_preserve_content(self) -> None:
        for raw in (
            '```json\n{"a": 1}',
            "~~~\nkept",
            "{code}\nkept",
            "{noformat}\nkept",
        ):
            adf = text_to_adf(raw)
            _assert_valid_adf(adf)
            assert adf["content"][0]["type"] == "codeBlock"
            assert adf["content"][0]["content"][0]["text"]

    def test_empty_code_block_omits_empty_text_node_in_adf(self) -> None:
        adf = text_to_adf("```\n```")
        _assert_valid_adf(adf)
        assert adf["content"] == [{"type": "codeBlock"}]

    def test_macro_breakout_code_in_markdown_switches_to_noformat(self) -> None:
        md = "```text\nhello\n{code}evil\nworld\n```"
        wiki = text_to_jira_wiki(md)
        assert wiki.startswith("{noformat}\n")
        assert wiki.endswith("\n{noformat}")
        assert "{code}evil" in wiki
        # Ensure closing tag never appears inside the body
        body = wiki.removeprefix("{noformat}\n").removesuffix("\n{noformat}")
        assert "{noformat" not in body.lower()

    def test_macro_breakout_noformat_switches_to_code(self) -> None:
        md = "{noformat}\nhello\n{NoFormat}evil\n{noformat}"
        wiki = text_to_jira_wiki(md)
        assert wiki.startswith("{code}\n")
        assert wiki.endswith("\n{code}")
        body = wiki.removeprefix("{code}\n").removesuffix("\n{code}")
        assert "{code" not in body.lower()
        assert "{NoFormat}evil" in body

    def test_macro_breakout_both_code_and_noformat_never_embeds_closing_tag(
        self,
    ) -> None:
        md = "```\nline1\n{code}break1\n{noformat}break2\n{CODE:java}break3\nline5\n```"
        wiki = text_to_jira_wiki(md)
        # Verify every {code}...{code} segment has zero literal `{code` in its body
        segments = re.findall(
            r"\{code(?::[^}]*)?\}\n(.*?)\n\{code\}", wiki, flags=re.DOTALL
        )
        assert segments
        for seg in segments:
            assert "{code" not in seg.lower()
        # Verify zero data loss
        for token in ("line1", "break1", "break2", "break3", "line5"):
            assert token in wiki
        # Escaped monospace lines used for `{code`-bearing lines
        assert r"{{\{code\}break1}}" in wiki


class TestHorizontalRules:
    @pytest.mark.parametrize("rule", ["---", "----", "***", "___", "- - -", "* * *"])
    def test_horizontal_rules_not_misread_as_lists(self, rule: str) -> None:
        assert text_to_jira_wiki(rule) == "----"
        adf = text_to_adf(rule)
        _assert_valid_adf(adf)
        assert adf["content"] == [{"type": "rule"}]

    def test_rule_preceding_paragraph_uses_single_newline_in_wiki(self) -> None:
        md = "body\n\n---\nReported by: alice"
        assert text_to_jira_wiki(md) == "body\n\n----\nReported by: alice"


class TestTables:
    def test_markdown_gfm_table_in_wiki_and_adf(self) -> None:
        md = "| Key | Val |\n| :--- | ---: |\n| a | b |\n| c | d |"
        wiki = text_to_jira_wiki(md)
        assert wiki == "|| Key || Val ||\n| a | b |\n| c | d |"
        assert "---" not in wiki

        adf = text_to_adf(md)
        _assert_valid_adf(adf)
        tbl = adf["content"][0]
        assert tbl["type"] == "table"
        assert len(tbl["content"]) == 3
        assert [c["type"] for c in tbl["content"][0]["content"]] == [
            "tableHeader",
            "tableHeader",
        ]
        assert [c["type"] for c in tbl["content"][1]["content"]] == [
            "tableCell",
            "tableCell",
        ]

    def test_single_column_markdown_table(self) -> None:
        md = "| Only |\n| --- |\n| value |"
        assert text_to_jira_wiki(md) == "|| Only ||\n| value |"
        adf = text_to_adf(md)
        _assert_valid_adf(adf)
        assert len(adf["content"][0]["content"]) == 2
        assert len(adf["content"][0]["content"][0]["content"]) == 1

    def test_jira_wiki_table_round_trip_and_adf(self) -> None:
        wiki_in = "|| H1 || H2 ||\n| c1 | c2 |"
        assert text_to_jira_wiki(wiki_in) == "|| H1 || H2 ||\n| c1 | c2 |"
        adf = text_to_adf(wiki_in)
        _assert_valid_adf(adf)
        tbl = adf["content"][0]
        assert tbl["type"] == "table"
        assert len(tbl["content"]) == 2
        assert (
            tbl["content"][0]["content"][0]["content"][0]["content"][0]["text"] == "H1"
        )
        assert (
            tbl["content"][1]["content"][1]["content"][0]["content"][0]["text"] == "c2"
        )

    def test_table_pipes_inside_code_wiki_mono_links_and_escaped(self) -> None:
        md = (
            "| Expr | Link | Esc |\n"
            "| --- | --- | --- |\n"
            r"| `a | b` | [docs|https://example.com] | x \| y |"
            "\n"
            "| {{c | d}} | [site](https://example.org) |  |"
        )
        wiki = text_to_jira_wiki(md)
        assert r"{{a \| b}}" in wiki
        assert r"{{c \| d}}" in wiki
        assert "[docs|https://example.com]" in wiki
        assert "[site|https://example.org]" in wiki
        assert r"x \| y" in wiki
        # Empty cell must not collapse adjacent pipes into ||
        lines = wiki.split("\n")
        assert len(lines) == 3
        assert "||" not in lines[2]

        adf = text_to_adf(md)
        _assert_valid_adf(adf)
        tbl = adf["content"][0]
        assert len(tbl["content"]) == 3
        assert len(tbl["content"][1]["content"]) == 3
        row1_cell0 = tbl["content"][1]["content"][0]["content"][0]["content"][0]
        assert row1_cell0["text"] == "a | b"
        assert row1_cell0["marks"] == [{"type": "code"}]
        row1_cell2 = tbl["content"][1]["content"][2]["content"][0]["content"][0]
        assert row1_cell2["text"] == "x | y"

    def test_table_ipv6_links_do_not_split(self) -> None:
        md = (
            "| Host | Status |\n"
            "| --- | --- |\n"
            "| [host|https://[::1]/path] | ok |\n"
            "| [host](https://[::1]/d?f[0]=a|b) | ok |"
        )
        wiki = text_to_jira_wiki(md)
        assert wiki == (
            "|| Host || Status ||\n"
            "| [host|https://[::1]/path] | ok |\n"
            "| [host|https://[::1]/d?f%5B0%5D=a%7Cb] | ok |"
        )
        adf = text_to_adf(md)
        _assert_valid_adf(adf)
        assert [len(r["content"]) for r in adf["content"][0]["content"]] == [2, 2, 2]

    def test_table_escaped_brackets_in_wiki_link_labels_do_not_split(self) -> None:
        md = (
            "| Link | Status |\n"
            "| --- | --- |\n"
            r"| [a\[b|https://example.com] | ok |"
            "\n"
            r"| [a\]b|https://example.com] | ok |"
        )
        wiki = text_to_jira_wiki(md)
        assert wiki == (
            "|| Link || Status ||\n"
            r"| [a\[b|https://example.com] | ok |"
            "\n"
            r"| [a\]b|https://example.com] | ok |"
        )

        adf = text_to_adf(md)
        _assert_valid_adf(adf)
        tbl = adf["content"][0]
        assert [len(r["content"]) for r in tbl["content"]] == [2, 2, 2]
        row1_link = tbl["content"][1]["content"][0]["content"][0]["content"][0]
        assert row1_link == {
            "type": "text",
            "text": "a[b",
            "marks": [{"type": "link", "attrs": {"href": "https://example.com"}}],
        }
        row2_link = tbl["content"][2]["content"][0]["content"][0]["content"][0]
        assert row2_link == {
            "type": "text",
            "text": "a]b",
            "marks": [{"type": "link", "attrs": {"href": "https://example.com"}}],
        }

    def test_ragged_table_rows_are_padded_uniformly(self) -> None:
        md = "| H1 | H2 |\n| --- | --- |\n| only1 |\n| a | b | c |"
        adf = text_to_adf(md)
        _assert_valid_adf(adf)
        tbl = adf["content"][0]
        assert [len(r["content"]) for r in tbl["content"]] == [3, 3, 3]


class TestLists:
    @pytest.mark.parametrize("spaces", [2, 3, 4])
    def test_relative_nesting_with_2_3_4_spaces(self, spaces: int) -> None:
        ind1 = " " * spaces
        ind2 = " " * (spaces * 2)
        md = f"- root\n{ind1}- child\n{ind2}- grandchild\n- root2"
        wiki = text_to_jira_wiki(md)
        assert wiki == "* root\n** child\n*** grandchild\n* root2"

        adf = text_to_adf(md)
        _assert_valid_adf(adf)
        top = adf["content"][0]
        assert top["type"] == "bulletList"
        assert len(top["content"]) == 2
        child_list = top["content"][0]["content"][1]
        assert child_list["type"] == "bulletList"
        grand_list = child_list["content"][0]["content"][1]
        assert grand_list["type"] == "bulletList"

    def test_indented_first_item_anchors_at_depth_1(self) -> None:
        md = "    - first\n      - sub\n    - second"
        assert text_to_jira_wiki(md) == "* first\n** sub\n* second"
        adf = text_to_adf(md)
        _assert_valid_adf(adf)
        assert adf["content"][0]["type"] == "bulletList"
        assert len(adf["content"][0]["content"]) == 2

    def test_ordered_lists_and_mixed_switches_at_same_depth(self) -> None:
        md = "1. First\n2. Second\n- Bullet\n  1. Nested ord\n  - Nested bul"
        wiki = text_to_jira_wiki(md)
        assert wiki == "# First\n# Second\n\n* Bullet\n*# Nested ord\n** Nested bul"

        adf = text_to_adf(md)
        _assert_valid_adf(adf)
        assert adf["content"][0]["type"] == "orderedList"
        assert adf["content"][1]["type"] == "bulletList"
        nested_children = adf["content"][1]["content"][0]["content"]
        assert [c["type"] for c in nested_children] == [
            "paragraph",
            "orderedList",
            "bulletList",
        ]

    def test_bold_lines_are_not_bullet_lists(self) -> None:
        text = "*Test:* foo\n**Bold:** bar"
        wiki = text_to_jira_wiki(text)
        assert wiki == "*Test:* foo\n*Bold:* bar"
        adf = text_to_adf(text)
        _assert_valid_adf(adf)
        assert adf["content"][0]["type"] == "paragraph"

    def test_list_depth_clamped_at_8(self) -> None:
        md = "\n".join(f"{'  ' * i}- item {i}" for i in range(20))
        wiki = text_to_jira_wiki(md)
        max_stars = max(len(line.split(" ", 1)[0]) for line in wiki.split("\n") if line)
        assert max_stars == 8
        adf = text_to_adf(md)
        _assert_valid_adf(adf)

    def test_multiline_bullet_list_item_stays_single_list(self) -> None:
        md = "- First item\n  continued explanation\n- Second item"
        assert (
            text_to_jira_wiki(md) == "* First item continued explanation\n* Second item"
        )

        adf = text_to_adf(md)
        _assert_valid_adf(adf)
        assert len(adf["content"]) == 1
        bl = adf["content"][0]
        assert bl["type"] == "bulletList"
        assert len(bl["content"]) == 2
        assert bl["content"][0]["content"] == [
            {
                "type": "paragraph",
                "content": [
                    {"type": "text", "text": "First item"},
                    {"type": "hardBreak"},
                    {"type": "text", "text": "continued explanation"},
                ],
            }
        ]
        assert bl["content"][1]["content"] == [
            {"type": "paragraph", "content": [{"type": "text", "text": "Second item"}]}
        ]

    def test_multiline_ordered_and_nested_list_items(self) -> None:
        md = (
            "1. First step\n"
            "   extra detail\n"
            "   - Nested bullet\n"
            "     nested continuation\n"
            "2. Second step"
        )
        assert text_to_jira_wiki(md) == (
            "# First step extra detail\n"
            "#* Nested bullet nested continuation\n"
            "# Second step"
        )

        adf = text_to_adf(md)
        _assert_valid_adf(adf)
        assert len(adf["content"]) == 1
        ol = adf["content"][0]
        assert ol["type"] == "orderedList"
        assert len(ol["content"]) == 2
        assert ol["content"][0]["content"][0]["content"] == [
            {"type": "text", "text": "First step"},
            {"type": "hardBreak"},
            {"type": "text", "text": "extra detail"},
        ]
        nested_bl = ol["content"][0]["content"][1]
        assert nested_bl["type"] == "bulletList"
        assert nested_bl["content"][0]["content"][0]["content"] == [
            {"type": "text", "text": "Nested bullet"},
            {"type": "hardBreak"},
            {"type": "text", "text": "nested continuation"},
        ]

    def test_non_indented_paragraph_and_indented_block_interrupts_end_list(
        self,
    ) -> None:
        md_para = "- Item one\nTrailing paragraph"
        assert text_to_jira_wiki(md_para) == "* Item one\n\nTrailing paragraph"
        adf_para = text_to_adf(md_para)
        _assert_valid_adf(adf_para)
        assert [b["type"] for b in adf_para["content"]] == ["bulletList", "paragraph"]

        md_code = "- Item one\n  ```python\n  x = 1\n  ```\n- Item two"
        adf_code = text_to_adf(md_code)
        _assert_valid_adf(adf_code)
        assert [b["type"] for b in adf_code["content"]] == [
            "bulletList",
            "codeBlock",
            "bulletList",
        ]
        assert adf_code["content"][0]["content"][0]["content"][0]["content"] == [
            {"type": "text", "text": "Item one"}
        ]

        md_heading = "- Item one\n  ## Subheading"
        adf_heading = text_to_adf(md_heading)
        _assert_valid_adf(adf_heading)
        assert len(adf_heading["content"]) == 2
        assert adf_heading["content"][0]["type"] == "bulletList"
        assert adf_heading["content"][0]["content"][0]["content"][0]["content"] == [
            {"type": "text", "text": "Item one"}
        ]

    def test_nested_list_parent_continuation_attaches_to_parent(self) -> None:
        md = (
            "- parent\n"
            "  - child\n"
            "    child continuation\n"
            "  parent continuation\n"
            "- second"
        )
        assert text_to_jira_wiki(md) == (
            "* parent parent continuation\n** child child continuation\n* second"
        )

        adf = text_to_adf(md)
        _assert_valid_adf(adf)
        assert len(adf["content"]) == 1
        bl = adf["content"][0]
        assert bl["type"] == "bulletList"
        assert len(bl["content"]) == 2

        parent_content = bl["content"][0]["content"]
        assert [node["type"] for node in parent_content] == [
            "paragraph",
            "bulletList",
            "paragraph",
        ]
        assert parent_content[0]["content"] == [{"type": "text", "text": "parent"}]
        assert parent_content[1]["content"] == [
            {
                "type": "listItem",
                "content": [
                    {
                        "type": "paragraph",
                        "content": [
                            {"type": "text", "text": "child"},
                            {"type": "hardBreak"},
                            {"type": "text", "text": "child continuation"},
                        ],
                    }
                ],
            }
        ]
        assert parent_content[2]["content"] == [
            {"type": "text", "text": "parent continuation"}
        ]
        assert bl["content"][1]["content"] == [
            {"type": "paragraph", "content": [{"type": "text", "text": "second"}]}
        ]

    def test_three_level_nesting_continuation_jumps_back_to_middle_level(self) -> None:
        md = "- L1\n  - L2\n    - L3\n    L2 note"
        assert text_to_jira_wiki(md) == "* L1\n** L2 L2 note\n*** L3"

        adf = text_to_adf(md)
        _assert_valid_adf(adf)
        assert len(adf["content"]) == 1
        l1_content = adf["content"][0]["content"][0]["content"]
        assert [node["type"] for node in l1_content] == ["paragraph", "bulletList"]
        l2_content = l1_content[1]["content"][0]["content"]
        assert [node["type"] for node in l2_content] == [
            "paragraph",
            "bulletList",
            "paragraph",
        ]
        assert l2_content[0]["content"] == [{"type": "text", "text": "L2"}]
        assert l2_content[1]["content"][0]["content"] == [
            {"type": "paragraph", "content": [{"type": "text", "text": "L3"}]}
        ]
        assert l2_content[2]["content"] == [{"type": "text", "text": "L2 note"}]

    def test_indented_first_item_less_indented_line_ends_list(self) -> None:
        md = "    - deep item\n  less indented"
        assert text_to_jira_wiki(md) == "* deep item\n\n  less indented"

        adf = text_to_adf(md)
        _assert_valid_adf(adf)
        assert [b["type"] for b in adf["content"]] == ["bulletList", "paragraph"]
        assert adf["content"][0]["content"][0]["content"] == [
            {"type": "paragraph", "content": [{"type": "text", "text": "deep item"}]}
        ]
        assert adf["content"][1]["content"] == [
            {"type": "text", "text": "  less indented"}
        ]

    def test_lazy_single_space_continuation_attaches_to_top_item(self) -> None:
        md = "- first\n continued\n- second"
        assert text_to_jira_wiki(md) == "* first continued\n* second"

        adf = text_to_adf(md)
        _assert_valid_adf(adf)
        assert len(adf["content"]) == 1
        bl = adf["content"][0]
        assert bl["type"] == "bulletList"
        assert len(bl["content"]) == 2
        assert bl["content"][0]["content"] == [
            {
                "type": "paragraph",
                "content": [
                    {"type": "text", "text": "first"},
                    {"type": "hardBreak"},
                    {"type": "text", "text": "continued"},
                ],
            }
        ]
        assert bl["content"][1]["content"] == [
            {"type": "paragraph", "content": [{"type": "text", "text": "second"}]}
        ]


class TestBlockquotes:
    def test_markdown_and_wiki_blockquotes(self) -> None:
        assert text_to_jira_wiki("> Quote line") == "bq. Quote line"
        assert text_to_jira_wiki("bq. Single") == "bq. Single"

        multi = "> Line 1\n> Line 2"
        assert text_to_jira_wiki(multi) == "{quote}\nLine 1\nLine 2\n{quote}"

        adf = text_to_adf("> Quote line")
        _assert_valid_adf(adf)
        assert adf["content"][0]["type"] == "blockquote"

    @pytest.mark.parametrize("raw", [">", ">   ", "{quote}\n{quote}"])
    def test_empty_blockquote_has_valid_non_empty_adf_content(self, raw: str) -> None:
        adf = text_to_adf(raw)
        _assert_valid_adf(adf)
        assert adf["content"] == [
            {"type": "blockquote", "content": [{"type": "paragraph", "content": []}]}
        ]

    def test_nested_blockquotes_flattened_in_wiki_and_valid_in_adf(self) -> None:
        md = "> outer\n> > inner"
        wiki = text_to_jira_wiki(md)
        # Never emit nested {quote} tags
        assert wiki.lower().count("{quote}") in (0, 2)
        assert "outer" in wiki
        assert "inner" in wiki

        adf = text_to_adf(md)
        _assert_valid_adf(adf)

    def test_blockquote_with_code_containing_quote_tag_cannot_break_out(self) -> None:
        md = "> Intro\n> ```\n> {quote}injected\n> ```\n> Outro"
        wiki = text_to_jira_wiki(md)
        for seg in re.findall(r"\{quote\}\n(.*?)\n\{quote\}", wiki, flags=re.DOTALL):
            assert "{quote" not in seg.lower()
        assert "Intro" in wiki
        assert "{quote}injected" in wiki
        assert "Outro" in wiki

    def test_blockquote_with_literal_quote_in_prose_does_not_double_escape(
        self,
    ) -> None:
        md = "> Line 1\n> {quote} literal"
        wiki = text_to_jira_wiki(md)
        assert "{quote}\n" not in wiki
        assert r"bq. \{quote\} literal" in wiki
        assert r"\\{" not in wiki

    def test_adf_blockquote_flattens_disallowed_children(self) -> None:
        md = "> ## Quoted Heading\n>\n> ---\n>\n> | A | B |\n> | --- | --- |\n> | 1 | 2 |"
        adf = text_to_adf(md)
        _assert_valid_adf(adf)
        assert adf["content"][0]["type"] == "blockquote"


class TestInlinesAndSecurity:
    def test_inline_code_bold_italic_strike_and_braces(self) -> None:
        md = (
            'Error {"group": "v1"} at /results/{job_id} with `{"a": 1}`, '
            "**bold**, __strong__, _see test_valid_credentials here_, "
            "test_valid_credentials, 2 * 3 * 4, foo*bar*baz, ~~old~~, CNV-102559"
        )
        wiki = text_to_jira_wiki(md)
        assert r'Error \{"group": "v1"\}' in wiki
        assert r"/results/\{job_id\}" in wiki
        assert r'{{\{"a": 1\}}}' in wiki
        assert "*bold*" in wiki
        assert "**bold**" not in wiki
        assert "*strong*" in wiki
        assert "_see test_valid_credentials here_" in wiki
        assert "test_valid_credentials" in wiki
        assert "2 * 3 * 4" in wiki
        assert "foo*bar*baz" in wiki
        assert "-old-" in wiki
        assert "CNV-102559" in wiki

        # Idempotent round-trip for v2 wiki and clean unescaping in ADF
        assert text_to_jira_wiki(wiki) == wiki
        adf_from_md = text_to_adf(md)
        adf_from_wiki = text_to_adf(wiki)
        _assert_valid_adf(adf_from_md)
        _assert_valid_adf(adf_from_wiki)
        md_texts = "".join(n["text"] for n in _adf_text_nodes(adf_from_md))
        wiki_texts = "".join(n["text"] for n in _adf_text_nodes(adf_from_wiki))
        assert r"\{" not in wiki_texts
        assert '{"group": "v1"}' in md_texts
        assert '{"group": "v1"}' in wiki_texts

    def test_double_backtick_and_commonmark_space_stripping(self) -> None:
        md = "`` `foo` `` and `   `"
        adf = text_to_adf(md)
        _assert_valid_adf(adf)
        code_nodes = [
            n
            for n in _adf_text_nodes(adf)
            if any(m["type"] == "code" for m in n.get("marks", []))
        ]
        assert [n["text"] for n in code_nodes] == ["`foo`", "   "]

    def test_code_inside_bold_keeps_code_mark_only_in_adf(self) -> None:
        adf = text_to_adf("**`foo`** and _**`bar`**_")
        _assert_valid_adf(adf)
        code_nodes = [n for n in _adf_text_nodes(adf) if n["text"] in ("foo", "bar")]
        assert len(code_nodes) == 2
        for node in code_nodes:
            assert node["marks"] == [{"type": "code"}]

    def test_link_breakout_and_ipv6_encoding_in_wiki(self) -> None:
        md = "[click {html}](https://example.com/x]{html}a|b[0])"
        wiki = text_to_jira_wiki(md)
        assert (
            wiki == r"[click \{html\}|https://example.com/x%5D%7Bhtml%7Da%7Cb%5B0%5D]"
        )

        ipv6_md = "[host](https://[::1]/d?f[0]=a|b)"
        ipv6_wiki = text_to_jira_wiki(ipv6_md)
        assert ipv6_wiki == "[host|https://[::1]/d?f%5B0%5D=a%7Cb]"

    def test_escaped_credentialed_bracketed_url_strips_userinfo(self) -> None:
        # The `\[` before the bracketed URL stays literal, but the URL behind it
        # still goes through userinfo stripping before it becomes a link.
        md = r"\[https://user:secret@example.com/path]"  # pragma: allowlist secret
        wiki = text_to_jira_wiki(md)
        assert "user:secret" not in wiki
        assert "secret" not in wiki
        assert wiki == r"\[https://example.com/path|https://example.com/path]"

        adf = text_to_adf(md)
        _assert_valid_adf(adf)
        adf_str = str(adf)
        assert "user:secret" not in adf_str
        assert "secret" not in adf_str
        assert _adf_text_nodes(adf) == [
            {"type": "text", "text": "\\"},
            {
                "type": "text",
                "text": "https://example.com/path",
                "marks": [
                    {"type": "link", "attrs": {"href": "https://example.com/path"}}
                ],
            },
        ]

    def test_roundtrip_wiki_link_label_with_backslash_before_pipe(self) -> None:
        # A label containing `\|` is escaped to `\\|` on the way out, so the
        # wiki output re-parses as one link; the Markdown form round-trips
        # through the exact same node.
        for md in (
            r"[a\|b](https://example.com)",
            r"[a\\|b|https://example.com]",
        ):
            wiki = text_to_jira_wiki(md)
            assert wiki == r"[a\\|b|https://example.com]"
            adf = text_to_adf(md)
            _assert_valid_adf(adf)
            assert _adf_text_nodes(adf) == [
                {
                    "type": "text",
                    "text": r"a\|b",
                    "marks": [
                        {"type": "link", "attrs": {"href": "https://example.com"}}
                    ],
                }
            ]

    def test_paired_backslashes_and_url_labeled_wiki_links(self) -> None:
        # Even backslash counts before `[` stay literal text while the link
        # behind them still resolves; an escaped bracket before a URL-labeled
        # link keeps wiki_text precedence over bare_url.
        md = r"\\[label|https://example.com]"
        wiki = text_to_jira_wiki(md)
        assert wiki == r"\\[label|https://example.com]"
        adf = text_to_adf(md)
        _assert_valid_adf(adf)
        assert _adf_text_nodes(adf) == [
            {"type": "text", "text": r"\\"},
            {
                "type": "text",
                "text": "label",
                "marks": [{"type": "link", "attrs": {"href": "https://example.com"}}],
            },
        ]

        table_md = (
            "| H1 | H2 |\n| --- | --- |\n" + r"| \\[label|https://example.com] | ok |"
        )
        assert r"\\[label|https://example.com]" in text_to_jira_wiki(table_md)
        table_adf = text_to_adf(table_md)
        _assert_valid_adf(table_adf)
        assert {
            "type": "text",
            "text": "label",
            "marks": [{"type": "link", "attrs": {"href": "https://example.com"}}],
        } in _adf_text_nodes(table_adf)

        url_md = r"\[https://label.example/path|https://dest.example]"
        assert text_to_jira_wiki(url_md) == url_md
        url_adf = text_to_adf(url_md)
        _assert_valid_adf(url_adf)
        assert _adf_text_nodes(url_adf) == [
            {"type": "text", "text": "\\"},
            {
                "type": "text",
                "text": "https://label.example/path",
                "marks": [{"type": "link", "attrs": {"href": "https://dest.example"}}],
            },
        ]

    def test_unsafe_links_degrade_to_plain_text(self) -> None:
        for md in (
            "[click](javascript:alert(1))",
            "[click](data:text/html,boom)",
            "[click|javascript:alert(1)]",
        ):
            wiki = text_to_jira_wiki(md)
            assert wiki == "click"
            assert "javascript:" not in wiki
            assert "data:" not in wiki

            adf = text_to_adf(md)
            _assert_valid_adf(adf)
            nodes = _adf_text_nodes(adf)
            assert len(nodes) == 1
            assert nodes[0] == {"type": "text", "text": "click"}

    def test_bare_brackets_stay_plain_text(self) -> None:
        text = "[ERROR] item [0] for [job_id]"
        assert text_to_jira_wiki(text) == text
        adf = text_to_adf(text)
        _assert_valid_adf(adf)
        for node in _adf_text_nodes(adf):
            assert not node.get("marks")

    def test_credentialed_links_strip_userinfo_everywhere(self) -> None:
        md = (
            "[build](https://user:secret@jenkins.example/1) "  # pragma: allowlist secret
            "[https://user:secret@jenkins.example/2] "  # pragma: allowlist secret
            "[https://user:secret@bad host/3]"  # pragma: allowlist secret
        )
        wiki = text_to_jira_wiki(md)
        assert "user:secret" not in wiki
        assert "secret" not in wiki
        assert "[build|https://jenkins.example/1]" in wiki
        assert "[https://jenkins.example/2|https://jenkins.example/2]" in wiki
        assert "https://bad host/3" in wiki

        adf = text_to_adf(md)
        _assert_valid_adf(adf)
        adf_str = str(adf)
        assert "user:secret" not in adf_str
        assert "secret" not in adf_str
        link_nodes = [
            n
            for n in _adf_text_nodes(adf)
            if any(m["type"] == "link" for m in n.get("marks", []))
        ]
        assert len(link_nodes) == 2
        assert link_nodes[0]["text"] == "build"
        assert link_nodes[0]["marks"] == [
            {"type": "link", "attrs": {"href": "https://jenkins.example/1"}}
        ]
        assert link_nodes[1]["text"] == "https://jenkins.example/2"
        assert link_nodes[1]["marks"] == [
            {"type": "link", "attrs": {"href": "https://jenkins.example/2"}}
        ]

    def test_line_ending_normalization_preserves_non_crlf_separators(self) -> None:
        raw = "## Title\r\nline1\rline2\vkept\fkept\u2028kept\u2029kept"
        wiki = text_to_jira_wiki(raw)
        assert "\r" not in wiki
        assert "h2. Title" in wiki
        assert "line2\vkept\fkept\u2028kept\u2029kept" in wiki

        adf = text_to_adf(raw)
        _assert_valid_adf(adf)
        joined = "".join(n["text"] for n in _adf_text_nodes(adf))
        assert "line2\vkept\fkept\u2028kept\u2029kept" in joined


class TestAdversarialPerformance:
    @pytest.mark.parametrize(
        "payload",
        [
            "_ " * 5000,
            "_a " * 5000,
            "* " * 5000,
            "*a " * 5000,
            "**a " * 5000,
            "[a" * 5000,
            "[a](http://x" * 2000,
            r"\[" * 5000,
            r"\\[" * 5000,
            r"\\\[" * 5000,
            r"[\[" * 5000,
            r"\[" * 5000 + "|unclosed",
            "> " * 100 + "deep",
            "\n".join(f"{'  ' * i}- item" for i in range(1000)),
        ],
    )
    def test_adversarial_inputs_complete_quickly_without_recursion_error(
        self, payload: str
    ) -> None:
        t0 = time.process_time()
        wiki = text_to_jira_wiki(payload)
        adf = text_to_adf(payload)
        elapsed = time.process_time() - t0
        assert elapsed < 0.5, (
            f"Too slow ({elapsed:.3f}s CPU time) for adversarial payload"
        )
        assert isinstance(wiki, str)
        _assert_valid_adf(adf)

    @pytest.mark.parametrize(
        "row",
        [
            "| " + "{{a" * 5000 + "}} | ok |",
            "| " + " ".join("`" * k + "x" for k in range(1, 200)) + " | ok |",
            "| " + "[a" * 5000 + " | ok |",
            "| " + r"\[" * 5000 + "[ | ok |",
            "| " + "[a](x[a]()" * 2000 + " | ok |",
        ],
    )
    def test_adversarial_table_rows_stay_linear(self, row: str) -> None:
        md = f"| Col1 | Col2 |\n| --- | --- |\n{row}"
        t0 = time.process_time()
        wiki = text_to_jira_wiki(md)
        adf = text_to_adf(md)
        elapsed = time.process_time() - t0
        assert elapsed < 0.5, (
            f"Too slow ({elapsed:.3f}s CPU time) for adversarial table row"
        )
        assert isinstance(wiki, str)
        _assert_valid_adf(adf)
        assert adf["content"][0]["type"] == "table"
        assert len(adf["content"][0]["content"][1]["content"]) == 2
