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
    assert (
        doc["type"] == "doc"
        and doc["version"] == 1
        and isinstance(doc["content"], list)
    )

    def _walk(node: dict[str, Any]) -> None:
        node_type = node["type"]
        if node_type == "text":
            assert isinstance(node.get("text"), str) and len(node["text"]) >= 1, (
                f"Empty text node: {node}"
            )
            mark_types = [m["type"] for m in node.get("marks", [])]
            assert len(mark_types) == len(set(mark_types)), f"Duplicate marks: {node}"
            if "code" in mark_types:
                assert not (set(mark_types) & _CODE_INCOMPATIBLE_MARKS), (
                    f"Incompatible marks with code: {node}"
                )
            for mark in node.get("marks", []):
                if mark["type"] == "link":
                    assert mark["attrs"]["href"].startswith(("http://", "https://")), (
                        f"Unsafe href: {mark}"
                    )
            return
        if node_type in _NON_EMPTY_CONTAINERS:
            children = node.get("content")
            assert isinstance(children, list) and len(children) >= 1, (
                f"Empty container {node_type}: {node}"
            )
        if node_type == "blockquote":
            for child in node["content"]:
                assert child["type"] in _VALID_BLOCKQUOTE_CHILDREN, (
                    f"Invalid blockquote child: {child}"
                )
        if node_type == "table":
            assert len({len(row["content"]) for row in node["content"]}) == 1, (
                "Ragged ADF table rows"
            )
        for child in node.get("content", []):
            _walk(child)

    for top in doc["content"]:
        _walk(top)


