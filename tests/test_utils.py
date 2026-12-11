"""Tests for shared helpers in ``rootcoz.utils``."""

from __future__ import annotations

import pytest

from rootcoz import repository
from rootcoz.utils import (
    normalize_gating_free_text,
    normalize_identifier,
    sanitize_gating_free_text,
    single_line_diagnostic,
    strip_gating_text,
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("plain cause", "plain cause"),
        # ANSI CSI: the whole sequence goes, not only the ESC byte.
        ("\x1b[31mred\x1b[0m cause", "red cause"),
        # ANSI OSC with a BEL and with an ST terminator.
        ("\x1b]0;title\x07cause", "cause"),
        ("\x1b]8;;http://x\x1b\\link\x1b]8;;\x1b\\", "link"),
        # NUL and other non-printables are dropped.
        ("a\x00b", "ab"),
        # Every Unicode line separator collapses into one line.
        ("a\nb", "a b"),
        ("a\r\nb", "a b"),
        ("a\rb", "a b"),
        ("a\x85b", "a b"),
        ("a\u2028b", "a b"),
        ("a\u2029b", "a b"),
        # Runs of whitespace collapse; the message stays readable.
        ("Cannot  clone   repo", "Cannot clone repo"),
        ("", ""),
    ],
)
def test_single_line_diagnostic(raw: str, expected: str) -> None:
    result = single_line_diagnostic(raw)
    assert result == expected
    assert "\n" not in result
    assert all(ch.isprintable() for ch in result)


def test_single_line_diagnostic_keeps_spaces_between_words() -> None:
    """A collapsed line, not a concatenation: the cause must stay readable."""
    assert single_line_diagnostic("the remote refused the ref") == (
        "the remote refused the ref"
    )


