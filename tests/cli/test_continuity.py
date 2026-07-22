from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

from hermes_cli import continuity


def test_write_handoff_creates_latest_markdown_and_archive(tmp_path):
    # Mock the WS-2 kernel bridge so this stays hermetic (no node subprocess).
    with patch.object(continuity, "_fetch_kernel_capsule_sections", return_value={}):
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


def test_write_handoff_forwards_kernel_capsule_sections(tmp_path):
    # WS-2: the handoff capsule carries the Memory Kernel sections across the
    # /new --continue boundary. The node bridge is mocked so the test is hermetic.
    fake = {
        "work_cycle_stack": {"title": "Open work-cycle stack", "body": "Active cycle: demo_root."},
        "mcp_freshness_warning": {"title": "MCP server freshness", "body": "serving STALE code"},
    }
    with patch.object(continuity, "_fetch_kernel_capsule_sections", return_value=fake):
        result = continuity.write_handoff(
            session_id="session/kernel",
            cwd="/tmp/project",
            agent="stitch",
            objective="verify kernel forwarding",
            hermes_home=tmp_path,
        )
    latest = json.loads(result.latest_json.read_text(encoding="utf-8"))
    assert latest["kernel_sections"]["work_cycle_stack"]["body"] == "Active cycle: demo_root."
    md = result.latest_md.read_text(encoding="utf-8")
    assert "Memory Kernel (carried across boundary)" in md
    assert "Active cycle: demo_root." in md
    assert "serving STALE code" in md


def test_write_handoff_kernel_fetch_failure_is_soft(tmp_path):
    # Fail-soft: when the bridge returns nothing, the capsule is written exactly
    # as before (no kernel_sections key, markdown still produced).
    with patch.object(continuity, "_fetch_kernel_capsule_sections", return_value={}):
        result = continuity.write_handoff(
            session_id="session/none",
            agent="stitch",
            hermes_home=tmp_path,
        )
    latest = json.loads(result.latest_json.read_text(encoding="utf-8"))
    assert "kernel_sections" not in latest
    assert result.latest_md.exists()


def test_load_latest_missing_or_malformed_returns_none(tmp_path):
    assert continuity.load_latest(hermes_home=tmp_path) is None

    base = tmp_path / "continuity"
    base.mkdir()
    (base / "latest.json").write_text("{not json", encoding="utf-8")

    assert continuity.load_latest(hermes_home=tmp_path) is None


def test_rolling_state_write_read_roundtrip(tmp_path):
    state = continuity.create_rolling_state(
        session_id="rolling-session",
        cwd="/tmp/project",
        user_message="Implement rolling continuity",
        result={
            "final_response": "Added rolling state helpers",
            "messages": [
                {"role": "user", "content": "Implement rolling continuity"},
                {"role": "assistant", "content": "Added rolling state helpers"},
            ],
        },
        config={
            "project_paths": ["/tmp"],
            "project_boot": {
                "tmp": {
                    "match_paths": ["/tmp/project"],
                    "instructions": "Read project boot docs before work.",
                }
            },
        },
    )
    result = continuity.write_rolling_state(state, hermes_home=tmp_path)

    assert result.rolling_json == tmp_path / "continuity" / "rolling.json"
    assert result.rolling_md == tmp_path / "continuity" / "rolling.md"
    assert result.archive_json == tmp_path / "continuity" / "rolling" / "rolling-session.json"
    loaded = continuity.load_rolling_state(hermes_home=tmp_path, session_id="rolling-session")
    assert loaded is not None
    assert loaded["current_objective"] == "Implement rolling continuity"
    assert "Added rolling state helpers" in loaded["markdown"]
    assert loaded["project_boot_hint"]["matched_project_paths"]
    assert "Read project boot docs" in loaded["project_boot_hint"]["instructions"]


def test_load_rolling_state_missing_malformed_or_wrong_session_returns_none(tmp_path):
    assert continuity.load_rolling_state(hermes_home=tmp_path, session_id="missing") is None

    base = tmp_path / "continuity"
    base.mkdir()
    (base / "rolling.json").write_text("{not json", encoding="utf-8")
    assert continuity.load_rolling_state(hermes_home=tmp_path) is None

    valid = continuity.create_rolling_state(session_id="one", cwd="/tmp", user_message="task")
    continuity.write_rolling_state(valid, hermes_home=tmp_path)
    assert continuity.load_rolling_state(hermes_home=tmp_path, session_id="two") is None


