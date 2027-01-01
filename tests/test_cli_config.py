"""Tests for rootcoz CLI config module and config-driven server resolution."""

import importlib
import json
import os
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from typer.testing import CliRunner

from rootcoz.cli.config import (
    ServerConfig,
    get_default_server_name,
    get_server_config,
    list_servers,
    load_config,
)
from rootcoz.cli.main import app
from tests.conftest import host_env

runner = CliRunner()
_URL_ERR = r"servers\.myserver\.url must be a non-empty"

_SAMPLE_TOML = """\
[default]
server = "dev"

[servers.dev]
url = "http://localhost:8000"
username = "dev-user"
no_verify_ssl = true
jenkins_url = "https://jenkins.dev.local"
jenkins_user = "jenkins-dev"
jenkins_password = "dev-token"  # pragma: allowlist secret
jenkins_ssl_verify = false
tests_repo_url = "https://github.com/org/tests"
ai_provider = "claude"
ai_model = "opus-4"
ai_call_timeout = 15
max_concurrent_ai_calls = 7
jira_project_key = "DEV"
jira_max_results = 30
enable_jira = true
github_token = "ghp_dev123"
wait_for_completion = true
poll_interval_minutes = 2
max_wait_minutes = 45
greenwave_waiver_comment = "known flake"

[servers.prod]
url = "https://rootcoz.example.com"
username = "prod-user"
no_verify_ssl = false

[servers.staging]
url = "https://staging-rootcoz.example.com"
username = "admin"
"""

_DEFAULTS_TOML = """\
[default]
server = "dev"

[defaults]
jenkins_url = "https://jenkins.shared.local"
jenkins_user = "shared-user"
jenkins_password = "shared-token"  # pragma: allowlist secret
ai_provider = "claude"
ai_model = "opus-4"
tests_repo_url = "https://github.com/org/tests"

[servers.dev]
url = "http://localhost:8000"
username = "dev-user"
jenkins_ssl_verify = false

[servers.prod]
url = "https://rootcoz.example.com"
username = "prod-user"
ai_provider = "cursor"
ai_model = "gpt-5"
"""


def _write_config(tmp_path: Path, content: str) -> Path:
    cfg = tmp_path / "config.toml"
    cfg.write_text(content)
    return cfg


@pytest.fixture()
def config_file(tmp_path: Path) -> Path:
    return _write_config(tmp_path, _SAMPLE_TOML)


def _healthy_client() -> MagicMock:
    client = MagicMock()
    client.health.return_value = {"status": "healthy"}
    return client


@contextmanager
def _reload_config_under_env(env_patch: dict[str, str], *, clear: bool = False):
    import rootcoz.cli.config as cfg_mod

    try:
        with patch.dict(os.environ, env_patch, clear=clear):
            importlib.reload(cfg_mod)
            yield cfg_mod
    finally:
        importlib.reload(cfg_mod)


class TestLoadConfig:
    def test_loads_valid_and_missing(self, config_file: Path, tmp_path: Path):
        config = load_config(config_file)
        assert config["default"]["server"] == "dev"
        assert {"dev", "prod", "staging"} <= set(config["servers"])
        assert load_config(tmp_path / "missing.toml") == {}

    @pytest.mark.parametrize(
        ("content", "exc", "match"),
        [
            ("[invalid\n", ValueError, r"Invalid TOML"),
            ('default = "not-a-dict"\n', ValueError, r"'default' must be a mapping"),
            ('defaults = "not-a-dict"\n', ValueError, r"'defaults' must be a mapping"),
            ('[servers.myserver]\nusername = "user"\n', ValueError, _URL_ERR),
            ('[servers.myserver]\nurl = ""\n', ValueError, _URL_ERR),
            ('[servers.myserver]\nurl = "   "\n', ValueError, _URL_ERR),
            (
                '[servers.myserver]\nurl = " https://api.example.com "\n',
                ValueError,
                _URL_ERR,
            ),
            (
                '[servers]\nmyserver = "not-a-dict"\n',
                TypeError,
                r"servers\.myserver must be a mapping",
            ),
            (
                '[defaults]\nserver = "prod"\n',
                ValueError,
                r"'defaults\.server' is not supported",
            ),
        ],
        ids=[
            "malformed",
            "non_dict_default",
            "non_dict_defaults",
            "missing_url",
            "empty_url",
            "whitespace_url",
            "untrimmed_url",
            "non_dict_server",
            "defaults_server_key",
        ],
    )
    def test_rejects_invalid_toml(
        self, tmp_path: Path, content: str, exc: type[Exception], match: str
    ):
        with pytest.raises(exc, match=match):
            load_config(_write_config(tmp_path, content))


