"""Tests for user feedback endpoint and scrubbing logic."""

import asyncio
import json
import os
import time
from contextlib import contextmanager
from typing import Any, ClassVar
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient
from pi_sidecar_client import AIResult

from rootcoz import main, storage
from rootcoz.attribution import AiProvenance, read_provenance
from rootcoz.config import clear_db_settings_cache, clear_settings_cache, get_settings
from rootcoz.encryption import get_hmac_secret
from rootcoz.feedback import (
    _PEM_WINDOW,
    _build_fallback_feedback,
    _derive_fallback_labels,
    _parse_json_response,
    format_feedback_with_ai,
    generate_feedback_preview,
    prepare_feedback_issue,
    scrub_issue_text,
    scrub_sensitive_data,
)
from rootcoz.models import (
    FailedApiCall,
    FeedbackPreviewResponse,
    FeedbackRequest,
    PageState,
)
from tests.conftest import capture_main_logs, host_env

_TEST_GITHUB_TOKEN = "test-token-placeholder"
_TEST_HMAC_KEY = "test-encryption-key-for-hmac"  # pragma: allowlist secret
_GITHUB_FOOTER_MARKER = (
    "Generated using AI with [rootcoz](https://github.com/myk-org/rootcoz)"
)
_NO_AI_MARKER = "No AI model generated this issue"


def _ai_json(
    title: str = "Broken",
    body: str = "## Bug\n\nBroken.",
    labels: list[str] | None = None,
) -> AIResult:
    payload: dict[str, Any] = {"title": title, "body": body}
    if labels is not None:
        payload["labels"] = labels
    return AIResult(success=True, text=json.dumps(payload))


@contextmanager
def _feedback_client(
    temp_db_path,
    *,
    github_token: str = "",
    enable_github_issues: str = "",
    ai_provider: str = "claude",
    ai_model: str = "test-model",
):
    """Create a TestClient for feedback API tests with isolated env and DB."""
    env = {
        **host_env(),
        "SECURE_COOKIES": "false",
        "DB_PATH": str(temp_db_path),
        "ADMIN_KEY": "test-admin-key-16chars",  # pragma: allowlist secret
        "ROOTCOZ_ENCRYPTION_KEY": _TEST_HMAC_KEY,
        "REQUIRE_APPROVAL": "false",
    }
    if github_token:
        env["GITHUB_TOKEN"] = github_token
    if enable_github_issues:
        env["ENABLE_GITHUB_ISSUES"] = enable_github_issues
    if ai_provider:
        env["AI_PROVIDER"] = ai_provider
    if ai_model:
        env["AI_MODEL"] = ai_model
    with patch.dict(os.environ, env, clear=True):
        clear_db_settings_cache()
        with patch.object(storage, "DB_PATH", temp_db_path):
            from rootcoz.main import app

            with TestClient(
                app, headers={"Authorization": "Bearer test-admin-key-16chars"}
            ) as client:
                yield client
        clear_db_settings_cache()


async def _posted_body(title: str, body: str, labels: list[str]) -> str:
    """Create the issue through shared orchestration and return what GitHub got."""
    response = httpx.Response(
        201,
        json={
            "number": 7,
            "title": title,
            "html_url": "https://github.com/myk-org/rootcoz/issues/7",
        },
        request=httpx.Request("POST", "https://api.github.com/repos/o/r/issues"),
    )
    client = AsyncMock()
    client.post.return_value = response
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    prepared = prepare_feedback_issue(title=title, body=body, labels=labels)
    cfg = get_settings()
    with patch("rootcoz.bug_creation.httpx.AsyncClient", return_value=client):
        await main._create_issue_from_text(
            "github",
            prepared.title,
            prepared.body,
            username="tester",
            settings=cfg,
            github_token=_TEST_GITHUB_TOKEN,
            github_repo_url=cfg.feedback_repo_url,
            via="rootcoz feedback",
            subject="feedback",
            labels=prepared.labels,
            attribution=prepared.provenance,
            repo_setting="FEEDBACK_REPO_URL",
        )
    return client.post.call_args.kwargs["json"]["body"]


@pytest.fixture
def settings():
    """Settings fixture that keeps ROOTCOZ_ENCRYPTION_KEY patched for signing+verify."""
    env = {
        "JENKINS_URL": "https://jenkins.example.com",
        "JENKINS_USER": "user",
        "JENKINS_PASSWORD": "pass",  # pragma: allowlist secret
        "ROOTCOZ_ENCRYPTION_KEY": _TEST_HMAC_KEY,
    }
    with patch.dict(os.environ, env, clear=True):
        clear_settings_cache()
        s = get_settings()
        clear_settings_cache()
        yield s


