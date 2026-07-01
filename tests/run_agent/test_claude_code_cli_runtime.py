from types import SimpleNamespace
from unittest.mock import patch

import pytest

from run_agent import AIAgent


def _make_agent(**kwargs):
    with (
        patch("run_agent.get_tool_definitions", return_value=[]),
        patch("run_agent.check_toolset_requirements", return_value={}),
        patch("run_agent.OpenAI") as openai,
    ):
        agent = AIAgent(
            model=kwargs.pop("model", "claude-opus-4-7"),
            provider=kwargs.pop("provider", "claude-code"),
            api_mode=kwargs.pop("api_mode", None),
            api_key=kwargs.pop("api_key", ""),
            base_url=kwargs.pop("base_url", ""),
            quiet_mode=True,
            skip_context_files=True,
            skip_memory=True,
            **kwargs,
        )
    return agent, openai


def test_init_infers_claude_code_cli_from_provider():
    agent, openai = _make_agent()

    assert agent.provider == "claude-code"
    assert agent.api_mode == "claude_code_cli"
    openai.assert_not_called()


def test_init_routes_claude_code_local_http_base_url_through_anthropic_proxy():
    with patch("agent.anthropic_adapter.build_anthropic_client") as anthropic_client:
        agent, openai = _make_agent(base_url="http://127.0.0.1:8787")

    assert agent.provider == "claude-code"
    assert agent.api_mode == "anthropic_messages"
    assert agent._anthropic_base_url == "http://127.0.0.1:8787"
    assert agent._anthropic_api_key == "claude-code-subscription-proxy"
    anthropic_client.assert_called_once()
    openai.assert_not_called()


def test_build_api_kwargs_for_claude_code_cli():
    agent, _openai = _make_agent(reasoning_config={"effort": "xhigh"})
    agent.tools = [
        {
            "type": "function",
            "function": {
                "name": "read_file",
                "description": "Read file",
                "parameters": {"type": "object", "properties": {}},
            },
        }
    ]

    kwargs = agent._build_api_kwargs(
        [
            {"role": "system", "content": "Be short."},
            {"role": "user", "content": "Say hi"},
        ]
    )

    assert kwargs["model"] == "opus"
    assert kwargs["effort"] == "xhigh"
    assert kwargs["system_prompt"] == "Be short."
    assert kwargs["prompt_text"] == "User: Say hi"
    assert "messages" in kwargs
    assert kwargs["tools"] == agent.tools


def test_interruptible_api_call_uses_adapter_not_openai(monkeypatch):
    agent, openai = _make_agent()

    def fake_create(**kwargs):
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content="adapter-ok", tool_calls=None),
                    finish_reason="stop",
                )
            ],
            model="opus",
            usage=SimpleNamespace(prompt_tokens=1, completion_tokens=2, total_tokens=3),
        )

    monkeypatch.setattr(
        "agent.claude_code_cli_adapter.create_chat_completion",
        fake_create,
    )

    response = agent._interruptible_api_call(
        {
            "model": "opus",
            "messages": [{"role": "user", "content": "Hi"}],
            "prompt_text": "User: Hi",
            "timeout": 5,
        }
    )

    assert response.choices[0].message.content == "adapter-ok"
    openai.assert_not_called()


def test_run_conversation_returns_adapter_content(monkeypatch):
    agent, openai = _make_agent(max_iterations=2)

    def fake_create(**kwargs):
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content="final from claude code", tool_calls=None),
                    finish_reason="stop",
                )
            ],
            model="opus",
            usage=SimpleNamespace(prompt_tokens=1, completion_tokens=4, total_tokens=5),
        )

    monkeypatch.setattr(
        "agent.claude_code_cli_adapter.create_chat_completion",
        fake_create,
    )

    result = agent.run_conversation("hello")

    assert result["final_response"] == "final from claude code"
    assert result["completed"] is True
    openai.assert_not_called()


def test_claude_code_adapter_error_does_not_native_fallback(monkeypatch):
    agent, openai = _make_agent(
        max_iterations=1,
        fallback_model=[{"provider": "anthropic", "model": "claude-opus-4-7"}],
    )

    def fake_create(**kwargs):
        from agent.claude_code_cli_adapter import ClaudeCodeCLIError

        raise ClaudeCodeCLIError("plan lane unavailable")

    monkeypatch.setattr(
        "agent.claude_code_cli_adapter.create_chat_completion",
        fake_create,
    )
    with patch("agent.anthropic_adapter.build_anthropic_client") as anthropic_client:
        with pytest.raises(Exception, match="plan lane unavailable"):
            agent._interruptible_api_call(
                {
                    "model": "opus",
                    "messages": [{"role": "user", "content": "Hi"}],
                    "prompt_text": "User: Hi",
                    "timeout": 5,
                }
            )

    openai.assert_not_called()
    anthropic_client.assert_not_called()


def test_claude_code_runtime_disables_configured_fallback_chain():
    agent, openai = _make_agent(
        max_iterations=1,
        fallback_model=[{"provider": "anthropic", "model": "claude-opus-4-7"}],
    )

    with patch("agent.auxiliary_client.resolve_provider_client") as resolve_provider_client:
        assert agent._try_activate_fallback() is False

    assert getattr(agent, "provider") == "claude-code"
    assert getattr(agent, "api_mode") == "claude_code_cli"
    assert getattr(agent, "model") == "claude-opus-4-7"
    assert getattr(agent, "_fallback_index") == 0
    openai.assert_not_called()
    resolve_provider_client.assert_not_called()


def test_claude_code_subscription_proxy_disables_configured_fallback_chain():
    with patch("agent.anthropic_adapter.build_anthropic_client"):
        agent, openai = _make_agent(
            base_url="http://localhost:8787",
            max_iterations=1,
            fallback_model=[{"provider": "anthropic", "model": "claude-opus-4-7"}],
        )

    with patch("agent.auxiliary_client.resolve_provider_client") as resolve_provider_client:
        assert agent._try_activate_fallback() is False

    assert getattr(agent, "provider") == "claude-code"
    assert getattr(agent, "api_mode") == "anthropic_messages"
    assert getattr(agent, "model") == "claude-opus-4-7"
    assert getattr(agent, "_fallback_index") == 0
    openai.assert_not_called()
    resolve_provider_client.assert_not_called()


def test_switch_model_routes_claude_code_local_http_base_url_through_anthropic_proxy():
    agent, openai = _make_agent()

    with patch("agent.anthropic_adapter.build_anthropic_client") as anthropic_client:
        agent.switch_model(
            "claude-opus-4-8",
            "claude-code",
            base_url="http://127.0.0.1:8787",
        )

    assert agent.provider == "claude-code"
    assert agent.api_mode == "anthropic_messages"
    assert agent.base_url == "http://127.0.0.1:8787"
    assert agent._anthropic_api_key == "claude-code-subscription-proxy"
    anthropic_client.assert_called_once()
    openai.assert_not_called()
