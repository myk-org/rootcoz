"""Tests for pi-sidecar session transcript access (#328/#329)."""

from __future__ import annotations

import asyncio
import subprocess
from collections.abc import Generator
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from rootcoz import transcripts as transcripts_module

# Real implementations bound at import time before conftest neutralizes them.
from rootcoz.transcripts import live_recording_enabled as _real_live_recording
from rootcoz.transcripts import (
    sync_transcript_recording as _real_sync_transcript_recording,
)
from rootcoz.transcripts import (
    transcript_path,
    valid_session_id,
    write_sidecar_env_bridge,
    write_transcript_env_bridge,
)


@pytest.fixture
def transcripts_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    directory = tmp_path / "transcripts"
    directory.mkdir()
    monkeypatch.setattr(
        transcripts_module, "resolve_transcripts_dir", lambda: directory
    )
    return directory


@pytest.fixture
def env_bridge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    bridge = tmp_path / "env"
    monkeypatch.setattr(transcripts_module, "ENV_BRIDGE_PATH", bridge)
    return bridge


def _write_transcript(directory: Path, session_id: str, lines: list[str]) -> Path:
    path = directory / f"{session_id}.jsonl"
    path.write_text("\n".join(lines) + "\n")
    return path


class TestSessionIdValidation:
    """The UUID gate is the path-traversal defense — it must be airtight."""

    @pytest.mark.parametrize(
        ("candidate", "expected"),
        [
            ("550e8400-e29b-41d4-a716-446655440000", True),
            ("550E8400-E29B-41D4-A716-446655440000", False),
            ("", False),
            ("..", False),
            ("../../etc/passwd", False),
            ("foo/bar", False),
            ("foo\\bar", False),
            ("..jsonl", False),
            ("not-a-uuid", False),
            ("00000000-0000-0000-0000-00000000000", False),
            ("00000000-0000-0000-0000-0000000000000.jsonl", False),
            ("00000000-0000-0000-0000-000000000000\n", False),
            ("00000000-0000-0000-0000-000000000000 ", False),
        ],
    )
    def test_valid_session_id_gate(self, candidate: str, expected: bool):
        assert valid_session_id(candidate) is expected

    def test_transcript_path_rejects_traversal(self):
        for bad in ("../../etc/passwd", "..", ""):
            assert transcript_path(bad) is None


class TestListTranscripts:
    def test_lists_valid_files_counts_turns_and_skips_foreign(
        self, transcripts_dir: Path
    ):
        s1 = "00000000-0000-0000-0000-000000000001"
        s2 = "00000000-0000-0000-0000-000000000002"
        s3 = "00000000-0000-0000-0000-000000000003"
        _write_transcript(
            transcripts_dir,
            s1,
            [
                f'{{"type": "session_header", "session_id": "{s1}"}}',
                '{"type": "turn", "turn_number": 1}',
                '{"type": "turn", "turn_number": 2}',
            ],
        )
        _write_transcript(transcripts_dir, s2, ['{"type": "turn", "turn_number": 1}'])
        _write_transcript(transcripts_dir, s3, ["not json"])
        (transcripts_dir / "not-a-uuid.jsonl").write_text("x\n")
        (transcripts_dir / "README.md").write_text("x")
        (transcripts_dir / "sub").mkdir()

        by_id = {
            info.session_id: info for info in transcripts_module.list_transcripts()
        }
        assert set(by_id) == {s1, s2, s3}
        assert by_id[s1].turns == 2 and by_id[s1].size_bytes > 0
        assert by_id[s2].turns == 1 and by_id[s3].turns == 1

    def test_missing_dir_returns_empty(self, tmp_path: Path, monkeypatch):
        monkeypatch.setattr(
            transcripts_module, "resolve_transcripts_dir", lambda: tmp_path / "missing"
        )
        assert transcripts_module.list_transcripts() == []


class TestDirResolution:
    @pytest.mark.parametrize(
        ("env_val", "sidecar_exists", "expected_key"),
        [
            (None, True, "sidecar"),
            (None, False, "rootcoz"),
            ("custom", True, "custom"),
            ("   ", True, "sidecar"),
        ],
    )
    def test_resolve_transcripts_dir_precedence(
        self, tmp_path: Path, monkeypatch, env_val, sidecar_exists, expected_key
    ):
        assert transcripts_module.SIDECAR_DEFAULT_TRANSCRIPTS_DIR == Path(
            Path.home(), ".pi", "sidecar", "transcripts"
        )
        sidecar_dir = tmp_path / "home" / ".pi" / "sidecar" / "transcripts"
        if sidecar_exists:
            sidecar_dir.mkdir(parents=True)
        rootcoz_dir = tmp_path / "data" / "pi-sidecar" / "transcripts"
        rootcoz_dir.mkdir(parents=True)
        custom_dir = tmp_path / "custom"

        monkeypatch.setattr(
            transcripts_module, "SIDECAR_DEFAULT_TRANSCRIPTS_DIR", sidecar_dir
        )
        monkeypatch.setattr(
            transcripts_module, "ROOTCOZ_DEFAULT_TRANSCRIPTS_DIR", rootcoz_dir
        )
        if env_val is None:
            monkeypatch.delenv("PI_SIDECAR_TRANSCRIPTS_DIR", raising=False)
        else:
            monkeypatch.setenv(
                "PI_SIDECAR_TRANSCRIPTS_DIR",
                str(custom_dir) if env_val == "custom" else env_val,
            )
        expected = {
            "sidecar": sidecar_dir,
            "rootcoz": rootcoz_dir,
            "custom": custom_dir,
        }[expected_key]
        assert transcripts_module.resolve_transcripts_dir() == expected


