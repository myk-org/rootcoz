"""Tests for VAPID key auto-generation and configuration."""

import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from rootcoz.config import (
    clear_db_settings_cache,
    clear_settings_cache,
    get_settings,
    update_db_settings_cache,
)
from rootcoz.vapid import (
    DEFAULT_CLAIM_EMAIL,
    _generate_vapid_keys,
    _get_or_create_vapid_keys,
    get_vapid_config,
)

_EMPTY_VAPID_ENV = {
    "VAPID_PUBLIC_KEY": "",
    "VAPID_PRIVATE_KEY": "",  # pragma: allowlist secret  # gitleaks:allow
    "VAPID_CLAIM_EMAIL": "",
}


@pytest.fixture(autouse=True)
def _isolate_vapid_state(monkeypatch):
    """Unpin DB_PATH (vapid prefers its parent over XDG_DATA_HOME) and reset DB cache."""
    monkeypatch.delenv("DB_PATH", raising=False)
    clear_db_settings_cache()
    yield
    clear_db_settings_cache()


def test_generate_vapid_keys_returns_unique_non_empty_pairs():
    k1 = _generate_vapid_keys()
    k2 = _generate_vapid_keys()
    for keys in (k1, k2):
        assert isinstance(keys["public_key"], str) and keys["public_key"]
        assert isinstance(keys["private_key"], str) and keys["private_key"]
    assert k1["public_key"] != k2["public_key"]
    assert k1["private_key"] != k2["private_key"]


class TestGetOrCreateVapidKeys:
    """Tests for _get_or_create_vapid_keys() file persistence."""

    def test_creates_0600_key_file_and_reuses_it(self, tmp_path):
        with patch.dict(os.environ, {"XDG_DATA_HOME": str(tmp_path)}, clear=False):
            keys1 = _get_or_create_vapid_keys()
            keys2 = _get_or_create_vapid_keys()
        key_file = tmp_path / "rootcoz" / ".vapid_keys.json"
        assert keys1 == keys2
        assert json.loads(key_file.read_text()) == keys1
        assert (key_file.stat().st_mode & 0o777) == 0o600

    def test_tightens_loose_permissions(self, tmp_path):
        rootcoz_dir = tmp_path / "rootcoz"
        rootcoz_dir.mkdir()
        key_file = rootcoz_dir / ".vapid_keys.json"
        keys = _generate_vapid_keys()
        key_file.write_text(json.dumps(keys))
        key_file.chmod(0o644)
        with patch.dict(os.environ, {"XDG_DATA_HOME": str(tmp_path)}, clear=False):
            result = _get_or_create_vapid_keys()
        assert result == keys
        assert (key_file.stat().st_mode & 0o777) == 0o600

    def test_regenerates_corrupt_file(self, tmp_path):
        rootcoz_dir = tmp_path / "rootcoz"
        rootcoz_dir.mkdir()
        key_file = rootcoz_dir / ".vapid_keys.json"
        key_file.write_text("not valid json")
        key_file.chmod(0o600)
        with patch.dict(os.environ, {"XDG_DATA_HOME": str(tmp_path)}, clear=False):
            keys = _get_or_create_vapid_keys()
        assert keys["public_key"] and keys["private_key"]

    def test_handles_o_excl_race_condition(self, tmp_path, monkeypatch):
        """When another process wins the O_EXCL race, falls back to reading their file."""
        rootcoz_dir = tmp_path / "rootcoz"
        rootcoz_dir.mkdir()
        key_file = rootcoz_dir / ".vapid_keys.json"
        existing_keys = _generate_vapid_keys()
        key_file.write_text(json.dumps(existing_keys))
        key_file.chmod(0o600)

        real_exists = Path.exists
        monkeypatch.setattr(
            Path,
            "exists",
            lambda self: False if self == key_file else real_exists(self),
        )
        with patch.dict(os.environ, {"XDG_DATA_HOME": str(tmp_path)}, clear=False):
            assert _get_or_create_vapid_keys() == existing_keys


