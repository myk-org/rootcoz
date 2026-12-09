"""Tests for XML extraction and enrichment functions."""

from xml.etree import ElementTree as ET

import pytest

from rootcoz.xml_enrichment import (
    apply_analysis_to_xml,
    extract_failures_from_xml,
    extract_suite_name_from_xml,
)

JUNIT_XML_WITH_FAILURES = """<?xml version="1.0" encoding="UTF-8"?>
<testsuite name="TestSuite" tests="3" failures="2" errors="0">
    <testcase classname="com.example.Tests" name="test_pass" time="0.1"/>
    <testcase classname="com.example.Tests" name="test_fail_with_message" time="0.5">
        <failure message="Expected true but got false" type="AssertionError">
            at com.example.Tests.test_fail_with_message(Tests.java:42)
        </failure>
    </testcase>
    <testcase classname="com.example.Tests" name="test_fail_no_message" time="1.2">
        <failure type="Failure">tests/storage/datavolume.go:229
Timed out after 500.055s.
Expected Running but got Scheduling</failure>
    </testcase>
</testsuite>"""

JUNIT_XML_NO_FAILURES = """<?xml version="1.0" encoding="UTF-8"?>
<testsuite name="TestSuite" tests="2" failures="0" errors="0">
    <testcase classname="com.example.Tests" name="test_a" time="0.1"/>
    <testcase classname="com.example.Tests" name="test_b" time="0.2"/>
</testsuite>"""


def _find_testcase(xml_text: str, name: str) -> ET.Element:
    root = ET.fromstring(xml_text)
    for testcase in root.iter("testcase"):
        if testcase.get("name") == name:
            return testcase
    raise AssertionError(f"testcase {name!r} not found")


class TestExtractFailuresFromXml:
    """Tests for extract_failures_from_xml()."""

    def test_extracts_multiple_failures_with_message_and_fallback(self) -> None:
        failures = extract_failures_from_xml(JUNIT_XML_WITH_FAILURES)
        by_name = {f["test_name"]: f for f in failures}
        assert set(by_name) == {
            "com.example.Tests.test_fail_with_message",
            "com.example.Tests.test_fail_no_message",
        }
        msg_failure = by_name["com.example.Tests.test_fail_with_message"]
        assert msg_failure["error_message"] == "Expected true but got false"
        assert msg_failure["status"] == "FAILED"

        no_msg = by_name["com.example.Tests.test_fail_no_message"]
        assert no_msg["error_message"] == "tests/storage/datavolume.go:229"
        assert "Timed out after 500.055s" in no_msg["stack_trace"]

    @pytest.mark.parametrize(
        ("xml", "expected_name", "expected_status", "expected_msg", "trace_substr"),
        [
            pytest.param(
                """<testsuite name="S"><testcase classname="tests.network" name="test_id:1514">
                <failure type="Failure">\n\n            tests/network/networkpolicy.go:136
Timed out after 15.001s.</failure></testcase></testsuite>""",
                "tests.network.test_id:1514",
                "FAILED",
                "tests/network/networkpolicy.go:136",
                "Timed out after 15.001s",
                id="leading_newlines_body_fallback",
            ),
            pytest.param(
                """<testsuite name="S"><testcase classname="com.example" name="test_both">
                <failure message="Attribute message" type="AssertionError">Body line one
Body line two</failure></testcase></testsuite>""",
                "com.example.test_both",
                "FAILED",
                "Attribute message",
                "Body line one",
                id="attribute_precedence",
            ),
            pytest.param(
                """<testsuite name="S"><testcase classname="com.example" name="test_empty_msg">
                <failure message="" type="Failure">actual error text here</failure></testcase></testsuite>""",
                "com.example.test_empty_msg",
                "FAILED",
                "actual error text here",
                "actual error text here",
                id="empty_message_attr_falls_back",
            ),
            pytest.param(
                '<testsuite name="S"><testcase classname="com.example" name="test_bare"><failure type="Failure"/></testcase></testsuite>',
                "com.example.test_bare",
                "FAILED",
                "",
                "",
                id="bare_self_closing",
            ),
            pytest.param(
                """<testsuite name="S"><testcase classname="com.example.Tests" name="test_error">
                <error message="NullPointerException" type="NPE">at Tests.java:55</error></testcase></testsuite>""",
                "com.example.Tests.test_error",
                "ERROR",
                "NullPointerException",
                "at Tests.java:55",
                id="error_element",
            ),
            pytest.param(
                '<testsuite name="S"><testcase name="test_no_class"><failure message="failed">stack trace</failure></testcase></testsuite>',
                "test_no_class",
                "FAILED",
                "failed",
                "stack trace",
                id="missing_classname",
            ),
        ],
    )
    def test_extracts_single_failure_variants(
        self,
        xml: str,
        expected_name: str,
        expected_status: str,
        expected_msg: str,
        trace_substr: str,
    ) -> None:
        failures = extract_failures_from_xml(xml)
        assert len(failures) == 1
        assert failures[0]["test_name"] == expected_name
        assert failures[0]["status"] == expected_status
        assert failures[0]["error_message"] == expected_msg
        if trace_substr:
            assert trace_substr in failures[0]["stack_trace"]
        else:
            assert failures[0]["stack_trace"] == ""

    def test_no_failures_and_invalid_xml(self) -> None:
        assert extract_failures_from_xml(JUNIT_XML_NO_FAILURES) == []
        with pytest.raises(ET.ParseError):
            extract_failures_from_xml("this is not xml <<<<")