class TestServerLookup:
    @pytest.mark.parametrize(
        ("config", "expected"),
        [
            ({"default": {"server": "dev"}}, "dev"),
            ({}, ""),
            ({"servers": {"x": {}}}, ""),
        ],
        ids=["present", "empty", "missing_default_section"],
    )
    def test_get_default_server_name(self, config: dict[str, Any], expected: str):
        assert get_default_server_name(config) == expected

    def test_get_server_config_populates_and_defaults(self, config_file: Path):
        config = load_config(config_file)
        dev = get_server_config(None, config)
        assert dev is not None
        assert (dev.url, dev.username, dev.no_verify_ssl) == (
            "http://localhost:8000",
            "dev-user",
            True,
        )
        assert (
            dev.jenkins_url,
            dev.jenkins_user,
            dev.jenkins_password,
            dev.jenkins_ssl_verify,
        ) == (
            "https://jenkins.dev.local",
            "jenkins-dev",
            "dev-token",
            False,  # pragma: allowlist secret
        )
        assert (dev.tests_repo_url, dev.ai_provider, dev.ai_model) == (
            "https://github.com/org/tests",
            "claude",
            "opus-4",
        )
        assert (dev.ai_call_timeout, dev.max_concurrent_ai_calls) == (15, 7)
        assert (dev.jira_project_key, dev.jira_max_results, dev.enable_jira) == (
            "DEV",
            30,
            True,
        )
        assert (
            dev.github_token,
            dev.wait_for_completion,
            dev.poll_interval_minutes,
            dev.max_wait_minutes,
        ) == (
            "ghp_dev123",
            True,
            2,
            45,
        )
        assert dev.greenwave_waiver_comment == "known flake"

        prod = get_server_config("prod", config)
        assert prod is not None
        assert (prod.url, prod.username, prod.no_verify_ssl) == (
            "https://rootcoz.example.com",
            "prod-user",
            False,
        )
        assert (
            prod.jenkins_url,
            prod.jenkins_ssl_verify,
            prod.ai_provider,
            prod.ai_call_timeout,
        ) == ("", None, "", 0)
        assert (
            prod.max_concurrent_ai_calls,
            prod.jira_max_results,
            prod.enable_jira,
            prod.github_token,
        ) == (0, 0, None, "")
        assert (
            prod.wait_for_completion,
            prod.poll_interval_minutes,
            prod.max_wait_minutes,
        ) == (None, 0, 0)
        assert prod.greenwave_waiver_comment == ""
        assert (
            prod.analysis_repos,
            prod.fix_target_repos,
            prod.fix_target_include_analysis_repos,
            prod.issue_repo_url,
            prod.labels,
            prod.peers,
            prod.peer_analysis_max_rounds,
        ) == (None, None, None, "", "", "", 0)
        assert not hasattr(prod, "pr_repo_url")
        assert not hasattr(prod, "pr_repos")

    @pytest.mark.parametrize(
        ("name", "config"),
        [
            ("nonexistent", {"servers": {"a": {"url": "http://a"}}}),
            ("anything", {}),
            (None, {"servers": {"a": {"url": "http://a"}}}),
        ],
        ids=["unknown_name", "empty_config", "no_default"],
    )
    def test_get_server_config_returns_none(
        self, name: str | None, config: dict[str, Any]
    ):
        assert get_server_config(name, config) is None

    def test_list_servers(self, config_file: Path):
        servers = list_servers(load_config(config_file))
        assert set(servers) == {"dev", "prod", "staging"} and isinstance(
            servers["dev"], ServerConfig
        )
        assert (
            servers["staging"].url,
            servers["staging"].username,
            servers["staging"].no_verify_ssl,
        ) == (
            "https://staging-rootcoz.example.com",
            "admin",
            False,
        )
        assert (
            servers["dev"].jenkins_url,
            servers["dev"].ai_provider,
            servers["dev"].enable_jira,
        ) == (
            "https://jenkins.dev.local",
            "claude",
            True,
        )
        assert list_servers({}) == {}


