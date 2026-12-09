"""Tests for CLI output formatting helpers."""

import json

import pytest

from rootcoz.cli.output import format_table, print_output


class TestFormatTable:
    @pytest.mark.parametrize(
        ("data", "columns", "labels", "expected", "min_lines"),
        [
            (
                [{"name": "Alice", "age": 30}, {"name": "Bob", "age": 25}],
                ["name", "age"],
                None,
                ("NAME", "AGE", "Alice", "Bob"),
                4,
            ),
            ([], ["name"], None, ("No results",), 1),
            ([{"status": "healthy"}], ["status"], None, ("STATUS", "healthy"), 3),
            (
                [{"name": "Alice"}],
                ["name", "missing"],
                None,
                ("NAME", "MISSING", "Alice"),
                3,
            ),
            (
                [{"short": "a", "long": "a" * 50}],
                ["short", "long"],
                None,
                ("a" * 50, "-" * 50),
                3,
            ),
            (
                [{"job_id": "abc"}],
                ["job_id"],
                {"job_id": "Job ID"},
                ("Job ID", "abc"),
                3,
            ),
        ],
        ids=[
            "basic",
            "empty",
            "single_row",
            "missing_key",
            "wide_column",
            "custom_labels",
        ],
    )
    def test_format_table_rendering(self, data, columns, labels, expected, min_lines):
        result = format_table(data, columns=columns, labels=labels)
        for token in expected:
            assert token in result
        assert len(result.strip().split("\n")) >= min_lines

    def test_no_truncation(self):
        result = format_table([{"val": "x" * 200}], columns=["val"])
        assert "x" * 200 in result
        assert "..." not in result


class TestPrintOutput:
    def test_print_output_table_mode(self, capsys):
        print_output({"name": "test"}, columns=["name"], as_json=False)
        assert "test" in capsys.readouterr().out

    def test_print_output_json_mode(self, capsys):
        print_output({"status": "ok"}, columns=[], as_json=True)
        assert json.loads(capsys.readouterr().out)["status"] == "ok"