class TestApplyAnalysisToXml:
    """Tests for apply_analysis_to_xml()."""

    @pytest.mark.parametrize(
        ("analysis_entry", "report_url", "expected_props", "expected_sysout"),
        [
            pytest.param(
                {
                    "classification": "CODE ISSUE",
                    "details": "The assertion is incorrect",
                    "affected_tests": ["test_fail_with_message"],
                },
                "http://server/results/job-1",
                {"ai_classification", "ai_details"},
                ["Classification: CODE ISSUE", "The assertion is incorrect"],
                id="code_issue_with_report_url",
            ),
            pytest.param(
                {
                    "classification": "PRODUCT BUG",
                    "details": "VM scheduling issue",
                    "product_bug_report": {
                        "title": "VM fails to schedule",
                        "severity": "high",
                        "component": "scheduler",
                        "description": "VMs are not being scheduled properly",
                    },
                },
                None,
                {"ai_classification", "ai_bug_title", "ai_bug_severity"},
                ["Classification: PRODUCT BUG", "VM scheduling issue"],
                id="product_bug_properties",
            ),
        ],
    )
    def test_injects_properties_system_out_and_report_url(
        self,
        analysis_entry: dict,
        report_url: str | None,
        expected_props: set[str],
        expected_sysout: list[str],
    ) -> None:
        analysis_map = {("com.example.Tests", "test_fail_with_message"): analysis_entry}
        kwargs = {"report_url": report_url} if report_url else {}
        enriched = apply_analysis_to_xml(
            JUNIT_XML_WITH_FAILURES, analysis_map, **kwargs
        )
        testcase = _find_testcase(enriched, "test_fail_with_message")
        props = testcase.find("properties")
        assert props is not None
        assert expected_props <= {p.get("name") for p in props}

        system_out = testcase.find("system-out")
        assert system_out is not None and system_out.text is not None
        for expected in expected_sysout:
            assert expected in system_out.text

        if report_url:
            root = ET.fromstring(enriched)
            ts_props = next(root.iter("testsuite")).find("properties")
            assert ts_props is not None
            report_props = [p for p in ts_props if p.get("name") == "report_url"]
            assert [p.get("value") for p in report_props] == [report_url]

    @pytest.mark.parametrize(
        "analysis_map",
        [
            pytest.param({}, id="empty_map"),
            pytest.param(
                {
                    ("nonexistent.Class", "test_missing"): {
                        "classification": "CODE ISSUE",
                        "details": "test",
                    }
                },
                id="unmatched_entry",
            ),
        ],
    )
    def test_empty_or_unmatched_analysis_returns_valid_xml(
        self, analysis_map: dict
    ) -> None:
        enriched = apply_analysis_to_xml(JUNIT_XML_WITH_FAILURES, analysis_map)
        assert isinstance(enriched, str)
        assert "<?xml" in enriched
        ET.fromstring(enriched)

    def test_enriched_xml_carries_github_duplicates(self) -> None:
        """The shipped artifact shows both trackers, not just Jira (#501)."""
        analysis_map = {
            ("com.example.Tests", "test_fail_with_message"): {
                "classification": "PRODUCT BUG",
                "details": "VM scheduling issue",
                "product_bug_report": {
                    "title": "VM fails to schedule",
                    "jira_matches": [
                        {
                            "key": "PROJ-1",
                            "summary": "Scheduling fails",
                            "status": "Open",
                            "url": "https://jira.example.com/browse/PROJ-1",
                            "priority": "High",
                        }
                    ],
                    "github_matches": [
                        {
                            "number": 42,
                            "title": "Scheduling fails on GitHub",
                            "status": "open",
                            "url": "https://github.com/org/repo/issues/42",
                        }
                    ],
                },
            },
        }
        enriched = apply_analysis_to_xml(JUNIT_XML_WITH_FAILURES, analysis_map)
        testcase = _find_testcase(enriched, "test_fail_with_message")
        props = testcase.find("properties")
        assert props is not None
        values = {p.get("name"): p.get("value") for p in props}
        assert "ai_jira_match_0_key" in values
        assert values["ai_github_match_0_number"] == "42"
        assert values["ai_github_match_0_title"] == "Scheduling fails on GitHub"
        assert values["ai_github_match_0_status"] == "open"
        assert (
            values["ai_github_match_0_url"] == "https://github.com/org/repo/issues/42"
        )
        system_out = testcase.find("system-out")
        assert system_out is not None and system_out.text is not None
        assert "Possible Jira Matches:" in system_out.text
        assert "Possible GitHub Matches:" in system_out.text
        assert "Scheduling fails on GitHub" in system_out.text

    def test_enriched_xml_omits_github_properties_without_matches(self) -> None:
        analysis_map = {
            ("com.example.Tests", "test_fail_with_message"): {
                "classification": "PRODUCT BUG",
                "details": "VM scheduling issue",
                "product_bug_report": {
                    "title": "VM fails to schedule",
                    "jira_matches": [],
                    "github_matches": [],
                },
            },
        }
        enriched = apply_analysis_to_xml(JUNIT_XML_WITH_FAILURES, analysis_map)
        testcase = _find_testcase(enriched, "test_fail_with_message")
        props = testcase.find("properties")
        prop_names = [p.get("name") for p in props] if props is not None else []
        assert not [name for name in prop_names if name.startswith("ai_github_match_")]
        system_out = testcase.find("system-out")
        assert "Possible GitHub Matches:" not in (system_out.text or "")


