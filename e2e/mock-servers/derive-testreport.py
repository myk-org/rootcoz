"""Derive Jenkins ``testReport.json`` from each fixture's ``junit.xml`` at image build.

Deterministic (sorted keys, no timestamps, no network) and executed inside the Docker
image build so no generated ``testReport.json`` files ever appear in the git working tree.
Skips any sample without ``junit.xml`` (e.g. ``jenkins-console-only``) so its
``testReport/api/json`` route returns 404 to exercise console-only fallback.

Usage: ``python derive-testreport.py /app/fixtures``
"""

from __future__ import annotations

import json
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import TypedDict


class _Case(TypedDict):
    className: str
    name: str
    status: str
    duration: int
    errorDetails: str | None
    errorStackTrace: str | None


def _case(element: ET.Element) -> _Case:
    error = element.find("error")
    failure = element.find("failure")
    skipped = element.find("skipped")
    if error is not None or failure is not None:
        status = "FAILED"
    elif skipped is not None:
        status = "SKIPPED"
    else:
        status = "PASSED"

    problem = error if error is not None else failure
    # JUnit time is seconds; Jenkins testReport duration is milliseconds.
    duration = round(float(element.get("time") or 0) * 1000)

    return {
        "className": element.get("classname") or "",
        "name": element.get("name") or "",
        "status": status,
        "duration": duration,
        "errorDetails": (problem.get("message") or "") if problem is not None else None,
        "errorStackTrace": (problem.text or "") if problem is not None else None,
    }


def derive(junit: Path) -> dict[str, object]:
    root = ET.parse(junit).getroot()
    cases = [_case(case) for case in root.iter("testcase")]
    suites = [
        {
            "name": suite.get("name") or "",
            "cases": [_case(case) for case in suite.iter("testcase")],
        }
        for suite in root.iter("testsuite")
    ]

    def count(status: str) -> int:
        return sum(1 for case in cases if case["status"] == status)

    return {
        "_class": "hudson.tasks.junit.TestResult",
        "failCount": count("FAILED"),
        "passCount": count("PASSED"),
        "skipCount": count("SKIPPED"),
        "totalCount": len(cases),
        "duration": sum(case["duration"] for case in cases),
        "empty": not cases,
        "suites": suites,
    }


def main(argv: list[str]) -> int:
    fixtures = Path(argv[1] if len(argv) > 1 else "/app/fixtures")
    derived = 0
    for junit in sorted(fixtures.glob("*/junit.xml")):
        data = derive(junit)
        out = junit.with_name("testReport.json")
        out.write_text(
            json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        print(
            f"[derive-testreport] {out}: "
            f"{data['failCount']} FAILED, {data['passCount']} PASSED, {data['skipCount']} SKIPPED"
        )
        derived += 1
    if not derived:
        print(f"[derive-testreport] no junit.xml under {fixtures} — nothing to derive")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
