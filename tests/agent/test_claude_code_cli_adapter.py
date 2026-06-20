import json
import subprocess

import pytest

from agent import claude_code_cli_adapter as adapter


def test_model_aliases_map_to_claude_code_names():
    assert adapter.normalize_model("claude-opus-4-7") == "opus"
    assert adapter.normalize_model("anthropic/claude-opus-4.7") == "opus"
    assert adapter.normalize_model("claude-sonnet-4-6") == "sonnet"
    assert adapter.normalize_model("sonnet") == "sonnet"


def test_reasoning_effort_defaults_and_clamps_minimal():
    assert adapter.resolve_effort(None) == "high"
    assert adapter.resolve_effort({"effort": "xhigh"}) == "xhigh"
    assert adapter.resolve_effort({"effort": "minimal"}) == "low"
    assert adapter.resolve_effort({"enabled": False, "effort": "max"}) == "low"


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
    assert "json" in argv
    assert "--tools" in argv
    assert "" in argv
    assert "--system-prompt" in argv
    assert "system text" in argv
    assert "--bare" not in argv


def test_create_chat_completion_invokes_subprocess_without_shell(monkeypatch):
    captured = {}

    def fake_run(argv, **kwargs):
        captured["argv"] = argv
        captured["kwargs"] = kwargs
        return subprocess.CompletedProcess(
            argv,
            0,
            stdout=json.dumps(
                {
                    "result": "HERMES_CLAUDE_CODE_RUNTIME_OK",
                    "usage": {"input_tokens": 3, "output_tokens": 4},
                    "modelUsage": {"claude-opus-4-7": {"requests": 1}},
                }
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
    assert "shell" not in captured["kwargs"]
    assert captured["kwargs"]["timeout"] == 12
    assert response.choices[0].message.content == "HERMES_CLAUDE_CODE_RUNTIME_OK"
    assert response.usage.prompt_tokens == 3
    assert response.usage.completion_tokens == 4


def test_create_chat_completion_rejects_invalid_json(monkeypatch):
    monkeypatch.setattr(adapter, "discover_claude_binary", lambda: "/opt/bin/claude")
    monkeypatch.setattr(
        adapter.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a[0], 0, stdout="not json", stderr=""),
    )

    with pytest.raises(adapter.ClaudeCodeCLIError):
        adapter.create_chat_completion(model="opus", messages=[{"role": "user", "content": "x"}])
