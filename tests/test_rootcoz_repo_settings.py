"""Tests for .rootcoz/settings.json load, schema validation, and merge priority."""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest
from pydantic import ValidationError

from rootcoz import main
from rootcoz import rootcoz_repo_settings as rrs
from rootcoz.config import Settings
from rootcoz.encryption import encrypt_sensitive_fields
from rootcoz.models import AdditionalRepo, AiConfigEntry, BaseAnalysisRequest
from rootcoz.rootcoz_repo_settings import (
    RootcozRepoSettings,
    RootcozSettingsError,
    apply_rootcoz_repo_settings,
    load_rootcoz_repo_settings,
)

REPO_A = {"name": "extra", "url": "https://github.com/org/a"}
REPO_B = {"name": "extra", "url": "https://github.com/org/b"}
CLAUDE = {"ai_provider": "claude", "ai_model": "sonnet"}
GEMINI = {"ai_provider": "gemini", "ai_model": "pro"}
EMPTY_AI = {"ai_provider": "", "ai_model": ""}


def _write_settings(repo: Path, data: dict) -> Path:
    rc = repo / ".rootcoz"
    rc.mkdir(parents=True, exist_ok=True)
    path = rc / "settings.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def _repo_dicts(prefix: str, count: int) -> list[dict]:
    return [
        {"name": f"{prefix}{i}", "url": f"https://example.com/{prefix}{i}"}
        for i in range(count)
    ]


class TestRootcozRepoSettingsSchema:
    def test_valid_full_document_and_thirteen_repos(self) -> None:
        repos = [{**r, "ref": "main"} for r in _repo_dicts("repo", 13)]
        s = RootcozRepoSettings.model_validate(
            {
                **CLAUDE,
                "ai_thinking_level": "medium",
                "ai_call_timeout": 10,
                "max_concurrent_ai_calls": 3,
                "peer_ai_configs": [{**GEMINI, "thinking_level": "high"}],
                "peer_analysis_max_rounds": 3,
                "additional_repos": repos,
            }
        )
        assert (s.ai_provider, s.ai_thinking_level) == ("claude", "medium")
        assert s.additional_repos is not None
        assert [r.name for r in s.additional_repos] == [r["name"] for r in repos]

    @pytest.mark.parametrize(
        ("payload", "match"),
        [
            ({"jenkins_url": "https://x"}, "Unknown keys|extra"),
            (
                {
                    "additional_repos": [{**REPO_A, "token": "secret"}]
                },  # pragma: allowlist secret
                None,
            ),
            ({"additional_repos": [REPO_A, REPO_B]}, "Duplicate additional repo names"),
            ({"peer_ai_configs": [{**CLAUDE, "unexpected": 1}]}, "extra|forbidden"),
            ({"ai_thinking_level": ["high"]}, None),
            ({"ai_thinking_level": "turbo"}, "Invalid thinking_level"),
        ],
    )
    def test_rejects_invalid_documents(self, payload: dict, match: str | None) -> None:
        with pytest.raises(ValidationError, match=match):
            RootcozRepoSettings.model_validate(payload)

    def test_schema_file_matches_model(self, tmp_path: Path) -> None:
        generated = rrs.write_rootcoz_settings_schema(tmp_path / "schema.json")
        shipped = json.loads(rrs.ROOTCOZ_SETTINGS_SCHEMA_PATH.read_text("utf-8"))
        assert json.loads(generated.read_text("utf-8")) == shipped
        schema = rrs.rootcoz_settings_json_schema()
        assert schema["additionalProperties"] is False
        assert "ai_thinking_level" in shipped["properties"]
        assert "thinking_level" in shipped["$defs"]["RootcozPeerConfig"]["properties"]
        for phrase in ("request (CLI/API/UI)", "this file", "server defaults"):
            assert phrase in schema["description"]