class TestEnvBridge:
    @pytest.mark.parametrize(
        ("state", "snippet", "shell_value"),
        [
            (True, "RECORD_TRANSCRIPTS=true", "true"),
            (False, "RECORD_TRANSCRIPTS=false", "false"),
            (None, "# no DB override", ""),
        ],
    )
    def test_transcript_bridge_states_and_shell_sourcing(
        self, env_bridge: Path, state, snippet, shell_value
    ):
        write_transcript_env_bridge(state)
        content = env_bridge.read_text()
        assert snippet in content and "PI_SIDECAR_TRANSCRIPTS_DIR" not in content
        if state is None:
            assert "RECORD_TRANSCRIPTS=" not in content
        res = subprocess.run(
            ["/bin/sh", "-c", f". {env_bridge} && printf '%s' \"$RECORD_TRANSCRIPTS\""],
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0, res.stderr
        assert res.stdout == shell_value

    def test_empty_override_beats_deployment_env_while_none_yields(
        self, env_bridge: Path
    ):
        write_sidecar_env_bridge({"CLI_AGENTS": ""})
        assert "CLI_AGENTS=''" in env_bridge.read_text()
        res = subprocess.run(
            [
                "/bin/sh",
                "-c",
                f"CLI_AGENTS=cursor; . {env_bridge} && printf '%s' \"$CLI_AGENTS\"",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0 and res.stdout == ""
        write_sidecar_env_bridge({"CLI_AGENTS": None})
        assert "CLI_AGENTS" not in env_bridge.read_text()

    def test_unwritable_path_is_best_effort(self, monkeypatch):
        monkeypatch.setattr(
            transcripts_module, "ENV_BRIDGE_PATH", Path("/proc/definitely/not/writable")
        )
        write_transcript_env_bridge(True)


class TestTranscriptEndpoints:
    """Admin-only API: gating, listing with context join, download, traversal."""

    @pytest.fixture
    def client(self, temp_db_path: Path, monkeypatch) -> Generator:
        from tests.conftest import make_app_client

        monkeypatch.setattr(
            transcripts_module, "live_recording_enabled", AsyncMock(return_value=None)
        )
        monkeypatch.setattr(
            transcripts_module,
            "sync_transcript_recording",
            AsyncMock(return_value=True),
        )
        monkeypatch.setattr("rootcoz.main.sidecar_transcripts", transcripts_module)
        yield from make_app_client(temp_db_path)

    @pytest.fixture
    def admin_headers(self, client) -> dict[str, str]:
        from tests.conftest import admin_login

        return {"Cookie": "; ".join(f"{k}={v}" for k, v in admin_login(client).items())}

    def test_auth_gating_for_unauthenticated_and_non_admin(self, client):
        assert client.get("/api/admin/transcripts").status_code in (401, 403)
        reg = client.post("/api/auth/register", json={"username": "viewer-user"})
        assert reg.status_code == 200
        headers = {"Authorization": f"Bearer {reg.json()['api_key']}"}
        assert client.get("/api/admin/transcripts", headers=headers).status_code == 403

    def test_list_with_context_join_and_job_filter(
        self, client, admin_headers, transcripts_dir
    ):
        from rootcoz import storage

        s1 = "00000000-0000-0000-0000-00000000000a"
        s2 = "00000000-0000-0000-0000-00000000000b"
        _write_transcript(transcripts_dir, s1, ["turn1", "turn2"])
        _write_transcript(transcripts_dir, s2, ["msg"])

        async def seed():
            await storage.record_token_usage(
                job_id="job-1",
                ai_provider="claude",
                ai_model="opus-4-6",
                call_type="primary",
                input_tokens=10,
                session_id=s1,
            )
            await storage.record_token_usage(
                job_id="job-2",
                ai_provider="claude",
                ai_model="m",
                call_type="primary",
                session_id=s2,
            )
            await storage.add_chat_message(
                "job-1", "user", "hello", "someuser", session_id=s2
            )

        asyncio.run(seed())

        resp = client.get("/api/admin/transcripts", headers=admin_headers)
        assert resp.status_code == 200
        data = resp.json()
        assert data["count"] == 2 and "transcripts_dir" not in data
        by_id = {item["session_id"]: item for item in data["items"]}
        assert by_id[s1]["turns"] == 2
        assert by_id[s1]["context"]["job_id"] == "job-1"
        assert by_id[s1]["context"]["call_type"] == "primary"
        assert by_id[s2]["context"]["chat_username"] == "someuser"

        filtered = client.get(
            "/api/admin/transcripts", params={"job_id": "job-1"}, headers=admin_headers
        )
        assert filtered.status_code == 200
        assert [item["session_id"] for item in filtered.json()["items"]] == [s1]

    def test_download_streams_full_content_and_404_when_missing(
        self, client, admin_headers, transcripts_dir
    ):
        session = "00000000-0000-0000-0000-00000000000c"
        _write_transcript(transcripts_dir, session, ['{"turn":1}', '{"turn":2}'])

        resp = client.get(f"/api/admin/transcripts/{session}", headers=admin_headers)
        assert resp.status_code == 200 and resp.text == '{"turn":1}\n{"turn":2}\n'
        assert (
            resp.headers["content-disposition"]
            == f'attachment; filename="{session}.jsonl"'
        )
        assert resp.headers["cache-control"] == "no-store"

        missing = "00000000-0000-0000-0000-00000000000d"
        assert (
            client.get(
                f"/api/admin/transcripts/{missing}", headers=admin_headers
            ).status_code
            == 404
        )

    @pytest.mark.parametrize(
        "bad", ["..", "../../etc/passwd", "%2e%2e%2f", "not-a-uuid", ""]
    )
    def test_download_rejects_malformed_ids(self, client, admin_headers, bad):
        resp = client.get(f"/api/admin/transcripts/{bad}", headers=admin_headers)
        if bad == "not-a-uuid":
            assert (
                resp.status_code == 400
                and "Invalid session id" in resp.json()["detail"]
            )
        else:
            assert resp.status_code in (400, 404), resp.status_code

    async def test_reset_setting_rewrites_bridge_without_override(
        self, client, admin_headers, env_bridge, monkeypatch
    ):
        from rootcoz import storage

        sync_calls: list[bool | None] = []

        async def fake_sync(enabled):
            sync_calls.append(enabled)
            return True

        monkeypatch.setattr(transcripts_module, "sync_transcript_recording", fake_sync)
        await storage.set_server_setting(
            "record_transcripts", "true", updated_by="admin"
        )
        write_transcript_env_bridge(True)

        resp = client.delete(
            "/api/admin/settings/record_transcripts", headers=admin_headers
        )
        assert resp.status_code == 200
        assert "RECORD_TRANSCRIPTS=" not in env_bridge.read_text()
        assert sync_calls == [None] and "warnings" not in resp.json()


class TestSessionIdRecording:
    """#328: usage rows carry the sidecar session id for transcript joins."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("attr", "session_id", "call_type"),
        [
            (
                "transcript_session_id",
                "00000000-0000-0000-0000-00000000000e",
                "primary",
            ),
            ("session_id", "00000000-0000-0000-0000-00000000000f", "chat"),
        ],
    )
    async def test_record_ai_usage_stores_session_id(self, attr, session_id, call_type):
        from pi_sidecar_client import AIResult, AITokenUsage

        from rootcoz.token_tracking import record_ai_usage

        result = AIResult(
            success=True,
            text="out",
            usage=AITokenUsage(input_tokens=1, output_tokens=1),
        )
        setattr(result, attr, session_id)
        with patch(
            "rootcoz.token_tracking.storage.record_token_usage", new_callable=AsyncMock
        ) as mock_rec:
            await record_ai_usage(job_id="job-1", result=result, call_type=call_type)
            assert mock_rec.call_args.kwargs["session_id"] == session_id

    @pytest.mark.asyncio
    async def test_storage_round_trip_and_rowid_tiebreak(self, initialized_db):
        """Same-second usage rows resolve deterministically to the LAST insert."""
        from rootcoz import storage

        session = "00000000-0000-0000-0000-000000000011"
        for job in ("job-first", "job-second"):
            await storage.record_token_usage(
                job_id=job,
                ai_provider="claude",
                ai_model="m",
                call_type="primary",
                session_id=session,
            )
        assert (await storage.get_usage_context_for_sessions([session]))[session][
            "job_id"
        ] == "job-second"
        assert (await storage.get_token_usage_for_job("job-second"))[0][
            "session_id"
        ] == session

    @pytest.mark.asyncio
    async def test_chat_context_latest_message_tiebreak(self, initialized_db):
        """Same-second chat messages: username comes from the LAST message."""
        from rootcoz import storage

        session = "00000000-0000-0000-0000-000000000012"
        await storage.add_chat_message(
            "job-c", "user", "m1", "first-user", session_id=session
        )
        await storage.add_chat_message(
            "job-c", "user", "m2", "second-user", session_id=session
        )
        assert (await storage.get_chat_context_for_sessions([session]))[session][
            "username"
        ] == "second-user"


class TestRuntimeSync:
    """pi-sidecar >= 4.14.0 runtime toggle: no restart to change recording."""

    @pytest.fixture(autouse=True)
    def _real_sync(self, monkeypatch):
        monkeypatch.setattr(
            transcripts_module,
            "sync_transcript_recording",
            _real_sync_transcript_recording,
        )
        monkeypatch.setattr(
            transcripts_module, "live_recording_enabled", _real_live_recording
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("arg", "deploy_env", "should_fail", "expected_ok", "expected_calls"),
        [
            (True, None, False, True, {"set": True}),
            (None, None, False, True, {"reset": True}),
            (None, "false", False, True, {"set": False}),
            (None, "true", False, True, {"set": True}),
            (True, None, True, False, {}),
        ],
    )
    async def test_sync_transcript_recording_behavior(
        self, monkeypatch, arg, deploy_env, should_fail, expected_ok, expected_calls
    ):
        calls: dict = {}

        class FakeClient:
            async def set_recording(self, enabled):
                if should_fail:
                    raise RuntimeError("sidecar 4.12.0: no such endpoint")
                calls["set"] = enabled
                return {"enabled": enabled, "source": "override"}

            async def reset_recording(self):
                calls["reset"] = True
                return {"enabled": False, "source": "env"}

        if deploy_env is None:
            monkeypatch.delenv("ROOTCOZ_DEPLOY_RECORD_TRANSCRIPTS", raising=False)
        else:
            monkeypatch.setenv("ROOTCOZ_DEPLOY_RECORD_TRANSCRIPTS", deploy_env)
        monkeypatch.setattr(
            "rootcoz.ai_client.get_sidecar_client", lambda: FakeClient()
        )
        assert await transcripts_module.sync_transcript_recording(arg) is expected_ok
        assert calls == expected_calls

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            (None, None),
            ("", False),
            ("false", False),
            ("0", False),
            ("banana", False),
            ("true", True),
            ("1", True),
            ("YES", True),
            (" on ", True),
        ],
    )
    def test_deployment_record_transcripts_parses_marker(
        self, monkeypatch, raw, expected
    ):
        if raw is None:
            monkeypatch.delenv("ROOTCOZ_DEPLOY_RECORD_TRANSCRIPTS", raising=False)
        else:
            monkeypatch.setenv("ROOTCOZ_DEPLOY_RECORD_TRANSCRIPTS", raw)
        assert transcripts_module.deployment_record_transcripts() is expected

    def test_entrypoint_captures_deployment_before_bridge(self):
        """The capture export must precede the bridge sourcing in entrypoint.sh."""
        entrypoint = (Path(__file__).resolve().parents[1] / "entrypoint.sh").read_text()
        capture = entrypoint.index("ROOTCOZ_DEPLOY_RECORD_TRANSCRIPTS=")
        source = entrypoint.index(". /data/pi-sidecar/env")
        assert capture < source

    def test_entrypoint_capture_idiom_preserves_deployment_value(self, env_bridge):
        """Executing the shipped entrypoint.sh capture + bridge block keeps the deployment value."""
        entrypoint = (Path(__file__).resolve().parents[1] / "entrypoint.sh").read_text()
        start = entrypoint.index("export ROOTCOZ_DEPLOY_RECORD_TRANSCRIPTS=")
        end = entrypoint.index("fi", entrypoint.index(". /data/pi-sidecar/env")) + 2
        shipped_block = entrypoint[start:end].replace(
            "/data/pi-sidecar/env", str(env_bridge)
        )
        write_transcript_env_bridge(True)
        res = subprocess.run(
            [
                "/bin/sh",
                "-c",
                (
                    "RECORD_TRANSCRIPTS=false\n"
                    f"{shipped_block}\n"
                    'printf "%s:%s" "$ROOTCOZ_DEPLOY_RECORD_TRANSCRIPTS" "$RECORD_TRANSCRIPTS"'
                ),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0 and res.stdout == "false:true"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("fail", "expected"), [(False, True), (True, None)])
    async def test_live_recording_enabled(self, monkeypatch, fail, expected):
        class FakeClient:
            async def get_recording(self):
                if fail:
                    raise RuntimeError("unreachable")
                return {"enabled": True, "source": "override"}

        monkeypatch.setattr(
            "rootcoz.ai_client.get_sidecar_client", lambda: FakeClient()
        )
        assert await transcripts_module.live_recording_enabled() is expected