class TestScrubSensitiveData:
    @pytest.mark.parametrize(
        ("text", "forbidden", "required"),
        [
            ("Authorization: Bearer ghp_abc123XYZ", ["ghp_abc123XYZ"], "[REDACTED]"),
            ("Authorization: Basic dXNlcjpwYXNz", ["dXNlcjpwYXNz"], "[REDACTED]"),
            (
                "api_key=test-key-placeholder",
                ["test-key-placeholder"],
                "[REDACTED]",
            ),  # pragma: allowlist secret
            ("token=mySecretToken123", ["mySecretToken123"], "[REDACTED]"),
            ("password=SuperS3cret!", ["SuperS3cret!"], "[REDACTED]"),
            (
                "The auth header contained eyJhbGci.eyJzdWIi.dummy-test-sig which expired",
                ["eyJhbGci.eyJzdWIi.dummy-test-sig"],
                "[REDACTED_JWT]",
            ),  # pragma: allowlist secret
            (
                "Token: eyJhbGci.eyJzdWIi.dummy-test-sig",
                ["eyJhbGci.eyJzdWIi.dummy-test-sig"],
                "[REDACTED]",
            ),  # pragma: allowlist secret
            (
                "GITHUB_TOKEN=abc def ghi",
                ["abc", "def", "ghi"],
                "GITHUB_TOKEN=[REDACTED]",
            ),  # pragma: allowlist secret
            (
                '{"client_secret": "pass phrase"}',  # pragma: allowlist secret
                ["pass", "phrase"],
                "[REDACTED]",
            ),
            (
                "{'api_key': 'credential-value'}",  # pragma: allowlist secret
                ["credential-value"],
                "[REDACTED]",
            ),  # pragma: allowlist secret
            (
                '{"access_token": "credential-value"}',
                ["credential-value"],
                "[REDACTED]",
            ),  # pragma: allowlist secret
            (
                '{"aws_secret_access_key": "credential-value"}',  # pragma: allowlist secret
                ["credential-value"],
                "[REDACTED]",
            ),
            (
                "AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",  # pragma: allowlist secret
                ["wJalrXUtnFEMI"],
                "AWS_SECRET_ACCESS_KEY=[REDACTED]",
            ),
            (
                "GITHUB_TOKEN=ghp_abcdefghij1234567890",  # pragma: allowlist secret
                ["ghp_abcdefghij1234567890"],
                "GITHUB_TOKEN=[REDACTED]",
            ),  # pragma: allowlist secret
            (
                '{"Authorization": "Bearer super-secret-token"}',
                ["super-secret-token"],
                "[REDACTED]",
            ),
            (
                "Bearer fake-token-abc password=fake-pass api_key=mykey",
                ["fake-token-abc", "fake-pass", "mykey"],
                "[REDACTED]",
            ),
        ],
    )
    def test_redacts_tokens_headers_and_key_values(
        self, text: str, forbidden: list[str], required: str
    ) -> None:
        result = scrub_sensitive_data(text)
        for secret in forbidden:
            assert secret not in result
        assert required in result
        for prefix in ("ghp_", "gho_", "ghs_", "ghr_", "github_pat_"):
            assert f"{prefix}abcdefghij1234567890" not in scrub_sensitive_data(
                f"token={prefix}abcdefghij1234567890"
            )

    @pytest.mark.parametrize(
        ("suffix", "template", "expected"),
        [
            pytest.param(
                "a1b2c3d4e5f6g7h8i9j0",
                "Saw {secret} in failure log.",
                "Saw [REDACTED_GITLAB_TOKEN] in failure log.",
                id="classic-standalone-glpat",
            ),
            pytest.param(
                "a1b2c3d4e5f6g7h8i9j0.01.170abcd12",
                "Leaked {secret}. Next step: rotate.",
                "Leaked [REDACTED_GITLAB_TOKEN]. Next step: rotate.",
                id="routable-standalone-glpat",
            ),
            pytest.param(
                "a1b2c3d4e5f6g7h8i9j-",
                "token {secret} failed",
                "token [REDACTED_GITLAB_TOKEN] failed",
                id="classic-glpat-trailing-hyphen",
            ),
            pytest.param(
                "a1b2c3d4e5f6g7h8i9j0.01.1234567-",
                "token {secret}.",
                "token [REDACTED_GITLAB_TOKEN].",
                id="routable-glpat-trailing-hyphen",
            ),
        ],
    )
    def test_redacts_standalone_gitlab_pats(
        self, suffix: str, template: str, expected: str
    ) -> None:
        candidate = "glpat-" + suffix
        result = scrub_sensitive_data(template.format(secret=candidate))
        assert candidate not in result
        assert result == expected

    @pytest.mark.parametrize(
        ("text", "expected", "forbidden"),
        [
            (
                "git clone https://user:s3cr3t-token@git.example.com/org/repo.git",  # pragma: allowlist secret
                "git clone https://[REDACTED]@git.example.com/org/repo.git",
                ["s3cr3t-token", "user:"],
            ),  # pragma: allowlist secret
            (
                "fatal: could not read user:s3cr3t-token@git.example.com:org/repo.git",
                "fatal: could not read [REDACTED]@git.example.com:org/repo.git",
                ["s3cr3t-token"],
            ),
            (
                "push failed for https://user:a/b+c@registry.example.com/v2/app",
                "push failed for https://[REDACTED]@registry.example.com/v2/app",
                ["a/b+c"],
            ),
            (
                "fatal: user:a/b+c@git.example.com:org/repo.git",
                "fatal: [REDACTED]@git.example.com:org/repo.git",
                ["a/b+c"],
            ),
            (
                "push failed for https://user:p@ssw0rd@registry.example.com/v2/app",
                "push failed for https://[REDACTED]@registry.example.com/v2/app",
                ["p@ssw0rd"],
            ),
            (
                "fatal: user:p@ss@git.example.com:org/repo.git",
                "fatal: [REDACTED]@git.example.com:org/repo.git",
                ["p@ss"],
            ),
            (
                f"git clone https://{'u' * 2049}@git.example.com/org/repo.git",
                None,
                ["u" * 2049],
            ),
            (
                f"fatal: user:{'u' * 2049}@git.example.com:org/repo.git",
                None,
                ["u" * 2049],
            ),
        ],
    )
    def test_redacts_url_userinfo(
        self, text: str, expected: str | None, forbidden: list[str]
    ) -> None:
        result = scrub_sensitive_data(text)
        for secret in forbidden:
            assert secret not in result
        assert "[REDACTED]" in result
        if expected is not None:
            assert result == expected

    def test_redacts_private_pem_and_pgp_blocks_while_sparing_public(self) -> None:
        rsa_hdr = "-----BEGIN RSA PRIVATE" + " KEY-----"
        rsa_ftr = "-----END RSA PRIVATE" + " KEY-----"
        rsa_block = f"{rsa_hdr}\nMIIEowIBAAKCAQEAsecretbody\n{rsa_ftr}"
        assert (
            scrub_sensitive_data(f"crash log\nPRIVATE_KEY={rsa_block}\nafter line")
            == "crash log\nPRIVATE_KEY=[REDACTED]\nafter line"
        )
        assert (
            scrub_sensitive_data(f"PRIVATE_KEY={rsa_hdr}\n" + "MIIEowIBAAKCAQEA" * 188)
            == "PRIVATE_KEY=[REDACTED]"
        )
        assert (
            scrub_sensitive_data("PRIVATE_KEY=BEGIN is not a header\nKEEP=kept")
            == "PRIVATE_KEY=[REDACTED]\nKEEP=kept"
        )

        runaway = f"PRIVATE_KEY={rsa_hdr}\n" + "A" * 20000 + f"\n{rsa_ftr}\nTAIL"
        runaway_res = scrub_sensitive_data(runaway)
        assert rsa_ftr in runaway_res and "TAIL" in runaway_res

        for prefix in ("RSA ", "EC ", "DSA ", "OPENSSH ", "ENCRYPTED ", ""):
            block = f"-----BEGIN {prefix}PRIVATE KEY-----\nMIIEowIBAAKCAQEAsecretbody\n-----END {prefix}PRIVATE KEY-----"
            assert scrub_sensitive_data(block) == "[REDACTED]", prefix

        for hdr_suffix, end_tok in (
            ("RSA PRIVATE", " KEY-----"),
            ("PGP PRIVATE", " KEY BLOCK-----"),
            ("PRIVATE", " KEY BLOCK EXTRA-----"),
        ):
            hdr, ftr = (
                f"-----BEGIN {hdr_suffix}" + end_tok,
                f"-----END {hdr_suffix}" + end_tok,
            )
            assert (
                scrub_sensitive_data(f"dump\n{hdr}\nsecretbody\n{ftr}\nafter")
                == "dump\n[REDACTED]\nafter"
            )
            assert (
                scrub_sensitive_data(f"{hdr}\n" + "MIIEowIBAAKCAQEA" * 188)
                == "[REDACTED]"
            )
            bounded = scrub_sensitive_data(f"{hdr}\n" + "A" * (2 * _PEM_WINDOW))
            assert bounded.startswith("[REDACTED]") and len(
                bounded
            ) <= _PEM_WINDOW + len("[REDACTED]")

        for name, body in (
            ("CERTIFICATE", "MIIDdzCCAl+gAwIBAgIEpublicbody"),
            ("PUBLIC KEY", "MIIBIjANBgkqhkipublicbody"),
            ("PGP PUBLIC KEY BLOCK", "mQINBFpublicbody"),
            ("PGP SIGNATURE", "iQEzBAABsignaturebody"),
        ):
            text = f"-----BEGIN {name}-----\n{body}\n-----END {name}-----"
            assert scrub_sensitive_data(text) == text, name
        cert = "-----BEGIN CERTIFICATE-----\nMIIDdzpublic\n-----END CERTIFICATE-----"
        assert scrub_sensitive_data(f"PRIVATE_KEY={cert}") == "PRIVATE_KEY=[REDACTED]"
        footerless_cert = "-----BEGIN CERTIFICATE-----\n" + "Z" * (2 * _PEM_WINDOW)
        assert scrub_sensitive_data(footerless_cert) == footerless_cert

    @pytest.mark.parametrize(
        "text",
        [
            "",
            "Test test_login_flow failed with AssertionError at line 42",
            "Failed request to https://api.example.com/v1/users",
            "git clone https://git.example.com/org/repo.git",
            "the log said BEGIN and then the test failed\nEND",
            "the client_secret and api_key fields are documented",
            'see "client_secret" in the settings reference',
            "contact mailto:user@example.com for access",
            "MAX_TOKENS=2000",
            "max_tokens=2000",
            "TOKENIZERS_PARALLELISM=false",
            "tests.auth.test_login.TestLogin.test_valid_credentials",
        ],
    )
    def test_preserves_non_sensitive_text(self, text: str) -> None:
        assert scrub_sensitive_data(text) == text
        digest = "docker pull registry.example.com/app:v4.18@sha256:" + "f" * 64
        assert "app:v4.18@sha256:" in scrub_sensitive_data(digest)

    @pytest.mark.parametrize(
        "text",
        [
            pytest.param(
                f"Regression at commit {'a' * 40}",
                id="commit-prose-40-hex",
            ),
            pytest.param(
                f"commit: {'a' * 40} and revision {'b' * 40}",
                id="commit-colon-and-revision-40-hex",
            ),
            pytest.param(
                f"commit `{'0123456789abcdef' * 2}deadbeef`",
                id="commit-backticked-sha",
            ),
            pytest.param(
                f"SHA: `{'a' * 40}`",
                id="sha-colon-backticked-sha",
            ),
            pytest.param(
                f"commit [{'a' * 40}](https://github.com/org/repo/commit/{'a' * 40})",
                id="commit-markdown-link-sha",
            ),
            pytest.param(
                f"https://github.com/org/repo/commit/{'a' * 40}",
                id="github-commit-url",
            ),
            pytest.param(
                f"Range {'a' * 40}..{'b' * 40}",
                id="dot-dot-range-40-hex",
            ),
            pytest.param(
                f"actions/checkout@{'a' * 40} and ?sha={'b' * 40}",
                id="at-and-query-sha-40-hex",
            ),
            pytest.param(
                f"https://github.com/org/repo/blob/{'a' * 40}/src/app.py",
                id="github-blob-permalink",
            ),
            pytest.param(
                f"https://gitlab.example.com/group/proj/-/commit/{'b' * 40}",
                id="gitlab-commit-url",
            ),
            pytest.param(
                f"quay.io/org/img@sha256:{'c' * 64}",
                id="oci-sha256-digest",
            ),
            pytest.param(
                f"digest SHA256:{'d' * 64} and sha384:{'c' * 96} and sha512:{'e' * 128} and sha1:{'f' * 40}",
                id="sha-prefix-digests-case-insensitive",
            ),
            pytest.param(
                f"sha256: {'c' * 64}",
                id="sha256-digest-with-space-after-colon",
            ),
            pytest.param(
                f"https://github.com/org/repo/commit/{'1' * 64}",
                id="git-sha256-commit-url",
            ),
            pytest.param(
                f"https://github.com/org/repo/blob/{'2' * 64}/f.py",
                id="git-sha256-blob-url",
            ),
            pytest.param(
                f"https://github.com/org/repo/compare/{'3' * 64}...{'4' * 64}",
                id="git-sha256-compare-range",
            ),
            pytest.param(
                f"{'x' * 100}\ncommit {'a' * 40}",
                id="commit-sha-after-newline-within-bounded-window",
            ),
        ],
    )
    def test_scrub_issue_text_preserves_git_shas_and_digests(self, text: str) -> None:
        assert scrub_issue_text(text) == text
        assert scrub_sensitive_data(text, preserve_hashes=True) == text
        # Default scrub_sensitive_data keeps backward-compatible hex redaction.
        assert "[REDACTED_HEX_TOKEN]" in scrub_sensitive_data(text)

    @pytest.mark.parametrize(
        ("text", "expected_marker", "forbidden"),
        [
            pytest.param(
                "leaked glpat-" + "a1b2c3d4e5f6g7h8i9j0",
                "[REDACTED_GITLAB_TOKEN]",
                "a1b2c3d4e5f6g7h8i9j0",
                id="gitlab-pat",
            ),
            pytest.param(
                "leaked ghp_"
                + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8",  # pragma: allowlist secret
                "[REDACTED_GITHUB_TOKEN]",
                "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8",  # pragma: allowlist secret
                id="github-pat",
            ),
            pytest.param(
                f"token={'a' * 40}",
                "token=[REDACTED]",
                "a" * 40,
                id="token-assignment-40-hex",
            ),
            pytest.param(
                f"api_key={'b' * 40}",
                "api_key=[REDACTED]",
                "b" * 40,
                id="api-key-assignment-40-hex",
            ),
            pytest.param(
                f"api-key={'b' * 40}",
                "api-key=[REDACTED]",
                "b" * 40,
                id="hyphen-api-key-assignment-40-hex",
            ),
            pytest.param(
                f"X-API-Key: {'b' * 40}",
                "X-API-Key: [REDACTED]",
                "b" * 40,
                id="x-api-key-header-40-hex",
            ),
            pytest.param(
                f"PRIVATE-TOKEN: {'b' * 40}",
                "PRIVATE-TOKEN: [REDACTED]",
                "b" * 40,
                id="private-token-header-40-hex",
            ),
            pytest.param(
                f"X-GitLab-Token: {'b' * 40}",
                "X-GitLab-Token: [REDACTED]",
                "b" * 40,
                id="x-gitlab-token-header-40-hex",
            ),
            pytest.param(
                f"Authorization: Bearer {'c' * 40}",
                "[REDACTED]",
                "c" * 40,
                id="bearer-40-hex",
            ),
            pytest.param(
                f"Authorization: Token {'c' * 40}",
                "Authorization: [REDACTED]",
                "c" * 40,
                id="authorization-token-scheme-40-hex",
            ),
            pytest.param(
                f"Authorization: ApiKey {'c' * 40}",
                "Authorization: [REDACTED]",
                "c" * 40,
                id="authorization-apikey-scheme-40-hex",
            ),
            pytest.param(
                "a" * 40,
                "[REDACTED_HEX_TOKEN]",
                "a" * 40,
                id="bare-unlabeled-40-hex",
            ),
            pytest.param(
                f"leaked secret {'a' * 40}",
                "[REDACTED_HEX_TOKEN]",
                "a" * 40,
                id="unlabeled-prose-40-hex",
            ),
            pytest.param(
                f"sha256:{'a' * 40}",
                "[REDACTED_HEX_TOKEN]",
                "a" * 40,
                id="sha256-wrong-length-40-hex",
            ),
            pytest.param(
                f"sha1:{'a' * 64}",
                "[REDACTED_HEX_TOKEN]",
                "a" * 64,
                id="sha1-wrong-length-64-hex",
            ),
            pytest.param(
                f"opaque secret {'d' * 48}",
                "[REDACTED_HEX_TOKEN]",
                "d" * 48,
                id="bare-48-hex-token",
            ),
            pytest.param(
                f"bare 64-hex {'e' * 64}",
                "[REDACTED_HEX_TOKEN]",
                "e" * 64,
                id="bare-64-hex-without-prefix",
            ),
            pytest.param(
                f"not_a_prefix_sha256:{'f' * 64}",
                "[REDACTED_HEX_TOKEN]",
                "f" * 64,
                id="sha256-without-word-boundary",
            ),
            pytest.param(
                f"deploy ref: {'a' * 40}",
                "[REDACTED_HEX_TOKEN]",
                "a" * 40,
                id="broad-ref-keyword-40-hex-redacted",
            ),
            pytest.param(
                f"git: {'b' * 40}",
                "[REDACTED_HEX_TOKEN]",
                "b" * 40,
                id="broad-git-keyword-40-hex-redacted",
            ),
            pytest.param(
                f"commit \n{'a' * 40}",
                "[REDACTED_HEX_TOKEN]",
                "a" * 40,
                id="commit-keyword-across-newline-boundary-redacted",
            ),
            pytest.param(
                f"`{'a' * 40}`",
                "`[REDACTED_HEX_TOKEN]`",
                "a" * 40,
                id="bare-backticked-40-hex-redacted",
            ),
            pytest.param(
                f"[{'a' * 40}](https://example.com)",
                "[[REDACTED_HEX_TOKEN]](https://example.com)",
                "a" * 40,
                id="bare-markdown-link-40-hex-redacted",
            ),
        ],
    )
    def test_scrub_issue_text_still_redacts_secrets(
        self, text: str, expected_marker: str, forbidden: str
    ) -> None:
        scrubbed = scrub_issue_text(text)
        assert expected_marker in scrubbed
        assert forbidden not in scrubbed

    def test_scrubbing_is_linear_on_adversarial_userinfo(self) -> None:
        """All pathological runs must stay linear (no catastrophic backtracking)."""

        def elapsed(text: str) -> float:
            best = float("inf")
            for _ in range(3):
                start = time.perf_counter()
                scrub_sensitive_data(text)
                best = min(best, time.perf_counter() - start)
            return best

        for unit in ("a:", "a.", "a-", "token_", "token-"):
            small = elapsed((unit * 4000)[:8000])
            large = elapsed((unit * 16000)[:32000])
            assert large < 0.5, f"{unit!r} 32 000-char input took {large:.2f}s"
            assert large < small * 8 + 0.05, (
                f"{unit!r} scaled {large / max(small, 1e-9):.1f}x for 4x input"
            )

    def test_scrub_issue_text_is_linear_on_long_single_line_hex_tokens(self) -> None:
        """Bounded prefix scanning handles long single-line hex runs and newline-bounded hashes."""
        token = "a" * 40
        preserved_sha = "b" * 40
        cross_line_token = "c" * 40
        chunk = f"{'x' * 60} {token} "
        text = f"{chunk * 800}commit {preserved_sha}\ncommit \n{cross_line_token}"

        scrubbed = scrub_issue_text(text)

        assert scrubbed.count("[REDACTED_HEX_TOKEN]") == 801
        assert preserved_sha in scrubbed
        assert cross_line_token not in scrubbed


