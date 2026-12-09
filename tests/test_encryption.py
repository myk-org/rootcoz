"""Tests for encryption of sensitive fields in request_params."""

import copy
import os
import secrets
from unittest.mock import patch

import pytest

from rootcoz.encryption import (
    _ENCRYPTED_PREFIX,
    RESPONSE_REDACTED_KEYS,
    SENSITIVE_KEYS,
    _get_or_create_key_file,
    decrypt_sensitive_fields,
    encrypt_sensitive_fields,
    strip_sensitive_from_response,
)
from tests.conftest import host_env


@pytest.fixture
def _stable_encryption_key():
    """Pin the encryption key so tests are deterministic."""
    with patch.dict(os.environ, {"ROOTCOZ_ENCRYPTION_KEY": "test-secret-key"}):
        yield


@pytest.fixture
def fallback_key_env(tmp_path):
    """Run with no ROOTCOZ_ENCRYPTION_KEY so the file-based fallback key is used."""
    env = host_env()
    env["XDG_DATA_HOME"] = str(tmp_path)
    with patch.dict(os.environ, env, clear=True):
        yield


@pytest.fixture
def sample_params():
    """Return a ``request_params`` dict with sensitive and non-sensitive fields."""
    return {
        "ai_provider": "claude",
        "ai_model": "opus",
        "jenkins_url": "http://jenkins",
        "jenkins_user": "admin",
        "jenkins_password": "s3cret",  # pragma: allowlist secret
        "jenkins_ssl_verify": True,
        "jira_api_token": "jira-tok",  # pragma: allowlist secret
        "jira_pat": "jira-pat-value",  # pragma: allowlist secret
        "github_token": "ghp_abc123",  # pragma: allowlist secret
        "jira_url": "http://jira",
        "jira_email": "a@b.com",
        "base_url": "http://base",
    }


@pytest.mark.usefixtures("_stable_encryption_key")
class TestEncryptDecryptRoundTrip:
    """encrypt -> decrypt yields the originals, touching neither input."""

    def test_round_trip_encrypts_sensitive_keeps_rest_and_does_not_mutate(
        self, sample_params
    ) -> None:
        frozen = dict(sample_params)
        encrypted = encrypt_sensitive_fields(sample_params)
        for key in SENSITIVE_KEYS:
            original = sample_params.get(key)
            if original:
                assert encrypted[key] != original
                assert encrypted[key].startswith(_ENCRYPTED_PREFIX)
        for key in sample_params:
            if key not in SENSITIVE_KEYS:
                assert encrypted[key] == sample_params[key]
        assert sample_params == frozen  # encrypt did not mutate its input

        frozen_encrypted = dict(encrypted)
        assert decrypt_sensitive_fields(encrypted) == sample_params
        assert encrypted == frozen_encrypted  # decrypt did not mutate either

        # Empty values are left untouched and missing keys are not added.
        sparse = encrypt_sensitive_fields(
            {"ai_provider": "claude", "jenkins_password": "", "github_token": ""}
        )
        assert sparse["jenkins_password"] == ""
        assert sparse["github_token"] == ""
        assert "jira_api_token" not in sparse

    def test_plaintext_values_pass_through_decryption(self) -> None:
        """Legacy plaintext without the ``enc:`` prefix is returned as-is."""
        params = {
            "jenkins_password": "legacy-plain",  # pragma: allowlist secret
            "github_token": "ghp_old",  # pragma: allowlist secret
        }
        assert decrypt_sensitive_fields(params) == params

    def test_changed_key_preserves_ciphertext(self, sample_params) -> None:
        """Decryption with a different key silently keeps the ciphertext."""
        with patch.dict(os.environ, {"ROOTCOZ_ENCRYPTION_KEY": "key-A"}):
            encrypted = encrypt_sensitive_fields(sample_params)
        with patch.dict(os.environ, {"ROOTCOZ_ENCRYPTION_KEY": "key-B"}):
            decrypted = decrypt_sensitive_fields(encrypted)
        for key in SENSITIVE_KEYS:
            if sample_params.get(key):
                assert decrypted[key] == encrypted[key]


class TestFileBasedFallbackKey:
    """Without ROOTCOZ_ENCRYPTION_KEY an auto-generated file key is used."""

    def test_round_trip_without_env_key(self, sample_params, fallback_key_env) -> None:
        encrypted = encrypt_sensitive_fields(sample_params)
        for key in SENSITIVE_KEYS:
            original = sample_params.get(key)
            if original:
                assert encrypted[key] != original
        assert decrypt_sensitive_fields(encrypted) == sample_params

    def test_key_file_created_0600_and_reused(self, tmp_path, fallback_key_env) -> None:
        key_file = tmp_path / "rootcoz" / ".encryption_key"
        assert not key_file.exists()
        key = _get_or_create_key_file()
        assert key_file.exists()
        assert key_file.read_text().strip() == key
        assert oct(key_file.stat().st_mode & 0o777) == "0o600"
        assert _get_or_create_key_file() == key

    def test_reads_existing_key_after_create_race(
        self, tmp_path, fallback_key_env
    ) -> None:
        """When another process wins the atomic create, we read their key."""
        existing_key = secrets.token_urlsafe(32)
        key_file = tmp_path / "rootcoz" / ".encryption_key"
        key_file.parent.mkdir(parents=True, exist_ok=True)

        # Simulate the TOCTOU race: the file does not exist when checked,
        # but os.open raises FileExistsError because another process created
        # it between the check and the open.  The side_effect callback
        # writes the file before raising, so the fallback read succeeds.
        def race_side_effect(*_args, **_kwargs):
            key_file.write_text(existing_key)
            key_file.chmod(0o600)
            raise FileExistsError

        with patch(
            "rootcoz.encryption.os.open", side_effect=race_side_effect
        ) as mock_os_open:
            assert _get_or_create_key_file() == existing_key
            mock_os_open.assert_called()


