"""Tests for scripts/helm-setup.py helpers."""

import importlib.util
import os
import stat
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

_SETUP_PATH = Path(__file__).resolve().parents[1] / "scripts" / "helm-setup.py"
_SPEC = importlib.util.spec_from_file_location("rootcoz_setup", _SETUP_PATH)
assert _SPEC and _SPEC.loader
setup = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(setup)


def _run_main(
    out: Path,
    inputs: list[str],
    getpass_vals: list[str] | str = "",
    *,
    extra_patches=(),
) -> int:
    gp = (
        patch("getpass.getpass", return_value=getpass_vals)
        if isinstance(getpass_vals, str)
        else patch("getpass.getpass", side_effect=getpass_vals)
    )
    with (
        patch("sys.argv", ["helm-setup.py", "--skip-helm", "--output-dir", str(out)]),
        patch("builtins.input", side_effect=iter(inputs)),
        gp,
        patch("shutil.which", return_value=None),
    ):
        for ctx in extra_patches:
            ctx.__enter__()
        try:
            return setup.main()
        finally:
            for ctx in reversed(extra_patches):
                ctx.__exit__(None, None, None)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("hello", "hello"),
        ("key:val", '"key:val"'),
        *(
            (w, f'"{w}"')
            for w in (
                "true",
                "false",
                "yes",
                "no",
                "on",
                "off",
                "null",
                "~",
                "True",
                "FALSE",
            )
        ),
        ("123", '"123"'),
        ("3.14", '"3.14"'),
        ("0", '"0"'),
    ],
)
def test_yaml_scalar_quoting(raw: str, expected: str) -> None:
    assert setup._yaml_scalar(raw) == expected


def test_yaml_scalar_and_dump_multiline_roundtrip() -> None:
    result = setup._yaml_scalar("line1\nline2", indent=2)
    assert result.startswith("|\n")
    assert all(line.startswith("      ") for line in result.split("\n")[1:])
    sa_key = '{\n  "type": "service_account",\n  "project_id": "my-proj"\n}'
    parsed = yaml.safe_load(
        setup._dump_yaml({"ai": {"vertex": {"serviceAccountKey": sa_key}}})
    )
    assert parsed["ai"]["vertex"]["serviceAccountKey"] == sa_key + "\n"


def test_sanitize_input_and_yaml_text() -> None:
    assert (
        setup._sanitize_user_input("\x1b[2~\x1b[2~my-secret-key\x1b[2~")
        == "my-secret-key"
    )
    assert setup._sanitize_user_input("ab\x00\x1fcd\x9b") == "abcd"
    assert setup._sanitize_yaml_text("\nai:\n  key: ok\n") == "\nai:\n  key: ok\n"


@pytest.mark.parametrize(
    ("inputs", "existing", "exp_route", "exp_ingress"),
    [
        (
            ["openshift", "rootcoz.apps.mycluster.com"],
            None,
            {"enabled": True, "host": "rootcoz.apps.mycluster.com"},
            {"enabled": False},
        ),
        (["openshift", ""], None, {"enabled": True}, {"enabled": False}),
        (
            ["kubernetes", "rootcoz.example.com", "nginx", "rootcoz-tls"],
            None,
            {"enabled": False},
            {
                "enabled": True,
                "host": "rootcoz.example.com",
                "className": "nginx",
                "tls": {
                    "enabled": True,
                    "secretName": "rootcoz-tls",  # pragma: allowlist secret
                },
            },
        ),
        (
            ["kubernetes", "rootcoz.example.com", "traefik", "my-tls-secret"],
            None,
            {"enabled": False},
            {
                "enabled": True,
                "host": "rootcoz.example.com",
                "className": "traefik",
                "tls": {
                    "enabled": True,
                    "secretName": "my-tls-secret",  # pragma: allowlist secret
                },
            },
        ),
        (["clusterip"], None, {"enabled": False}, {"enabled": False}),
        (["docker", "clusterip"], None, {"enabled": False}, {"enabled": False}),
        (
            ["", ""],
            {
                "route": {"enabled": True, "host": "rootcoz.apps.mycluster.com"},
                "ingress": {"enabled": False},
            },
            {"enabled": True, "host": "rootcoz.apps.mycluster.com"},
            {"enabled": False},
        ),
    ],
)
def test_collect_routing(inputs, existing, exp_route, exp_ingress) -> None:
    with patch("builtins.input", side_effect=iter(inputs)):
        result = setup._collect_routing(existing)
    assert result["route"] == exp_route
    for k, v in exp_ingress.items():
        assert result["ingress"][k] == v