class TestGetVapidConfigPrecedence:
    """Priority: Server Settings DB > env var > generated key file (issue #288)."""

    @pytest.mark.parametrize(
        ("db_spec", "env_spec", "with_file", "expected_source", "expected_email"),
        [
            (
                {},
                {"pub": "env", "priv": "env", "email": "test@example.com"},
                False,
                "env",
                "test@example.com",
            ),
            (
                {},
                {"pub": "env", "priv": "env", "email": ""},
                True,
                "env",
                DEFAULT_CLAIM_EMAIL,
            ),
            ({"pub": "db", "priv": "db"}, {}, False, "db", DEFAULT_CLAIM_EMAIL),
            (
                {"pub": "db", "priv": "db"},
                {"pub": "env", "priv": "env"},
                False,
                "db",
                DEFAULT_CLAIM_EMAIL,
            ),
            ({"pub": "db"}, {"priv": "env"}, False, "env", DEFAULT_CLAIM_EMAIL),
            ({"priv": "db"}, {"pub": "env"}, False, "db", DEFAULT_CLAIM_EMAIL),
            ({"pub": "other", "priv": "db"}, {}, False, "db", DEFAULT_CLAIM_EMAIL),
            (
                {"priv": "db", "email": "db@example.com"},
                {},
                False,
                "db",
                "db@example.com",
            ),
            ({}, {"priv": "env"}, False, "env", DEFAULT_CLAIM_EMAIL),
        ],
    )
    def test_source_precedence_and_pair_consistency(
        self,
        tmp_path,
        db_spec,
        env_spec,
        with_file,
        expected_source,
        expected_email,
    ):
        pools = {
            "db": _generate_vapid_keys(),
            "env": _generate_vapid_keys(),
            "other": _generate_vapid_keys(),
            "file": _generate_vapid_keys(),
        }
        if with_file:
            rootcoz_dir = tmp_path / "rootcoz"
            rootcoz_dir.mkdir()
            (rootcoz_dir / ".vapid_keys.json").write_text(json.dumps(pools["file"]))

        db_vals = {}
        if "pub" in db_spec:
            db_vals["vapid_public_key"] = pools[db_spec["pub"]]["public_key"]
        if "priv" in db_spec:
            db_vals["vapid_private_key"] = pools[db_spec["priv"]]["private_key"]
        if "email" in db_spec:
            db_vals["vapid_claim_email"] = db_spec["email"]
        if db_vals:
            update_db_settings_cache(db_vals)

        env = _EMPTY_VAPID_ENV | {"XDG_DATA_HOME": str(tmp_path)}
        if "pub" in env_spec:
            env["VAPID_PUBLIC_KEY"] = pools[env_spec["pub"]]["public_key"]
        if "priv" in env_spec:
            env["VAPID_PRIVATE_KEY"] = pools[env_spec["priv"]]["private_key"]
        if "email" in env_spec:
            env["VAPID_CLAIM_EMAIL"] = env_spec["email"]

        with patch.dict(os.environ, env, clear=False):
            cfg = get_vapid_config()
        assert cfg["public_key"] == pools[expected_source]["public_key"]
        assert cfg["private_key"] == pools[expected_source]["private_key"]
        assert cfg["claim_email"] == expected_email

    def test_auto_generates_key_file_when_nothing_configured(self, tmp_path):
        env = _EMPTY_VAPID_ENV | {"XDG_DATA_HOME": str(tmp_path)}
        with patch.dict(os.environ, env, clear=False):
            cfg = get_vapid_config()
        stored = json.loads((tmp_path / "rootcoz" / ".vapid_keys.json").read_text())
        assert cfg["public_key"] == stored["public_key"]
        assert cfg["private_key"] == stored["private_key"]
        assert cfg["claim_email"] == DEFAULT_CLAIM_EMAIL

    def test_returns_empty_dict_on_invalid_key_or_generation_failure(self):
        update_db_settings_cache(
            {"vapid_private_key": "not-a-real-key"}  # pragma: allowlist secret
        )
        with patch.dict(os.environ, _EMPTY_VAPID_ENV, clear=False):
            assert get_vapid_config() == {}

        clear_db_settings_cache()
        with (
            patch(
                "rootcoz.vapid._get_or_create_vapid_keys",
                side_effect=RuntimeError("boom"),
            ),
            patch.dict(os.environ, _EMPTY_VAPID_ENV, clear=False),
        ):
            assert get_vapid_config() == {}

    def test_web_push_enabled_with_only_db_private_key(self):
        keys = _generate_vapid_keys()
        update_db_settings_cache({"vapid_private_key": keys["private_key"]})
        env = _EMPTY_VAPID_ENV | {"JENKINS_URL": "https://jenkins.example.com"}
        with patch.dict(os.environ, env, clear=True):
            clear_settings_cache()
            try:
                assert get_settings().web_push_enabled is True
            finally:
                clear_settings_cache()
