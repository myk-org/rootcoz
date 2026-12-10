"""Verify mount hosts, inert alias defaults, and the no-github.com wiring rule.

Reads ``e2e/mock-servers/annotations.yaml`` and scans all wiring files under ``e2e/mock-servers/``.
Fails when:
* Mount count != 17 or inert alias count != 6.
* Any mount host or alias default resolves to ``github.com`` (non-``api.github.com``).
* Any alias default equals a vendor host.
* Any non-comment wiring line references bare ``github.com``.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import yaml

MOCK_SERVERS_DIR = Path(__file__).resolve().parent.parent
ANNOTATIONS = MOCK_SERVERS_DIR / "annotations.yaml"
COMPOSE = MOCK_SERVERS_DIR / "docker-compose.yaml"

GITHUB_HOST = re.compile(r"(?<!api\.)\bgithub\.com\b")
EXPECTED_MOUNTS = 17
EXPECTED_ALIASES = 6


def main() -> int:
    annotations = yaml.safe_load(ANNOTATIONS.read_text(encoding="utf-8"))
    hosts = [m["host"] for m in annotations["mounts"]]
    defaults = list(annotations["aliases"].values())
    failures: list[str] = []

    if len(hosts) != EXPECTED_MOUNTS:
        failures.append(f"expected {EXPECTED_MOUNTS} mounts, found {len(hosts)}")
    if len(defaults) != EXPECTED_ALIASES:
        failures.append(
            f"expected {EXPECTED_ALIASES} inert aliases, found {len(defaults)}"
        )

    for host in hosts:
        if host == "github.com" or GITHUB_HOST.search(host):
            failures.append(
                f"mount host {host} resolves to github.com — git clones must reach real GitHub"
            )

    vendor_hosts = set(hosts)
    for var, default in annotations["aliases"].items():
        if default in vendor_hosts or GITHUB_HOST.search(default):
            failures.append(
                f"alias default {var}={default} names a vendor host — defaults must be inert"
            )

    scanned = [
        *sorted(MOCK_SERVERS_DIR.glob("*.py")),
        *sorted(MOCK_SERVERS_DIR.glob("*.yaml")),
        *sorted(MOCK_SERVERS_DIR.glob("*.sh")),
        *sorted(MOCK_SERVERS_DIR.glob("tls/*.sh")),
        COMPOSE,
    ]
    seen: set[Path] = set()
    for path in scanned:
        if path in seen or not path.is_file():
            continue
        seen.add(path)
        for line_no, line in enumerate(
            path.read_text(encoding="utf-8").splitlines(), start=1
        ):
            if line.lstrip().startswith("#"):
                continue
            if GITHUB_HOST.search(line) and "api.github.com" not in line:
                failures.append(f"{path}:{line_no} names github.com — never aliasable")

    for failure in failures:
        print(f"[vendor-hosts] FAIL: {failure}", file=sys.stderr)
    if failures:
        return 1
    print(
        f"[vendor-hosts] ok: {len(hosts)} hosts, {len(defaults)} inert alias defaults, no github.com"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
