from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

from hermes_cli import continuity


def test_write_handoff_creates_latest_markdown_and_archive(tmp_path):
    result = continuity.write_handoff(
        session_id="session/one",
        cwd="/tmp/project",
        agent="Hermes",
        objective="Finish the continuity MVP",
        conversation_history=[
            {"role": "user", "content": "Use token sk-test-supersecret1234567890"},
            {"role": "assistant", "content": "Working on it"},
        ],
        config={"include_recent_messages": True},
        hermes_home=tmp_path,
    )

    base = tmp_path / "continuity"
    assert result.latest_json == base / "latest.json"
    assert result.latest_md == base / "latest.md"
    assert result.archive_json.parent == base / "sessions"
    assert result.archive_json.exists()
    assert result.latest_json.exists()
    assert result.latest_md.exists()

    latest = json.loads(result.latest_json.read_text(encoding="utf-8"))
    assert latest["schema_version"] == 1
    assert latest["session_id"] == "session/one"
    assert "Finish the continuity MVP" in latest["markdown"]
    assert "sk-test-supersecret1234567890" not in result.latest_md.read_text(encoding="utf-8")


def test_load_latest_missing_or_malformed_returns_none(tmp_path):
    assert continuity.load_latest(hermes_home=tmp_path) is None

    base = tmp_path / "continuity"
    base.mkdir()
    (base / "latest.json").write_text("{not json", encoding="utf-8")

    assert continuity.load_latest(hermes_home=tmp_path) is None


def test_pending_rehydrate_roundtrip_consumes_marker(tmp_path):
    result = continuity.write_handoff(
        session_id="s1",
        cwd="/tmp/project",
        conversation_history=[{"role": "user", "content": "continue this task"}],
        hermes_home=tmp_path,
    )
    marker = continuity.write_pending_rehydrate(result, hermes_home=tmp_path)

    assert marker.exists()
    capsule = continuity.consume_pending_rehydrate(hermes_home=tmp_path)

    assert capsule is not None
    assert capsule["session_id"] == "s1"
    assert not marker.exists()


def test_build_rehydrate_note_is_bounded():
    capsule = {
        "created_at": "now",
        "session_id": "s1",
        "cwd": "/tmp",
        "objective": "x" * 10000,
    }

    note = continuity.build_rehydrate_note(capsule, max_chars=1000)

    assert "not new user input" in note
    assert len(note) < 1300
    assert "[truncated]" in note


def test_handoff_command_writes_capsule_and_does_not_reset(tmp_path):
    import cli as cli_mod

    cli = cli_mod.HermesCLI.__new__(cli_mod.HermesCLI)
    cli.session_id = "active-session"
    cli.conversation_history = [{"role": "user", "content": "handoff objective"}]
    cli.agent = None
    cli._pending_title = None
    cli._session_db = None
    cli.model = "test-model"
    cli.enabled_toolsets = []

    with patch.object(cli_mod, "CLI_CONFIG", {"continuity": {"enabled": True}}), \
         patch("hermes_cli.continuity.get_hermes_home", return_value=tmp_path), \
         patch.object(cli_mod, "_cprint") as cprint:
        assert cli.process_command("/handoff")

    out = "\n".join(str(call.args[0]) for call in cprint.call_args_list)
    assert "Continuity handoff written" in out
    assert cli.session_id == "active-session"
    assert (tmp_path / "continuity" / "latest.json").exists()


def test_new_continue_writes_pending_marker_before_reset(tmp_path):
    import cli as cli_mod

    cli = cli_mod.HermesCLI.__new__(cli_mod.HermesCLI)
    cli.session_id = "old-session"
    cli.conversation_history = [{"role": "user", "content": "continue this"}]
    cli.agent = None
    cli._pending_title = None
    cli._session_db = MagicMock()
    cli._session_db.end_session.return_value = None
    cli.session_start = continuity.datetime.now()
    cli.model = "test-model"
    cli.enabled_toolsets = []
    marker = tmp_path / "continuity" / continuity.PENDING_MARKER
    original_new_session = cli.new_session
    seen = {}

    def spy_new_session(*args, **kwargs):
        seen["marker_before_reset"] = marker.exists()
        return original_new_session(*args, **kwargs)

    with patch.object(cli_mod, "CLI_CONFIG", {"continuity": {"enabled": True}}), \
         patch("hermes_cli.continuity.get_hermes_home", return_value=tmp_path), \
         patch.object(cli_mod, "_cprint"), \
         patch.object(
             cli_mod,
             "load_cli_config",
             return_value={"approvals": {"destructive_slash_confirm": False}},
         ), \
         patch.object(cli, "new_session", side_effect=spy_new_session):
        # Upstream now gates destructive /new behind a confirmation modal;
        # disable that gate here so the test exercises the continuity path.
        assert cli.process_command("/new --continue")

    assert seen["marker_before_reset"] is True
    assert not marker.exists()
    assert cli._pending_continuity_note is not None
    assert "continue this" in cli._pending_continuity_note
    assert cli.session_id != "old-session"


def test_continue_command_loads_latest_without_marker(tmp_path, capsys):
    import cli as cli_mod

    continuity.write_handoff(
        session_id="previous",
        cwd="/tmp/project",
        objective="resume this",
        hermes_home=tmp_path,
    )

    cli = cli_mod.HermesCLI.__new__(cli_mod.HermesCLI)
    cli._pending_continuity_note = None

    with patch.object(cli_mod, "CLI_CONFIG", {"continuity": {"enabled": True}}), \
         patch("hermes_cli.continuity.get_hermes_home", return_value=tmp_path), \
         patch.object(cli_mod, "_cprint") as cprint:
        assert cli.process_command("/continue")

    out = "\n".join(str(call.args[0]) for call in cprint.call_args_list)
    assert "Continuity context loaded" in out
    assert "resume this" in cli._pending_continuity_note


def test_startup_rehydrate_consumes_pending_marker(tmp_path):
    import cli as cli_mod

    result = continuity.write_handoff(
        session_id="previous",
        cwd="/tmp/project",
        objective="resume on startup",
        hermes_home=tmp_path,
    )
    continuity.write_pending_rehydrate(result, hermes_home=tmp_path)

    cli = cli_mod.HermesCLI.__new__(cli_mod.HermesCLI)
    with patch.object(cli_mod, "CLI_CONFIG", {"continuity": {"enabled": True, "auto_rehydrate_on_start": True}}), \
         patch("hermes_cli.continuity.get_hermes_home", return_value=tmp_path):
        cli._maybe_load_startup_continuity()

    assert not (tmp_path / "continuity" / continuity.PENDING_MARKER).exists()
    assert cli._pending_continuity_note is not None
    assert "resume on startup" in cli._pending_continuity_note
