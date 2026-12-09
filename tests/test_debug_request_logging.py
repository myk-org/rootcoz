"""Tests for DEBUG-level request body logging and sensitive data masking."""

import asyncio
import logging
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from rootcoz.utils import mask_sensitive_fields
from tests.conftest import capture_main_logs

# ---------------------------------------------------------------------------
# Unit tests for mask_sensitive_fields
# ---------------------------------------------------------------------------


class TestMaskSensitiveFields:
    @pytest.mark.parametrize(
        ("data", "expected"),
        [
            pytest.param(
                {
                    "jenkins_password": "s3cret",  # pragma: allowlist secret
                    "jenkins_user": "admin",
                    "jira_api_token": "tok-abc",  # pragma: allowlist secret
                    "jira_pat": "pat-xyz",  # pragma: allowlist secret
                    "jira_email": "user@example.com",
                    "github_token": "ghp_abc123",  # pragma: allowlist secret
                    "reportportal_api_token": "rp-token",  # pragma: allowlist secret
                    "job_name": "my-job",
                },
                {
                    "jenkins_password": "***",
                    "jenkins_user": "***",
                    "jira_api_token": "***",
                    "jira_pat": "***",
                    "jira_email": "***",
                    "github_token": "***",
                    "reportportal_api_token": "***",
                    "job_name": "my-job",
                },
                id="known-keys",
            ),
            pytest.param(
                {
                    "custom_password": "h",  # pragma: allowlist secret
                    "my_token": "h",  # pragma: allowlist secret
                    "api_secret": "h",  # pragma: allowlist secret
                    "encryption_key": "h",  # pragma: allowlist secret
                    "safe_field": "visible",
                },
                {
                    "custom_password": "***",
                    "my_token": "***",
                    "api_secret": "***",
                    "encryption_key": "***",
                    "safe_field": "visible",
                },
                id="generic-patterns",
            ),
            pytest.param(
                {
                    "jenkins_url": "https://user:s3cret@jenkins.example.com/job/1",  # pragma: allowlist secret
                    "nested": {
                        "repo": "https://ghp_secret@github.com/org/repo.git",  # pragma: allowlist secret
                        "urls": [
                            "https://tok:pw@gitlab.example.com/p/r.git",  # pragma: allowlist secret
                            "https://plain.example.com/ok",
                        ],
                    },
                },
                {
                    "jenkins_url": "https://***@jenkins.example.com/job/1",
                    "nested": {
                        "repo": "https://***@github.com/org/repo.git",
                        "urls": [
                            "https://***@gitlab.example.com/p/r.git",
                            "https://plain.example.com/ok",
                        ],
                    },
                },
                id="url-credentials-in-ordinary-fields",
            ),
            pytest.param(
                {
                    "a": {
                        "b": [
                            {
                                "name": "r1",
                                "token": "ghp_a",  # pragma: allowlist secret
                                "c": {
                                    "secret_key": "deep",  # pragma: allowlist secret
                                    "ok": "y",
                                },
                            }
                        ]
                    }
                },
                {
                    "a": {
                        "b": [
                            {
                                "name": "r1",
                                "token": "***",
                                "c": {"secret_key": "***", "ok": "y"},
                            }
                        ]
                    }
                },
                id="nested-dicts-lists",
            ),
            pytest.param(
                {
                    "jenkins_password": "",
                    "github_token": None,
                    "jira_pat": 0,
                    "job_name": "t",
                },  # pragma: allowlist secret
                {
                    "jenkins_password": "",
                    "github_token": None,
                    "jira_pat": 0,
                    "job_name": "t",
                },
                id="falsy-preserved",
            ),
            pytest.param(
                {"input": "ab\x00cd", "forged": "a\n[AUDIT] forged"},
                {"input": "abcd", "forged": "a[AUDIT] forged"},
                id="strips-control-bytes",
            ),
            pytest.param("hello", "hello", id="str"),
            pytest.param(42, 42, id="int"),
            pytest.param(None, None, id="none"),
            pytest.param({}, {}, id="empty-dict"),
            pytest.param([], [], id="empty-list"),
        ],
    )
    def test_masks_values_without_mutating_input(self, data, expected):
        snapshot = repr(data)
        assert mask_sensitive_fields(data) == expected
        assert repr(data) == snapshot

    def test_masks_pydantic_error_input_for_sensitive_fields(self):
        from rootcoz.main import _mask_pydantic_error

        errors = [
            {
                "type": "string_too_short",
                "loc": ["body", "github_token"],
                "msg": "short",
                "input": "ghp_secret123",
            },  # pragma: allowlist secret
            {
                "type": "missing",
                "loc": ["body", "job_name"],
                "msg": "required",
                "input": None,
            },
        ]
        masked = [_mask_pydantic_error(e) for e in errors]
        assert masked[0]["input"] == "***"
        assert masked[1]["input"] is None


