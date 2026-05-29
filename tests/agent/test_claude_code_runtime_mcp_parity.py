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