@pytest.mark.parametrize(
    ("inputs", "secret", "ex_gen", "ex_sec", "prov", "model", "s_key", "s_val", "msg"),
    [
        (
            ["gemini", ""],
            "gem-key-123",
            None,
            None,
            "gemini",
            "gemini-2.5-pro",
            "geminiApiKey",
            "gem-key-123",
            "",
        ),
        (
            ["gemini", "gemini-2.5-flash"],
            "gem-key-456",
            None,
            None,
            "gemini",
            "gemini-2.5-flash",
            "geminiApiKey",
            "gem-key-456",
            "",
        ),
        (
            ["claude", "", "n"],
            "sk-ant-key",
            None,
            None,
            "claude",
            "claude-sonnet-4-20250514",
            "anthropicApiKey",
            "sk-ant-key",
            "",
        ),
        (
            ["cursor", "gemini", ""],
            "gem-key-789",
            None,
            None,
            "gemini",
            "gemini-2.5-pro",
            "geminiApiKey",
            "gem-key-789",
            "Choose one of: gemini, claude",
        ),
        (
            ["", ""],
            "gem-key-upgrade",
            {"ai": {"provider": "cursor", "model": "gpt-5"}},
            {},
            "gemini",
            "gemini-2.5-pro",
            "geminiApiKey",
            "gem-key-upgrade",
            "",
        ),
        (
            ["", ""],
            "",
            {"ai": {"provider": "gemini", "model": "gemini-2.5-flash"}},
            {"ai": {"geminiApiKey": "stored-gem-key"}},  # pragma: allowlist secret
            "gemini",
            "gemini-2.5-flash",
            "geminiApiKey",
            "stored-gem-key",
            "",
        ),
    ],
)
def test_collect_ai_api_key_flows(
    capsys, inputs, secret, ex_gen, ex_sec, prov, model, s_key, s_val, msg
) -> None:
    assert "cursor" not in setup.VALID_PROVIDERS
    with (
        patch("builtins.input", side_effect=iter(inputs)),
        patch("getpass.getpass", return_value=secret),
    ):
        generated, secrets = setup._collect_ai(ex_gen, ex_sec)
    assert generated["ai"]["provider"] == prov
    assert generated["ai"]["model"] == model
    assert secrets["ai"][s_key] == s_val
    assert "cursor" not in secrets["ai"]
    if msg:
        assert msg in capsys.readouterr().out


def test_collect_ai_claude_vertex_and_empty_key_error(tmp_path: Path) -> None:
    sa_file = tmp_path / "sa.json"
    sa_file.write_text('{"type": "service_account"}')
    inputs = iter(["claude", "", "y", "my-gcp-proj", "us-east5", str(sa_file)])
    with patch("builtins.input", side_effect=inputs):
        generated, secrets = setup._collect_ai()
    assert generated["ai"]["vertex"] == {
        "enabled": True,
        "projectId": "my-gcp-proj",
        "region": "us-east5",
    }
    assert '{"type": "service_account"}' in secrets["ai"]["vertex"]["serviceAccountKey"]

    with (
        patch("builtins.input", side_effect=iter(["gemini", ""])),
        patch("getpass.getpass", return_value=""),
        pytest.raises(ValueError, match="(?i)required"),
    ):
        setup._collect_ai()


_K = setup._ADMIN_KEY_MIN_LENGTH


@pytest.mark.parametrize(
    ("prompts", "existing", "expected_key", "expected_msg"),
    [
        (["a" * _K, "a" * _K], None, "a" * _K, ""),
        (["short", "b" * _K, "b" * _K], None, "b" * _K, "at least"),
        (
            ["c" * _K, "wrong-confirmation!!", "c" * _K, "c" * _K],
            None,
            "c" * _K,
            "do not match",
        ),
        ([""], {"admin": {"key": "d" * _K}}, "d" * _K, ""),
        (["n" * _K, "n" * _K], {"admin": {"key": ""}}, "n" * _K, ""),
    ],
)
def test_collect_admin(capsys, prompts, existing, expected_key, expected_msg) -> None:
    with patch("getpass.getpass", side_effect=prompts):
        assert setup._collect_admin(existing) == {"admin": {"key": expected_key}}
    if expected_msg:
        assert expected_msg in capsys.readouterr().out.lower()


def test_collect_admin_empty_raises() -> None:
    with (
        patch("getpass.getpass", return_value=""),
        pytest.raises(ValueError, match="(?i)required"),
    ):
        setup._collect_admin()