class TestExtractSuiteNameFromXml:
    """Tests for extract_suite_name_from_xml() (#637)."""

    @pytest.mark.parametrize(
        ("xml", "expected"),
        [
            (
                '<testsuite name="qe-ui-check-submit" tests="1"><testcase name="t1"/></testsuite>',
                "qe-ui-check-submit",
            ),
            (
                '<testsuite name="  qe-ui-check-submit  " tests="1"/>',
                "qe-ui-check-submit",
            ),
            (
                '<testsuites name="outer-suite"><testsuite name="first-suite" tests="1"/><testsuite name="second-suite" tests="1"/></testsuites>',
                "first-suite",
            ),
            (
                '<testsuites><testsuite name="" tests="1"/><testsuite name="second-suite" tests="1"/></testsuites>',
                "second-suite",
            ),
            (
                '<testsuites name="outer-suite"><testsuite tests="1"/></testsuites>',
                "outer-suite",
            ),
            (
                '<testsuite xmlns="http://example.com/junit" name="ns-suite"/>',
                "ns-suite",
            ),
            ('<testsuite name="Kubernetes e2e suite"/>', "Kubernetes e2e suite"),
            ('<testsuite name="ocp-4.17_tier1:storage"/>', "ocp-4.17_tier1:storage"),
            ('<testsuite name="unit-tests (py3.12)"/>', "unit-tests (py3.12)"),
            ('<testsuite name="com.example.Suite+1"/>', "com.example.Suite+1"),
        ],
    )
    def test_extracts_safe_suite_name(self, xml: str, expected: str) -> None:
        assert extract_suite_name_from_xml(xml) == expected

    @pytest.mark.parametrize(
        "xml",
        [
            "<testsuite tests='1'/>",
            "<testsuite name='' tests='1'/>",
            "<testsuite name='   ' tests='1'/>",
            "<testsuites/>",
            "<testsuites><testsuite/></testsuites>",
            "not valid xml <<<<",
            "",
            "   ",
            '<!DOCTYPE foo [<!ENTITY xxe "bar">]><testsuite name="&xxe;"/>',
        ],
    )
    def test_missing_or_malformed_returns_none(self, xml: str) -> None:
        assert extract_suite_name_from_xml(xml) is None

    @pytest.mark.parametrize(
        "hostile",
        [
            "../etc/passwd",
            "foo/bar",
            "foo\\bar",
            "foo..bar",
            ".hidden",
            "..",
            "&lt;script&gt;alert(1)&lt;/script&gt;",
            "suite; rm -rf /",
            "suite&#10;forged",
            "[user=admin]",
            "-leading-dash",
            "a" * 501,
        ],
    )
    def test_hostile_suite_name_rejected_and_returns_none(self, hostile: str) -> None:
        xml = f'<testsuite name="{hostile}"/>'
        assert extract_suite_name_from_xml(xml) is None