def _adf_text_nodes(node: dict[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = [node] if node.get("type") == "text" else []
    for child in node.get("content", []):
        out.extend(_adf_text_nodes(child))
    return out


class TestHeadings:
    @pytest.mark.parametrize(
        ("raw", "expected_wiki", "expected_nodes"),
        [
            (
                "\n\n".join(f"{'#' * lvl} Level {lvl}" for lvl in range(1, 7)),
                "\n\n".join(f"h{lvl}. Level {lvl}" for lvl in range(1, 7)),
                [("heading", lvl, f"Level {lvl}") for lvl in range(1, 7)],
            ),
            (
                "## Environment ##\n\n## C#",
                "h2. Environment\n\nh2. C#",
                [("heading", 2, "Environment"), ("heading", 2, "C#")],
            ),
            (
                "#685 is tracked here",
                "#685 is tracked here",
                [("paragraph", None, "#685 is tracked here")],
            ),
            (
                "h2. Test Failure\nh3. Details",
                "h2. Test Failure\n\nh3. Details",
                [("heading", 2, "Test Failure"), ("heading", 3, "Details")],
            ),
        ],
    )
    def test_headings_wiki_and_adf(
        self,
        raw: str,
        expected_wiki: str,
        expected_nodes: list[tuple[str, int | None, str]],
    ) -> None:
        assert text_to_jira_wiki(raw) == expected_wiki
        adf = text_to_adf(raw)
        _assert_valid_adf(adf)
        assert [
            (n["type"], n.get("attrs", {}).get("level"), n["content"][0]["text"])
            for n in adf["content"]
        ] == expected_nodes

    @pytest.mark.parametrize("raw", ["##   ", "## ###", "h2.   "])
    def test_empty_headings_fall_back_to_plain_paragraph(self, raw: str) -> None:
        adf = text_to_adf(raw)
        _assert_valid_adf(adf)
        assert (
            adf["content"][0]["type"] == "paragraph" and text_to_jira_wiki(raw) == raw
        )


class TestCodeBlocks:
    @pytest.mark.parametrize(
        ("md", "expected_wiki", "expected_blocks"),
        [
            (
                '```json\n{"group": "v1", "nested": {"k": 1}}\n```',
                '{code:json}\n{"group": "v1", "nested": {"k": 1}}\n{code}',
                [("json", '{"group": "v1", "nested": {"k": 1}}')],
            ),
            (
                "~~~py\nprint('hi')\n~~~\n\n````yaml\nfoo: ```bar```\n````",
                "{code:python}\nprint('hi')\n{code}\n\n{code:yaml}\nfoo: ```bar```\n{code}",
                [("python", "print('hi')"), ("yaml", "foo: ```bar```")],
            ),
            (
                (
                    "{code:language=py|linenumbers=true}\nx = 1\n{code}\n\n{code:yml|title=Config}\na: 1\n{code}\n\n{NOFORMAT}\nraw **text**\n{NOFORMAT}"
                ),
                (
                    "{code:python}\nx = 1\n{code}\n\n{code:yaml}\na: 1\n{code}\n\n{noformat}\nraw **text**\n{noformat}"
                ),
                [("python", "x = 1"), ("yaml", "a: 1"), (None, "raw **text**")],
            ),
        ],
    )
    def test_fenced_and_wiki_code_blocks(
        self, md: str, expected_wiki: str, expected_blocks: list[tuple[str | None, str]]
    ) -> None:
        assert text_to_jira_wiki(md) == expected_wiki
        adf = text_to_adf(md)
        _assert_valid_adf(adf)
        assert [
            (b.get("attrs", {}).get("language"), b["content"][0]["text"])
            for b in adf["content"]
        ] == expected_blocks
        assert all(b["type"] == "codeBlock" for b in adf["content"])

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
        ["python}evil", "python|title=x", "python:bad", "python=bad", "a" * 33],
    )
    def test_language_injection_is_dropped(self, bad_info: str) -> None:
        md = f"```{bad_info}\nx = 1\n```"
        wiki = text_to_jira_wiki(md)
        assert wiki == "{code}\nx = 1\n{code}" and bad_info not in wiki
        adf = text_to_adf(md)
        _assert_valid_adf(adf)
        assert "attrs" not in adf["content"][0]

    def test_unterminated_and_empty_fences(self) -> None:
        for raw in (
            '```json\n{"a": 1}',
            "~~~\nkept",
            "{code}\nkept",
            "{noformat}\nkept",
        ):
            adf = text_to_adf(raw)
            _assert_valid_adf(adf)
            assert (
                adf["content"][0]["type"] == "codeBlock"
                and adf["content"][0]["content"][0]["text"]
            )
        empty_adf = text_to_adf("```\n```")
        _assert_valid_adf(empty_adf)
        assert empty_adf["content"] == [{"type": "codeBlock"}]

    @pytest.mark.parametrize(
        ("md", "outer_tag", "payload"),
        [
            ("```text\nhello\n{code}evil\nworld\n```", "noformat", "{code}evil"),
            ("{noformat}\nhello\n{NoFormat}evil\n{noformat}", "code", "{NoFormat}evil"),
        ],
    )
    def test_macro_breakout_switches_delimiter(
        self, md: str, outer_tag: str, payload: str
    ) -> None:
        wiki = text_to_jira_wiki(md)
        assert wiki.startswith(f"{{{outer_tag}}}\n") and wiki.endswith(
            f"\n{{{outer_tag}}}"
        )
        body = wiki.removeprefix(f"{{{outer_tag}}}\n").removesuffix(
            f"\n{{{outer_tag}}}"
        )
        assert f"{{{outer_tag}" not in body.lower() and payload in body

    def test_macro_breakout_both_code_and_noformat_never_embeds_closing_tag(
        self,
    ) -> None:
        md = "```\nline1\n{code}break1\n{noformat}break2\n{CODE:java}break3\nline5\n```"
        wiki = text_to_jira_wiki(md)
        segments = re.findall(
            r"\{code(?::[^}]*)?\}\n(.*?)\n\{code\}", wiki, flags=re.DOTALL
        )
        assert segments and all("{code" not in seg.lower() for seg in segments)
        for token in ("line1", "break1", "break2", "break3", "line5"):
            assert token in wiki
        assert r"{{\{code\}break1}}" in wiki


class TestHorizontalRulesAndTables:
    @pytest.mark.parametrize("rule", ["---", "----", "***", "___", "- - -", "* * *"])
    def test_horizontal_rules_not_misread_as_lists(self, rule: str) -> None:
        assert text_to_jira_wiki(rule) == "----"
        adf = text_to_adf(rule)
        _assert_valid_adf(adf)
        assert adf["content"] == [{"type": "rule"}]
        assert (
            text_to_jira_wiki(f"body\n\n{rule}\nReported by: alice")
            == "body\n\n----\nReported by: alice"
        )

    @pytest.mark.parametrize(
        ("raw", "expected_wiki", "expected_shape", "header_types"),
        [
            (
                "| Key | Val |\n| :--- | ---: |\n| a | b |\n| c | d |",
                "|| Key || Val ||\n| a | b |\n| c | d |",
                [2, 2, 2],
                ["tableHeader", "tableHeader"],
            ),
            (
                "| Only |\n| --- |\n| value |",
                "|| Only ||\n| value |",
                [1, 1],
                ["tableHeader"],
            ),
            (
                "|| H1 || H2 ||\n| c1 | c2 |",
                "|| H1 || H2 ||\n| c1 | c2 |",
                [2, 2],
                ["tableHeader", "tableHeader"],
            ),
            (
                "| H1 | H2 |\n| --- | --- |\n| only1 |\n| a | b | c |",
                None,
                [3, 3, 3],
                ["tableHeader", "tableHeader", "tableHeader"],
            ),
        ],
    )
    def test_basic_tables_wiki_and_adf(
        self,
        raw: str,
        expected_wiki: str | None,
        expected_shape: list[int],
        header_types: list[str],
    ) -> None:
        if expected_wiki is not None:
            assert text_to_jira_wiki(raw) == expected_wiki
        adf = text_to_adf(raw)
        _assert_valid_adf(adf)
        tbl = adf["content"][0]
        assert (
            tbl["type"] == "table"
            and [len(r["content"]) for r in tbl["content"]] == expected_shape
        )
        assert [c["type"] for c in tbl["content"][0]["content"]] == header_types
        assert all(c["type"] == "tableCell" for c in tbl["content"][1]["content"])

    def test_table_pipes_inside_code_wiki_mono_links_and_escaped(self) -> None:
        md = (
            "| Expr | Link | Esc |\n| --- | --- | --- |\n"
            r"| `a | b` | [docs|https://example.com] | x \| y |" + "\n"
            "| {{c | d}} | [site](https://example.org) |  |"
        )
        wiki = text_to_jira_wiki(md)
        for sub in (
            r"{{a \| b}}",
            r"{{c \| d}}",
            "[docs|https://example.com]",
            "[site|https://example.org]",
            r"x \| y",
        ):
            assert sub in wiki
        lines = wiki.split("\n")
        assert len(lines) == 3 and "||" not in lines[2]

        adf = text_to_adf(md)
        _assert_valid_adf(adf)
        tbl = adf["content"][0]
        assert [len(r["content"]) for r in tbl["content"]] == [3, 3, 3]
        assert tbl["content"][1]["content"][0]["content"][0]["content"][0] == {
            "type": "text",
            "text": "a | b",
            "marks": [{"type": "code"}],
        }
        assert (
            tbl["content"][1]["content"][2]["content"][0]["content"][0]["text"]
            == "x | y"
        )

    @pytest.mark.parametrize(
        ("md", "expected_wiki", "expected_link_texts"),
        [
            (
                (
                    "| Host | Status |\n| --- | --- |\n| [host|https://[::1]/path] | ok |\n| [host](https://[::1]/d?f[0]=a|b) | ok |"
                ),
                (
                    "|| Host || Status ||\n| [host|https://[::1]/path] | ok |\n| [host|https://[::1]/d?f%5B0%5D=a%7Cb] | ok |"
                ),
                ["host", "host"],
            ),
            (
                "| Link | Status |\n| --- | --- |\n"
                + r"| [a\[b|https://example.com] | ok |"
                + "\n"
                + r"| [a\]b|https://example.com] | ok |",
                "|| Link || Status ||\n"
                + r"| [a\[b|https://example.com] | ok |"
                + "\n"
                + r"| [a\]b|https://example.com] | ok |",
                ["a[b", "a]b"],
            ),
        ],
    )
    def test_table_special_links_do_not_split(
        self, md: str, expected_wiki: str, expected_link_texts: list[str]
    ) -> None:
        assert text_to_jira_wiki(md) == expected_wiki
        adf = text_to_adf(md)
        _assert_valid_adf(adf)
        tbl = adf["content"][0]
        assert [len(r["content"]) for r in tbl["content"]] == [2, 2, 2]
        assert [
            tbl["content"][i]["content"][0]["content"][0]["content"][0]["text"]
            for i in (1, 2)
        ] == expected_link_texts


class TestLists:
    @pytest.mark.parametrize("spaces", [2, 3, 4])
    def test_relative_nesting_with_2_3_4_spaces(self, spaces: int) -> None:
        ind1, ind2 = " " * spaces, " " * (spaces * 2)
        md = f"- root\n{ind1}- child\n{ind2}- grandchild\n- root2"
        assert text_to_jira_wiki(md) == "* root\n** child\n*** grandchild\n* root2"
        adf = text_to_adf(md)
        _assert_valid_adf(adf)
        top = adf["content"][0]
        assert top["type"] == "bulletList" and len(top["content"]) == 2
        child_list = top["content"][0]["content"][1]
        assert (
            child_list["type"] == "bulletList"
            and child_list["content"][0]["content"][1]["type"] == "bulletList"
        )

    @pytest.mark.parametrize(
        ("md", "expected_wiki", "expected_top_types"),
        [
            (
                "    - first\n      - sub\n    - second",
                "* first\n** sub\n* second",
                ["bulletList"],
            ),
            (
                "1. First\n2. Second\n- Bullet\n  1. Nested ord\n  - Nested bul",
                "# First\n# Second\n\n* Bullet\n*# Nested ord\n** Nested bul",
                ["orderedList", "bulletList"],
            ),
            ("*Test:* foo\n**Bold:** bar", "*Test:* foo\n*Bold:* bar", ["paragraph"]),
        ],
    )
    def test_list_variants_and_depth_clamp(
        self, md: str, expected_wiki: str, expected_top_types: list[str]
    ) -> None:
        assert text_to_jira_wiki(md) == expected_wiki
        adf = text_to_adf(md)
        _assert_valid_adf(adf)
        assert [b["type"] for b in adf["content"]] == expected_top_types
        deep_md = "\n".join(f"{'  ' * i}- item {i}" for i in range(20))
        assert (
            max(
                len(line.split(" ", 1)[0])
                for line in text_to_jira_wiki(deep_md).split("\n")
            )
            == 8
        )
        _assert_valid_adf(text_to_adf(deep_md))

    @pytest.mark.parametrize(
        ("md", "expected_wiki", "expected_list_type"),
        [
            (
                "- First item\n  continued explanation\n- Second item",
                "* First item continued explanation\n* Second item",
                "bulletList",
            ),
            (
                "- first\n continued\n- second",
                "* first continued\n* second",
                "bulletList",
            ),
            (
                "1. First step\n   extra detail\n   - Nested bullet\n     nested continuation\n2. Second step",
                "# First step extra detail\n#* Nested bullet nested continuation\n# Second step",
                "orderedList",
            ),
            (
                "- parent\n  - child\n    child continuation\n  parent continuation\n- second",
                "* parent parent continuation\n** child child continuation\n* second",
                "bulletList",
            ),
            (
                "- L1\n  - L2\n    - L3\n    L2 note",
                "* L1\n** L2 L2 note\n*** L3",
                "bulletList",
            ),
        ],
    )
    def test_list_continuations(
        self, md: str, expected_wiki: str, expected_list_type: str
    ) -> None:
        assert text_to_jira_wiki(md) == expected_wiki
        adf = text_to_adf(md)
        _assert_valid_adf(adf)
        assert (
            len(adf["content"]) == 1 and adf["content"][0]["type"] == expected_list_type
        )

    @pytest.mark.parametrize(
        ("md", "expected_types", "expected_wiki"),
        [
            (
                "- Item one\nTrailing paragraph",
                ["bulletList", "paragraph"],
                "* Item one\n\nTrailing paragraph",
            ),
            (
                "- Item one\n  ```python\n  x = 1\n  ```\n- Item two",
                ["bulletList", "codeBlock", "bulletList"],
                None,
            ),
            ("- Item one\n  ## Subheading", ["bulletList", "paragraph"], None),
            (
                "    - deep item\n  less indented",
                ["bulletList", "paragraph"],
                "* deep item\n\n  less indented",
            ),
        ],
    )
    def test_list_interruptions_end_list(
        self, md: str, expected_types: list[str], expected_wiki: str | None
    ) -> None:
        if expected_wiki is not None:
            assert text_to_jira_wiki(md) == expected_wiki
        adf = text_to_adf(md)
        _assert_valid_adf(adf)
        assert [b["type"] for b in adf["content"]] == expected_types


class TestBlockquotes:
    @pytest.mark.parametrize(
        ("raw", "expected_wiki"),
        [
            ("> Quote line", "bq. Quote line"),
            ("bq. Single", "bq. Single"),
            ("> Line 1\n> Line 2", "{quote}\nLine 1\nLine 2\n{quote}"),
        ],
    )
    def test_markdown_and_wiki_blockquotes(self, raw: str, expected_wiki: str) -> None:
        assert text_to_jira_wiki(raw) == expected_wiki
        adf = text_to_adf(raw)
        _assert_valid_adf(adf)
        assert adf["content"][0]["type"] == "blockquote"

    @pytest.mark.parametrize("raw", [">", ">   ", "{quote}\n{quote}"])
    def test_empty_blockquote_has_valid_non_empty_adf_content(self, raw: str) -> None:
        adf = text_to_adf(raw)
        _assert_valid_adf(adf)
        assert adf["content"] == [
            {"type": "blockquote", "content": [{"type": "paragraph", "content": []}]}
        ]

    @pytest.mark.parametrize(
        "md",
        [
            "> outer\n> > inner",
            "> ## Quoted Heading\n>\n> ---\n>\n> | A | B |\n> | --- | --- |\n> | 1 | 2 |",
        ],
    )
    def test_blockquote_flattening_and_adf_schema(self, md: str) -> None:
        assert text_to_jira_wiki(md).lower().count("{quote}") in (0, 2)
        adf = text_to_adf(md)
        _assert_valid_adf(adf)
        assert adf["content"][0]["type"] == "blockquote"

    def test_blockquote_with_code_containing_quote_tag_cannot_break_out(self) -> None:
        md = "> Intro\n> ```\n> {quote}injected\n> ```\n> Outro"
        wiki = text_to_jira_wiki(md)
        for seg in re.findall(r"\{quote\}\n(.*?)\n\{quote\}", wiki, flags=re.DOTALL):
            assert "{quote" not in seg.lower()
        assert "Intro" in wiki and "{quote}injected" in wiki and "Outro" in wiki

        literal_wiki = text_to_jira_wiki("> Line 1\n> {quote} literal")
        assert (
            "{quote}\n" not in literal_wiki
            and r"bq. \{quote\} literal" in literal_wiki
            and r"\\{" not in literal_wiki
        )


class TestInlinesAndSecurity:
    def test_inline_code_bold_italic_strike_and_braces(self) -> None:
        md = (
            'Error {"group": "v1"} at /results/{job_id} with `{"a": 1}`, '
            "**bold**, __strong__, _see test_valid_credentials here_, "
            "test_valid_credentials, 2 * 3 * 4, foo*bar*baz, ~~old~~, CNV-102559"
        )
        wiki = text_to_jira_wiki(md)
        for sub in (
            r'Error \{"group": "v1"\}',
            r"/results/\{job_id\}",
            r'{{\{"a": 1\}}}',
            "*bold*",
            "*strong*",
            "_see test_valid_credentials here_",
            "2 * 3 * 4",
            "foo*bar*baz",
            "-old-",
            "CNV-102559",
        ):
            assert sub in wiki
        assert "**bold**" not in wiki and text_to_jira_wiki(wiki) == wiki
        adf_from_md, adf_from_wiki = text_to_adf(md), text_to_adf(wiki)
        _assert_valid_adf(adf_from_md)
        _assert_valid_adf(adf_from_wiki)
        md_texts = "".join(n["text"] for n in _adf_text_nodes(adf_from_md))
        wiki_texts = "".join(n["text"] for n in _adf_text_nodes(adf_from_wiki))
        assert (
            r"\{" not in wiki_texts
            and '{"group": "v1"}' in md_texts
            and '{"group": "v1"}' in wiki_texts
        )

    def test_inline_code_mark_and_backtick_edge_cases(self) -> None:
        adf = text_to_adf("`` `foo` `` and `   ` and **`bar`** and _**`baz`**_")
        _assert_valid_adf(adf)
        code_nodes = [
            n
            for n in _adf_text_nodes(adf)
            if any(m["type"] == "code" for m in n.get("marks", []))
        ]
        assert [n["text"] for n in code_nodes] == ["`foo`", "   ", "bar", "baz"]
        assert all(n["marks"] == [{"type": "code"}] for n in code_nodes)

    def test_link_breakout_and_ipv6_encoding_in_wiki(self) -> None:
        assert (
            text_to_jira_wiki("[click {html}](https://example.com/x]{html}a|b[0])")
            == r"[click \{html\}|https://example.com/x%5D%7Bhtml%7Da%7Cb%5B0%5D]"
        )
        assert (
            text_to_jira_wiki("[host](https://[::1]/d?f[0]=a|b)")
            == "[host|https://[::1]/d?f%5B0%5D=a%7Cb]"
        )

    def test_escaped_credentialed_bracketed_url_strips_userinfo(self) -> None:
        md = r"\[https://user:secret@example.com/path]"  # pragma: allowlist secret
        wiki = text_to_jira_wiki(md)
        assert "user:secret" not in wiki and "secret" not in wiki
        assert wiki == r"\[https://example.com/path|https://example.com/path]"
        adf = text_to_adf(md)
        _assert_valid_adf(adf)
        assert "user:secret" not in str(adf) and "secret" not in str(adf)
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

    @pytest.mark.parametrize(
        ("md", "expected_wiki", "expected_adf_nodes"),
        [
            (
                r"[a\|b](https://example.com)",
                r"[a\\|b|https://example.com]",
                [
                    {
                        "type": "text",
                        "text": r"a\|b",
                        "marks": [
                            {"type": "link", "attrs": {"href": "https://example.com"}}
                        ],
                    }
                ],
            ),
            (
                r"[a\\|b|https://example.com]",
                r"[a\\|b|https://example.com]",
                [
                    {
                        "type": "text",
                        "text": r"a\|b",
                        "marks": [
                            {"type": "link", "attrs": {"href": "https://example.com"}}
                        ],
                    }
                ],
            ),
            (
                r"\\[label|https://example.com]",
                r"\\[label|https://example.com]",
                [
                    {"type": "text", "text": r"\\"},
                    {
                        "type": "text",
                        "text": "label",
                        "marks": [
                            {"type": "link", "attrs": {"href": "https://example.com"}}
                        ],
                    },
                ],
            ),
            (
                r"\[https://label.example/path|https://dest.example]",
                r"\[https://label.example/path|https://dest.example]",
                [
                    {"type": "text", "text": "\\"},
                    {
                        "type": "text",
                        "text": "https://label.example/path",
                        "marks": [
                            {"type": "link", "attrs": {"href": "https://dest.example"}}
                        ],
                    },
                ],
            ),
            (
                "[ERROR] item [0] for [job_id]",
                "[ERROR] item [0] for [job_id]",
                [{"type": "text", "text": "[ERROR] item [0] for [job_id]"}],
            ),
        ],
    )
    def test_wiki_link_escaping_and_bare_brackets(
        self, md: str, expected_wiki: str, expected_adf_nodes: list[dict[str, Any]]
    ) -> None:
        assert text_to_jira_wiki(md) == expected_wiki
        adf = text_to_adf(md)
        _assert_valid_adf(adf)
        assert _adf_text_nodes(adf) == expected_adf_nodes

    def test_unsafe_links_degrade_to_plain_text(self) -> None:
        for md in (
            "[click](javascript:alert(1))",
            "[click](data:text/html,boom)",
            "[click|javascript:alert(1)]",
        ):
            wiki = text_to_jira_wiki(md)
            assert wiki == "click" and "javascript:" not in wiki and "data:" not in wiki
            adf = text_to_adf(md)
            _assert_valid_adf(adf)
            assert _adf_text_nodes(adf) == [{"type": "text", "text": "click"}]

    def test_credentialed_links_strip_userinfo_everywhere(self) -> None:
        md = (
            "[build](https://user:secret@jenkins.example/1) "  # pragma: allowlist secret
            "[https://user:secret@jenkins.example/2] "  # pragma: allowlist secret
            "[https://user:secret@bad host/3]"  # pragma: allowlist secret
        )
        wiki = text_to_jira_wiki(md)
        assert "user:secret" not in wiki and "secret" not in wiki
        assert "[build|https://jenkins.example/1]" in wiki
        assert "[https://jenkins.example/2|https://jenkins.example/2]" in wiki
        assert "https://bad host/3" in wiki

        adf = text_to_adf(md)
        _assert_valid_adf(adf)
        assert "user:secret" not in str(adf) and "secret" not in str(adf)
        link_nodes = [
            n
            for n in _adf_text_nodes(adf)
            if any(m["type"] == "link" for m in n.get("marks", []))
        ]
        assert link_nodes == [
            {
                "type": "text",
                "text": "build",
                "marks": [
                    {"type": "link", "attrs": {"href": "https://jenkins.example/1"}}
                ],
            },
            {
                "type": "text",
                "text": "https://jenkins.example/2",
                "marks": [
                    {"type": "link", "attrs": {"href": "https://jenkins.example/2"}}
                ],
            },
        ]

    def test_line_ending_normalization_preserves_non_crlf_separators(self) -> None:
        raw = "## Title\r\nline1\rline2\vkept\fkept\u2028kept\u2029kept"
        wiki = text_to_jira_wiki(raw)
        assert (
            "\r" not in wiki
            and "h2. Title" in wiki
            and "line2\vkept\fkept\u2028kept\u2029kept" in wiki
        )
        adf = text_to_adf(raw)
        _assert_valid_adf(adf)
        assert "line2\vkept\fkept\u2028kept\u2029kept" in "".join(
            n["text"] for n in _adf_text_nodes(adf)
        )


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
        wiki, adf = text_to_jira_wiki(payload), text_to_adf(payload)
        assert time.process_time() - t0 < 0.5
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
        wiki, adf = text_to_jira_wiki(md), text_to_adf(md)
        assert time.process_time() - t0 < 0.5 and isinstance(wiki, str)
        _assert_valid_adf(adf)
        assert (
            adf["content"][0]["type"] == "table"
            and len(adf["content"][0]["content"][1]["content"]) == 2
        )