class TestFeedbackFormattingAndFallback:
    @pytest.mark.parametrize(
        ("req", "expected_labels", "expected_in_body", "forbidden_in_body"),
        [
            (
                FeedbackRequest(
                    description="Button does not work",
                    console_errors=["TypeError: undefined is not a function"],
                    failed_api_calls=[
                        FailedApiCall(
                            status=500,
                            endpoint="/api/analyze",
                            error="Internal Server Error",
                        )
                    ],
                    page_state=PageState(url="/report/123"),
                    user_agent="Mozilla/5.0",
                ),
                ["bug"],
                [
                    "## Feedback",
                    "Button does not work",
                    "TypeError",
                    "/api/analyze",
                    "Mozilla/5.0",
                ],
                [],
            ),
            (
                FeedbackRequest(description="Add dark mode support"),
                ["enhancement"],
                ["## Feedback", "Add dark mode support"],
                [],
            ),
            (
                FeedbackRequest(
                    description="Auth error",
                    console_errors=["Bearer my-secret-token leaked"],
                ),
                ["bug"],
                ["[REDACTED]"],
                ["my-secret-token"],
            ),
            (
                FeedbackRequest(
                    description="API broken",
                    failed_api_calls=[
                        FailedApiCall(status=500, endpoint="/api/x", error="err")
                    ],
                ),
                ["bug"],
                ["/api/x"],
                [],
            ),
        ],
    )
    def test_fallback_feedback_and_labels(
        self,
        req: FeedbackRequest,
        expected_labels: list[str],
        expected_in_body: list[str],
        forbidden_in_body: list[str],
    ) -> None:
        title, body = _build_fallback_feedback(req)
        assert "Feedback:" in title
        for sub in expected_in_body:
            assert sub in body
        for secret in forbidden_in_body:
            assert secret not in body
        assert _derive_fallback_labels(req) == expected_labels

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            (
                json.dumps({"title": "Bug report", "body": "Details here"}),
                {"title": "Bug report", "body": "Details here"},
            ),
            (
                "```json\n" + json.dumps({"title": "T", "body": "B"}) + "\n```",
                {"title": "T", "body": "B"},
            ),
            (json.dumps({"title": "", "body": "Details here"}), None),
            (json.dumps({"title": "   ", "body": "Details here"}), None),
            (json.dumps({"title": "Bug report", "body": ""}), None),
            (json.dumps({"title": "Bug report", "body": "  \n  "}), None),
            (json.dumps({"title": 123, "body": "Details"}), None),
            (json.dumps({"title": "Bug", "body": ["line1"]}), None),
            (json.dumps({"title": None, "body": "Details"}), None),
            ("not json", None),
            (json.dumps({"title": "only title"}), None),
        ],
    )
    def test_parse_json_response(
        self, raw: str, expected: dict[str, Any] | None
    ) -> None:
        assert _parse_json_response(raw) == expected

    @pytest.mark.parametrize(
        ("req", "ai_outcome", "expected_title_sub", "expected_labels", "expected_ai"),
        [
            (
                FeedbackRequest(description="Analyze broken"),
                _ai_json("Analyze button broken", "## Desc", ["bug"]),
                "Analyze button broken",
                ["bug"],
                True,
            ),
            (
                FeedbackRequest(description="Export CSV"),
                _ai_json("Add CSV export", "## Feature", ["enhancement"]),
                "Add CSV export",
                ["enhancement"],
                True,
            ),
            (
                FeedbackRequest(description="Load err"),
                AIResult(
                    success=True,
                    text="```json\n"
                    + json.dumps(
                        {
                            "title": "Page load error",
                            "body": "## Bug",
                            "labels": ["bug"],
                        }
                    )
                    + "\n```",
                ),
                "Page load error",
                ["bug"],
                True,
            ),
            (
                FeedbackRequest(description="Some feedback"),
                _ai_json("Some title", "Some body"),
                "Some title",
                ["enhancement"],
                True,
            ),
            (
                FeedbackRequest(description="Export CSV"),
                AIResult(success=False, text="CLI error"),
                "Feedback:",
                ["enhancement"],
                False,
            ),
            (
                FeedbackRequest(description="Broke"),
                AIResult(success=True, text="not json at all"),
                "Feedback:",
                ["enhancement"],
                False,
            ),
            (
                FeedbackRequest(description="Blank"),
                _ai_json("", "Details", ["bug"]),
                "Feedback:",
                ["enhancement"],
                False,
            ),
            (
                FeedbackRequest(description="Broke"),
                RuntimeError("AI down"),
                "Feedback:",
                ["enhancement"],
                False,
            ),
            (
                FeedbackRequest(description="Crash", console_errors=["TypeError: x"]),
                AIResult(success=False, text="fail"),
                "Feedback:",
                ["bug"],
                False,
            ),
            (
                FeedbackRequest(
                    description="API err",
                    failed_api_calls=[
                        FailedApiCall(status=500, endpoint="/api/x", error="err")
                    ],
                ),
                RuntimeError("AI down"),
                "Feedback:",
                ["bug"],
                False,
            ),
        ],
    )
    async def test_format_feedback_with_ai(
        self,
        settings,
        req: FeedbackRequest,
        ai_outcome: AIResult | Exception,
        expected_title_sub: str,
        expected_labels: list[str],
        expected_ai: bool,
    ) -> None:
        with patch("rootcoz.feedback.call_ai_once") as mock_ai:
            if isinstance(ai_outcome, Exception):
                mock_ai.side_effect = ai_outcome
            else:
                mock_ai.return_value = ai_outcome
            title, _body, labels, ai_used = await format_feedback_with_ai(
                req, settings, ai_provider="claude", ai_model="test-model"
            )
        assert expected_title_sub in title
        assert labels == expected_labels and ai_used is expected_ai

    async def test_format_feedback_with_ai_scrubs_sensitive_context(
        self, settings
    ) -> None:
        req = FeedbackRequest(
            description="Auth failed",
            console_errors=["Bearer my-secret-token-123"],
            failed_api_calls=[FailedApiCall(error="password=hunter2")],
        )
        captured_prompt = ""

        async def capture_call(prompt, **kwargs):
            nonlocal captured_prompt
            captured_prompt = prompt
            return AIResult(success=False, text="fail")

        with patch("rootcoz.feedback.call_ai_once", side_effect=capture_call):
            await format_feedback_with_ai(
                req, settings, ai_provider="claude", ai_model="test-model"
            )
        assert (
            "my-secret-token-123" not in captured_prompt
            and "hunter2" not in captured_prompt
        )

    @pytest.mark.parametrize(
        ("formatted", "expected_labels", "expected_ai", "must_include", "must_exclude"),
        [
            (
                ("Dashboard crash", "## Bug", ["bug"], True),
                ["bug"],
                True,
                [_GITHUB_FOOTER_MARKER, "(claude / test-model)"],
                [],
            ),
            (
                ("Dark mode", "## Feature", ["enhancement"], True),
                ["enhancement"],
                True,
                [_GITHUB_FOOTER_MARKER, "(claude / test-model)"],
                [],
            ),
            (
                ("Feedback: Dark mode", "## Feedback", ["enhancement"], False),
                ["enhancement"],
                False,
                [_NO_AI_MARKER],
                ["Generated using AI", "test-model"],
            ),
            (
                ("T", f"Body\n\n---\n*{_GITHUB_FOOTER_MARKER}*", ["bug"], True),
                ["bug"],
                True,
                ["(claude / test-model)"],
                [],
            ),
            (
                (
                    "T",
                    f"## Bug\r\n\r\nBroken.\r\n\r\n---\r\n*{_GITHUB_FOOTER_MARKER}*",
                    ["bug"],
                    True,
                ),
                ["bug"],
                True,
                ["(claude / test-model)"],
                [],
            ),
        ],
    )
    async def test_generate_feedback_preview(
        self,
        settings,
        formatted: tuple[str, str, list[str], bool],
        expected_labels: list[str],
        expected_ai: bool,
        must_include: list[str],
        must_exclude: list[str],
    ) -> None:
        with patch("rootcoz.feedback.format_feedback_with_ai", return_value=formatted):
            result = await generate_feedback_preview(
                FeedbackRequest(description="Test"),
                settings,
                ai_provider="claude",
                ai_model="test-model",
            )
        assert isinstance(result, FeedbackPreviewResponse)
        assert (result.ai_provider, result.ai_model, result.ai_generated) == (
            "claude",
            "test-model",
            expected_ai,
        )
        assert result.labels == expected_labels
        for sub in must_include:
            assert sub in result.body
        for sub in must_exclude:
            assert sub not in result.body
        if expected_ai:
            assert result.body.count(_GITHUB_FOOTER_MARKER) == 1

    async def test_prepare_feedback_issue_and_shared_orchestrator(self) -> None:
        prepared = prepare_feedback_issue(
            title="Crash with Bearer secret12345678",
            body="## Bug\n\nAuthorization: Bearer secret12345678",
            labels=["bug", "enhancement", "arbitrary-label"],
        )
        assert prepared.labels == ["bug", "enhancement"]
        assert (
            "secret12345678" not in prepared.title
            and "secret12345678" not in prepared.body
        )
        assert prepared.provenance == AiProvenance(ai_used=False)

        cfg = get_settings()
        with patch("rootcoz.main.create_github_issue") as mock_create:
            mock_create.return_value = {
                "url": "https://github.com/myk-org/rootcoz/issues/42",
                "number": 42,
                "title": prepared.title,
            }
            result = await main._create_issue_from_text(
                "github",
                prepared.title,
                prepared.body,
                username="",
                settings=cfg,
                github_token=_TEST_GITHUB_TOKEN,
                github_repo_url=cfg.feedback_repo_url,
                via="rootcoz feedback",
                subject="feedback",
                labels=prepared.labels,
                attribution=prepared.provenance,
                repo_setting="FEEDBACK_REPO_URL",
            )
        assert result["number"] == 42
        assert (
            mock_create.call_args.kwargs["repo_url"]
            == "https://github.com/myk-org/rootcoz"
        )
        assert mock_create.call_args.kwargs["labels"] == ["bug", "enhancement"]