# ---------------------------------------------------------------------------
# Integration tests for request body logging middleware
# ---------------------------------------------------------------------------

_TEST_ADMIN_KEY = "test-admin-key-16chars"  # pragma: allowlist secret


@pytest.fixture
def test_client(temp_db_path: Path):
    from starlette.testclient import TestClient

    from rootcoz import storage
    from rootcoz.config import clear_settings_cache
    from rootcoz.main import app

    env = {
        "JENKINS_URL": "https://jenkins.example.com",
        "JENKINS_USER": "testuser",
        "JENKINS_PASSWORD": "testpassword",  # pragma: allowlist secret
        "AI_PROVIDER": "claude",
        "AI_MODEL": "test-model",
        "DB_PATH": str(temp_db_path),
        "ADMIN_KEY": _TEST_ADMIN_KEY,  # pragma: allowlist secret
        "ROOTCOZ_ENCRYPTION_KEY": "test-encryption-key-for-hmac",  # pragma: allowlist secret
        "REQUIRE_APPROVAL": "false",
    }
    with patch.dict(os.environ, env, clear=True):
        clear_settings_cache()
        try:
            with (
                patch.object(storage, "DB_PATH", temp_db_path),
                TestClient(
                    app, headers={"Authorization": f"Bearer {_TEST_ADMIN_KEY}"}
                ) as client,
            ):
                yield client
        finally:
            clear_settings_cache()


def _messages(caplog, *, level: int, containing: str = "") -> list[str]:
    return [
        r.message
        for r in caplog.records
        if r.levelno == level and containing in r.message
    ]


def test_middleware_logs_masked_body(test_client, caplog):
    payload = {
        "token_type": "github",
        "token": "super-secret-token-value",
        "email": "user@example.com",
    }  # pragma: allowlist secret
    with capture_main_logs(caplog, logging.DEBUG):
        test_client.post(
            "/api/validate-token",
            json=payload,
            cookies={"rootcoz_username": "testuser"},
        )
    body_log = _messages(
        caplog,
        level=logging.DEBUG,
        containing="Incoming POST /api/validate-token body:",
    )
    assert body_log and "super-secret-token-value" not in body_log[0]
    assert "***" in body_log[0] and "user@example.com" in body_log[0]


@pytest.mark.parametrize(
    ("method", "path", "payload", "secret"),
    [
        (
            "POST",
            "/analyze",
            {"type": "jenkins", "job_name": "my-job", "build_number": 42},
            None,
        ),
        (
            "POST",
            "/api/chat-issue",
            {
                "target": "github",
                "title": "token ghp_secret",
                "body": "token ghp_secret",
            },
            "ghp_secret",
        ),
        (
            "POST",
            "/api/auth/sso/device/poll",
            {"device_code": "live-device-code-value"},
            "live-device-code-value",
        ),  # pragma: allowlist secret
        ("GET", "/health", None, None),
    ],
)
def test_skip_paths_and_get_requests_never_log_body(
    test_client, caplog, method, path, payload, secret
):
    with capture_main_logs(caplog, logging.DEBUG):
        if method == "GET":
            test_client.get(path, cookies={"rootcoz_username": "testuser"})
        else:
            test_client.post(
                path, json=payload, cookies={"rootcoz_username": "testuser"}
            )
        logging.getLogger("rootcoz.main").debug("capture control reached caplog")

    assert "capture control reached caplog" in caplog.text
    if secret is not None:
        assert secret not in caplog.text
    assert not [
        m
        for m in _messages(caplog, level=logging.DEBUG, containing=f"Incoming {method}")
        if "body:" in m
    ]


def test_validation_error_logged_at_error(test_client, caplog):
    payload = {
        "token_type": "invalid-type",
        "token": "oops-secret",
    }  # pragma: allowlist secret
    with capture_main_logs(caplog, logging.DEBUG):
        resp = test_client.post("/api/validate-token", json=payload)
    assert resp.status_code == 422
    logs = _messages(caplog, level=logging.WARNING, containing="RequestValidationError")
    assert logs and "oops-secret" not in logs[0] and "***" in logs[0]


