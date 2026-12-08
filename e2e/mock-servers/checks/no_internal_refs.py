"""Fail if any internal, corporate, product-specific, or personal reference appears under e2e/.

Scans every text file in the whole ``e2e/`` subtree (the mock servers, ``run.sh``,
``docker-compose.yaml``, ``metadata-rules.yaml``, the E2E skill, checks, fixtures —
excluding this check script itself and cache directories) plus
``.agents/skills/e2e-tests/SKILL.md`` (when present) against a strict list of forbidden
patterns, so the zero-internal-refs guarantee covers everything shipped for E2E.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

E2E_DIR = Path(__file__).resolve().parent.parent.parent
REPO_ROOT = E2E_DIR.parent
EXTRA_FILES = (REPO_ROOT / ".agents" / "skills" / "e2e-tests" / "SKILL.md",)
SELF_PATH = Path(__file__).resolve()
SKIP_DIRS = {"__pycache__", ".pytest_cache", ".git"}

# Substring patterns (matched case-insensitively anywhere in a line).
SUBSTRING_PATTERNS: tuple[str, ...] = (
    r"redhat",
    r"red\s+hat",
    r"rhel",
    r"rh-osbs",
    r"rhood",
    r"itup",
    r"rhodf",
    r"forklift",
    r"virtctl",
    r"kubevirt",
    # Upstream OpenShift OAuth SSO (`user.openshift.io`, `/openshift`) is a public RootCoz SSO provider;
    # internal product/cluster refs remain blocked below and via `ocp` / `redhat` / `rhel`.
    r"openshift-(?:cnv|mtv|storage|virtualization)",
    r"ovirt",
    r"migration\s+toolkit",
    r"container-native",
    r"hyperconverged",
    r"myakove",
    r"rnetser",
    # RootCoz's own hardcoded release repo (`myk-org/rootcoz` in main.py) is allowed for offline release tests.
    r"myk-org(?!/rootcoz\b)",
    r"redhatqe",
    r"awax",
    r"ysegev",
    r"dkeler",
    r"lbednar",
    r"enmaas",
    r"gitlab\.cee",
    r"issues\.redhat",
    r"engineering\.redhat",
    r"corp\.redhat",
    r"registry\.redhat",
    r"(?:^|[\s`'\"(])\.dev/",
    r"\.pi/tmp",
)

# Short acronyms matched on token boundaries so ordinary words (e.g. "docs") are not flagged.
WORD_PATTERNS: tuple[str, ...] = (
    r"rdu\d*",
    r"psi",
    r"brew",
    r"cnv",
    r"mtv",
    r"hco",
    r"ocp",
    r"cdi",
    r"ocs",
    r"rhv",
    r"rits",
)

COMPILED: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    [(p, re.compile(p, re.IGNORECASE)) for p in SUBSTRING_PATTERNS]
    + [
        (p, re.compile(rf"(?<![a-z0-9]){p}(?![a-z0-9])", re.IGNORECASE))
        for p in WORD_PATTERNS
    ]
)


def _iter_files() -> list[Path]:
    files: list[Path] = []
    for path in sorted(E2E_DIR.rglob("*")):
        if not path.is_file():
            continue
        if any(part in SKIP_DIRS for part in path.parts):
            continue
        if path.resolve() == SELF_PATH:
            continue
        files.append(path)
    for extra in EXTRA_FILES:
        if extra.is_file():
            files.append(extra)
    return files


def main() -> int:
    files = _iter_files()
    failures: list[str] = []

    for path in files:
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        rel = (
            path.relative_to(REPO_ROOT)
            if path.is_relative_to(REPO_ROOT)
            else path.relative_to(E2E_DIR)
        )
        for line_no, line in enumerate(text.splitlines(), start=1):
            for label, pattern in COMPILED:
                if pattern.search(line):
                    failures.append(
                        f"{rel}:{line_no}: matched forbidden pattern /{label}/"
                    )
                    break

    for failure in failures:
        print(f"[no-internal-refs] FAIL: {failure}", file=sys.stderr)
    if failures:
        return 1
    print(f"[no-internal-refs] ok: scanned {len(files)} files, 0 internal references")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
