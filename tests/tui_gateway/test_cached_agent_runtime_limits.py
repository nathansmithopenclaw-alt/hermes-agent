"""Regression tests for Desktop/TUI cached-agent runtime-limit refresh."""

import os
from types import SimpleNamespace

import pytest

from agent.iteration_budget import IterationBudget
import tui_gateway.server as tui_server


def _use_temp_config(monkeypatch, tmp_path, content: str):
    config_path = tmp_path / "config.yaml"
    config_path.write_text(content, encoding="utf-8")
    monkeypatch.setattr(tui_server, "_hermes_home", tmp_path)
    monkeypatch.setattr(tui_server, "_cfg_cache", None)
    monkeypatch.setattr(tui_server, "_cfg_mtime", None)
    monkeypatch.setattr(tui_server, "_cfg_path", None)
    return config_path


def test_cached_agent_refreshes_max_iterations_from_current_config(
    monkeypatch, tmp_path
):
    """A config change must apply on the next turn without rebuilding the session."""
    agent = SimpleNamespace(
        max_iterations=60,
        iteration_budget=IterationBudget(60),
    )
    config_path = _use_temp_config(
        monkeypatch,
        tmp_path,
        "agent:\n  max_turns: 60\n",
    )

    assert tui_server._refresh_agent_runtime_limits(agent) == 60

    initial_stat = config_path.stat()
    config_path.write_text("agent:\n  max_turns: 1000\n", encoding="utf-8")
    os.utime(
        config_path,
        ns=(initial_stat.st_atime_ns, initial_stat.st_mtime_ns + 1_000_000_000),
    )

    refreshed = tui_server._refresh_agent_runtime_limits(agent)

    assert refreshed == 1000
    assert agent.max_iterations == 1000
    # The helper runs at a turn boundary. The active budget is intentionally
    # untouched; agent.turn_context rebuilds it from max_iterations.
    assert agent.iteration_budget.max_total == 60


def test_cached_agent_keeps_last_good_limit_when_config_is_invalid(
    monkeypatch, tmp_path
):
    """A partial or malformed config write must not brick an existing session."""
    agent = SimpleNamespace(
        max_iterations=1000,
        iteration_budget=IterationBudget(1000),
    )
    _use_temp_config(
        monkeypatch,
        tmp_path,
        "agent:\n  max_turns: not-an-integer\n",
    )

    refreshed = tui_server._refresh_agent_runtime_limits(agent)

    assert refreshed == 1000
    assert agent.max_iterations == 1000


def test_removed_max_turns_restores_desktop_default(monkeypatch, tmp_path):
    """Removing an override must match construction from the same config."""
    agent = SimpleNamespace(max_iterations=1000)
    config_path = _use_temp_config(
        monkeypatch,
        tmp_path,
        "agent:\n  max_turns: 1000\n",
    )

    assert tui_server._refresh_agent_runtime_limits(agent) == 1000

    initial_stat = config_path.stat()
    config_path.write_text("agent: {}\n", encoding="utf-8")
    os.utime(
        config_path,
        ns=(initial_stat.st_atime_ns, initial_stat.st_mtime_ns + 1_000_000_000),
    )

    assert tui_server._refresh_agent_runtime_limits(agent) == 90
    assert agent.max_iterations == 90


@pytest.mark.parametrize(
    "content",
    [
        "not-a-mapping\n",
        "[]\n",
        "false\n",
        "0\n",
        "agent: not-a-mapping\n",
        "agent: []\n",
        "agent: false\n",
        "agent: 0\n",
    ],
)
def test_malformed_config_shape_keeps_last_good_limit(
    monkeypatch, tmp_path, content
):
    """Malformed YAML shapes must not brick an otherwise healthy cached session."""
    agent = SimpleNamespace(max_iterations=1000)
    _use_temp_config(monkeypatch, tmp_path, content)
    # Exercise the same cache path used when another Desktop setting reads the
    # malformed file before the next agent turn.
    tui_server._load_cfg()

    assert tui_server._refresh_agent_runtime_limits(agent) == 1000
    assert agent.max_iterations == 1000


def test_non_strict_config_load_normalizes_cached_non_mapping_root(
    monkeypatch, tmp_path
):
    """Legacy callers keep a mapping contract while strict refresh still rejects."""
    _use_temp_config(monkeypatch, tmp_path, "[]\n")
    monkeypatch.setattr(tui_server, "_apply_managed", lambda cfg: cfg)

    assert tui_server._load_cfg() == {}
    with pytest.raises(ValueError, match="config root must be a mapping"):
        tui_server._load_cfg(strict=True)


def test_run_agent_turn_refreshes_limit_before_conversation(monkeypatch, tmp_path):
    """The turn wrapper must expose the refreshed cap to run_conversation."""
    observed = {}

    class FakeAgent:
        max_iterations = 60

        def run_conversation(self, message, **kwargs):
            observed["message"] = message
            observed["kwargs"] = kwargs
            observed["max_iterations"] = self.max_iterations
            return {"final_response": "ok"}

    agent = FakeAgent()
    _use_temp_config(
        monkeypatch,
        tmp_path,
        "agent:\n  max_turns: 1000\n",
    )

    result = tui_server._run_agent_turn(
        agent,
        "continue building",
        {"conversation_history": [], "task_id": "session-1"},
    )

    assert result == {"final_response": "ok"}
    assert observed == {
        "message": "continue building",
        "kwargs": {"conversation_history": [], "task_id": "session-1"},
        "max_iterations": 1000,
    }