class TestServerFieldParsing:
    @pytest.mark.parametrize(
        ("source", "attr", "expected"),
        [
            (
                'analysis_repos = "infra:https://github.com/org/infra,product:https://github.com/org/product"\n',
                "analysis_repos",
                [
                    {"name": "infra", "url": "https://github.com/org/infra", "ref": ""},
                    {
                        "name": "product",
                        "url": "https://github.com/org/product",
                        "ref": "",
                    },
                ],
            ),
            (
                'additional_repos = "infra:https://github.com/org/infra"\n',
                "analysis_repos",
                [{"name": "infra", "url": "https://github.com/org/infra", "ref": ""}],
            ),
            (
                (
                    'analysis_repos = "canon:https://github.com/org/canon"\n'
                    'additional_repos = "legacy:https://github.com/org/legacy"\n'
                ),
                "analysis_repos",
                [{"name": "canon", "url": "https://github.com/org/canon", "ref": ""}],
            ),
            (
                (
                    'analysis_repos = ""\n'
                    'additional_repos = "legacy:https://github.com/org/legacy"\n'
                ),
                "analysis_repos",
                [],
            ),
            (
                'analysis_repos = [{name = "infra", url = "https://github.com/org/infra", ref = "main"}]\n',
                "analysis_repos",
                [
                    {
                        "name": "infra",
                        "url": "https://github.com/org/infra",
                        "ref": "main",
                    }
                ],
            ),
            (
                'fix_target_repos = "app:https://gitlab.example.com/team/app:main"\n',
                "fix_target_repos",
                [
                    {
                        "name": "app",
                        "url": "https://gitlab.example.com/team/app",
                        "ref": "main",
                    }
                ],
            ),
            (
                'fix_target_repos = [{name = "q", url = "https://github.com/org/q"}]\n',
                "fix_target_repos",
                [{"name": "q", "url": "https://github.com/org/q", "ref": ""}],
            ),
            (
                "fix_target_include_analysis_repos = true\n",
                "fix_target_include_analysis_repos",
                True,
            ),
            (
                "fix_target_include_analysis_repos = false\n",
                "fix_target_include_analysis_repos",
                False,
            ),
            (
                {"fix_target_include_analysis_repos": None},
                "fix_target_include_analysis_repos",
                None,
            ),
            ('labels = "Nightly,CNV"\n', "labels", "Nightly,CNV"),
            ('metadata_labels = "Nightly,CNV"\n', "labels", "Nightly,CNV"),
            ('labels = ""\nmetadata_labels = "Nightly,CNV"\n', "labels", ""),
            ('peers = "claude:opus,gemini:pro"\n', "peers", "claude:opus,gemini:pro"),
            ("peer_analysis_max_rounds = 5\n", "peer_analysis_max_rounds", 5),
            (
                'gitlab_repo_url = "https://gitlab.example.com/group/tests"\n',
                "gitlab_repo_url",
                "https://gitlab.example.com/group/tests",
            ),
            ({"gitlab_repo_url": None}, "gitlab_repo_url", ""),
            ({"peers": None}, "peers", ""),
            ({"peer_analysis_max_rounds": None}, "peer_analysis_max_rounds", 0),
        ],
        ids=[
            "analysis_repos_str",
            "legacy_additional_repos_fallback",
            "analysis_repos_beats_additional_repos",
            "empty_analysis_repos_no_fallback",
            "analysis_repos_toml_list",
            "fix_target_repos_str",
            "fix_target_repos_toml_list",
            "fix_target_include_analysis_repos_true",
            "fix_target_include_analysis_repos_false",
            "fix_target_include_analysis_repos_none",
            "labels",
            "legacy_metadata_labels",
            "empty_labels_no_fallback",
            "peers",
            "peer_max_rounds",
            "gitlab_repo_url",
            "gitlab_repo_url_none",
            "peers_none",
            "peer_max_rounds_none",
        ],
    )
    def test_optional_fields_and_fallbacks(
        self, tmp_path: Path, source: str | dict[str, Any], attr: str, expected: object
    ):
        config = (
            load_config(
                _write_config(tmp_path, f'[servers.a]\nurl = "http://a"\n{source}')
            )
            if isinstance(source, str)
            else {"servers": {"a": {"url": "http://a", **source}}}
        )
        cfg = get_server_config("a", config)
        assert cfg is not None and getattr(cfg, attr) == expected

    @pytest.mark.parametrize(
        ("extra_toml", "exc", "match"),
        [
            (
                "analysis_repos = 42\n",
                TypeError,
                r"analysis_repos.*must be a string or list",
            ),
            (
                "additional_repos = 42\n",
                TypeError,
                r"additional_repos.*must be a string or list",
            ),
            (
                "fix_target_repos = 42\n",
                TypeError,
                r"fix_target_repos.*must be a string or list",
            ),
            (
                'fix_target_include_analysis_repos = "true"\n',
                TypeError,
                r"fix_target_include_analysis_repos.*must be a boolean",
            ),
            ('labels = ["Nightly"]\n', TypeError, r"labels.*must be a string"),
            ("peers = 42\n", TypeError, r"peers.*must be a string"),
            (
                'peer_analysis_max_rounds = "five"\n',
                TypeError,
                r"peer_analysis_max_rounds.*must be an integer",
            ),
            (
                "peer_analysis_max_rounds = true\n",
                TypeError,
                r"peer_analysis_max_rounds.*must be an integer",
            ),
            (
                "max_concurrent_ai_calls = -1\n",
                ValueError,
                r"max_concurrent_ai_calls.*non-negative integer",
            ),
            (
                "max_concurrent_ai_calls = true\n",
                TypeError,
                r"max_concurrent_ai_calls.*must be an integer",
            ),
            (
                'max_concurrent_ai_calls = "five"\n',
                TypeError,
                r"max_concurrent_ai_calls.*must be an integer",
            ),
            (
                "greenwave_waiver_comment = 42\n",
                TypeError,
                r"greenwave_waiver_comment.*must be a string",
            ),
            (
                "gitlab_repo_url = 42\n",
                TypeError,
                r"gitlab_repo_url.*must be a string",
            ),
        ],
        ids=[
            "analysis_repos_int",
            "additional_repos_int",
            "fix_target_repos_int",
            "fix_target_include_analysis_repos_str",
            "labels_list",
            "peers_int",
            "peer_rounds_str",
            "peer_rounds_bool",
            "max_ai_calls_neg",
            "max_ai_calls_bool",
            "max_ai_calls_str",
            "greenwave_comment_int",
            "gitlab_repo_url_int",
        ],
    )
    def test_invalid_field_types_rejected(
        self, tmp_path: Path, extra_toml: str, exc: type[Exception], match: str
    ):
        config = load_config(
            _write_config(tmp_path, f'[servers.a]\nurl = "http://a"\n{extra_toml}')
        )
        with pytest.raises(exc, match=match):
            get_server_config("a", config)