def test_validation_error_skip_path_no_debug_body(test_client, caplog):
    payload = {
        "type": "jenkins",
        "jenkins_password": "oops-secret",  # pragma: allowlist secret
    }
    with capture_main_logs(caplog, logging.DEBUG):
        resp = test_client.post("/analyze", json=payload)
    assert resp.status_code == 422
    log_text = " ".join(
        _messages(caplog, level=logging.WARNING, containing="RequestValidationError")
    )
    assert (
        "body=<skipped>" in log_text
        and "oops-secret" not in log_text
        and "<redacted>" in log_text
    )


# ---------------------------------------------------------------------------
# Whole-value URL refusal masking (#562 Change 4)
# ---------------------------------------------------------------------------

_REJECTED_URLS = [
    "https://user:secret@[bad/repo?token=tok",  # pragma: allowlist secret
    "HTTPS://user:secret@[bad/repo?token=tok",  # pragma: allowlist secret
    "GIT://user:secret@[bad/repo",  # pragma: allowlist secret
    "ssh://user:secret@host/repo?token=tok",  # pragma: allowlist secret
    "ftp://admin:secret@jenkins.internal/job?token=tok",  # pragma: allowlist secret
    "https://github.com/org/repo with space?token=tok",  # pragma: allowlist secret
    "https:// user:secret@host/repo?token=tok",  # pragma: allowlist secret
    "https://[bad/repo@ghp_secret",
    "https:// github.com/org/repo@ghp_secret?foo=1",
    "ab\x00cd",
]


@pytest.mark.parametrize("url", _REJECTED_URLS)
def test_analyze_422_names_the_field_without_leaking_credentials_or_control_bytes(
    test_client, caplog, url: str
) -> None:
    with capture_main_logs(caplog, logging.DEBUG):
        resp = test_client.post(
            "/analyze",
            json={
                "type": "file",
                "raw_xml": "<testsuite/>",
                "job_name": "j",
                "build_number": 1,
                "tests_repo_url": url,
            },
        )
    assert resp.status_code == 422 and "tests_repo_url" in resp.text
    combined = resp.text + "\n" + "\n".join(r.getMessage() for r in caplog.records)
    for needle in ("secret", "tok", "ghp_secret", "\x1b", "\x00", "\\u0000"):
        assert needle not in combined


# ---------------------------------------------------------------------------
# [user=<actor>] attribution on request lines (#566)
# ---------------------------------------------------------------------------


class _TagSink(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.messages.append(record.getMessage())
        except Exception as exc:  # noqa: BLE001
            self.messages.append(f"<unrenderable {type(exc).__name__}>")


@pytest.fixture
def tag_sink():
    from rootcoz import main as main_module
    from tests.conftest import forget_duplicate_history

    logger = logging.getLogger("rootcoz.main")
    original_level = logger.level
    sink = _TagSink()
    sink.addFilter(main_module._job_id_filter)
    forget_duplicate_history(logger)
    logger.setLevel(logging.DEBUG)
    logger.addHandler(sink)
    try:
        yield sink
    finally:
        logger.removeHandler(sink)
        logger.setLevel(original_level)
        forget_duplicate_history(logger)


def test_an_authenticated_body_log_line_carries_the_user_tag(
    test_client, tag_sink
) -> None:
    resp = test_client.post(
        "/api/validate-token",
        json={"token_type": "github", "token": "x"},  # pragma: allowlist secret
    )
    assert resp.status_code in (200, 400, 422)
    assert [
        ln
        for ln in tag_sink.messages
        if ln.startswith("[user=admin] ")
        and "Incoming POST /api/validate-token body:" in ln
    ]


def test_an_auth_middleware_refusal_carries_the_user_tag(test_client, tag_sink) -> None:
    from rootcoz import storage

    _, key = asyncio.run(storage.create_user("disabled-tag"))
    asyncio.run(storage.set_user_disabled("disabled-tag", disabled=True))
    assert (
        test_client.get(
            "/api/results", headers={"Authorization": f"Bearer {key}"}
        ).status_code
        == 401
    )
    assert [
        ln for ln in tag_sink.messages if ln.startswith("[user=disabled-tag] [AUDIT]")
    ]


def test_a_forged_cookie_never_binds_a_user_tag(test_client, tag_sink) -> None:
    resp = test_client.post(
        "/api/validate-token",
        json={"token_type": "github", "token": "x"},  # pragma: allowlist secret
        headers={"Authorization": "Bearer not-a-real-key"},
        cookies={"rootcoz_username": "spoof"},
    )
    assert resp.status_code in (200, 400, 401, 422)
    assert not [ln for ln in tag_sink.messages if "[user=spoof]" in ln]
