"""Claude Code CLI adapter for Hermes' experimental claude_code_cli api_mode.

This is intentionally narrow: it runs ``claude -p`` in JSON mode and returns an
OpenAI ChatCompletion-shaped object so the existing Hermes agent loop can handle
final text responses. v0 does not pass Hermes tool schemas to Claude Code as
tool calls; prior tool messages are flattened into the transcript as text.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from types import SimpleNamespace
from typing import Any


VALID_EFFORTS = {"low", "medium", "high", "xhigh", "max"}
DEFAULT_TIMEOUT_SECONDS = 300.0


class ClaudeCodeCLIError(RuntimeError):
    """Raised when the Claude Code CLI runtime cannot produce a response."""


def discover_claude_binary() -> str:
    """Resolve the Claude Code CLI binary path."""
    override = os.getenv("CLAUDE_CODE_CLI", "").strip()
    if override:
        return override
    found = shutil.which("claude")
    if found:
        return found
    raise ClaudeCodeCLIError(
        "Claude Code CLI binary not found. Set CLAUDE_CODE_CLI or install 'claude'."
    )


def normalize_model(model: str | None) -> str:
    """Map Hermes model IDs to Claude Code CLI model aliases."""
    value = (model or "").strip().lower()
    if not value:
        return "opus"
    if value in {"opus", "claude-opus-4-7", "claude-opus-4.7"}:
        return "opus"
    if value in {"sonnet", "claude-sonnet-4-6", "claude-sonnet-4.6"}:
        return "sonnet"
    if value.startswith("anthropic/"):
        return normalize_model(value.split("/", 1)[1])
    return value


def resolve_effort(reasoning_config: dict[str, Any] | None = None) -> str:
    """Resolve Hermes reasoning_config into Claude Code's --effort value."""
    if isinstance(reasoning_config, dict):
        if reasoning_config.get("enabled") is False:
            return "low"
        raw = str(reasoning_config.get("effort") or "").strip().lower()
        if raw == "minimal":
            return "low"
        if raw in VALID_EFFORTS:
            return raw
    return "high"


def _content_to_text(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        pieces: list[str] = []
        for part in content:
            if isinstance(part, str):
                pieces.append(part)
            elif isinstance(part, dict):
                if isinstance(part.get("text"), str):
                    pieces.append(part["text"])
                elif isinstance(part.get("content"), str):
                    pieces.append(part["content"])
                elif part.get("type") in {"image_url", "input_image"}:
                    pieces.append("[Image content omitted by claude_code_cli v0]")
        return "\n".join(piece for piece in pieces if piece)
    return str(content)


def split_system_and_transcript(messages: list[dict[str, Any]]) -> tuple[str, str]:
    """Flatten OpenAI-style messages into Claude Code system text + stdin text."""
    system_parts: list[str] = []
    transcript_parts: list[str] = []

    for msg in messages or []:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "user").strip().lower()
        text = _content_to_text(msg.get("content")).strip()
        if role == "system":
            if text:
                system_parts.append(text)
            continue
        if role == "assistant":
            label = "Assistant"
        elif role in {"tool", "function"}:
            name = msg.get("name") or msg.get("tool_call_id") or "tool"
            label = f"Tool result ({name})"
        else:
            label = "User"
        if text:
            transcript_parts.append(f"{label}: {text}")

    return "\n\n".join(system_parts).strip(), "\n\n".join(transcript_parts).strip()


def build_argv(
    *,
    claude_bin: str,
    model: str,
    effort: str,
    system_prompt: str = "",
) -> list[str]:
    argv = [
        claude_bin,
        "-p",
        "--model",
        model,
        "--effort",
        effort,
        "--output-format",
        "json",
        "--permission-mode",
        "dontAsk",
        "--no-session-persistence",
        "--tools",
        "",
    ]
    if system_prompt:
        argv.extend(["--system-prompt", system_prompt])
    return argv


def build_kwargs(
    *,
    model: str,
    messages: list[dict[str, Any]],
    reasoning_config: dict[str, Any] | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Build the adapter request dict consumed by create_chat_completion()."""
    system_prompt, prompt_text = split_system_and_transcript(messages)
    return {
        "model": normalize_model(model),
        "messages": messages,
        "system_prompt": system_prompt,
        "prompt_text": prompt_text,
        "effort": resolve_effort(reasoning_config),
        "timeout": float(timeout or DEFAULT_TIMEOUT_SECONDS),
    }


def _extract_content(payload: dict[str, Any]) -> str:
    for key in ("result", "content", "response", "text"):
        value = payload.get(key)
        if isinstance(value, str):
            return value
    message = payload.get("message")
    if isinstance(message, dict):
        content = message.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return _content_to_text(content)
    return ""


def _usage_from_payload(payload: dict[str, Any]) -> SimpleNamespace:
    usage = payload.get("usage")
    if not isinstance(usage, dict):
        usage = {}
    prompt_tokens = int(usage.get("input_tokens") or usage.get("prompt_tokens") or 0)
    completion_tokens = int(
        usage.get("output_tokens") or usage.get("completion_tokens") or 0
    )
    total_tokens = int(usage.get("total_tokens") or (prompt_tokens + completion_tokens))
    return SimpleNamespace(
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=total_tokens,
    )


def response_from_payload(payload: dict[str, Any], *, model: str) -> SimpleNamespace:
    """Convert Claude Code JSON output into an OpenAI ChatCompletion-like object."""
    content = _extract_content(payload)
    if not content:
        raise ClaudeCodeCLIError("Claude Code CLI returned JSON without response text.")

    usage = _usage_from_payload(payload)
    message = SimpleNamespace(content=content, tool_calls=None)
    choice = SimpleNamespace(message=message, finish_reason="stop")
    return SimpleNamespace(
        choices=[choice],
        model=model,
        usage=usage,
        provider_metadata={
            "provider": "claude-code",
            "raw_model_usage": payload.get("modelUsage"),
            "session_id": payload.get("session_id"),
        },
    )


def create_chat_completion(**kwargs: Any) -> SimpleNamespace:
    """Run Claude Code CLI and return an OpenAI-compatible response object."""
    claude_bin = kwargs.get("claude_bin") or discover_claude_binary()
    model = normalize_model(kwargs.get("model"))
    effort = kwargs.get("effort") or resolve_effort(kwargs.get("reasoning_config"))
    system_prompt = str(kwargs.get("system_prompt") or "")
    prompt_text = str(kwargs.get("prompt_text") or "")
    if not prompt_text:
        _system, prompt_text = split_system_and_transcript(kwargs.get("messages") or [])
        if not system_prompt:
            system_prompt = _system
    timeout = float(kwargs.get("timeout") or DEFAULT_TIMEOUT_SECONDS)

    argv = build_argv(
        claude_bin=claude_bin,
        model=model,
        effort=effort,
        system_prompt=system_prompt,
    )
    try:
        completed = subprocess.run(
            argv,
            input=prompt_text,
            text=True,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise TimeoutError(f"Claude Code CLI timed out after {timeout:.0f}s") from exc

    if completed.returncode != 0:
        stderr = (completed.stderr or "").strip()
        stdout = (completed.stdout or "").strip()
        detail = stderr or stdout or f"exit code {completed.returncode}"
        raise ClaudeCodeCLIError(f"Claude Code CLI failed: {detail}")

    try:
        payload = json.loads(completed.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise ClaudeCodeCLIError("Claude Code CLI returned invalid JSON.") from exc
    if not isinstance(payload, dict):
        raise ClaudeCodeCLIError("Claude Code CLI returned non-object JSON.")
    return response_from_payload(payload, model=model)