class TestGlobalDefaults:
    def test_defaults_inherited_overridden_and_listed(self, tmp_path: Path):
        config = load_config(_write_config(tmp_path, _DEFAULTS_TOML))
        dev, prod = get_server_config("dev", config), get_server_config("prod", config)
        assert dev is not None and prod is not None
        assert (dev.jenkins_url, dev.jenkins_user, dev.jenkins_password) == (
            "https://jenkins.shared.local",
            "shared-user",
            "shared-token",  # pragma: allowlist secret
        )
        assert (dev.ai_provider, dev.ai_model, dev.tests_repo_url) == (
            "claude",
            "opus-4",
            "https://github.com/org/tests",
        )
        assert (dev.url, dev.username, dev.jenkins_ssl_verify) == (
            "http://localhost:8000",
            "dev-user",
            False,
        )
        assert (prod.ai_provider, prod.ai_model) == ("cursor", "gpt-5")
        assert (prod.jenkins_url, prod.jenkins_user, prod.tests_repo_url) == (
            "https://jenkins.shared.local",
            "shared-user",
            "https://github.com/org/tests",
        )
        assert (prod.url, prod.username) == ("https://rootcoz.example.com", "prod-user")

        servers = list_servers(config)
        assert (servers["dev"].jenkins_url, servers["dev"].ai_provider) == (
            "https://jenkins.shared.local",
            "claude",
        )
        assert (servers["prod"].jenkins_url, servers["prod"].ai_provider) == (
            "https://jenkins.shared.local",
            "cursor",
        )

    def test_missing_or_empty_defaults_section(self, config_file: Path, tmp_path: Path):
        dev = get_server_config("dev", load_config(config_file))
        assert dev is not None and (dev.jenkins_url, dev.ai_provider) == (
            "https://jenkins.dev.local",
            "claude",
        )
        empty_cfg = _write_config(
            tmp_path,
            '[default]\nserver = "a"\n\n[defaults]\n\n[servers.a]\nurl = "http://a"\n',
        )
        a = get_server_config("a", load_config(empty_cfg))
        assert a is not None and (a.url, a.jenkins_url, a.ai_provider) == (
            "http://a",
            "",
            "",
        )


