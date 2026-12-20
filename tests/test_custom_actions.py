"""Unit and API tests for admin-defined custom HTTP actions (#821)."""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import pytest
from pydantic import ValidationError

from rootcoz import custom_actions, main, storage
from tests.conftest import make_app_client

_ADMIN_KEY = "test-admin-key-16chars"  # pragma: allowlist secret
_ADMIN_HEADERS = {"Authorization": f"Bearer {_ADMIN_KEY}"}
_REAL_ASYNC_CLIENT = httpx.AsyncClient


# ---------------------------------------------------------------------------
# Shared Helpers
# ---------------------------------------------------------------------------


def _action_dict(**overrides: Any) -> dict[str, Any]:
    """Build a valid CustomActionConfig payload with optional overrides."""
    base: dict[str, Any] = {
        "id": "notify-team",
        "label": "Notify Team",
        "description": "Send job details to webhook",
        "scope": "job",
        "min_role": "reviewer",
        "url": "https://hooks.example.com/action",
        "timeout": 15,
    }
    base.update(overrides)
    return base


@contextmanager
def _mock_outbound_http(handler: Callable[[httpx.Request], httpx.Response]):
    """Intercept outbound ``httpx.AsyncClient`` calls in ``custom_actions`` with MockTransport."""
    captured: list[httpx.Request] = []

    def _wrapped(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return handler(request)

    transport = httpx.MockTransport(_wrapped)

    def _factory(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = transport
        return _REAL_ASYNC_CLIENT(*args, **kwargs)

    with patch.object(custom_actions.httpx, "AsyncClient", side_effect=_factory):
        yield captured


def _create_user_headers(
    db_path: Path,
    username: str,
    role: str = "reviewer",
    tokens: dict[str, str] | None = None,
) -> dict[str, str]:
    """Create a registered user with *role* and optional saved tracker tokens."""
    raw_key = storage.generate_api_key()
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO users (username, api_key_hash, role, status)"
            " VALUES (?, ?, ?, 'active')",
            (username, storage.hash_api_key(raw_key), role),
        )
    if tokens:
        with patch.object(storage, "DB_PATH", db_path):
            asyncio.run(storage.save_user_tokens(username, **tokens))
    return {"Authorization": f"Bearer {raw_key}"}


def _seed_job(
    db_path: Path,
    job_id: str = "job-1",
    *,
    job_name: str = "root-job",
    tier: str = "tier1",
    team: str = "cnv",
    labels: list[str] | None = None,
    analysis_type: str = "jenkins",
    failures: list[dict[str, Any]] | None = None,
    child_job_analyses: list[dict[str, Any]] | None = None,
    child_metadata: dict[str, dict[str, Any]] | None = None,
) -> None:
    """Insert a completed result + metadata for custom action API tests."""
    result_data: dict[str, Any] = {
        "job_id": job_id,
        "job_name": job_name,
        "build_number": 42,
        "build_url": f"https://ci.example.com/job/{job_name}/42/",
        "status": "completed",
        "summary": "Failure summary",
        "request_params": {"analysis_type": analysis_type},
        "failures": failures
        if failures is not None
        else [
            {
                "test_name": "suite.test_root",
                "error": "AssertionError: boom",
                "stack_trace": "trace...",
                "error_signature": "sig-root",
                "analysis": {
                    "classification": "PRODUCT BUG",
                    "pattern": "NEW",
                    "details": "Root detail",
                },
            }
        ],
        "child_job_analyses": child_job_analyses or [],
    }
    with patch.object(storage, "DB_PATH", db_path):
        asyncio.run(
            storage.save_result(
                job_id,
                result_data["build_url"],
                "completed",
                result_data,
            )
        )
        asyncio.run(
            storage.set_job_metadata(
                job_name,
                team=team,
                tier=tier,
                labels=labels if labels is not None else ["smoke", "nightly"],
            )
        )
        for child_name, meta in (child_metadata or {}).items():
            asyncio.run(
                storage.set_job_metadata(
                    child_name,
                    team=meta.get("team", ""),
                    tier=meta.get("tier", ""),
                    labels=meta.get("labels") or [],
                )
            )


def _audit_rows(db_path: Path, action: str | None = None) -> list[dict[str, Any]]:
    """Read audit_events rows directly from *db_path*."""
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        if action is None:
            rows = conn.execute(
                "SELECT action, actor, outcome, target_type, target_id, details"
                " FROM audit_events ORDER BY id"
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT action, actor, outcome, target_type, target_id, details"
                " FROM audit_events WHERE action = ? ORDER BY id",
                (action,),
            ).fetchall()
    return [
        {
            "action": r["action"],
            "actor": r["actor"],
            "outcome": r["outcome"],
            "target_type": r["target_type"],
            "target_id": r["target_id"],
            "details": json.loads(r["details"]) if r["details"] else {},
            "raw_details": r["details"] or "",
        }
        for r in rows
    ]


# ---------------------------------------------------------------------------
# 1. Schema & Input Validation
# ---------------------------------------------------------------------------


class TestSchemaAndInputValidation:
    @pytest.mark.parametrize(
        "overrides",
        [
            {"id": "UpperCase"},
            {"id": "has space"},
            {"id": "-leading-hyphen"},
            {"id": "trailing-nl\n"},
            {"id": "a" * 65},
            {"label": "   "},
            {"scope": "global"},
            {"min_role": "viewer"},
            {"min_role": "superuser"},
            {
                "url": "https://user:pass@hooks.example.com/action"  # pragma: allowlist secret
            },
            {"url": "ftp://hooks.example.com/action"},
            {"url": "javascript:alert(1)"},
            {"url": "not-a-url"},
            {"timeout": 0},
            {"timeout": 121},
            {"unexpected_extra_field": True},
            {"when": {"tier": ["t1"], "unknown_pred": ["x"]}},
            {"when": {"labels": [123]}},
            {
                "inputs": [
                    {"name": "opt", "label": "Opt", "type": "select", "options": []}
                ]
            },
            {
                "inputs": [
                    {
                        "name": "opt",
                        "label": "Opt",
                        "type": "select",
                        "options": ["a", "a"],
                    }
                ]
            },
            {
                "inputs": [
                    {
                        "name": "opt",
                        "label": "Opt",
                        "type": "select",
                        "options": ["a", "b"],
                        "default": "c",
                    }
                ]
            },
            {
                "inputs": [
                    {
                        "name": "pw",
                        "label": "Secret",
                        "type": "password",
                        "default": "hardcoded",
                    }
                ]
            },
            {
                "inputs": [
                    {
                        "name": "flag",
                        "label": "Flag",
                        "type": "checkbox",
                        "default": "true",
                    }
                ]
            },
            {
                "inputs": [
                    {
                        "name": "txt",
                        "label": "Text",
                        "type": "text",
                        "default": True,
                    }
                ]
            },
            {"inputs": [{"name": "1bad", "label": "Bad Name", "type": "text"}]},
            {
                "inputs": [
                    {"name": "dup", "label": "One", "type": "text"},
                    {"name": "dup", "label": "Two", "type": "text"},
                ]
            },
            {"inputs": [{"name": "x", "label": "X", "type": "text", "extra_key": 1}]},
        ],
        ids=[
            "id-uppercase",
            "id-space",
            "id-leading-hyphen",
            "id-newline",
            "id-too-long",
            "blank-label",
            "invalid-scope",
            "min-role-viewer",
            "min-role-unknown",
            "url-userinfo",
            "url-ftp",
            "url-javascript",
            "url-invalid",
            "timeout-below-min",
            "timeout-above-max",
            "config-extra-field",
            "when-extra-field",
            "when-non-string-item",
            "select-no-options",
            "select-duplicate-options",
            "select-invalid-default",
            "password-with-default",
            "checkbox-str-default",
            "text-bool-default",
            "input-invalid-name",
            "input-duplicate-name",
            "input-extra-field",
        ],
    )
    def test_invalid_config_rejected(self, overrides: dict[str, Any]) -> None:
        with pytest.raises(ValidationError):
            custom_actions.CustomActionConfig.model_validate(_action_dict(**overrides))

    def test_when_normalizes_strings_lists_and_upsert_rejects_secret_newlines(
        self,
    ) -> None:
        cfg = custom_actions.CustomActionConfig.model_validate(
            _action_dict(
                when={
                    "tier": " tier1 ",
                    "labels": ["smoke", " smoke ", ""],
                    "team": None,
                },
                forward_caller_tokens=["github", "github", "gitlab"],
            )
        )
        assert cfg.when.tier == ["tier1"]
        assert cfg.when.labels == ["smoke"]
        assert cfg.when.team == []
        assert cfg.forward_caller_tokens == ["github", "gitlab"]

        with pytest.raises(ValidationError):
            custom_actions.CustomActionUpsertPayload.model_validate(
                _action_dict(secret="line1\nline2")  # pragma: allowlist secret
            )

    @pytest.mark.parametrize(
        ("submitted", "expected", "error_sub"),
        [
            (
                {"env": "prod", "pw": "s3cr3t", "dry_run": True},
                {"env": "prod", "note": "hi", "pw": "s3cr3t", "dry_run": True},
                None,
            ),
            (
                {"env": "stage", "pw": "s3cr3t"},
                {"env": "stage", "note": "hi", "pw": "s3cr3t", "dry_run": False},
                None,
            ),
            ({"unknown": "x"}, None, "Unknown action input"),
            ({"env": "prod"}, None, "is required"),
            ({"env": "invalid", "pw": "x"}, None, "must be one of"),
            ({"env": "prod", "pw": "x", "dry_run": "yes"}, None, "must be a boolean"),
            ({"env": "prod", "pw": 123}, None, "must be a string"),
        ],
        ids=[
            "valid-all",
            "valid-defaults",
            "unknown-key",
            "missing-required-password",
            "invalid-select-option",
            "checkbox-not-bool",
            "password-not-str",
        ],
    )
    def test_validate_action_inputs(
        self,
        submitted: dict[str, Any],
        expected: dict[str, Any] | None,
        error_sub: str | None,
    ) -> None:
        cfg = custom_actions.CustomActionConfig.model_validate(
            _action_dict(
                inputs=[
                    {
                        "name": "env",
                        "label": "Environment",
                        "type": "select",
                        "required": True,
                        "options": ["stage", "prod"],
                    },
                    {
                        "name": "note",
                        "label": "Note",
                        "type": "text",
                        "default": "hi",
                    },
                    {
                        "name": "pw",
                        "label": "Token",
                        "type": "password",
                        "required": True,
                    },
                    {
                        "name": "dry_run",
                        "label": "Dry Run",
                        "type": "checkbox",
                        "default": False,
                    },
                ]
            )
        )
        if error_sub is not None:
            with pytest.raises(
                custom_actions.CustomActionValidationError, match=error_sub
            ):
                custom_actions.validate_action_inputs(cfg, submitted)
        else:
            assert custom_actions.validate_action_inputs(cfg, submitted) == expected


# ---------------------------------------------------------------------------
# 2. URL Policy, Allowlist & Transport Errors
# ---------------------------------------------------------------------------


class TestUrlPolicyAndTransport:
    @pytest.mark.parametrize(
        ("url", "allowlist", "forward_tokens", "allowed"),
        [
            ("https://hooks.example.com/a", "", (), True),
            ("https://hooks.example.com/a", "", ("github",), True),
            ("http://hooks.example.com/a", "", (), False),
            ("http://hooks.example.com/a", "", ("gitlab",), False),
            ("http://internal.local/hook", "internal.local", (), True),
            ("http://internal.local/hook", "internal.local", ("github",), True),
            ("http://internal.local:8080/hook", "internal.local:8080", (), True),
            ("http://internal.local:9090/hook", "internal.local:8080", (), False),
            ("http://[::1]:8080/hook", "[::1]:8080", (), True),
            (
                "http://svc.ns.svc.cluster.local/hook",
                ".svc.cluster.local",
                ("jira",),
                True,
            ),
            ("http://svc.cluster.local/hook", ".svc.cluster.local", (), False),
            ("http://evil-svc.cluster.local/hook", ".svc.cluster.local", (), False),
            ("http://any.example.com/hook", ".", (), False),
            (
                "https://user:pass@hooks.example.com/a",  # pragma: allowlist secret
                "",
                (),
                False,
            ),
        ],
        ids=[
            "https-ok",
            "https-with-tokens-ok",
            "http-refused-default",
            "http-with-tokens-refused",
            "http-exact-host-allowed",
            "http-exact-host-with-tokens-allowed",
            "http-host-port-allowed",
            "http-host-wrong-port-refused",
            "http-ipv6-host-port-allowed",
            "http-suffix-allowed",
            "http-suffix-bare-domain-refused",
            "http-suffix-partial-label-refused",
            "http-bare-dot-refused",
            "https-userinfo-refused",
        ],
    )
    def test_validate_action_target_url(
        self,
        url: str,
        allowlist: str,
        forward_tokens: tuple[str, ...],
        allowed: bool,
    ) -> None:
        if allowed:
            assert (
                custom_actions.validate_action_target_url(
                    url,
                    http_allowlist=allowlist,
                    forward_caller_tokens=forward_tokens,
                )
                == url
            )
        else:
            with pytest.raises(custom_actions.CustomActionValidationError):
                custom_actions.validate_action_target_url(
                    url,
                    http_allowlist=allowlist,
                    forward_caller_tokens=forward_tokens,
                )

    @pytest.mark.parametrize(
        ("handler_kind", "expected_sub"),
        [
            ("redirect_302", "redirect"),
            ("status_500_json", "HTTP 500: upstream exploded"),
            ("invalid_json", "invalid JSON"),
            ("non_object_json", "JSON object"),
            ("oversized", "exceeded"),
            ("timeout", "timed out"),
            ("connect_error", "Failed to connect"),
        ],
    )
    def test_execute_custom_action_transport_failures(
        self, handler_kind: str, expected_sub: str
    ) -> None:
        resolved = custom_actions.ResolvedCustomAction(
            config=custom_actions.CustomActionConfig.model_validate(_action_dict()),
            secret="",
            source="db",
        )

        def handler(request: httpx.Request) -> httpx.Response:
            if handler_kind == "redirect_302":
                return httpx.Response(
                    302, headers={"Location": "https://other.example.com/steal"}
                )
            if handler_kind == "status_500_json":
                return httpx.Response(500, json={"detail": "upstream exploded"})
            if handler_kind == "invalid_json":
                return httpx.Response(200, content=b"not-json")
            if handler_kind == "non_object_json":
                return httpx.Response(200, json=["list-not-object"])
            if handler_kind == "oversized":
                return httpx.Response(
                    200, content=b"x" * (custom_actions.MAX_RESPONSE_BYTES + 1)
                )
            if handler_kind == "timeout":
                raise httpx.ReadTimeout("slow", request=request)
            raise httpx.ConnectError("down", request=request)

        with (
            _mock_outbound_http(handler),
            pytest.raises(
                custom_actions.CustomActionTransportError, match=expected_sub
            ),
        ):
            asyncio.run(
                custom_actions.execute_custom_action(
                    resolved,
                    actor="alice",
                    job_payload={"job_id": "j1"},
                    failure_payload=None,
                    inputs={},
                    caller_credentials={},
                )
            )


# ---------------------------------------------------------------------------
# 3. File Loading, Merge & `when` Predicates
# ---------------------------------------------------------------------------


class TestFileLoadingAndWhenMatching:
    @pytest.mark.parametrize(
        ("filename", "content", "expected_ids", "expected_secret"),
        [
            (
                "actions.yaml",
                (
                    "custom_actions:\n"
                    "  - id: a1\n"
                    "    label: One\n"
                    "    scope: job\n"
                    "    url: https://hooks.example.com/1\n"
                    "    secret: file-secret-1\n"
                ),
                ["a1"],
                "file-secret-1",
            ),
            (
                "bare.yml",
                (
                    "- id: a2\n"
                    "  label: Two\n"
                    "  scope: failure\n"
                    "  url: https://hooks.example.com/2\n"
                ),
                ["a2"],
                "",
            ),
            (
                "actions.json",
                json.dumps({"custom_actions": [_action_dict(id="j1")]}),
                ["j1"],
                "",
            ),
            (
                "bare.json",
                json.dumps(
                    [_action_dict(id="j2", secret="s")]  # pragma: allowlist secret
                ),
                ["j2"],
                "s",
            ),
            ("empty.yaml", "", [], ""),
        ],
        ids=["yaml-wrapped", "yaml-bare", "json-wrapped", "json-bare", "yaml-empty"],
    )
    def test_load_custom_actions_file_valid(
        self,
        tmp_path: Path,
        filename: str,
        content: str,
        expected_ids: list[str],
        expected_secret: str,
    ) -> None:
        p = tmp_path / filename
        p.write_text(content, encoding="utf-8")
        loaded = custom_actions.load_custom_actions_file(str(p))
        assert [a.config.id for a in loaded] == expected_ids
        assert all(a.source == "file" for a in loaded)
        if loaded:
            assert loaded[0].secret == expected_secret

    @pytest.mark.parametrize(
        ("filename", "content", "error_sub"),
        [
            (
                "dup.json",
                json.dumps([_action_dict(id="dup"), _action_dict(id="dup")]),
                "Duplicate custom action id",
            ),
            ("bad.yaml", "custom_actions: [not-a-mapping]", "must be a mapping"),
            ("missing_key.json", json.dumps({"other": []}), "'custom_actions' key"),
            ("bad_json.json", "{not-json", "Failed to parse"),
            (
                "nl_secret.json",
                json.dumps(
                    [_action_dict(id="a1", secret="a\nb")]  # pragma: allowlist secret
                ),
                "newlines",
            ),
            (
                "int_secret.json",
                json.dumps([_action_dict(id="a1", secret=123)]),
                "must be a string",
            ),
        ],
        ids=[
            "duplicate-id",
            "non-mapping",
            "missing-key",
            "malformed-json",
            "newline-secret",
            "non-string-secret",
        ],
    )
    def test_load_custom_actions_file_invalid(
        self, tmp_path: Path, filename: str, content: str, error_sub: str
    ) -> None:
        p = tmp_path / filename
        p.write_text(content, encoding="utf-8")
        with pytest.raises(custom_actions.CustomActionValidationError, match=error_sub):
            custom_actions.load_custom_actions_file(str(p))

    def test_load_missing_file_raises_file_not_found(self, tmp_path: Path) -> None:
        with pytest.raises(FileNotFoundError):
            custom_actions.load_custom_actions_file(str(tmp_path / "absent.yaml"))

    @pytest.mark.parametrize(
        ("when_dict", "ctx", "expected"),
        [
            (
                {},
                {
                    "tier": None,
                    "team": None,
                    "labels": [],
                    "classifications": [],
                    "analysis_type": None,
                },
                True,
            ),
            (
                {"tier": ["TIER1", "tier2"], "team": ["CNV"]},
                {
                    "tier": "tier1",
                    "team": "cnv",
                    "labels": [],
                    "classifications": [],
                    "analysis_type": "jenkins",
                },
                True,
            ),
            (
                {"tier": ["tier1"], "team": ["cnv"]},
                {
                    "tier": "tier1",
                    "team": "storage",
                    "labels": [],
                    "classifications": [],
                    "analysis_type": "jenkins",
                },
                False,
            ),
            (
                {"labels": ["GA", "nightly"]},
                {
                    "tier": "tier1",
                    "team": "cnv",
                    "labels": ["NIGHTLY", "smoke"],
                    "classifications": [],
                    "analysis_type": "prow",
                },
                True,
            ),
            (
                {"labels": ["ga"]},
                {
                    "tier": "tier1",
                    "team": "cnv",
                    "labels": ["smoke"],
                    "classifications": [],
                    "analysis_type": "prow",
                },
                False,
            ),
            (
                {"classification": ["product bug"], "analysis_type": ["JENKINS"]},
                {
                    "tier": None,
                    "team": None,
                    "labels": [],
                    "classifications": ["PRODUCT BUG"],
                    "analysis_type": "jenkins",
                },
                True,
            ),
            (
                {"classification": ["INFRA"]},
                {
                    "tier": None,
                    "team": None,
                    "labels": [],
                    "classifications": ["CODE ISSUE"],
                    "analysis_type": "jenkins",
                },
                False,
            ),
        ],
        ids=[
            "empty-matches-all",
            "tier-team-case-insensitive-match",
            "and-across-fields-mismatch",
            "labels-or-case-insensitive-match",
            "labels-mismatch",
            "classification-and-analysis-type-match",
            "classification-mismatch",
        ],
    )
    def test_matches_when(
        self, when_dict: dict[str, Any], ctx: dict[str, Any], expected: bool
    ) -> None:
        when = custom_actions.CustomActionWhen.model_validate(when_dict)
        assert custom_actions.matches_when(when, **ctx) is expected


# ---------------------------------------------------------------------------
# 4. API End-to-End Tests (Admin CRUD, RBAC, Security, Credentials, Audit)
# ---------------------------------------------------------------------------


class TestCustomActionsApi:
    def test_admin_crud_file_override_encryption_and_secret_lifecycle(
        self, temp_db_path: Path, tmp_path: Path
    ) -> None:
        """File + DB merge, encrypted secret_enc at rest, secret preserve/clear, zero secret leakage, audit rows."""
        file_secret = "file-only-secret-xyz"  # pragma: allowlist secret
        db_secret = "db-override-secret-999"  # pragma: allowlist secret
        actions_file = tmp_path / "custom_actions.yaml"
        actions_file.write_text(
            (
                "custom_actions:\n"
                "  - id: shared-action\n"
                "    label: File Label\n"
                "    scope: job\n"
                "    url: https://hooks.example.com/file\n"
                f"    secret: {file_secret}\n"
            ),
            encoding="utf-8",
        )

        gen = make_app_client(
            temp_db_path,
            env_overrides={"CUSTOM_ACTIONS_FILE": str(actions_file)},
        )
        client = next(gen)
        try:
            # 1. File-backed action visible via admin GET without leaking secret.
            listed = client.get("/api/admin/custom-actions", headers=_ADMIN_HEADERS)
            assert listed.status_code == 200
            assert file_secret not in listed.text
            assert listed.json()["custom_actions_file"] == "custom_actions.yaml"
            assert listed.json()["actions"][0]["source"] == "file"
            assert listed.json()["actions"][0]["has_secret"] is True
            assert "secret" not in listed.json()["actions"][0]

            # 2. DB PUT overrides file action and encrypts secret at rest.
            put_resp = client.put(
                "/api/admin/custom-actions/shared-action",
                headers=_ADMIN_HEADERS,
                json=_action_dict(
                    id="shared-action",
                    label="DB Override",
                    url="https://hooks.example.com/db",
                    secret=db_secret,
                ),
            )
            assert put_resp.status_code == 200
            assert db_secret not in put_resp.text
            assert put_resp.json()["source"] == "db"
            assert put_resp.json()["has_secret"] is True
            assert "secret" not in put_resp.json()

            with sqlite3.connect(temp_db_path) as conn:
                enc = conn.execute(
                    "SELECT secret_enc FROM custom_actions WHERE id = 'shared-action'"
                ).fetchone()[0]
            assert enc.startswith("enc:") and enc != db_secret

            # 3. PUT omitting secret preserves existing encrypted secret.
            preserve_resp = client.put(
                "/api/admin/custom-actions/shared-action",
                headers=_ADMIN_HEADERS,
                json=_action_dict(
                    id="shared-action",
                    label="DB Override v2",
                    url="https://hooks.example.com/db",
                ),
            )
            assert preserve_resp.status_code == 200
            assert preserve_resp.json()["has_secret"] is True
            assert db_secret not in preserve_resp.text
            with patch.object(storage, "DB_PATH", temp_db_path):
                row = asyncio.run(storage.get_db_custom_action("shared-action"))
            assert row is not None and row["secret"] == db_secret

            # 4. PUT with secret="" clears the secret.
            clear_resp = client.put(
                "/api/admin/custom-actions/shared-action",
                headers=_ADMIN_HEADERS,
                json=_action_dict(
                    id="shared-action",
                    label="DB Override v3",
                    url="https://hooks.example.com/db",
                    secret="",
                ),
            )
            assert clear_resp.status_code == 200
            assert clear_resp.json()["has_secret"] is False

            # 5. Extra DB action appended; plain HTTP refused (422); id mismatch refused (422).
            assert (
                client.put(
                    "/api/admin/custom-actions/extra-db",
                    headers=_ADMIN_HEADERS,
                    json=_action_dict(id="extra-db", label="Extra"),
                ).status_code
                == 200
            )
            assert (
                client.put(
                    "/api/admin/custom-actions/bad-http",
                    headers=_ADMIN_HEADERS,
                    json=_action_dict(id="bad-http", url="http://plain.example.com/h"),
                ).status_code
                == 422
            )
            assert (
                client.put(
                    "/api/admin/custom-actions/id-a",
                    headers=_ADMIN_HEADERS,
                    json=_action_dict(id="id-b"),
                ).status_code
                == 422
            )

            merged = client.get(
                "/api/admin/custom-actions", headers=_ADMIN_HEADERS
            ).json()
            assert [a["id"] for a in merged["actions"]] == ["shared-action", "extra-db"]
            assert merged["actions"][0]["source"] == "db"

            # 6. Deleting DB override reverts shared-action to file source; deleting unknown returns 404.
            del_resp = client.delete(
                "/api/admin/custom-actions/shared-action", headers=_ADMIN_HEADERS
            )
            assert (
                del_resp.status_code == 200
                and del_resp.json()["deleted"] == "shared-action"
            )
            assert (
                client.delete(
                    "/api/admin/custom-actions/nonexistent", headers=_ADMIN_HEADERS
                ).status_code
                == 404
            )
            after_del = client.get(
                "/api/admin/custom-actions", headers=_ADMIN_HEADERS
            ).json()
            assert after_del["actions"][0]["source"] == "file"

            # 7. Audit events recorded for set & delete, never containing secrets.
            set_rows = _audit_rows(temp_db_path, "admin.custom_action_set")
            del_rows = _audit_rows(temp_db_path, "admin.custom_action_delete")
            assert any(r["outcome"] == "success" for r in set_rows)
            assert any(r["outcome"] == "failure" for r in set_rows)
            assert [r["outcome"] for r in del_rows] == ["success", "failure"]
            all_audit = json.dumps(_audit_rows(temp_db_path))
            assert file_secret not in all_audit and db_secret not in all_audit
        finally:
            gen.close()

    def test_put_override_over_file_action_preserves_and_clears_secret(
        self, temp_db_path: Path, tmp_path: Path
    ) -> None:
        """First DB PUT over a file action omitting secret preserves the file secret encrypted; secret='' clears it."""
        file_secret = "file-preserved-secret-123"  # pragma: allowlist secret
        actions_file = tmp_path / "custom_actions.yaml"
        actions_file.write_text(
            (
                "custom_actions:\n"
                "  - id: file-hook\n"
                "    label: File Hook\n"
                "    scope: job\n"
                "    url: https://hooks.example.com/file\n"
                f"    secret: {file_secret}\n"
            ),
            encoding="utf-8",
        )

        gen = make_app_client(
            temp_db_path,
            env_overrides={"CUSTOM_ACTIONS_FILE": str(actions_file)},
        )
        client = next(gen)
        try:
            _seed_job(temp_db_path, "job-file-sec")

            # 1. First DB PUT omits secret: file secret is carried over encrypted in DB.
            put_preserve = client.put(
                "/api/admin/custom-actions/file-hook",
                headers=_ADMIN_HEADERS,
                json=_action_dict(
                    id="file-hook",
                    label="Edited File Hook",
                    url="https://hooks.example.com/file-v2",
                ),
            )
            assert put_preserve.status_code == 200
            assert put_preserve.json()["source"] == "db"
            assert put_preserve.json()["has_secret"] is True
            assert "secret" not in put_preserve.json()
            assert file_secret not in put_preserve.text

            with sqlite3.connect(temp_db_path) as conn:
                enc = conn.execute(
                    "SELECT secret_enc FROM custom_actions WHERE id = 'file-hook'"
                ).fetchone()[0]
            assert enc.startswith("enc:") and enc != file_secret

            set_rows = _audit_rows(temp_db_path, "admin.custom_action_set")
            first_details = set_rows[-1]["details"]
            assert first_details["has_secret"] is True
            assert first_details["secret_updated"] is False

            with _mock_outbound_http(
                lambda _req: httpx.Response(200, json={"ok": True, "message": "sent"})
            ) as calls:
                exec_resp = client.post(
                    "/api/results/job-file-sec/actions/file-hook",
                    headers=_ADMIN_HEADERS,
                    json={},
                )
            assert exec_resp.status_code == 200
            assert len(calls) == 1
            assert (
                calls[0].headers.get(custom_actions.ACTION_SECRET_HEADER) == file_secret
            )

            # 2. Explicit secret="" clears it and stops sending the header.
            put_clear = client.put(
                "/api/admin/custom-actions/file-hook",
                headers=_ADMIN_HEADERS,
                json=_action_dict(
                    id="file-hook",
                    label="Cleared File Hook",
                    url="https://hooks.example.com/file-v2",
                    secret="",
                ),
            )
            assert put_clear.status_code == 200
            assert put_clear.json()["has_secret"] is False

            set_rows = _audit_rows(temp_db_path, "admin.custom_action_set")
            clear_details = set_rows[-1]["details"]
            assert clear_details["has_secret"] is False
            assert clear_details["secret_updated"] is True

            with _mock_outbound_http(
                lambda _req: httpx.Response(200, json={"ok": True, "message": "sent"})
            ) as calls:
                exec_cleared = client.post(
                    "/api/results/job-file-sec/actions/file-hook",
                    headers=_ADMIN_HEADERS,
                    json={},
                )
            assert exec_cleared.status_code == 200
            assert len(calls) == 1
            assert custom_actions.ACTION_SECRET_HEADER not in calls[0].headers

            # 3. Subsequent DB PUT omitting secret keeps it cleared (does not resurrect file secret).
            put_after_clear = client.put(
                "/api/admin/custom-actions/file-hook",
                headers=_ADMIN_HEADERS,
                json=_action_dict(
                    id="file-hook",
                    label="Still Cleared",
                    url="https://hooks.example.com/file-v2",
                ),
            )
            assert put_after_clear.status_code == 200
            assert put_after_clear.json()["has_secret"] is False
            assert file_secret not in json.dumps(_audit_rows(temp_db_path))
        finally:
            gen.close()

    @pytest.mark.parametrize(
        ("role", "expected_visible_ids", "expected_post_status"),
        [
            ("viewer", [], {"rev-act": 403, "op-act": 403, "adm-act": 403}),
            ("reviewer", ["rev-act"], {"rev-act": 200, "op-act": 403, "adm-act": 403}),
            (
                "operator",
                ["rev-act", "op-act"],
                {"rev-act": 200, "op-act": 200, "adm-act": 403},
            ),
            (
                "admin",
                ["rev-act", "op-act", "adm-act"],
                {"rev-act": 200, "op-act": 200, "adm-act": 200},
            ),
        ],
    )
    def test_rbac_matrix_and_admin_endpoints_protection(
        self,
        temp_db_path: Path,
        role: str,
        expected_visible_ids: list[str],
        expected_post_status: dict[str, int],
    ) -> None:
        gen = make_app_client(temp_db_path)
        client = next(gen)
        try:
            _seed_job(temp_db_path, "job-rbac")
            for act_id, min_role in (
                ("rev-act", "reviewer"),
                ("op-act", "operator"),
                ("adm-act", "admin"),
            ):
                assert (
                    client.put(
                        f"/api/admin/custom-actions/{act_id}",
                        headers=_ADMIN_HEADERS,
                        json=_action_dict(id=act_id, min_role=min_role),
                    ).status_code
                    == 200
                )

            headers = _create_user_headers(temp_db_path, f"u-{role}", role=role)
            list_resp = client.get("/api/results/job-rbac/actions", headers=headers)
            assert list_resp.status_code == 200
            assert sorted(a["id"] for a in list_resp.json()["job_actions"]) == sorted(
                expected_visible_ids
            )

            if role != "admin":
                assert (
                    client.get("/api/admin/custom-actions", headers=headers).status_code
                    == 403
                )
                assert (
                    client.put(
                        "/api/admin/custom-actions/x",
                        headers=headers,
                        json=_action_dict(id="x"),
                    ).status_code
                    == 403
                )
                assert (
                    client.delete(
                        "/api/admin/custom-actions/rev-act", headers=headers
                    ).status_code
                    == 403
                )

            with _mock_outbound_http(
                lambda _req: httpx.Response(200, json={"ok": True, "message": "done"})
            ) as calls:
                for act_id, expected_code in expected_post_status.items():
                    resp = client.post(
                        f"/api/results/job-rbac/actions/{act_id}",
                        headers=headers,
                        json={},
                    )
                    assert resp.status_code == expected_code
                assert len(calls) == sum(
                    1 for code in expected_post_status.values() if code == 200
                )
        finally:
            gen.close()

    @pytest.mark.parametrize(
        ("username", "role", "expected_status"),
        [
            ("blocked-rev", "reviewer", 403),
            ("allowed-rev", "reviewer", 200),
            ("offlist-admin", "admin", 200),
        ],
        ids=["offlist-reviewer-denied", "allowlisted-reviewer-ok", "admin-bypasses"],
    )
    def test_allowed_users_enforcement(
        self,
        temp_db_path: Path,
        username: str,
        role: str,
        expected_status: int,
    ) -> None:
        gen = make_app_client(
            temp_db_path, env_overrides={"ALLOWED_USERS": "allowed-rev"}
        )
        client = next(gen)
        try:
            _seed_job(temp_db_path, "job-allow")
            client.put(
                "/api/admin/custom-actions/ping",
                headers=_ADMIN_HEADERS,
                json=_action_dict(id="ping"),
            )
            headers = _create_user_headers(temp_db_path, username, role=role)
            with _mock_outbound_http(
                lambda _req: httpx.Response(200, json={"ok": True})
            ) as calls:
                resp = client.post(
                    "/api/results/job-allow/actions/ping", headers=headers, json={}
                )
            assert resp.status_code == expected_status
            assert len(calls) == (1 if expected_status == 200 else 0)
        finally:
            gen.close()

    @pytest.mark.parametrize("is_ai_session", [False, True], ids=["tool", "ai"])
    @pytest.mark.parametrize(
        ("method", "path", "body"),
        [
            ("GET", "/api/results/job-sec/actions", None),
            ("POST", "/api/results/job-sec/actions/ping", {}),
            ("GET", "/api/admin/custom-actions", None),
            ("PUT", "/api/admin/custom-actions/ping", _action_dict(id="ping")),
            ("DELETE", "/api/admin/custom-actions/ping", None),
        ],
        ids=[
            "get-job-actions",
            "post-job-action",
            "get-admin",
            "put-admin",
            "delete-admin",
        ],
    )
    def test_internal_ai_and_tool_sessions_blocked(
        self,
        temp_db_path: Path,
        is_ai_session: bool,
        method: str,
        path: str,
        body: dict[str, Any] | None,
    ) -> None:
        gen = make_app_client(temp_db_path)
        client = next(gen)
        try:
            _seed_job(temp_db_path, "job-sec")
            client.put(
                "/api/admin/custom-actions/ping",
                headers=_ADMIN_HEADERS,
                json=_action_dict(id="ping"),
            )
            auth_header = asyncio.run(
                main._create_ai_auth_header(
                    "admin", is_admin=True, is_ai_session=is_ai_session
                )
            )
            with _mock_outbound_http(
                lambda _req: httpx.Response(200, json={"ok": True})
            ) as calls:
                resp = client.request(
                    method,
                    path,
                    headers={"Authorization": auth_header},
                    json=body,
                )
            assert resp.status_code == 403
            assert calls == []
            denied = _audit_rows(temp_db_path, "auth.tool_session_denied")
            assert len(denied) == 1
            assert denied[0]["outcome"] == "denied"
            assert denied[0]["details"]["reason"] == "tool_session_forbidden"
        finally:
            gen.close()

    @pytest.mark.parametrize(
        ("forward_tokens", "user_tokens", "expected_creds"),
        [
            ([], {"github_token": "u-gh"}, None),
            (["github"], {"github_token": "u-gh"}, {"github": {"token": "u-gh"}}),
            (["gitlab"], {"gitlab_token": "u-gl"}, {"gitlab": {"token": "u-gl"}}),
            (
                ["jira"],
                {"jira_email": "u@ex.com", "jira_token": "u-jtok"},
                {
                    "jira": {
                        "auth_type": "basic",
                        "email": "u@ex.com",
                        "token": "u-jtok",
                        "url": "https://jira-cloud.example.com",
                        "site_url": "https://jira-site.example.com",
                        "project_key": "MTV",
                    }
                },
            ),
            (
                ["jira"],
                {"jira_token": "u-pat"},
                {
                    "jira": {
                        "auth_type": "pat",
                        "token": "u-pat",
                        "url": "https://jira-server.example.com",
                        "site_url": "https://jira-site.example.com",
                        "project_key": "MTV",
                    }
                },
            ),
            (
                ["jira"],
                {"jira_sa_token": "ATST-user-sa"},
                {
                    "jira": {
                        "auth_type": "atst",
                        "sa_token": "ATST-user-sa",
                        "site_url": "https://jira-site.example.com",
                        "cloud_id": "cloud-123",
                        "project_key": "MTV",
                    }
                },
            ),
            (
                ["jira"],
                {"jira_sa_token": "ATOA-user-oauth"},
                {
                    "jira": {
                        "auth_type": "oauth",
                        "sa_token": "ATOA-user-oauth",
                        "site_url": "https://jira-site.example.com",
                        "cloud_id": "cloud-123",
                        "project_key": "MTV",
                        "client_id": "cid-456",
                    }
                },
            ),
        ],
        ids=[
            "empty-omits-creds",
            "github",
            "gitlab",
            "jira-basic",
            "jira-pat",
            "jira-sa-atst",
            "jira-sa-oauth",
        ],
    )
    def test_forward_caller_tokens_strictly_from_caller_never_server(
        self,
        temp_db_path: Path,
        forward_tokens: list[str],
        user_tokens: dict[str, str],
        expected_creds: dict[str, Any] | None,
    ) -> None:
        server_secrets = {
            "GITHUB_TOKEN": "srv-github-secret",  # pragma: allowlist secret
            "JIRA_API_TOKEN": "srv-jira-api-secret",  # pragma: allowlist secret
            "JIRA_PAT": "srv-jira-pat-secret",  # pragma: allowlist secret
            "JIRA_CLOUD_URL": "https://jira-cloud.example.com",
            "JIRA_SERVER_URL": "https://jira-server.example.com",
            "JIRA_SITE_URL": "https://jira-site.example.com",
            "JIRA_PROJECT_KEY": "MTV",
            "ATLASSIAN_OAUTH_CLOUD_ID": "cloud-123",
            "ATLASSIAN_OAUTH_CLIENT_ID": "cid-456",
        }
        gen = make_app_client(temp_db_path, env_overrides=server_secrets)
        client = next(gen)
        try:
            _seed_job(temp_db_path, "job-creds")
            client.put(
                "/api/admin/custom-actions/fwd",
                headers=_ADMIN_HEADERS,
                json=_action_dict(id="fwd", forward_caller_tokens=forward_tokens),
            )
            headers = _create_user_headers(
                temp_db_path, "alice", role="reviewer", tokens=user_tokens
            )
            with _mock_outbound_http(
                lambda _req: httpx.Response(200, json={"ok": True})
            ) as calls:
                resp = client.post(
                    "/api/results/job-creds/actions/fwd", headers=headers, json={}
                )
            assert resp.status_code == 200
            assert len(calls) == 1
            sent_text = calls[0].content.decode()
            sent_body = json.loads(sent_text)
            for srv_val in (
                "srv-github-secret",
                "srv-jira-api-secret",
                "srv-jira-pat-secret",
            ):
                assert srv_val not in sent_text
            if expected_creds is None:
                assert "caller_credentials" not in sent_body
            else:
                assert sent_body["caller_credentials"] == expected_creds
        finally:
            gen.close()

    @pytest.mark.parametrize(
        ("token_type", "use_bootstrap_admin", "expected_sub"),
        [
            ("github", False, "Profile Settings"),
            ("gitlab", False, "Profile Settings"),
            ("jira", False, "Profile Settings"),
            ("github", True, "Sign in with your own account"),
            ("gitlab", True, "Sign in with your own account"),
            ("jira", True, "Sign in with your own account"),
        ],
        ids=[
            "missing-github",
            "missing-gitlab",
            "missing-jira",
            "bootstrap-admin-github",
            "bootstrap-admin-gitlab",
            "bootstrap-admin-jira",
        ],
    )
    def test_missing_caller_credentials_and_bootstrap_admin_refused_without_http(
        self,
        temp_db_path: Path,
        token_type: str,
        use_bootstrap_admin: bool,
        expected_sub: str,
    ) -> None:
        """Missing user token or bootstrap admin (no users row) -> 400 and NEVER falls back to server secrets."""
        gen = make_app_client(
            temp_db_path,
            env_overrides={
                "GITHUB_TOKEN": "srv-gh",  # pragma: allowlist secret
                "JIRA_API_TOKEN": "srv-jira",  # pragma: allowlist secret
                "JIRA_PAT": "srv-pat",  # pragma: allowlist secret
            },
        )
        client = next(gen)
        try:
            _seed_job(temp_db_path, "job-nocred")
            client.put(
                "/api/admin/custom-actions/need-tok",
                headers=_ADMIN_HEADERS,
                json=_action_dict(id="need-tok", forward_caller_tokens=[token_type]),
            )
            headers = (
                _ADMIN_HEADERS
                if use_bootstrap_admin
                else _create_user_headers(temp_db_path, "notokenuser", role="reviewer")
            )
            with _mock_outbound_http(
                lambda _req: httpx.Response(200, json={"ok": True})
            ) as calls:
                resp = client.post(
                    "/api/results/job-nocred/actions/need-tok",
                    headers=headers,
                    json={},
                )
            assert resp.status_code == 400
            assert expected_sub in resp.json()["detail"]
            assert calls == []
        finally:
            gen.close()

    def test_child_failure_when_matching_and_scope_validation(
        self, temp_db_path: Path
    ) -> None:
        """Failure-scoped actions resolve root & child job metadata and enforce when/test_name rules."""
        gen = make_app_client(temp_db_path)
        client = next(gen)
        try:
            _seed_job(
                temp_db_path,
                "job-child",
                tier="tier1",
                team="cnv",
                labels=["root-lbl"],
                child_job_analyses=[
                    {
                        "job_name": "child-storage",
                        "build_number": 9,
                        "failures": [
                            {
                                "test_name": "suite.test_child",
                                "error": "disk full",
                                "analysis": {"classification": "INFRASTRUCTURE"},
                            }
                        ],
                    }
                ],
                child_metadata={
                    "child-storage": {
                        "tier": "tier2",
                        "team": "storage",
                        "labels": ["storage-lbl"],
                    }
                },
            )
            client.put(
                "/api/admin/custom-actions/storage-only",
                headers=_ADMIN_HEADERS,
                json=_action_dict(
                    id="storage-only",
                    scope="failure",
                    when={"team": ["STORAGE"], "classification": ["infrastructure"]},
                ),
            )
            headers = _create_user_headers(temp_db_path, "alice", role="reviewer")
            listed = client.get(
                "/api/results/job-child/actions", headers=headers
            ).json()
            child_key = storage._tracked_in_key("suite.test_child", "child-storage", 9)
            assert list(listed["failure_actions"].keys()) == [child_key]
            assert [a["id"] for a in listed["failure_actions"][child_key]] == [
                "storage-only"
            ]

            # Missing test_name -> 400; non-matching root failure -> 400; matching child -> 200.
            assert (
                client.post(
                    "/api/results/job-child/actions/storage-only",
                    headers=headers,
                    json={},
                ).status_code
                == 400
            )
            assert (
                client.post(
                    "/api/results/job-child/actions/storage-only",
                    headers=headers,
                    json={"test_name": "suite.test_root"},
                ).status_code
                == 400
            )
            with _mock_outbound_http(
                lambda _req: httpx.Response(200, json={"ok": True, "message": "ok"})
            ) as calls:
                ok_resp = client.post(
                    "/api/results/job-child/actions/storage-only",
                    headers=headers,
                    json={
                        "test_name": "suite.test_child",
                        "child_job_name": "child-storage",
                        "child_build_number": 9,
                    },
                )
            assert ok_resp.status_code == 200
            sent = json.loads(calls[0].content.decode())
            assert sent["failure"]["test_name"] == "suite.test_child"
            assert sent["failure"]["child_job_name"] == "child-storage"
            assert sent["failure"]["child_build_number"] == 9
        finally:
            gen.close()

    def test_password_secret_header_links_dedup_deletion_and_audit_hygiene(
        self, temp_db_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """End-to-end check: password input, X-Rootcoz-Action-Secret, link sanitization/dedup/delete, and full audit hygiene."""
        action_secret = "hdr-action-secret-777"  # pragma: allowlist secret
        pw_value = "ephemeral-form-pw-888"  # pragma: allowlist secret
        user_gl = "glpat-caller-secret-555"  # pragma: allowlist secret

        gen = make_app_client(temp_db_path)
        client = next(gen)
        try:
            _seed_job(temp_db_path, "job-full")
            # Action WITH secret + password input + gitlab forwarding
            client.put(
                "/api/admin/custom-actions/secure-act",
                headers=_ADMIN_HEADERS,
                json=_action_dict(
                    id="secure-act",
                    label="Secure Act",
                    secret=action_secret,
                    forward_caller_tokens=["gitlab"],
                    inputs=[
                        {
                            "name": "passcode",
                            "label": "Passcode",
                            "type": "password",
                            "required": True,
                        },
                        {"name": "note", "label": "Note", "type": "text"},
                    ],
                ),
            )
            # Action WITHOUT secret
            client.put(
                "/api/admin/custom-actions/plain-act",
                headers=_ADMIN_HEADERS,
                json=_action_dict(id="plain-act", label="Plain Act"),
            )
            headers = _create_user_headers(
                temp_db_path,
                "alice",
                role="operator",
                tokens={"gitlab_token": user_gl},
            )

            caplog.set_level(logging.DEBUG)

            # 1. Execute secure-act: sends header, password, gitlab creds; sanitizes links.
            call_count = 0

            def _ok_handler(request: httpx.Request) -> httpx.Response:
                nonlocal call_count
                call_count += 1
                return httpx.Response(
                    200,
                    json={
                        "ok": True,
                        "message": "Created",
                        "links": [
                            {"label": "Bad JS", "url": "javascript:alert(1)"},
                            {"label": "Bad Data", "url": "data:text/html,hi"},
                            {
                                "label": f"Ticket v{call_count}",
                                "url": "https://tracker.example.com/issue/42",
                            },
                        ],
                    },
                )

            with _mock_outbound_http(_ok_handler) as calls:
                r1 = client.post(
                    "/api/results/job-full/actions/secure-act",
                    headers=headers,
                    json={"inputs": {"passcode": pw_value, "note": "secret-note-val"}},
                )
                # Re-run to verify deduplication updates label without duplicating rows.
                r2 = client.post(
                    "/api/results/job-full/actions/secure-act",
                    headers=headers,
                    json={"inputs": {"passcode": pw_value, "note": "secret-note-val"}},
                )
            assert r1.status_code == 200 and r2.status_code == 200
            assert len(calls) == 2
            assert (
                calls[0].headers.get(custom_actions.ACTION_SECRET_HEADER)
                == action_secret
            )
            sent_body = json.loads(calls[0].content.decode())
            assert sent_body["inputs"]["passcode"] == pw_value
            assert sent_body["caller_credentials"] == {"gitlab": {"token": user_gl}}
            assert len(r1.json()["links"]) == 1
            assert (
                r1.json()["links"][0]["url"] == "https://tracker.example.com/issue/42"
            )
            assert action_secret not in r1.text and pw_value not in r1.text

            # Persisted link is deduplicated and returned on subsequent GET.
            after_get = client.get("/api/results/job-full/actions", headers=headers)
            assert after_get.status_code == 200
            job_links = after_get.json()["links"]["job"]
            assert len(job_links) == 1
            assert job_links[0]["label"] == "Ticket v2"
            assert job_links[0]["url"] == "https://tracker.example.com/issue/42"

            # 2. Action without secret omits X-Rootcoz-Action-Secret; remote ok=False does not persist links.
            with _mock_outbound_http(
                lambda _req: httpx.Response(
                    200,
                    json={
                        "ok": False,
                        "message": "Rejected remotely",
                        "links": [
                            {"label": "Ignored", "url": "https://ignored.example.com/1"}
                        ],
                    },
                )
            ) as plain_calls:
                r_fail = client.post(
                    "/api/results/job-full/actions/plain-act",
                    headers=headers,
                    json={},
                )
            assert r_fail.status_code == 200 and r_fail.json()["ok"] is False
            assert custom_actions.ACTION_SECRET_HEADER not in plain_calls[0].headers
            assert (
                len(
                    client.get("/api/results/job-full/actions", headers=headers).json()[
                        "links"
                    ]["job"]
                )
                == 1
            )

            # 3. 502 transport failure & 400 refusal are audited.
            with _mock_outbound_http(
                lambda req: (_ for _ in ()).throw(
                    httpx.ConnectError("down", request=req)
                )
            ):
                assert (
                    client.post(
                        "/api/results/job-full/actions/plain-act",
                        headers=headers,
                        json={},
                    ).status_code
                    == 502
                )
            assert (
                client.post(
                    "/api/results/job-full/actions/secure-act",
                    headers=headers,
                    json={"inputs": {}},  # missing required passcode -> 400
                ).status_code
                == 400
            )

            # 4. Verify audit outcomes and ZERO leakage of secrets, credentials, or form inputs in DB & logs.
            exec_audits = _audit_rows(temp_db_path, "custom_action.execute")
            outcomes = [e["outcome"] for e in exec_audits]
            assert outcomes == ["success", "success", "failure", "failure", "failure"]
            assert exec_audits[3]["details"]["reason"] == "upstream_failure"
            assert exec_audits[4]["details"]["reason"] == "invalid_request"

            with sqlite3.connect(temp_db_path) as conn:
                db_dump = json.dumps(
                    {
                        "actions": conn.execute(
                            "SELECT id, config_json, secret_enc FROM custom_actions"
                        ).fetchall(),
                        "links": conn.execute(
                            "SELECT action_id, label, url FROM custom_action_links"
                        ).fetchall(),
                        "audit": conn.execute(
                            "SELECT action, actor, target_id, outcome, details FROM audit_events"
                        ).fetchall(),
                    }
                )
            log_text = caplog.text
            for sensitive in (action_secret, pw_value, user_gl, "secret-note-val"):
                assert sensitive not in db_dump
                assert sensitive not in log_text

            # 5. Deleting the job deletes its custom_action_links rows.
            assert (
                client.delete("/results/job-full", headers=_ADMIN_HEADERS).status_code
                == 200
            )
            with sqlite3.connect(temp_db_path) as conn:
                remaining = conn.execute(
                    "SELECT COUNT(*) FROM custom_action_links WHERE job_id = 'job-full'"
                ).fetchone()[0]
            assert remaining == 0
        finally:
            gen.close()