def test_rolling_state_is_bounded_and_redacted(tmp_path):
    secret = "sk-test-supersecret1234567890"
    state = continuity.create_rolling_state(
        session_id="s1",
        cwd="/tmp",
        user_message=f"Use token {secret}",
        result={"final_response": "x" * 10000},
        config={"max_capsule_chars": 1200},
        warnings=[f"warning {secret}"],
    )
    result = continuity.write_rolling_state(state, hermes_home=tmp_path, max_chars=1200)
    encoded = result.rolling_json.read_text(encoding="utf-8")

    assert secret not in encoded
    assert len(result.state["markdown"]) <= 1200
    assert "[truncated]" in encoded


def test_capsule_creation_merges_rolling_state_and_renders_context(tmp_path):
    rolling_state = continuity.create_rolling_state(
        session_id="s1",
        cwd="/tmp/project",
        objective="Ship rolling continuity phase 2",
        recent_actions=["user: asked for phase 2", "assistant: implemented helpers"],
        next_best_action="Run focused continuity tests.",
    )
    capsule = continuity.create_capsule(
        session_id="s1",
        cwd="/tmp/project",
        conversation_history=[],
    )

    merged = continuity.capsule_from_rolling_state(capsule, rolling_state)

    assert merged["objective"] == "Ship rolling continuity phase 2"
    assert "implemented helpers" in merged["markdown"]
    assert "Run focused continuity tests" in merged["markdown"]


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


def test_handoff_command_prefers_rolling_state_with_sparse_history(tmp_path):
    import cli as cli_mod

    rolling_state = continuity.create_rolling_state(
        session_id="active-session",
        cwd=str(tmp_path),
        objective="Recover rich objective from rolling state",
        recent_actions=["user: requested rolling journal", "assistant: wrote state before compaction"],
        next_best_action="Finish tests and commit.",
    )
    continuity.write_rolling_state(rolling_state, hermes_home=tmp_path)

    cli = cli_mod.HermesCLI.__new__(cli_mod.HermesCLI)
    cli.session_id = "active-session"
    cli.conversation_history = []
    cli.agent = None
    cli._pending_title = None
    cli._session_db = None
    cli.model = "test-model"
    cli.enabled_toolsets = []

    with patch.object(cli_mod, "CLI_CONFIG", {"continuity": {"enabled": True}}), \
         patch("hermes_cli.continuity.get_hermes_home", return_value=tmp_path), \
         patch.object(cli_mod, "_cprint"):
        assert cli.process_command("/handoff")

    latest = json.loads((tmp_path / "continuity" / "latest.json").read_text(encoding="utf-8"))
    assert latest["objective"] == "Recover rich objective from rolling state"
    assert "wrote state before compaction" in latest["markdown"]
    assert "Finish tests and commit" in latest["markdown"]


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

    with patch.object(
        cli_mod,
        "CLI_CONFIG",
        {"agent": {}, "continuity": {"enabled": True}},
    ), \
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


def test_new_continue_uses_rolling_state_with_sparse_history_and_consumes_marker(tmp_path):
    import cli as cli_mod

    rolling_state = continuity.create_rolling_state(
        session_id="old-session",
        cwd=str(tmp_path),
        objective="Preserve objective despite compacted history",
        recent_actions=["user: observed sparse handoff", "assistant: added rolling state"],
        next_best_action="Verify the next model turn receives this note.",
    )
    continuity.write_rolling_state(rolling_state, hermes_home=tmp_path)

    cli = cli_mod.HermesCLI.__new__(cli_mod.HermesCLI)
    cli.session_id = "old-session"
    cli.conversation_history = []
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

    with patch.object(
        cli_mod,
        "CLI_CONFIG",
        {"agent": {}, "continuity": {"enabled": True}},
    ), \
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
    assert "Preserve objective despite compacted history" in cli._pending_continuity_note
    assert "added rolling state" in cli._pending_continuity_note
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


