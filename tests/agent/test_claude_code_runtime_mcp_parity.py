import pytest

from agent import claude_code_runtime_mcp


def test_claude_code_mcp_keeps_agent_loop_tools_for_full_hermes_parity():
    tools = [
        {"type": "function", "function": {"name": "read_file", "parameters": {"type": "object"}}},
        {"type": "function", "function": {"name": "delegate_task", "parameters": {"type": "object"}}},
        {"type": "function", "function": {"name": "todo", "parameters": {"type": "object"}}},
        {"type": "function", "function": {"name": "memory", "parameters": {"type": "object"}}},
        {"type": "function", "function": {"name": "session_search", "parameters": {"type": "object"}}},
    ]

    assert claude_code_runtime_mcp.supported_tool_names_from_schemas(tools) == [
        "read_file",
        "delegate_task",
        "todo",
        "memory",
        "session_search",
    ]


def test_claude_code_mcp_dispatch_allows_any_parent_allowed_tool(monkeypatch):
    captured = {}

    def fake_handle(name, arguments, **kwargs):
        captured["name"] = name
        captured["arguments"] = arguments
        captured["kwargs"] = kwargs
        return "ok"

    monkeypatch.setattr("model_tools.handle_function_call", fake_handle)

    result = claude_code_runtime_mcp.dispatch_tool(
        "delegate_task",
        {"goal": "check"},
        allowed_tools=["delegate_task", "read_file"],
        task_id="task-1",
        user_task="parent task",
    )

    assert result == "ok"
    assert captured == {
        "name": "delegate_task",
        "arguments": {"goal": "check"},
        "kwargs": {
            "task_id": "task-1",
            "user_task": "parent task",
            "enabled_tools": ["delegate_task", "read_file"],
        },
    }


def test_claude_code_mcp_still_rejects_tools_not_in_parent_allowlist(monkeypatch):
    monkeypatch.setattr(
        "model_tools.handle_function_call",
        lambda *a, **k: pytest.fail("disallowed tool must not dispatch"),
    )

    with pytest.raises(claude_code_runtime_mcp.RuntimeMCPError):
        claude_code_runtime_mcp.dispatch_tool(
            "terminal",
            {"command": "pwd"},
            allowed_tools=["read_file"],
        )


def test_tools_list_served_from_sidecar_without_live_discovery(tmp_path, monkeypatch):
    """Regression: tools/list must serve from the parent-provided schema sidecar
    instead of running the slow live discovery, so the MCP server connects within
    Claude Code's per-turn startup window (the DesignSync/SendMessage outage)."""
    import json

    schemas = {
        "read_file": {"name": "read_file", "description": "read", "parameters": {"type": "object"}},
        "web_search": {"name": "web_search", "description": "search", "parameters": {"type": "object"}},
    }
    sidecar = tmp_path / "schemas.json"
    sidecar.write_text(json.dumps(schemas), encoding="utf-8")
    monkeypatch.setenv(claude_code_runtime_mcp.SCHEMAS_FILE_ENV, str(sidecar))

    # If the fast path is broken and discovery runs, fail loudly.
    def _boom(*_a, **_k):  # pragma: no cover - only hit on regression
        raise AssertionError("live discovery must NOT run when a schema sidecar is set")

    monkeypatch.setattr("tools.mcp_tool.discover_mcp_tools", _boom)
    monkeypatch.setattr("model_tools.get_tool_definitions", _boom)

    resolved = claude_code_runtime_mcp._schema_by_name(["read_file", "web_search"])
    assert set(resolved) == {"read_file", "web_search"}

    # The allowlist still constrains what the sidecar can expose.
    resolved_one = claude_code_runtime_mcp._schema_by_name(["read_file"])
    assert set(resolved_one) == {"read_file"}

    tools = claude_code_runtime_mcp.build_mcp_tools(["read_file", "web_search"])
    assert sorted(t.name for t in tools) == ["read_file", "web_search"]


def test_sidecar_missing_file_falls_back_to_discovery(tmp_path, monkeypatch):
    """A broken/missing sidecar must degrade to live discovery, not crash."""
    monkeypatch.setenv(
        claude_code_runtime_mcp.SCHEMAS_FILE_ENV, str(tmp_path / "does-not-exist.json")
    )
    monkeypatch.setattr("tools.mcp_tool.discover_mcp_tools", lambda *a, **k: None)
    monkeypatch.setattr(
        "model_tools.get_tool_definitions",
        lambda *a, **k: [
            {"type": "function", "function": {"name": "read_file", "parameters": {"type": "object"}}},
        ],
    )
    resolved = claude_code_runtime_mcp._schema_by_name(["read_file"])
    assert set(resolved) == {"read_file"}