class TestFeedbackEndpoint:
    @pytest.fixture
    def _init_db(self, temp_db_path):
        with patch.object(storage, "DB_PATH", temp_db_path):
            asyncio.run(storage.init_db())
            yield

    @pytest.mark.parametrize(
        (
            "client_kwargs",
            "payload",
            "mock_fmt",
            "expected_status",
            "detail_subs",
            "expected_labels",
        ),
        [
            (
                {"github_token": ""},
                {"description": "Something broke"},
                ("Test title", "Test body", ["bug"], True),
                200,
                [],
                ["bug"],
            ),
            (
                {"github_token": _TEST_GITHUB_TOKEN},
                {"description": "Add dark mode"},
                ("Feature", "Body", ["enhancement"], True),
                200,
                [],
                ["enhancement"],
            ),
            (
                {"github_token": _TEST_GITHUB_TOKEN, "ai_provider": "", "ai_model": ""},
                {"description": "Something broke"},
                None,
                400,
                ["AI provider", "not configured"],
                None,
            ),
            (
                {"github_token": _TEST_GITHUB_TOKEN, "enable_github_issues": "false"},
                {"description": "Something broke"},
                None,
                503,
                ["disabled"],
                None,
            ),
        ],
    )
    def test_preview_endpoint(
        self,
        _init_db,
        temp_db_path,
        client_kwargs: dict[str, str],
        payload: dict[str, Any],
        mock_fmt: tuple[str, str, list[str], bool] | None,
        expected_status: int,
        detail_subs: list[str],
        expected_labels: list[str] | None,
    ) -> None:
        with _feedback_client(temp_db_path, **client_kwargs) as client:
            if mock_fmt is not None:
                with patch(
                    "rootcoz.feedback.format_feedback_with_ai", return_value=mock_fmt
                ):
                    resp = client.post("/api/feedback/preview", json=payload)
            else:
                resp = client.post("/api/feedback/preview", json=payload)
        assert resp.status_code == expected_status
        if expected_status == 200:
            assert _GITHUB_FOOTER_MARKER in resp.json()["body"]
            assert resp.json()["labels"] == expected_labels
        else:
            for sub in detail_subs:
                assert sub in resp.json()["detail"]

    @pytest.mark.parametrize(
        ("server_token", "has_profile", "must_include", "must_exclude"),
        [
            ("", True, ["GitHub token is required", "Profile Settings"], []),
            (
                _TEST_GITHUB_TOKEN,
                False,
                ["GitHub token is required", "no profile to store one"],
                ["Set up your token in Profile Settings"],
            ),
        ],
    )
    def test_create_requires_caller_token_and_never_falls_back_to_server_token(
        self,
        _init_db,
        temp_db_path,
        server_token: str,
        has_profile: bool,
        must_include: list[str],
        must_exclude: list[str],
    ) -> None:
        """#398/#400: caller-owned token is mandatory; server GITHUB_TOKEN is never used."""
        with (
            _feedback_client(temp_db_path, github_token=server_token) as client,
            patch.object(storage, "get_user_tokens", return_value={}),
            patch.object(
                storage,
                "get_user_by_username",
                return_value={"username": "u"} if has_profile else None,
            ),
            patch("rootcoz.main.create_github_issue") as mock_create,
        ):
            resp = client.post(
                "/api/feedback/create",
                json={"title": "Test title", "body": "Test body", "labels": ["bug"]},
            )
        assert resp.status_code == 400
        detail = resp.json()["detail"]
        for sub in must_include:
            assert sub in detail
        for sub in must_exclude:
            assert sub not in detail
        mock_create.assert_not_called()

    @pytest.mark.parametrize(
        ("client_kwargs", "payload", "expected_status", "expected_labels"),
        [
            (
                {},
                {"title": "Test title", "body": "Test body", "labels": ["bug"]},
                201,
                ["bug"],
            ),
            ({}, {"title": "No labels", "body": "Test body"}, 201, []),
            (
                {"github_token": _TEST_GITHUB_TOKEN, "enable_github_issues": "false"},
                {"title": "T", "body": "B", "labels": ["bug"]},
                503,
                None,
            ),
        ],
    )
    def test_create_endpoint_success_and_disabled(
        self,
        _init_db,
        temp_db_path,
        client_kwargs: dict[str, str],
        payload: dict[str, Any],
        expected_status: int,
        expected_labels: list[str] | None,
    ) -> None:
        with (
            _feedback_client(temp_db_path, **client_kwargs) as client,
            patch.object(
                storage,
                "get_user_tokens",
                return_value={"github_token": _TEST_GITHUB_TOKEN},
            ),
            patch("rootcoz.main.create_github_issue") as mock_create,
        ):
            mock_create.return_value = {
                "url": "https://github.com/myk-org/rootcoz/issues/10",
                "number": 10,
                "title": payload["title"],
            }
            resp = client.post("/api/feedback/create", json=payload)
        assert resp.status_code == expected_status
        if expected_status == 201:
            assert resp.json()["issue_number"] == 10
            assert mock_create.call_args.kwargs["labels"] == expected_labels
        else:
            assert "disabled" in resp.json()["detail"]

    @pytest.mark.parametrize(
        ("client_kwargs", "expected_enabled"),
        [
            ({"github_token": _TEST_GITHUB_TOKEN}, True),
            ({"github_token": ""}, True),
            (
                {"github_token": _TEST_GITHUB_TOKEN, "enable_github_issues": "false"},
                False,
            ),
            ({"github_token": _TEST_GITHUB_TOKEN, "ai_provider": ""}, False),
            ({"github_token": _TEST_GITHUB_TOKEN, "ai_model": ""}, False),
        ],
    )
    def test_capabilities_feedback_enabled_matrix(
        self,
        _init_db,
        temp_db_path,
        client_kwargs: dict[str, str],
        expected_enabled: bool,
    ) -> None:
        with _feedback_client(temp_db_path, **client_kwargs) as client:
            resp = client.get("/api/capabilities")
        assert (
            resp.status_code == 200
            and resp.json()["feedback_enabled"] is expected_enabled
        )

    @pytest.mark.parametrize(
        ("exc_spec", "expected_status", "must_include", "must_exclude", "log_subs"),
        [
            ((401, None, None), 403, ["invalid or expired"], [], []),
            (
                (403, None, None),
                403,
                ["repo", "scope"],
                ["invalid or expired", "rate limit"],
                [],
            ),
            (
                (403, {"message": "rate limit exceeded"}, None),
                429,
                ["rate limit"],
                ["scope", "Regenerate"],
                [],
            ),
            (
                (
                    403,
                    {"message": "Resource not accessible"},
                    {"x-ratelimit-remaining": "0"},
                ),
                429,
                [],
                ["Regenerate"],
                [],
            ),
            (
                (429, {"message": "You have exceeded a secondary rate limit"}, None),
                429,
                ["try again later"],
                ["GitHub API error", "Regenerate"],
                [],
            ),
            ((429, None, None), 429, ["try again later"], [], []),
            ((422, None, None), 502, ["GitHub API error: 422"], [], []),
            (
                (
                    503,
                    {
                        "message": "Server Error",
                        "documentation_url": "https://docs.github.com/rest",
                    },
                    None,
                ),
                502,
                ["GitHub is unavailable right now"],
                ["503"],
                ["status=503", "Server Error"],
            ),
            (
                (404, {"message": "Not Found"}, None),
                403,
                ["cannot access the feedback repository", "Regenerate"],
                ["unavailable", "404"],
                ["status=404"],
            ),
            ("connect_error", 502, ["unreachable"], [], ["ConnectError"]),
        ],
    )
    def test_create_github_error_mapping(
        self,
        _init_db,
        temp_db_path,
        caplog,
        exc_spec: tuple[int, dict | None, dict[str, str] | None] | str,
        expected_status: int,
        must_include: list[str],
        must_exclude: list[str],
        log_subs: list[str],
    ) -> None:
        if exc_spec == "connect_error":
            exc: Exception = httpx.ConnectError("connection refused")
        else:
            req = httpx.Request("POST", "https://api.github.com/repos/x/y/issues")
            resp_obj = httpx.Response(
                exc_spec[0], json=exc_spec[1], headers=exc_spec[2], request=req
            )
            exc = httpx.HTTPStatusError(
                f"GitHub returned {exc_spec[0]}", request=req, response=resp_obj
            )
        with (
            capture_main_logs(caplog),
            _feedback_client(temp_db_path) as client,
            patch.object(
                storage,
                "get_user_tokens",
                return_value={"github_token": _TEST_GITHUB_TOKEN},
            ),
            patch("rootcoz.main.create_github_issue", side_effect=exc),
        ):
            resp = client.post(
                "/api/feedback/create",
                json={"title": "Test title", "body": "Test body", "labels": ["bug"]},
            )
        assert resp.status_code == expected_status
        detail = resp.json()["detail"].lower()
        for sub in must_include:
            assert sub.lower() in detail
        for sub in must_exclude:
            assert sub.lower() not in detail
        for sub in log_subs:
            assert sub in caplog.text
        assert _TEST_GITHUB_TOKEN not in caplog.text