class TestStripSensitiveFromResponse:
    """strip_sensitive_from_response removes credential fields from request_params."""

    def test_redacted_keys_are_superset_of_sensitive_keys(self) -> None:
        assert SENSITIVE_KEYS <= RESPONSE_REDACTED_KEYS

    def test_strips_every_redacted_key_and_preserves_the_rest(
        self, sample_params
    ) -> None:
        # Seed every redacted key, including ones sample_params does not
        # carry, so "absent from the output" can never pass vacuously.
        params = dict(sample_params)
        for key in RESPONSE_REDACTED_KEYS:
            params[key] = "leak"  # pragma: allowlist secret
        frozen = dict(params)
        result_data = {
            "job_name": "my-job",
            "build_number": 42,
            "request_params": params,
        }
        stripped = strip_sensitive_from_response(result_data)
        for key in RESPONSE_REDACTED_KEYS:
            assert key not in stripped["request_params"]
        for key in sample_params:
            if key not in RESPONSE_REDACTED_KEYS:
                assert stripped["request_params"][key] == sample_params[key]
        assert stripped["job_name"] == "my-job"
        assert stripped["build_number"] == 42
        assert result_data["request_params"] == frozen  # outer payload not mutated
        assert params == frozen  # input dict not mutated

    @pytest.mark.parametrize(
        "payload",
        [
            {},
            None,
            {"job_name": "my-job", "failures": []},
            {"job_name": "my-job", "request_params": None},
            {"status": "completed"},
        ],
        ids=[
            "empty-dict",
            "none",
            "no-request-params",
            "none-request-params",
            "no-carrier",
        ],
    )
    def test_payloads_without_credentials_pass_through_unchanged(self, payload) -> None:
        assert strip_sensitive_from_response(payload) is payload

    def test_masks_credentials_in_url_valued_fields(self) -> None:
        """An ``@<token>`` in the URL *path* is masked, storage untouched."""
        url = "https://github.com/org/repo@ghp_secret?foo=1"  # pragma: allowlist secret
        result_data = {"request_params": {"tests_repo_url": url, "build_url": url}}
        stripped = strip_sensitive_from_response(result_data)
        masked = "https://github.com/org/repo@***?***"
        for key in ("tests_repo_url", "build_url"):
            assert stripped["request_params"][key] == masked
            assert result_data["request_params"][key] == url


@pytest.mark.usefixtures("_stable_encryption_key")
class TestAdditionalReposTokenEncryption:
    """Tokens nested in ``additional_repos`` entries are encrypted and stripped."""

    def test_tokens_round_trip_without_mutation(self) -> None:
        params = {
            "additional_repos": [
                {
                    "name": "a",
                    "url": "https://github.com/org/a",
                    "token": "tok1",  # pragma: allowlist secret
                },
                {"name": "b", "url": "https://github.com/org/b"},
                {"name": "c", "url": "https://github.com/org/c", "token": ""},
                {
                    "name": "d",
                    "url": "https://github.com/org/d",
                    "token": "tok3",  # pragma: allowlist secret
                },
            ],
        }
        frozen = copy.deepcopy(params)
        encrypted = encrypt_sensitive_fields(params)
        entries = encrypted["additional_repos"]
        assert entries[0]["token"].startswith(_ENCRYPTED_PREFIX)
        assert "token" not in entries[1]
        assert entries[2]["token"] == ""  # empty tokens are not encrypted
        assert entries[3]["token"].startswith(_ENCRYPTED_PREFIX)
        assert params == frozen  # the nested input is not mutated
        decrypted = decrypt_sensitive_fields(encrypted)
        assert (
            decrypted["additional_repos"][0]["token"] == "tok1"
        )  # pragma: allowlist secret
        assert "token" not in decrypted["additional_repos"][1]
        assert decrypted["additional_repos"][2]["token"] == ""
        assert (
            decrypted["additional_repos"][3]["token"] == "tok3"
        )  # pragma: allowlist secret

        # Degenerate shapes pass through: None and a missing key.
        assert (
            encrypt_sensitive_fields({"additional_repos": None})["additional_repos"]
            is None
        )
        assert "additional_repos" not in encrypt_sensitive_fields(
            {"ai_provider": "claude"}
        )

    def test_strip_removes_tokens_from_additional_repos(self) -> None:
        result_data = {
            "request_params": {
                "ai_provider": "claude",
                "additional_repos": [
                    {
                        "name": "infra",
                        "url": "https://github.com/org/infra",
                        "token": "enc:xyz",  # pragma: allowlist secret
                    },
                    {"name": "product", "url": "https://github.com/org/product"},
                ],
            }
        }
        stripped = strip_sensitive_from_response(result_data)
        entry = stripped["request_params"]["additional_repos"][0]
        assert "token" not in entry
        assert entry["name"] == "infra"
        assert entry["url"] == "https://github.com/org/infra"


def test_progress_log_is_masked_even_without_request_params() -> None:
    """A payload carrying only ``progress_log`` must not keep its token (#562).

    The two carriers are written together by the enqueue path, but that is an
    assumption; the early returns used to skip the masker for any payload
    without ``request_params``.
    """
    tokenized = {"url": "https://host/org/repo@ghp_SECRET123"}
    for payload in (
        {"progress_log": [tokenized]},
        {"progress_log": [tokenized], "status": "completed"},
        {"request_params": None, "progress_log": [tokenized]},
    ):
        masked = strip_sensitive_from_response(dict(payload))
        rendered = repr(masked)
        assert "ghp_SECRET123" not in rendered, rendered
        assert "***" in rendered, rendered
