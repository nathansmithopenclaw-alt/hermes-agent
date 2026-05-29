import json
import subprocess

import pytest

from agent import claude_code_cli_adapter as adapter
from agent import claude_code_runtime_mcp


def test_model_aliases_map_to_claude_code_names():
    assert adapter.normalize_model("claude-opus-4-8") == "claude-opus-4-8"
    assert adapter.normalize_model("anthropic/claude-opus-4.8") == "claude-opus-4.8"
    assert adapter.normalize_model("claude-opus-4-7") == "opus"
    assert adapter.normalize_model("anthropic/claude-opus-4.7") == "opus"
    assert adapter.normalize_model("claude-sonnet-4-6") == "sonnet"
    assert adapter.normalize_model("sonnet") == "sonnet"


def test_reasoning_effort_defaults_and_clamps_minimal():
    assert adapter.resolve_effort(None) == "high"
    assert adapter.resolve_effort({"effort": "xhigh"}) == "xhigh"
    assert adapter.resolve_effort({"effort": "minimal"}) == "low"
    assert adapter.resolve_effort({"enabled": False, "effort": "max"}) == "low"


def test_build_kwargs_defaults_claude_code_subprocess_timeout_to_one_hour(monkeypatch):
    monkeypatch.setattr(
        "hermes_cli.timeouts.get_provider_request_timeout",
        lambda provider, model: None,
    )

    kwargs = adapter.build_kwargs(
        model="claude-opus-4-8",
        messages=[{"role": "user", "content": "long task"}],
    )

    assert kwargs["model"] == "claude-opus-4-8"
    assert kwargs["timeout"] == 3600.0


def test_build_kwargs_uses_configured_claude_code_request_timeout(monkeypatch):
    monkeypatch.setattr(
        "hermes_cli.timeouts.get_provider_request_timeout",
        lambda provider, model: 4200.0 if (provider, model) == ("claude-code", "claude-opus-4-8") else None,
    )

    kwargs = adapter.build_kwargs(
        model="claude-opus-4-8",
        messages=[{"role": "user", "content": "long task"}],
    )

    assert kwargs["timeout"] == 4200.0


def test_message_flattening_separates_system_and_tool_result():
    messages = [
        {"role": "system", "content": "Be exact."},
        {"role": "user", "content": "Question"},
        {"role": "assistant", "content": "Working"},
        {"role": "tool", "tool_call_id": "call_1", "content": "42"},
    ]

    system, transcript = adapter.split_system_and_transcript(messages)

    assert system == "Be exact."
    assert "User: Question" in transcript
    assert "Assistant: Working" in transcript
    assert "Tool result (call_1): 42" in transcript


def test_build_argv_uses_stdin_for_prompt_and_optional_system_prompt():
    argv = adapter.build_argv(
        claude_bin="/bin/claude",
        model="opus",
        effort="high",
        system_prompt="system text",
    )

    assert argv[:6] == ["/bin/claude", "-p", "--model", "opus", "--effort", "high"]
    assert "--output-format" in argv
    assert "stream-json" in argv
    assert "--verbose" in argv
    assert "--tools" in argv
    assert "" in argv
    assert "--system-prompt" in argv
    assert "system text" in argv
    assert "--bare" not in argv


def test_build_argv_adds_strict_mcp_args_when_tools_are_visible():
    argv = adapter.build_argv(
        claude_bin="/bin/claude",
        model="opus",
        effort="high",
        mcp_config_path="/tmp/hermes-mcp.json",
        mcp_tool_names=["mcp__hermes__read_file", "mcp__hermes__search_files"],
    )

    visible = "mcp__hermes__read_file,mcp__hermes__search_files"
    assert argv[argv.index("--permission-mode") + 1] == "default"
    assert argv[argv.index("--tools") + 1] == "default"
    assert argv[argv.index("--allowedTools") + 1] == visible
    assert "Bash" in argv[argv.index("--disallowedTools") + 1]
    assert "Read" in argv[argv.index("--disallowedTools") + 1]
    assert argv[argv.index("--mcp-config") + 1] == "/tmp/hermes-mcp.json"
    assert "--strict-mcp-config" in argv
    assert "--bare" not in argv