class TestXDGConfigHome:
    def test_default_config_dir_uses_home_dot_config(self, tmp_path: Path):
        # Path.home() reads HOME on POSIX but USERPROFILE on Windows, so pin both.
        env = host_env(HOME=str(tmp_path), USERPROFILE=str(tmp_path))
        with _reload_config_under_env(env, clear=True) as cfg_mod:
            assert cfg_mod.CONFIG_DIR == tmp_path / ".config" / "rootcoz"
            assert (
                cfg_mod.CONFIG_FILE == tmp_path / ".config" / "rootcoz" / "config.toml"
            )

    def test_xdg_config_home_override(self, tmp_path: Path):
        with _reload_config_under_env({"XDG_CONFIG_HOME": str(tmp_path)}) as cfg_mod:
            assert cfg_mod.CONFIG_DIR == tmp_path / "rootcoz"
            assert cfg_mod.CONFIG_FILE == tmp_path / "rootcoz" / "config.toml"


class TestCLIServerResolution:
    @pytest.mark.parametrize(
        ("args", "expected_name"),
        [(["--server", "prod", "health"], "prod"), (["health"], None)],
        ids=["named_server", "default_server"],
    )
    def test_server_resolves_from_config(
        self, config_file: Path, args: list[str], expected_name: str | None
    ):
        config = load_config(config_file)
        with (
            patch("rootcoz.cli.config.load_config", return_value=config),
            patch(
                "rootcoz.cli.main.get_server_config", wraps=get_server_config
            ) as mock_get,
            patch("rootcoz.cli.main._get_client", return_value=_healthy_client()),
            patch.dict(os.environ, {}, clear=True),
        ):
            result = runner.invoke(app, args)
            assert result.exit_code == 0 and "healthy" in result.output
            mock_get.assert_called_once()
            call_args = mock_get.call_args.args
            assert (call_args[0] if call_args else None) == expected_name

    @pytest.mark.parametrize(
        ("args", "available", "expected_tokens"),
        [
            (
                ["--server", "nonexistent", "health"],
                {"dev": ServerConfig(url="http://x")},
                ("nonexistent", "dev"),
            ),
            (["health"], {}, ("No server specified", "config.toml")),
        ],
        ids=["unknown_name", "no_server_no_config"],
    )
    def test_server_resolution_errors(
        self,
        args: list[str],
        available: dict[str, ServerConfig],
        expected_tokens: tuple[str, ...],
    ):
        with (
            patch("rootcoz.cli.main.get_server_config", return_value=None),
            patch("rootcoz.cli.main.list_servers", return_value=available),
            patch.dict(os.environ, {}, clear=True),
        ):
            result = runner.invoke(app, args)
            assert result.exit_code == 1
            for token in expected_tokens:
                assert token in result.output

    @pytest.mark.parametrize(
        ("flag_args", "state_key", "expected"),
        [
            (["--user", "cli-user"], "username", "cli-user"),
            (["--no-verify-ssl"], "no_verify_ssl", True),
        ],
        ids=["user_override", "no_verify_ssl_override"],
    )
    def test_cli_flags_override_config(
        self, flag_args: list[str], state_key: str, expected: object
    ):
        profile = ServerConfig(
            url="http://localhost:8000", username="config-user", no_verify_ssl=False
        )
        with (
            patch(
                "rootcoz.cli.main.get_server_config", return_value=profile
            ) as mock_get,
            patch("rootcoz.cli.main._get_client", return_value=_healthy_client()),
            patch("rootcoz.cli.main._state", {}) as mock_state,
            patch.dict(os.environ, {}, clear=True),
        ):
            result = runner.invoke(app, ["--server", "dev", *flag_args, "health"])
            assert result.exit_code == 0 and mock_state[state_key] == expected
            mock_get.assert_called_once_with("dev")

    def test_url_does_not_inherit_config_profile(self):
        profile = ServerConfig(
            url="http://default:8000", username="default-user", no_verify_ssl=False
        )
        with (
            patch(
                "rootcoz.cli.main.get_server_config", return_value=profile
            ) as mock_get,
            patch("rootcoz.cli.main._get_client", return_value=_healthy_client()),
            patch("rootcoz.cli.main._state", {}) as mock_state,
            patch.dict(os.environ, {}, clear=True),
        ):
            result = runner.invoke(app, ["--server", "http://custom:9000", "health"])
            assert result.exit_code == 0
            assert mock_state["server_url"] == "http://custom:9000"
            assert mock_state["username"] == ""
            assert mock_state["server_config"] is None
            mock_get.assert_not_called()


class TestConfigSubcommands:
    @pytest.mark.parametrize(
        ("args", "has_config", "expected_tokens"),
        [
            (["config", "show"], False, ("No config file",)),
            (["config", "show"], True, ("dev", "prod", "Default server: dev")),
            (["config", "servers"], False, ("No servers configured",)),
            (["config", "servers"], True, ("dev", "localhost")),
        ],
        ids=["show_empty", "show_populated", "servers_empty", "servers_populated"],
    )
    def test_config_subcommands_text(
        self,
        config_file: Path,
        args: list[str],
        has_config: bool,
        expected_tokens: tuple[str, ...],
    ):
        config = load_config(config_file) if has_config else {}
        with patch("rootcoz.cli.main.load_config", return_value=config):
            result = runner.invoke(app, args)
            assert result.exit_code == 0
            for token in expected_tokens:
                assert token in result.output

    def test_config_servers_json(self, config_file: Path):
        with patch(
            "rootcoz.cli.main.load_config", return_value=load_config(config_file)
        ):
            result = runner.invoke(app, ["config", "servers", "--json"])
            assert result.exit_code == 0
            parsed = json.loads(result.output)
            assert parsed["dev"]["url"] == "http://localhost:8000"
            assert parsed["dev"]["default"] is True