@pytest.mark.parametrize(("secret", "expected_mode"), [(False, 0o644), (True, 0o600)])
def test_write_values_permissions_roundtrip_and_overwrite(
    tmp_path: Path, secret: bool, expected_mode: int
) -> None:
    path = tmp_path / "values.yaml"
    path.write_text("old: content\n")
    data = {
        "route": {"enabled": True, "host": "rootcoz.apps.cluster.com"},
        "ingress": {"enabled": False},
        "ai": {"provider": "gemini", "model": "gemini-2.5-pro"},
    }
    setup._write_values(path, data, secret=secret)
    assert stat.S_IMODE(path.stat().st_mode) == expected_mode
    assert "old" not in path.read_text()
    assert setup._load_values(path) == data


@pytest.mark.parametrize(
    ("content", "exc_type", "match"),
    [
        ("- just\n- a\n- list\n", TypeError, "Expected a YAML mapping"),
        ('admin:\n  key: "\x1b[2~"\n  :\n', ValueError, "Failed to parse"),
        (":\n  - not: valid: yaml: [[[\n", ValueError, "Failed to parse"),
    ],
)
def test_load_values_missing_and_invalid(
    tmp_path: Path, content, exc_type, match
) -> None:
    assert setup._load_values(tmp_path / "missing.yaml") == {}
    bad = tmp_path / "bad.yaml"
    bad.write_text(content, encoding="utf-8")
    with pytest.raises(exc_type, match=match):
        setup._load_values(bad)


def test_load_values_recovers_escape_corruption(tmp_path: Path, capsys) -> None:
    path = tmp_path / "values.secrets.yaml"
    path.write_text(
        'ai:\n  geminiApiKey: kept\nadmin:\n  key: "\x1b[2~\x1b[2~"\n',  # pragma: allowlist secret
        encoding="utf-8",
    )
    os.chmod(path, 0o644)
    loaded = setup._load_values(path)
    assert loaded["ai"]["geminiApiKey"] == "kept"  # pragma: allowlist secret
    assert loaded["admin"]["key"] == ""
    assert "\x1b" not in path.read_text(encoding="utf-8")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert "stripped terminal escape" in capsys.readouterr().err

    ro_path = tmp_path / "ro.secrets.yaml"
    ro_path.write_text('admin:\n  key: "\x1b[2~"\n', encoding="utf-8")
    with patch.object(setup, "_write_values", side_effect=OSError(30, "Read-only")):
        assert setup._load_values(ro_path)["admin"]["key"] == ""
    assert "\x1b" in ro_path.read_text(encoding="utf-8")
    assert "in memory only" in capsys.readouterr().err


def test_cluster_inference_install_target_and_output_paths(tmp_path: Path) -> None:
    assert setup._infer_cluster({}) == "openshift"
    assert (
        setup._infer_cluster({"route": {"enabled": True, "host": "x"}}) == "openshift"
    )
    assert (
        setup._infer_cluster(
            {"route": {"enabled": False}, "ingress": {"enabled": True, "host": "x"}}
        )
        == "kubernetes"
    )
    assert (
        setup._infer_cluster(
            {"route": {"enabled": False}, "ingress": {"enabled": False}}
        )
        == "clusterip"
    )

    with patch("builtins.input", side_effect=["", ""]):
        assert setup._collect_install_target() == {
            "release": "rootcoz",
            "namespace": "rootcoz",
        }
    with patch("builtins.input", side_effect=["", ""]):
        assert setup._collect_install_target(
            {"release": "my-release", "namespace": "my-ns"}
        ) == {
            "release": "my-release",
            "namespace": "my-ns",
        }

    with patch("shutil.which", return_value="/usr/bin/helm"):
        assert setup._resolve_helm() == "/usr/bin/helm"
    with (
        patch("shutil.which", return_value=None),
        pytest.raises(RuntimeError, match="helm not found in PATH"),
    ):
        setup._resolve_helm()
    with pytest.raises(ValueError, match="outside|Refusing|git repo"):
        setup._ensure_output_dir(setup.REPO_ROOT / "chart")

    base = tmp_path / "helm-values"
    gen, sec = setup._resolve_output_paths(str(base), prompt=False)
    assert (gen, sec) == (
        base / setup._GENERATED_FILENAME,
        base / setup._SECRETS_FILENAME,
    )
    assert stat.S_IMODE(base.stat().st_mode) == 0o700