def test_project_boot_hook_markdown_is_in_handoff_capsule(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    command = [
        sys.executable,
        "-c",
        "import os; print('# Project Boot\\nactive_session: 83\\nwatchdog: green\\n' + os.environ.get('HERMES_CONTINUITY_PROJECT_PATH', ''))",
    ]

    result = continuity.write_handoff(
        session_id="s1",
        cwd=str(project),
        objective="Boot Smith Crafts project",
        config={
            "project_boot": {
                "smith_crafts": {
                    "match_paths": [str(project)],
                    "command": command,
                    "timeout_seconds": 5,
                    "max_chars": 1000,
                    "instructions": "Run Smith Crafts boot hook.",
                }
            }
        },
        hermes_home=tmp_path,
    )

    latest = json.loads(result.latest_json.read_text(encoding="utf-8"))
    markdown = result.latest_md.read_text(encoding="utf-8")
    assert latest["project_boot"]["entries"][0]["name"] == "smith_crafts"
    assert "## Project Boot Context" in markdown
    assert "active_session: 83" in markdown
    assert "watchdog: green" in markdown
    assert "Run Smith Crafts boot hook" in markdown


def test_project_boot_hook_can_match_parent_cwd_with_required_marker(tmp_path):
    home = tmp_path / "home"
    project = home / "smith-crafts"
    project.mkdir(parents=True)
    marker = project / "AGENTS.md"
    marker.write_text("# marker\n", encoding="utf-8")
    command = [sys.executable, "-c", "print('Smith Crafts Project Boot Context\\nactive_session: 83\\nWatchdog: green')"]

    result = continuity.write_handoff(
        session_id="s1",
        cwd=str(home),
        objective="Boot Smith Crafts from normal Stitch home cwd",
        config={
            "project_boot": {
                "smith_crafts": {
                    "match_paths": [str(project), str(home)],
                    "required_existing_paths": [str(marker)],
                    "command": command,
                    "timeout_seconds": 5,
                    "max_chars": 1000,
                    "instructions": "Run Smith Crafts boot hook.",
                }
            }
        },
        hermes_home=tmp_path,
    )

    latest = json.loads(result.latest_json.read_text(encoding="utf-8"))
    markdown = result.latest_md.read_text(encoding="utf-8")
    assert latest["project_boot"]["entries"][0]["matched_path"] == str(home.resolve())
    assert "Smith Crafts Project Boot Context" in markdown
    assert "active_session: 83" in markdown


def test_project_boot_hook_required_marker_missing_skips_entry(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    missing_marker = home / "smith-crafts" / "AGENTS.md"

    result = continuity.write_handoff(
        session_id="s1",
        cwd=str(home),
        objective="Boot unavailable project",
        config={
            "project_boot": {
                "smith_crafts": {
                    "match_paths": [str(home)],
                    "required_existing_paths": [str(missing_marker)],
                    "command": [sys.executable, "-c", "print('should not run')"],
                }
            }
        },
        hermes_home=tmp_path,
    )

    markdown = result.latest_md.read_text(encoding="utf-8")
    assert "should not run" not in markdown
    assert "project_boot" not in json.loads(result.latest_json.read_text(encoding="utf-8"))


def test_apply_continuity_capsule_uses_configured_capsule_size():
    import cli as cli_mod

    cli = cli_mod.HermesCLI.__new__(cli_mod.HermesCLI)
    long_tail = "x" * 5000 + "\nDirect-Report / Watchdog Autonomous Status"
    capsule = {
        "schema_version": 1,
        "session_id": "s1",
        "markdown": "# Hermes Continuity Handoff\n\n" + long_tail,
    }

    with patch.object(cli_mod, "CLI_CONFIG", {"continuity": {"enabled": True, "max_capsule_chars": 12000}}):
        cli._apply_continuity_capsule(capsule, source="manual")

    assert "Direct-Report / Watchdog Autonomous Status" in cli._pending_continuity_note


def test_project_boot_hook_failure_warns_without_breaking_handoff(tmp_path):
    project = tmp_path / "project"
    project.mkdir()

    result = continuity.write_handoff(
        session_id="s1",
        cwd=str(project),
        objective="Boot with failing hook",
        config={
            "project_boot": {
                "broken": {
                    "match_paths": [str(project)],
                    "command": [sys.executable, "-c", "import sys; print('bad hook', file=sys.stderr); sys.exit(3)"],
                }
            }
        },
        hermes_home=tmp_path,
    )

    markdown = result.latest_md.read_text(encoding="utf-8")
    assert "Continuity Handoff" in markdown
    assert "Project boot hook 'broken' exited 3" in markdown
    assert "bad hook" in markdown