def test_create_chat_completion_invokes_subprocess_without_shell(monkeypatch):
    captured = {}

    def fake_run(argv, **kwargs):
        captured["argv"] = argv
        captured["kwargs"] = kwargs
        return subprocess.CompletedProcess(
            argv,
            0,
            stdout="\n".join(
                [
                    json.dumps(
                        {
                            "type": "rate_limit_event",
                            "rate_limit_info": {
                                "isUsingOverage": False,
                                "rateLimitType": "five_hour",
                                "status": "allowed",
                            },
                        }
                    ),
                    json.dumps(
                        {
                            "type": "result",
                            "result": "HERMES_CLAUDE_CODE_RUNTIME_OK",
                            "usage": {"input_tokens": 3, "output_tokens": 4},
                            "modelUsage": {"claude-opus-4-7": {"requests": 1}},
                        }
                    ),
                ]
            ),
            stderr="",
        )

    monkeypatch.setattr(adapter, "discover_claude_binary", lambda: "/opt/bin/claude")
    monkeypatch.setattr(adapter.subprocess, "run", fake_run)

    response = adapter.create_chat_completion(
        model="claude-opus-4-7",
        messages=[{"role": "user", "content": "Reply ok"}],
        effort="high",
        timeout=12,
    )

    assert captured["argv"][0] == "/opt/bin/claude"
    assert captured["kwargs"]["input"] == "User: Reply ok"
    assert "Reply ok" not in captured["argv"]
    assert "shell" not in captured["kwargs"]
    assert captured["kwargs"]["timeout"] == 12
    assert response.choices[0].message.content == "HERMES_CLAUDE_CODE_RUNTIME_OK"
    assert response.usage.prompt_tokens == 3
    assert response.usage.completion_tokens == 4


def test_create_chat_completion_generates_strict_mcp_config_for_supported_tools(monkeypatch):
    captured = {}

    def fake_run(argv, **kwargs):
        captured["argv"] = argv
        captured["kwargs"] = kwargs
        config_path = argv[argv.index("--mcp-config") + 1]
        captured["config_path"] = config_path
        with open(config_path, encoding="utf-8") as f:
            captured["config"] = json.load(f)
        return subprocess.CompletedProcess(
            argv,
            0,
            stdout="\n".join(
                [
                    json.dumps(
                        {
                            "type": "rate_limit_event",
                            "rate_limit_info": {"isUsingOverage": False},
                        }
                    ),
                    json.dumps({"type": "result", "result": "tool-ok"}),
                ]
            ),
            stderr="",
        )

    monkeypatch.setattr(adapter, "discover_claude_binary", lambda: "/opt/bin/claude")
    monkeypatch.setattr(adapter.subprocess, "run", fake_run)

    response = adapter.create_chat_completion(
        model="opus",
        messages=[{"role": "user", "content": "use tools"}],
        tools=[
            {
                "type": "function",
                "function": {
                    "name": "read_file",
                    "description": "Read file",
                    "parameters": {"type": "object", "properties": {}},
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "todo",
                    "description": "Agent loop",
                    "parameters": {"type": "object", "properties": {}},
                },
            },
        ],
    )

    visible = "mcp__hermes__read_file,mcp__hermes__todo"
    assert captured["argv"][captured["argv"].index("--permission-mode") + 1] == "default"
    assert captured["argv"][captured["argv"].index("--tools") + 1] == "default"
    assert captured["argv"][captured["argv"].index("--allowedTools") + 1] == visible
    assert "Bash" in captured["argv"][captured["argv"].index("--disallowedTools") + 1]
    assert "--strict-mcp-config" in captured["argv"]
    assert "use tools" not in captured["argv"]
    assert "--bare" not in captured["argv"]
    server = captured["config"]["mcpServers"]["hermes"]
    assert server["args"][-1] == "read_file,todo"
    assert server["args"][:2] == ["-m", "agent.claude_code_runtime_mcp"]
    assert response.choices[0].message.content == "tool-ok"
    assert not adapter.os.path.exists(captured["config_path"])


def test_create_chat_completion_includes_mcp_config_when_only_agent_loop_tools(monkeypatch):
    captured = {}

    def fake_run(argv, **kwargs):
        captured["argv"] = argv
        config_path = argv[argv.index("--mcp-config") + 1]
        with open(config_path, encoding="utf-8") as f:
            captured["config"] = json.load(f)
        return subprocess.CompletedProcess(
            argv,
            0,
            stdout="\n".join(
                [
                    json.dumps(
                        {
                            "type": "rate_limit_event",
                            "rate_limit_info": {"isUsingOverage": False},
                        }
                    ),
                    json.dumps({"type": "result", "result": "no-tools"}),
                ]
            ),
            stderr="",
        )

    monkeypatch.setattr(adapter, "discover_claude_binary", lambda: "/opt/bin/claude")
    monkeypatch.setattr(adapter.subprocess, "run", fake_run)

    adapter.create_chat_completion(
        model="opus",
        messages=[{"role": "user", "content": "x"}],
        tools=[
            {
                "type": "function",
                "function": {
                    "name": "delegate_task",
                    "description": "Agent loop",
                    "parameters": {"type": "object", "properties": {}},
                },
            }
        ],
    )

    assert captured["argv"][captured["argv"].index("--tools") + 1] == "default"
    assert "--mcp-config" in captured["argv"]
    assert captured["argv"][captured["argv"].index("--allowedTools") + 1] == "mcp__hermes__delegate_task"
    server = captured["config"]["mcpServers"]["hermes"]
    assert server["args"][-1] == "delegate_task"