class TestLoadRootcozRepoSettings:
    def test_missing_file_returns_none(self, tmp_path: Path) -> None:
        assert load_rootcoz_repo_settings(tmp_path) is None

    def test_valid_file(self, tmp_path: Path) -> None:
        _write_settings(tmp_path, GEMINI)
        loaded = load_rootcoz_repo_settings(tmp_path)
        assert loaded is not None
        assert (loaded.ai_provider, loaded.ai_model) == ("gemini", "pro")

    def test_retired_key_is_ignored_with_one_warning(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        retired = next(iter(rrs._DEPRECATED_SETTINGS_KEYS))
        _write_settings(tmp_path, {retired: True, "ai_provider": "gemini"})
        logger = logging.getLogger("rootcoz.rootcoz_repo_settings")
        logger.propagate = True
        try:
            with caplog.at_level(logging.WARNING):
                loaded = load_rootcoz_repo_settings(tmp_path)
        finally:
            logger.propagate = False
        assert loaded is not None and loaded.ai_provider == "gemini"
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        assert "settings.json" in warnings[0].getMessage()
        assert retired in warnings[0].getMessage()

    @pytest.mark.parametrize(
        ("kind", "match", "forbidden"),
        [
            ("invalid_json", "Invalid JSON", None),
            ("non_utf8", "encoding|Invalid", None),
            ("schema_failure", "JSON Schema validation", "input_value"),
            ("unknown_keys", "Unknown keys.*jenkins_url", None),
            ("duplicate_repos", "Duplicate additional repo names", None),
            ("symlink_file", "symlink|regular file", None),
            ("dangling_symlink_file", "symlink|regular file", None),
            ("symlink_dir_external", "symlink", None),
            ("symlink_dir_internal", "symlink", None),
            ("symlink_dir_dangling", "symlink", None),
            ("dir_settings", "regular file", None),
            ("oversized", "maximum size", None),
        ],
    )
    def test_rejects_unsafe_or_malformed_file(
        self, tmp_path: Path, kind: str, match: str, forbidden: str | None
    ) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        rc, sample = repo / ".rootcoz", '{"ai_provider": "claude"}'
        if kind == "invalid_json":
            rc.mkdir()
            (rc / "settings.json").write_text("{not-json", "utf-8")
        elif kind == "non_utf8":
            rc.mkdir()
            (rc / "settings.json").write_bytes(b"\xff\xfe not utf-8")
        elif kind == "dir_settings":
            (rc / "settings.json").mkdir(parents=True)
        elif kind == "oversized":
            rc.mkdir()
            (rc / "settings.json").write_bytes(
                b"{" + b"a" * (rrs.MAX_SETTINGS_JSON_BYTES + 1) + b"}"
            )
        elif kind == "schema_failure":
            _write_settings(repo, {"ai_call_timeout": -1})
        elif kind == "unknown_keys":
            _write_settings(repo, {"jenkins_url": "https://x", "ai_provider": "claude"})
        elif kind == "duplicate_repos":
            _write_settings(repo, {"additional_repos": [REPO_A, REPO_B]})
        elif kind in {"symlink_file", "dangling_symlink_file"}:
            rc.mkdir()
            target = tmp_path / "target.json"
            if kind == "symlink_file":
                target.write_text(sample, "utf-8")
            (rc / "settings.json").symlink_to(target)
        else:
            dest = {
                "symlink_dir_external": tmp_path / "outside-dir",
                "symlink_dir_internal": repo / "real-dir",
                "symlink_dir_dangling": tmp_path / "missing-dir",
            }[kind]
            if kind != "symlink_dir_dangling":
                dest.mkdir()
                (dest / "settings.json").write_text(sample, "utf-8")
            rc.symlink_to(dest)

        with pytest.raises(RootcozSettingsError, match=match) as exc_info:
            load_rootcoz_repo_settings(repo)
        if forbidden is not None:
            msg = str(exc_info.value)
            assert forbidden not in msg and "ai_call_timeout" in msg

    @pytest.mark.parametrize(
        ("repo_entry", "required", "forbidden"),
        [
            (
                {
                    **REPO_A,
                    "token": "super-secret-token-value",
                },  # pragma: allowlist secret
                (),
                ("super-secret-token-value", "input_value"),
            ),
            (
                {
                    "name": "extra",
                    "url": "ftp://user:p@ssw0rd-secret@evil.example/r",
                },  # pragma: allowlist secret
                ("invalid additional_repos url",),
                ("p@ssw0rd-secret", "ftp://", "evil.example"),
            ),
            (
                {"name": "extra", "url": "http://github.com/org/repo"},
                ("invalid additional_repos url",),
                (),
            ),
        ],
    )
    def test_rejects_secret_or_disallowed_url_without_leaking(
        self, tmp_path: Path, repo_entry: dict, required: tuple, forbidden: tuple
    ) -> None:
        _write_settings(tmp_path, {"additional_repos": [repo_entry]})
        with pytest.raises(RootcozSettingsError) as exc_info:
            load_rootcoz_repo_settings(tmp_path)
        msg = str(exc_info.value)
        assert all(t in msg for t in required)
        assert all(s not in msg for s in forbidden)

    def test_propagate_repo_settings_overlay_mutates_caller(self) -> None:
        caller = Settings(ai_call_timeout=10, max_concurrent_ai_calls=3)
        eff = Settings(
            ai_call_timeout=42, max_concurrent_ai_calls=9, peer_analysis_max_rounds=5
        )
        rrs.propagate_repo_settings_overlay(caller, eff)
        assert caller.ai_call_timeout == 42
        assert caller.max_concurrent_ai_calls == 9
        assert caller.peer_analysis_max_rounds == 5

    def test_collision_detection(self) -> None:
        repos = [
            AdditionalRepo(name="my-tests", url="https://github.com/org/o", ref="")
        ]
        with pytest.raises(RootcozSettingsError, match="collides"):
            rrs.assert_no_tests_repo_name_collision("my-tests", repos)


class TestApplyRootcozRepoSettings:
    @pytest.mark.parametrize(
        ("body_kw", "srv_kw", "repo_kw", "overrides", "want_pair", "want_extra"),
        [
            (
                {
                    "ai_provider": "cursor",
                    "ai_model": "gpt-5",
                    "peer_analysis_max_rounds": 2,
                    "max_concurrent_ai_calls": 7,
                },
                {**CLAUDE, "peer_analysis_max_rounds": 3, "max_concurrent_ai_calls": 3},
                {**GEMINI, "peer_analysis_max_rounds": 9, "max_concurrent_ai_calls": 1},
                CLAUDE,
                ("cursor", "gpt-5"),
                {"peer_analysis_max_rounds": 2, "max_concurrent_ai_calls": 7},
            ),
            (
                {},
                {**CLAUDE, "ai_call_timeout": 10},
                {
                    **GEMINI,
                    "ai_call_timeout": 20,
                    "max_concurrent_ai_calls": 5,
                    "peer_ai_configs": [CLAUDE],
                    "peer_analysis_max_rounds": 4,
                    "additional_repos": [REPO_A],
                },
                CLAUDE,
                ("gemini", "pro"),
                {
                    "ai_call_timeout": 20,
                    "max_concurrent_ai_calls": 5,
                    "peer_analysis_max_rounds": 4,
                    "peer_providers": ["claude"],
                    "repo_names": ["extra"],
                },
            ),
            ({}, EMPTY_AI, GEMINI, {}, ("gemini", "pro"), {}),
            (
                {},
                {**CLAUDE, "peer_ai_configs": "gemini:flash"},
                None,
                CLAUDE,
                ("claude", "sonnet"),
                {"peer_providers": ["gemini"]},
            ),
            (
                {},
                EMPTY_AI,
                None,
                {"ai_provider": "not-a-provider", "ai_model": "x"},
                ("not-a-provider", "x"),
                {},
            ),
        ],
    )
    def test_precedence_matrix(
        self, body_kw, srv_kw, repo_kw, overrides, want_pair, want_extra
    ) -> None:
        repo = RootcozRepoSettings(**repo_kw) if repo_kw is not None else None
        eff = apply_rootcoz_repo_settings(
            BaseAnalysisRequest(**body_kw), Settings(**srv_kw), repo, **overrides
        )
        assert (eff.ai_provider, eff.ai_model) == want_pair
        for f in (
            "ai_call_timeout",
            "max_concurrent_ai_calls",
            "peer_analysis_max_rounds",
        ):
            if f in want_extra:
                assert getattr(eff.settings, f) == want_extra[f]
        if "peer_providers" in want_extra:
            assert eff.peer_ai_configs is not None
            assert [p.ai_provider for p in eff.peer_ai_configs] == want_extra[
                "peer_providers"
            ]
        if "repo_names" in want_extra:
            assert [r.name for r in eff.additional_repos] == want_extra["repo_names"]

    @pytest.mark.parametrize(
        ("req_repos", "repo_repos", "expected_names"),
        [
            ([], [REPO_A], []),
            (
                [AdditionalRepo(**r) for r in _repo_dicts("req", 13)],
                [REPO_A],
                [f"req{i}" for i in range(13)],
            ),
            (None, _repo_dicts("repo", 13), [f"repo{i}" for i in range(13)]),
        ],
    )
    def test_additional_repos_precedence(
        self, req_repos, repo_repos, expected_names
    ) -> None:
        body = (
            BaseAnalysisRequest(additional_repos=req_repos)
            if req_repos is not None
            else BaseAnalysisRequest()
        )
        eff = apply_rootcoz_repo_settings(
            body,
            Settings(additional_repos="server:https://example.com/server"),
            RootcozRepoSettings(additional_repos=repo_repos),
        )
        assert [r.name for r in eff.additional_repos] == expected_names

    def test_repo_peer_settings_skip_malformed_server_default(self) -> None:
        eff = apply_rootcoz_repo_settings(
            BaseAnalysisRequest(),
            Settings(peer_ai_configs="malformed"),
            RootcozRepoSettings(peer_ai_configs=[GEMINI]),
        )
        assert eff.peer_ai_configs == [AiConfigEntry(**GEMINI)]

    def test_persist_patch_encrypts_additional_repo_tokens(self) -> None:
        eff = rrs.EffectiveRepoAnalysisSettings(
            settings=Settings(**CLAUDE),
            ai_provider="claude",
            ai_model="sonnet",
            peer_ai_configs=None,
            additional_repos=[
                AdditionalRepo(
                    name="infra",
                    url="https://github.com/org/infra",
                    token="ghp_plain_token_value",  # pragma: allowlist secret
                )
            ],
        )
        patch = encrypt_sensitive_fields(
            rrs.effective_repo_settings_request_params_patch(eff)
        )
        token = patch["additional_repos"][0]["token"]
        assert token.startswith("enc:") and "ghp_plain_token_value" not in token

    @pytest.mark.parametrize(
        ("req_lvl", "repo_lvl", "srv_lvl", "expected"),
        [
            ("max", "medium", "low", "max"),
            (None, "medium", "low", "medium"),
            (None, None, "low", "low"),
            (None, None, None, "off"),
        ],
    )
    def test_thinking_level_four_tier_precedence(
        self, req_lvl, repo_lvl, srv_lvl, expected
    ) -> None:
        body = (
            BaseAnalysisRequest(ai_thinking_level=req_lvl)
            if req_lvl
            else BaseAnalysisRequest()
        )
        server = Settings(ai_thinking_level=srv_lvl) if srv_lvl else Settings()
        repo = (
            RootcozRepoSettings.model_validate({"ai_thinking_level": repo_lvl})
            if repo_lvl
            else None
        )
        eff = apply_rootcoz_repo_settings(body, server, repo)
        assert (eff.ai_thinking_level, eff.settings.ai_thinking_level) == (
            expected,
            expected,
        )

    def test_thinking_level_request_params_patch(self) -> None:
        peers = [{**CLAUDE, "thinking_level": "high"}, GEMINI]
        repo = RootcozRepoSettings.model_validate(
            {"ai_thinking_level": "medium", "peer_ai_configs": peers}
        )
        eff = apply_rootcoz_repo_settings(
            BaseAnalysisRequest(), Settings(ai_thinking_level="low"), repo
        )
        assert eff.peer_ai_configs is not None
        assert [p.thinking_level for p in eff.peer_ai_configs] == ["high", None]
        patch = rrs.effective_repo_settings_request_params_patch(eff)
        assert patch["ai_thinking_level"] == "medium"
        assert patch["peer_ai_configs"] == peers

    def test_reanalyze_request_params_replay_preserves_thinking_level(self) -> None:
        peers = [
            AiConfigEntry(**GEMINI, thinking_level="low"),
            AiConfigEntry(**CLAUDE),
        ]
        body = BaseAnalysisRequest(
            ai_provider="openai",
            ai_model="gpt-5",
            ai_thinking_level="high",
            peer_ai_configs=peers,
        )
        merged = main._merge_settings(body, Settings())
        assert merged.ai_thinking_level == "high"

        params = main._build_base_request_params(
            "openai", "gpt-5", body.peer_ai_configs
        )
        main._apply_base_analysis_overrides(params, body, merged)
        assert params["ai_thinking_level"] == "high"
        assert params["peer_ai_configs"] == [
            {**GEMINI, "thinking_level": "low"},
            CLAUDE,
        ]
        unified: dict = {}
        main._copy_analysis_settings(params, unified)
        assert unified["ai_thinking_level"] == "high"
        assert unified["peer_ai_configs"] == params["peer_ai_configs"]


class TestTestsRepoAvailable:
    @pytest.mark.parametrize(
        ("body", "in_set", "expected_url", "available"),
        [
            (BaseAnalysisRequest(tests_repo_url=""), True, "", False),
            (BaseAnalysisRequest(), False, "https://github.com/org/tests", True),
        ],
    )
    def test_tests_repo_url_resolution_and_availability(
        self, body, in_set, expected_url, available
    ) -> None:
        settings = Settings(tests_repo_url="https://github.com/org/tests", **EMPTY_AI)
        assert ("tests_repo_url" in body.model_fields_set) is in_set
        assert rrs.resolve_tests_repo_url(body, settings) == expected_url
        assert rrs.tests_repo_available(body, settings) is available