def test_repository_has_no_private_printable_copy() -> None:
    """One shared printable helper: ``repository._printable`` is gone."""
    assert not hasattr(repository, "_printable")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("\x1b[31mred\x1b[0m", "red"),
        ("\x1b]0;title\x07value", "value"),
        ("\x1b]8;;https://example.com\x1b\\link\x1b]8;;\x1b\\", "link"),
        ("\x1b[31m\u200buser\n\x1b[0m", "user"),
        ("\x1b[31m\x1b[0m\x1b]0;title\x07", ""),
        ("", ""),
    ],
)
def test_strip_gating_text_removes_ansi_csi_and_osc_without_residue(
    raw: str, expected: str
) -> None:
    result = strip_gating_text(raw)
    assert result == expected
    for residue in ("[31m", "[0m", "]0;title", "\x1b"):
        assert residue not in result


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (" \x1b[31mred\x1b[0m ", "red"),
        ("\x1b]0;title\x07pkg-1.0", "pkg-1.0"),
        ("\x1b[31m\x1b[0m", None),
        ("\x1b]0;title\x07", None),
        ("\x1b[31m \u200b \x1b[0m", None),
    ],
)
def test_normalize_identifier_removes_ansi_csi_and_osc_without_residue(
    raw: str, expected: str | None
) -> None:
    result = normalize_identifier(raw)
    assert result == expected
    if result is not None:
        for residue in ("[31m", "[0m", "]0;title", "\x1b"):
            assert residue not in result


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        # Intentional line breaks and a single paragraph break are preserved.
        ("line 1\nline 2", "line 1\nline 2"),
        ("para 1\n\npara 2", "para 1\n\npara 2"),
        ("line 1\nline 2\n\npara 2\nline 4", "line 1\nline 2\n\npara 2\nline 4"),
        # CRLF and bare CR normalize to LF (including paragraph breaks).
        ("line 1\r\nline 2\rline 3", "line 1\nline 2\nline 3"),
        ("para 1\r\n\r\npara 2\r\rpara 3", "para 1\n\npara 2\n\npara 3"),
        # 3+ consecutive newlines collapse to a single blank paragraph break,
        # and leading/trailing blank (or whitespace/invisible-only) lines drop.
        ("para 1\n\n\n\npara 2", "para 1\n\npara 2"),
        ("para 1\n   \n\t\n\u200b\npara 2", "para 1\n\npara 2"),
        ("\n\n  \nline 1\nline 2\n  \n\n", "line 1\nline 2"),
        ("\r\n\t\r\nonly line\r\n\u200b\r\n", "only line"),
        # Horizontal whitespace (tabs, multiple spaces) collapses per line
        # without gluing adjacent words together.
        (
            "  hello\tworld   here  \n\tsecond\t\tline  ",
            "hello world here\nsecond line",
        ),
        ("word1\tword2", "word1 word2"),
        # Non-CR/LF Cc whitespace (VT, FF, NEL) collapses to spaces instead of
        # gluing adjacent words together.
        ("foo\x0bbar\x0cbaz\u0085qux", "foo bar baz qux"),
        # ANSI CSI/OSC (including cross-line OSC) and Unicode invisible/bidi
        # chars are stripped while preserving intentional line breaks.
        (
            "alert \x1b[31mred\x1b[0m\n\x1b]0;title\x07ok\u200b\u00ad\u202e\ufeff\x00\x7f line",
            "alert red\nok line",
        ),
        ("before\x1b]0;title\nspanning-line\x07after\nnext", "beforeafter\nnext"),
        (
            "first\n\x1b]8;;https://example.com\npart\x1b\\link\x1b]8;;\x1b\\\nlast",
            "first\nlink\nlast",
        ),
        # Unicode line/paragraph separators on a line collapse to spaces.
        ("a\u2028b\u2029c\nd", "a b c\nd"),
        # Blank, whitespace-only, invisible-only, and ANSI-only inputs -> None.
        (None, None),
        ("", None),
        ("   \n\t\r\n  ", None),
        ("\u200b\u00ad\u202e\ufeff\n\u200b", None),
        ("\x1b[31m\x1b[0m\n\x1b]0;title\nmore\x07", None),
    ],
)
def test_normalize_gating_free_text(raw: str | None, expected: str | None) -> None:
    result = normalize_gating_free_text(raw)
    assert result == expected
    if result is not None:
        assert "\r" not in result
        assert "\t" not in result
        assert "\x0b" not in result
        assert "\x0c" not in result
        assert "\u0085" not in result
        assert "\n\n\n" not in result
        assert not result.startswith("\n")
        assert not result.endswith("\n")
        for residue in ("[31m", "[0m", "]0;title", "spanning-line", "\x1b"):
            assert residue not in result


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (
            (
                "First line: https://alice:s3cr3t@tracker.example/1\r\n"  # pragma: allowlist secret
                "  Second\tline: http://bob:pw@ci.example/job/2\n\n\n"  # pragma: allowlist secret
                "Third: git://token@git.example/repo.git"  # pragma: allowlist secret
            ),
            (
                "First line: https://tracker.example/1\n"
                "Second line: http://ci.example/job/2\n\n"
                "Third: git://git.example/repo.git"
            ),
        ),
        (
            (
                "Note \x1b[31mred\x1b[0m\n"
                "\x1b]0;cross\nline\x07See https://user:pass@example.com/a\u200b\n\n"  # pragma: allowlist secret
                "Clean https://github.com/org/repo/pull/42"
            ),
            "Note red\nSee https://example.com/a\n\nClean https://github.com/org/repo/pull/42",
        ),
        ("line1\x0bword\nline2\x0cword\u0085end", "line1 word\nline2 word end"),
        (None, None),
        (" \n\u200b\t\r\n ", None),
    ],
)
def test_sanitize_gating_free_text_multiline_and_url_userinfo(
    raw: str | None, expected: str | None
) -> None:
    result = sanitize_gating_free_text(raw)
    assert result == expected
    if result is not None:
        for leaked in (
            "s3cr3t",
            "bob:pw",
            "user:pass",
            "token@",
            "\x1b",
            "\r",
            "\t",
            "\x0b",
            "\x0c",
            "\u0085",
        ):
            assert leaked not in result


@pytest.mark.parametrize(
    ("raw", "expected_strip", "expected_ident"),
    [
        ("line1\nline2", "line1line2", "line1line2"),
        ("a\r\nb\tc", "abc", "abc"),
        ("\n  pkg-1.0 \r\n", "  pkg-1.0 ", "pkg-1.0"),
        ("foo\n\nbar", "foobar", "foobar"),
    ],
)
def test_strip_gating_text_and_normalize_identifier_stay_single_line(
    raw: str, expected_strip: str, expected_ident: str
) -> None:
    stripped = strip_gating_text(raw)
    normalized = normalize_identifier(raw)
    assert stripped == expected_strip
    assert normalized == expected_ident
    for val in (stripped, normalized):
        assert val is not None
        assert "\n" not in val
        assert "\r" not in val
        assert "\t" not in val