def test_create_chat_completion_fails_closed_on_overage(monkeypatch):
    monkeypatch.setattr(adapter, "discover_claude_binary", lambda: "/opt/bin/claude")
    monkeypatch.setattr(
        adapter.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(
            a[0],
            0,
            stdout="\n".join(
                [
                    json.dumps(
                        {
                            "type": "rate_limit_event",
                            "rate_limit_info": {
                                "isUsingOverage": True,
                                "rateLimitType": "five_hour",
                                "status": "allowed",
                            },
                        }
                    ),
                    json.dumps({"type": "result", "result": "should not return"}),
                ]
            ),
            stderr="",
        ),
    )

    with pytest.raises(adapter.ClaudeCodeCLIError, match="overage"):
        adapter.create_chat_completion(model="opus", messages=[{"role": "user", "content": "x"}])


def test_create_chat_completion_fails_closed_when_rate_event_missing(monkeypatch):
    monkeypatch.setattr(adapter, "discover_claude_binary", lambda: "/opt/bin/claude")
    monkeypatch.setattr(
        adapter.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(
            a[0],
            0,
            stdout=json.dumps({"type": "result", "result": "text without telemetry"}),
            stderr="",
        ),
    )

    with pytest.raises(adapter.ClaudeCodeCLIError, match="rate-limit telemetry"):
        adapter.create_chat_completion(model="opus", messages=[{"role": "user", "content": "x"}])


def test_create_chat_completion_can_disable_missing_rate_event_for_tests(monkeypatch):
    monkeypatch.setattr(adapter, "discover_claude_binary", lambda: "/opt/bin/claude")
    monkeypatch.setattr(
        adapter.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(
            a[0],
            0,
            stdout=json.dumps({"type": "result", "result": "test-only"}),
            stderr="",
        ),
    )

    response = adapter.create_chat_completion(
        model="opus",
        messages=[{"role": "user", "content": "x"}],
        allow_missing_rate_event=True,
    )

    assert response.choices[0].message.content == "test-only"


def test_create_chat_completion_passes_claude_config_dir(monkeypatch):
    captured = {}

    def fake_run(argv, **kwargs):
        captured["kwargs"] = kwargs
        return subprocess.CompletedProcess(
            argv,
            0,
            stdout="\n".join(
                [
                    json.dumps(
                        {
                            "type": "rate_limit_event",
                            "rate_limit_info": {"isUsingOverage": False},
                        }
                    ),
                    json.dumps({"type": "result", "result": "ok"}),
                ]
            ),
            stderr="",
        )

    monkeypatch.setattr(adapter, "discover_claude_binary", lambda: "/opt/bin/claude")
    monkeypatch.setattr(adapter.subprocess, "run", fake_run)

    adapter.create_chat_completion(
        model="opus",
        messages=[{"role": "user", "content": "x"}],
        claude_config_dir="/tmp/claude-config",
    )

    assert captured["kwargs"]["env"]["CLAUDE_CONFIG_DIR"] == "/tmp/claude-config"


def test_create_chat_completion_rejects_invalid_json(monkeypatch):
    monkeypatch.setattr(adapter, "discover_claude_binary", lambda: "/opt/bin/claude")
    monkeypatch.setattr(
        adapter.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a[0], 0, stdout="not json", stderr=""),
    )

    with pytest.raises(adapter.ClaudeCodeCLIError):
        adapter.create_chat_completion(
            model="opus",
            messages=[{"role": "user", "content": "x"}],
            allow_missing_rate_event=True,
        )


def test_runtime_mcp_supported_tool_names_include_agent_loop_tools():
    names = claude_code_runtime_mcp.supported_tool_names_from_schemas(
        [
            {"type": "function", "function": {"name": "read_file"}},
            {"type": "function", "function": {"name": "todo"}},
            {"type": "function", "function": {"name": "memory"}},
        ]
    )

    assert names == ["read_file", "todo", "memory"]


def test_runtime_mcp_dispatch_uses_model_tools_handle_function_call(monkeypatch):
    captured = {}

    def fake_handle(name, args, **kwargs):
        captured["name"] = name
        captured["args"] = args
        captured["kwargs"] = kwargs
        return json.dumps({"ok": True})

    monkeypatch.setattr("model_tools.handle_function_call", fake_handle)
    monkeypatch.setattr(
        "tools.registry.registry.dispatch",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("registry.dispatch used directly")),
    )

    result = claude_code_runtime_mcp.dispatch_tool(
        "read_file",
        {"path": "/tmp/x"},
        allowed_tools=["read_file", "search_files"],
        task_id="task-1",
        user_task="inspect",
    )

    assert json.loads(result) == {"ok": True}
    assert captured["name"] == "read_file"
    assert captured["args"] == {"path": "/tmp/x"}
    assert captured["kwargs"]["task_id"] == "task-1"
    assert captured["kwargs"]["user_task"] == "inspect"
    assert captured["kwargs"]["enabled_tools"] == ["read_file", "search_files"]


def test_runtime_mcp_disallowed_tool_fails_closed():
    with pytest.raises(claude_code_runtime_mcp.RuntimeMCPError, match="not allowed"):
        claude_code_runtime_mcp.dispatch_tool(
            "write_file",
            {"path": "/tmp/x", "content": "bad"},
            allowed_tools=["read_file"],
        )