def test_main_fails_fast_when_helm_missing(capsys) -> None:
    with (
        patch("sys.argv", ["helm-setup.py"]),
        patch("shutil.which", return_value=None),
        patch.object(setup, "_collect_routing") as collect_routing,
    ):
        rc = setup.main()
    assert rc == 1
    collect_routing.assert_not_called()
    err = capsys.readouterr().err
    assert "helm not found in PATH" in err and "--skip-helm" in err


def test_main_skip_helm_writes_values_and_meta(tmp_path: Path) -> None:
    rc = _run_main(
        tmp_path,
        ["", "", "clusterip", "gemini", "gemini-2.5-pro"],
        ["test-gemini-key", "test-admin-key-16", "test-admin-key-16"],
    )
    assert rc == 0
    assert (tmp_path / setup._GENERATED_FILENAME).is_file()
    assert "test-admin-key-16" in (tmp_path / setup._SECRETS_FILENAME).read_text()
    assert yaml.safe_load((tmp_path / setup._SETUP_META_FILENAME).read_text()) == {
        "release": "rootcoz",
        "namespace": "rootcoz",
    }


def test_main_rerun_reuses_defaults_and_preserves_custom_keys(
    tmp_path: Path, capsys
) -> None:
    gen = tmp_path / setup._GENERATED_FILENAME
    sec = tmp_path / setup._SECRETS_FILENAME
    meta = tmp_path / setup._SETUP_META_FILENAME
    setup._write_values(
        meta, {"release": "kept-release", "namespace": "kept-ns"}, secret=False
    )
    setup._write_values(
        gen,
        {
            "route": {"enabled": False},
            "ingress": {"enabled": False, "tls": {"enabled": False}},
            "ai": {"provider": "gemini", "model": "gemini-2.5-flash"},
            "resources": {"limits": {"cpu": "4", "memory": "8Gi"}},
            "nodeSelector": {"disktype": "ssd"},
        },
        secret=False,
    )
    setup._write_values(
        sec,
        {
            "ai": {"geminiApiKey": "kept-gemini"},  # pragma: allowlist secret
            "admin": {"key": "e" * _K},
        },
        secret=True,
    )

    assert (
        _run_main(tmp_path, ["", "", "openshift", "new.apps.example.com", "", ""], "")
        == 0
    )
    assert "Loaded existing values" in capsys.readouterr().out
    loaded_sec = yaml.safe_load(sec.read_text())
    assert loaded_sec["ai"]["geminiApiKey"] == "kept-gemini"  # pragma: allowlist secret
    assert loaded_sec["admin"]["key"] == "e" * _K
    loaded_gen = yaml.safe_load(gen.read_text())
    assert loaded_gen["route"] == {"enabled": True, "host": "new.apps.example.com"}
    assert loaded_gen["ai"]["model"] == "gemini-2.5-flash"
    assert loaded_gen["resources"] == {"limits": {"cpu": "4", "memory": "8Gi"}}
    assert loaded_gen["nodeSelector"] == {"disktype": "ssd"}
    assert yaml.safe_load(meta.read_text()) == {
        "release": "kept-release",
        "namespace": "kept-ns",
    }


def test_main_scrubs_legacy_cursor_secrets_before_ai_prompts_complete(
    tmp_path: Path,
) -> None:
    """Legacy pre-#622 Cursor secrets are scrubbed even if setup aborts mid-run."""
    gen = tmp_path / setup._GENERATED_FILENAME
    setup._write_values(
        tmp_path / setup._SETUP_META_FILENAME,
        {"release": "r", "namespace": "n"},
        secret=False,
    )
    setup._write_values(
        gen,
        {
            "route": {"enabled": False},
            "ingress": {"enabled": False, "tls": {"enabled": False}},
            "ai": {
                "provider": "cursor",
                "cursor": {
                    "apiKey": "legacy-cursor-key",  # pragma: allowlist secret
                    "authJson": {
                        "accessToken": "legacy-tok"
                    },  # pragma: allowlist secret
                },
            },
        },
        secret=False,
    )
    with pytest.raises(SystemExit):
        _run_main(
            tmp_path,
            ["", "", "clusterip"],
            "",
            extra_patches=(
                patch.object(setup, "_collect_ai", side_effect=ValueError("aborted")),
            ),
        )
    cursor_cfg = yaml.safe_load(gen.read_text()).get("ai", {}).get("cursor", {})
    assert "apiKey" not in cursor_cfg and "authJson" not in cursor_cfg