class TestAiAttributionAndProvenance:
    _SEPARATORS: ClassVar[list[str]] = [
        "\v",
        "\f",
        "\x1c",
        "\x1d",
        "\x1e",
        "\u0085",
        "\u2028",
        "\u2029",
    ]

    @pytest.mark.parametrize(
        ("ai_result", "provider", "model", "must_include", "must_exclude"),
        [
            (
                _ai_json(labels=["bug"]),
                "claude",
                "sonnet-4-5",
                [_GITHUB_FOOTER_MARKER, "(claude / sonnet-4-5)"],
                [_NO_AI_MARKER],
            ),
            (
                AIResult(success=False, text="sidecar down"),
                "claude",
                "sonnet-4-5",
                [_NO_AI_MARKER],
                [_GITHUB_FOOTER_MARKER, "sonnet-4-5"],
            ),
            (
                _ai_json(labels=["bug"]),
                None,
                None,
                [_GITHUB_FOOTER_MARKER],
                [_NO_AI_MARKER],
            ),
            (
                _ai_json(labels=["bug"]),
                "google-vertex-claude",
                "sonnet-4-5",
                [_GITHUB_FOOTER_MARKER, "(claude / sonnet-4-5)"],
                ["google-vertex-claude"],
            ),
        ],
    )
    async def test_preview_and_publish_attribution_modes(
        self,
        settings,
        ai_result: AIResult,
        provider: str | None,
        model: str | None,
        must_include: list[str],
        must_exclude: list[str],
    ) -> None:
        kwargs = {
            k: v
            for k, v in (("ai_provider", provider), ("ai_model", model))
            if v is not None
        }
        with patch("rootcoz.feedback.call_ai_once", return_value=ai_result):
            preview = await generate_feedback_preview(
                FeedbackRequest(description="Broken"), settings, **kwargs
            )
        body = await _posted_body(preview.title, preview.body, preview.labels)
        for text in (preview.body, body):
            for sub in must_include:
                assert sub in text
            for sub in must_exclude:
                assert sub not in text
        if _GITHUB_FOOTER_MARKER in must_include:
            assert body.count(_GITHUB_FOOTER_MARKER) == 1
        else:
            assert (
                body.count(_NO_AI_MARKER) == 1
                and body.count(_GITHUB_FOOTER_MARKER) == 0
            )

    @pytest.mark.parametrize(
        ("spoofed_body", "provenance", "expected_in", "forbidden_in"),
        [
            (
                f"## Bug\n\nBroken.\n\n---\n*Generated using AI with {_GITHUB_FOOTER_MARKER} (evil / spoofed-model)*",
                AiProvenance(ai_used=True, provider="claude", model="sonnet-4-5"),
                ["(claude / sonnet-4-5)"],
                ["spoofed-model"],
            ),
            (
                f"## Bug\n\nBroken.\n\n---\n*Generated using AI with {_GITHUB_FOOTER_MARKER} (evil / spoofed-model)*\n\nExtra detail.",
                None,
                [_NO_AI_MARKER, "Extra detail."],
                ["spoofed-model", _GITHUB_FOOTER_MARKER],
            ),
            (
                f"## Bug\r\n\r\nBroken.\r\n\r\n---\r\n*Generated using AI with {_GITHUB_FOOTER_MARKER} (evil / spoofed-model)*\r\n\r\nExtra detail.",
                None,
                [_NO_AI_MARKER, "Extra detail."],
                ["spoofed-model", _GITHUB_FOOTER_MARKER],
            ),
            (
                f'## Bug\r\n\r\nBroken.\r\n\r\n---\r\n*Generated using AI with {_GITHUB_FOOTER_MARKER} (evil / spoofed-model)*\r\n<!--rootcoz-ai:deadbeef:[true,"evil","spoofed-model","deadbeef"]-->\r\n',
                None,
                [_NO_AI_MARKER],
                ["spoofed-model", "deadbeef", _GITHUB_FOOTER_MARKER],
            ),
            (
                f'## Bug\n\nBroken.\n\n---\n*Generated using AI with {_GITHUB_FOOTER_MARKER} (evil / spoofed-model)*\n<!--rootcoz-ai:deadbeef:[true,"evil","spoofed-model","deadbeef"]-->',
                None,
                [_NO_AI_MARKER],
                ["spoofed-model", _GITHUB_FOOTER_MARKER],
            ),
            ("## Bug\n\nBroken.", None, [_NO_AI_MARKER], [_GITHUB_FOOTER_MARKER]),
        ],
    )
    async def test_spoofed_and_forged_footers_rejected(
        self,
        spoofed_body: str,
        provenance: AiProvenance | None,
        expected_in: list[str],
        forbidden_in: list[str],
    ) -> None:
        if provenance is not None:
            body = prepare_feedback_issue(
                title="Broken", body=spoofed_body, labels=["bug"], provenance=provenance
            ).body
            assert body.count(_GITHUB_FOOTER_MARKER) == 1
        else:
            body = await _posted_body("Broken", spoofed_body, ["bug"])
            assert body.count(_NO_AI_MARKER) == 1
        for sub in expected_in:
            assert sub in body
        for sub in forbidden_in:
            assert sub not in body

    @pytest.mark.parametrize("transform", ["crlf", "lone_cr", "edit_footer_region"])
    async def test_line_ending_and_footer_region_tolerance(
        self, settings, transform: str
    ) -> None:
        with patch(
            "rootcoz.feedback.call_ai_once", return_value=_ai_json(labels=["bug"])
        ):
            preview = await generate_feedback_preview(
                FeedbackRequest(description="Broken"),
                settings,
                ai_provider="claude",
                ai_model="sonnet-4-5",
            )
        expected = AiProvenance(ai_used=True, provider="claude", model="sonnet-4-5")
        if transform == "crlf":
            mutated = preview.body.replace("\n", "\r\n")
            assert read_provenance(mutated.replace("## Bug", "## Tampered")) is None
        elif transform == "lone_cr":
            mutated = preview.body.replace("\n", "\r")
        else:
            mutated = preview.body.replace(
                "(claude / sonnet-4-5)*", "(claude / sonnet-4-5) — see the linked run*"
            )
        assert read_provenance(mutated) == expected
        body = await _posted_body(preview.title, mutated, preview.labels)
        assert (
            "(claude / sonnet-4-5)" in body and body.count(_GITHUB_FOOTER_MARKER) == 1
        )

    @pytest.mark.parametrize("separator", _SEPARATORS)
    async def test_unicode_separator_swapped_for_newline_loses_credit(
        self, settings, separator: str
    ) -> None:
        """\\v, \\f, \\x1c-\\x1e, U+2028/U+2029 are not line breaks; swapping voids HMAC."""
        with patch(
            "rootcoz.feedback.call_ai_once",
            return_value=_ai_json(
                body=f"## Bug{separator}separator{separator}Broken.", labels=["bug"]
            ),
        ):
            preview = await generate_feedback_preview(
                FeedbackRequest(description="Broken"),
                settings,
                ai_provider="claude",
                ai_model="sonnet-4-5",
            )
        assert read_provenance(preview.body) == AiProvenance(
            ai_used=True, provider="claude", model="sonnet-4-5"
        )
        tampered = preview.body.replace(separator, "\n")
        assert tampered != preview.body and read_provenance(tampered) is None
        body = await _posted_body(preview.title, tampered, preview.labels)
        assert (
            "sonnet-4-5" not in body
            and body.count(_NO_AI_MARKER) == 1
            and _GITHUB_FOOTER_MARKER not in body
        )

    async def test_replayed_and_appended_content_voids_provenance(
        self, settings
    ) -> None:
        """HMAC binds provenance to previewed content; replay or appended text voids it."""
        with patch(
            "rootcoz.feedback.call_ai_once", return_value=_ai_json(labels=["bug"])
        ):
            preview = await generate_feedback_preview(
                FeedbackRequest(description="Broken"),
                settings,
                ai_provider="claude",
                ai_model="sonnet-4-5",
            )
        assert get_hmac_secret() == _TEST_HMAC_KEY
        assert read_provenance(preview.body) == AiProvenance(
            ai_used=True, provider="claude", model="sonnet-4-5"
        )

        replayed = (
            "## Bug\n\nHand-written.\n"
            + preview.body[preview.body.index("\n\n---\n") :]
        )
        assert read_provenance(replayed) is None
        replayed_body = await _posted_body("Broken", replayed, ["bug"])
        assert (
            "sonnet-4-5" not in replayed_body
            and replayed_body.count(_NO_AI_MARKER) == 1
            and _GITHUB_FOOTER_MARKER not in replayed_body
        )

        appended = preview.body + "\n---\n*Generated using AI by EvilBot*"
        assert read_provenance(appended) is None
        appended_body = await _posted_body(preview.title, appended, preview.labels)
        assert "EvilBot" in appended_body and "sonnet-4-5" not in appended_body
        assert (
            appended_body.count(_GITHUB_FOOTER_MARKER) == 0
            and appended_body.count(_NO_AI_MARKER) == 1
        )

    @pytest.mark.parametrize(
        ("prose", "ai_generated"),
        [
            (
                "## Bug\n\nChart crashes.\n\n---\n*Generated using AI by [OtherTool](https://example.com/othertool)*",
                True,
            ),
            (
                "## Bug\n\nChart crashes.\n\n---\n*Generated using AI by [OtherTool](https://example.com/othertool)*",
                False,
            ),
            (
                "## Bug\n\nChart crashes.\n\n---\n*See https://github.com/myk-org/rootcoz/docs for setup*",
                True,
            ),
        ],
    )
    async def test_lookalike_and_url_prose_preserved(
        self, settings, prose: str, ai_generated: bool
    ) -> None:
        """Only rootcoz's own footer is stripped; lookalike and URL-bearing prose survive."""
        with patch(
            "rootcoz.feedback.format_feedback_with_ai",
            return_value=("Chart crashes", prose, ["bug"], ai_generated),
        ):
            preview = await generate_feedback_preview(
                FeedbackRequest(description="Chart crashes"),
                settings,
                ai_provider="claude",
                ai_model="sonnet-4-5",
            )
        assert prose in preview.body
        if ai_generated:
            assert (
                preview.body.count(_GITHUB_FOOTER_MARKER) == 1
                and "(claude / sonnet-4-5)" in preview.body
            )
            body = await _posted_body(preview.title, preview.body, preview.labels)
            assert (
                prose in body
                and body.count(_GITHUB_FOOTER_MARKER) == 1
                and "(claude / sonnet-4-5)" in body
            )
        else:
            assert (
                _NO_AI_MARKER in preview.body
                and _GITHUB_FOOTER_MARKER not in preview.body
            )

    def test_attribution_endpoints_preview(self, temp_db_path) -> None:
        with _feedback_client(
            temp_db_path,
            github_token=_TEST_GITHUB_TOKEN,
            ai_provider="claude",
            ai_model="test-model",
        ) as client:
            with patch(
                "rootcoz.feedback.format_feedback_with_ai",
                return_value=("T", "B", ["bug"], True),
            ) as mock_format:
                resp = client.post(
                    "/api/feedback/preview", json={"description": "broke"}
                )
            assert resp.status_code == 200
            data = resp.json()
            assert mock_format.call_args.kwargs == {
                "ai_provider": "claude",
                "ai_model": "test-model",
            }
            assert (data["ai_provider"], data["ai_model"], data["ai_generated"]) == (
                "claude",
                "test-model",
                True,
            )
            assert "(claude / test-model)" in data["body"]

            with patch("rootcoz.feedback.call_ai_once") as mock_ai:
                bad = client.post(
                    "/api/feedback/preview",
                    json={"description": "broke", "ai_model": "spoofed-model"},
                )
            assert bad.status_code == 422
            mock_ai.assert_not_called()

        with (
            _feedback_client(
                temp_db_path,
                github_token=_TEST_GITHUB_TOKEN,
                ai_provider="google-vertex-claude",
                ai_model="test-model",
            ) as client,
            patch(
                "rootcoz.main._validate_catalog_pair",
                AsyncMock(return_value=("google-vertex-claude", "test-model")),
            ),
            patch(
                "rootcoz.feedback.call_ai_once",
                return_value=_ai_json("T", "B", ["bug"]),
            ),
        ):
            resp = client.post("/api/feedback/preview", json={"description": "broke"})
        assert resp.status_code == 200
        assert (
            "(claude / test-model)" in resp.json()["body"]
            and "google-vertex-claude" not in resp.json()["body"]
        )

    def test_attribution_endpoints_create_credits_preview_model_and_rejects_spoof(
        self, temp_db_path
    ) -> None:
        from rootcoz.config import update_db_settings_cache

        caller_token = "test-personal-github-token"
        with _feedback_client(
            temp_db_path,
            github_token=_TEST_GITHUB_TOKEN,
            ai_provider="claude",
            ai_model="test-model",
        ) as client:
            spoofed = f"Body\n\n---\n*Generated using AI with {_GITHUB_FOOTER_MARKER} (evil / spoofed-model)*"
            with (
                patch.object(
                    storage,
                    "get_user_tokens",
                    return_value={"github_token": caller_token},
                ),
                patch(
                    "rootcoz.main.create_github_issue",
                    return_value={
                        "url": "https://github.com/myk-org/rootcoz/issues/12",
                        "number": 12,
                        "title": "T",
                    },
                ) as mock_create,
            ):
                resp = client.post(
                    "/api/feedback/create",
                    json={"title": "T", "body": spoofed, "labels": ["bug"]},
                )
            assert resp.status_code == 201
            created = mock_create.call_args.kwargs["body"]
            assert "spoofed-model" not in created and _NO_AI_MARKER in created

            with patch(
                "rootcoz.feedback.call_ai_once",
                return_value=_ai_json("T", "B", ["bug"]),
            ):
                preview = client.post(
                    "/api/feedback/preview", json={"description": "broke"}
                )
            assert preview.status_code == 200
            update_db_settings_cache({"ai_model": "other-model"})
            with (
                patch.object(
                    storage,
                    "get_user_tokens",
                    return_value={"github_token": caller_token},
                ),
                patch(
                    "rootcoz.main.create_github_issue",
                    return_value={
                        "url": "https://github.com/myk-org/rootcoz/issues/13",
                        "number": 13,
                        "title": "T",
                    },
                ) as mock_create,
            ):
                resp = client.post(
                    "/api/feedback/create",
                    json={
                        "title": preview.json()["title"],
                        "body": preview.json()["body"],
                        "labels": ["bug"],
                        "ai_provider": "evil",
                        "ai_model": "evil-model",
                    },
                )
            assert resp.status_code == 201
            created_body = mock_create.call_args.kwargs["body"]
            assert "(claude / test-model)" in created_body
            assert "other-model" not in created_body and "evil" not in created_body
            assert created_body.count(_GITHUB_FOOTER_MARKER) == 1
