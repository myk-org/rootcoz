"""Verify fail-closed compose rendering when MOCK_SERVERS_ALIAS_* env vars are unset.

Renders ``e2e/mock-servers/docker-compose.yaml`` with all ``MOCK_SERVERS_ALIAS_*`` stripped from the
environment and asserts that all 6 aliases are the inert defaults from ``annotations.yaml``
and zero vendor hosts are shadowed.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import yaml

MOCK_SERVERS_DIR = Path(__file__).resolve().parent.parent


def main() -> int:
    annotations = yaml.safe_load(
        (MOCK_SERVERS_DIR / "annotations.yaml").read_text(encoding="utf-8")
    )
    vendor_hosts = {m["host"] for m in annotations["mounts"]} | {"github.com"}
    defaults = set(annotations["aliases"].values())

    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("MOCK_SERVERS_ALIAS_")
    }
    result = subprocess.run(
        [
            "docker",
            "compose",
            "--env-file",
            os.devnull,
            "-f",
            "docker-compose.yaml",
            "config",
            "--format",
            "json",
        ],
        cwd=MOCK_SERVERS_DIR,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        print(
            f"[alias-off-render] FAIL: compose render failed\n{result.stderr.strip()}",
            file=sys.stderr,
        )
        return 1

    rendered = json.loads(result.stdout)["services"]["rootcoz-mock-servers"]
    aliases = set(rendered.get("networks", {}).get("default", {}).get("aliases", []))

    failures: list[str] = []
    shadowed = sorted(aliases & vendor_hosts)
    if shadowed:
        failures.append(
            f"vendor hosts aliased with MOCK_SERVERS_ALIAS_* unset: {', '.join(shadowed)}"
        )
    missing = sorted(defaults - aliases)
    if missing:
        failures.append(f"inert defaults missing from render: {', '.join(missing)}")
    unexpected = sorted(aliases - defaults)
    if unexpected:
        failures.append(f"unexpected aliases in render: {', '.join(unexpected)}")

    for failure in failures:
        print(f"[alias-off-render] FAIL: {failure}", file=sys.stderr)
    if failures:
        return 1
    print(f"[alias-off-render] ok: {len(aliases)} inert aliases, 0 vendor hosts")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
