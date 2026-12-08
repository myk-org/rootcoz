#!/usr/bin/env bash
# Bake offline bare git repositories into the image at build time (zero host files).
set -euo pipefail

GIT_ROOT="${MOCK_GIT_ROOT:-/srv/mock-git}"
TMP_SRC="$(mktemp -d)"
trap 'rm -rf "$TMP_SRC"' EXIT

mkdir -p "$GIT_ROOT" "$TMP_SRC/.rootcoz" "$TMP_SRC/tests"

cat >"$TMP_SRC/.rootcoz/settings.json" <<'JSON'
{
  "ai_call_timeout": 120,
  "max_concurrent_ai_calls": 2
}
JSON

cat >"$TMP_SRC/.rootcoz/ROOTCOZ_PROMPT.md" <<'MD'
# Demo Repository Analysis Prompt

Inspect failing pytest cases under `tests/` and correlate errors with cluster version and lock timeouts.
MD

cat >"$TMP_SRC/.rootcoz/ROOTCOZ_HISTORY_PROMPT.md" <<'MD'
# Demo Repository History Prompt

Compare recurring failures across builds by normalized error signature and test name.
MD

cat >"$TMP_SRC/tests/test_sample.py" <<'PY'
"""Minimal pytest suite matching demo-app-e2e-failed fixtures."""

import pytest


@pytest.mark.parametrize("tier", ["fast-tier"])
def test_create_storage_pool(tier: str) -> None:
    assert tier == "fast-tier"


@pytest.mark.parametrize("tier", ["fast-tier"])
def test_attach_network_policy(tier: str) -> None:
    assert tier == "fast-tier"


@pytest.mark.parametrize("tier", ["fast-tier"])
def test_execute_sync_plan(tier: str) -> None:
    assert tier == "fast-tier"
PY

git -C "$TMP_SRC" init -b main >/dev/null
git -C "$TMP_SRC" config user.name "e2e-bot"
git -C "$TMP_SRC" config user.email "e2e@example.test"
git -C "$TMP_SRC" add .
git -C "$TMP_SRC" commit -m "Initial demo test repository" >/dev/null

for repo in demo-repo.git private-demo-repo.git; do
  rm -rf "$GIT_ROOT/$repo"
  git clone --bare "$TMP_SRC" "$GIT_ROOT/$repo" >/dev/null 2>&1
  git --git-dir="$GIT_ROOT/$repo" config http.receivepack false
  git --git-dir="$GIT_ROOT/$repo" config uploadpack.allowFilter true
  git --git-dir="$GIT_ROOT/$repo" config uploadpack.allowAnySHA1InWant true
  git --git-dir="$GIT_ROOT/$repo" update-server-info
done

echo "[git] baked bare repositories in $GIT_ROOT: demo-repo.git, private-demo-repo.git"
