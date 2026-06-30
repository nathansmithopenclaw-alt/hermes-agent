"""Claude Code CLI adapter for Hermes' experimental claude_code_cli api_mode.

This is intentionally narrow: it runs ``claude -p`` in stream JSON mode and returns an
OpenAI ChatCompletion-shaped object so the existing Hermes agent loop can handle
final text responses. When Hermes tool schemas are supplied, v1 exposes them to
Claude Code through a strict, per-run stdio MCP bridge; prior tool messages are
flattened into the transcript as text.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
from pathlib import Path
from typing import Any


VALID_EFFORTS = {"low", "medium", "high", "xhigh", "max"}
# Claude Code Opus plan-lane turns can legitimately run far longer than five
# minutes. Keep the adapter's subprocess kill timeout at one hour by default so
# any profile/agent running Opus 4.8 via claude-code is not killed at 300s when
# no profile-local timeout override is present.
DEFAULT_TIMEOUT_SECONDS = 3600.0
TRUE_VALUES = {"1", "true", "yes", "on"}
FALSE_VALUES = {"0", "false", "no", "off"}
CLAUDE_CODE_BUILTIN_DENY_TOOLS = (
    "Task",
    "AskUserQuestion",
    "Bash",
    "CronCreate",
    "CronDelete",
    "CronList",
    "Edit",
    "EnterPlanMode",
    "EnterWorktree",
    "ExitPlanMode",
    "ExitWorktree",
    "Glob",
    "Grep",
    "Monitor",
    "NotebookEdit",
    "PushNotification",
    "Read",
    "RemoteTrigger",
    "ScheduleWakeup",
    "ShareOnboardingGuide",
    "Skill",
    "TaskCreate",
    "TaskGet",
    "TaskList",
    "TaskOutput",
    "TaskStop",
    "TaskUpdate",
    "WebFetch",
    "WebSearch",
    "Write",
)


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
    mcp_config_path: str = "",
    mcp_tool_names: list[str] | None = None,
) -> list[str]:
    has_mcp_tools = bool(mcp_config_path and mcp_tool_names)
    visible_tools = "default" if has_mcp_tools else ""
    allowed_tools = ",".join(mcp_tool_names or [])
    argv = [
        claude_bin,
        "-p",
        "--model",
        model,
        "--effort",
        effort,
        "--output-format",
        "stream-json",
        "--verbose",
        "--permission-mode",
        "default" if has_mcp_tools else "dontAsk",
        "--no-session-persistence",
        "--tools",
        visible_tools,
    ]
    if mcp_config_path and mcp_tool_names:
        argv.extend(
            [
                "--mcp-config",
                mcp_config_path,
                "--strict-mcp-config",
                "--allowedTools",
                allowed_tools,
                "--disallowedTools",
                ",".join(CLAUDE_CODE_BUILTIN_DENY_TOOLS),
            ]
        )
    if system_prompt:
        argv.extend(["--system-prompt", system_prompt])
    return argv


def build_runtime_mcp_entry(allowed_tool_names: list[str], *, schemas_path: str = "") -> dict[str, Any]:
    """Build the Claude Code MCP stdio entry for this Hermes checkout."""
    repo_root = str(Path(__file__).resolve().parent.parent)
    existing_pythonpath = os.environ.get("PYTHONPATH", "")
    pythonpath = repo_root if not existing_pythonpath else os.pathsep.join([repo_root, existing_pythonpath])

    env: dict[str, str] = {
        "HERMES_QUIET": "1",
        "HERMES_REDACT_SECRETS": os.environ.get("HERMES_REDACT_SECRETS", "true"),
        "PYTHONPATH": pythonpath,
    }
    hermes_home = os.environ.get("HERMES_HOME")
    if hermes_home:
        env["HERMES_HOME"] = hermes_home
    # Point the child at the parent-provided schemas so it serves tools/list
    # without re-running the slow full Hermes tool discovery — otherwise the MCP
    # server stays "pending" past Claude Code's startup window and ZERO Hermes
    # tools reach the model.
    if schemas_path:
        env["HERMES_CLAUDE_CODE_MCP_SCHEMAS_FILE"] = schemas_path

    return {
        "command": sys.executable,
        "args": [
            "-m",
            "agent.claude_code_runtime_mcp",
            "--allowed-tools",
            ",".join(allowed_tool_names),
        ],
        "env": env,
    }


def write_runtime_mcp_schemas(allowed_tool_names: list[str], tools: list[dict[str, Any]] | None) -> str:
    """Write the OpenAI-style schemas for the allowed tools to a sidecar file.

    The runtime MCP child reads this instead of re-discovering the full Hermes
    tool registry, so tools/list returns well within Claude Code's per-turn MCP
    startup window. The parent already holds these exact schemas (they are the
    source of the allowlist), so this is ground-truth, not a re-derivation.
    """
    from agent.claude_code_runtime_mcp import schema_map_from_schemas

    allowed = set(allowed_tool_names or [])
    full = schema_map_from_schemas(tools or [])
    payload = {name: spec for name, spec in full.items() if name in allowed}
    fd, path = tempfile.mkstemp(prefix="hermes-claude-code-mcp-schemas-", suffix=".json")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(payload, f)
    return path


def _write_temp_mcp_config(payload: dict[str, Any]) -> str:
    fd, path = tempfile.mkstemp(prefix="hermes-claude-code-mcp-", suffix=".json")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(payload, f)
    return path


def write_runtime_mcp_config(allowed_tool_names: list[str], *, schemas_path: str = "") -> str:
    """Write a per-run Claude MCP config and return its path."""
    payload = {"mcpServers": {"hermes": build_runtime_mcp_entry(allowed_tool_names, schemas_path=schemas_path)}}
    return _write_temp_mcp_config(payload)


def _read_bridge_endpoint() -> dict[str, Any] | None:
    try:
        from agent.claude_code_warm_bridge import endpoint_path

        path = endpoint_path()
        if not path.exists():
            return None
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def build_warm_bridge_config(
    allowed_tool_names: list[str], *, task_id: str | None = None, user_task: str | None = None
) -> dict[str, Any] | None:
    """Return an HTTP mcp-config from the persistent warm bridge, or None.

    Opt-in via HERMES_CLAUDE_CODE_WARM_BRIDGE. Returns None — so the caller falls
    back to the per-run stdio bridge — when the feature is disabled, the daemon is
    down or not yet warm, or grant registration fails. Never raises: the stdio
    path is always a safe fallback.
    """
    if not _env_flag("HERMES_CLAUDE_CODE_WARM_BRIDGE", default=False):
        return None
    endpoint = _read_bridge_endpoint()
    if not endpoint:
        return None
    host = endpoint.get("host") or "127.0.0.1"
    port = int(endpoint.get("port") or 0)
    admin = endpoint.get("admin_token") or ""
    mcp_path = endpoint.get("mcp_path") or "/mcp"
    if not port or not admin:
        return None
    base = f"http://{host}:{port}"

    import urllib.request

    try:
        with urllib.request.urlopen(f"{base}/health", timeout=2) as resp:
            health = json.loads(resp.read().decode("utf-8"))
        if not health.get("ready"):
            return None
        body = json.dumps(
            {"allowed_tools": list(allowed_tool_names), "task_id": task_id, "user_task": user_task}
        ).encode("utf-8")
        req = urllib.request.Request(
            f"{base}/grant",
            data=body,
            method="POST",
            headers={"content-type": "application/json", "authorization": f"Bearer {admin}"},
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            grant = json.loads(resp.read().decode("utf-8"))
        token = grant.get("token")
        if not token:
            return None
    except Exception:
        return None

    return {
        "mcpServers": {
            "hermes": {
                "type": "http",
                "url": f"{base}{mcp_path}",
                "headers": {"Authorization": f"Bearer {token}"},
            }
        }
    }


def build_kwargs(
    *,
    model: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None = None,
    reasoning_config: dict[str, Any] | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Build the adapter request dict consumed by create_chat_completion()."""
    system_prompt, prompt_text = split_system_and_transcript(messages)
    # Honor the configured per-provider/per-model request timeout for the
    # claude-code CLI subprocess kill, mirroring how the non-stream stale
    # watchdog reads providers.<id>.stale_timeout_seconds. Without this the
    # subprocess timeout was hardcoded to DEFAULT_TIMEOUT_SECONDS (300s)
    # regardless of config, causing "Claude Code CLI timed out after 300s"
    # on long high-reasoning turns (S83 2026-05-29). Falls back to the
    # default only when nothing is configured.
    if timeout is None:
        try:
            from hermes_cli.timeouts import get_provider_request_timeout

            timeout = get_provider_request_timeout("claude-code", model)
        except Exception:
            timeout = None
    return {
        "model": normalize_model(model),
        "messages": messages,
        "system_prompt": system_prompt,
        "prompt_text": prompt_text,
        "tools": tools or [],
        "effort": resolve_effort(reasoning_config),
        "timeout": float(timeout or DEFAULT_TIMEOUT_SECONDS),
    }


def _env_flag(name: str, *, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    value = raw.strip().lower()
    if value in TRUE_VALUES:
        return True
    if value in FALSE_VALUES:
        return False
    return default


def _bool_kwarg(kwargs: dict[str, Any], key: str, *, env_name: str, default: bool) -> bool:
    if key in kwargs and kwargs[key] is not None:
        return bool(kwargs[key])
    return _env_flag(env_name, default=default)


def _redacted_excerpt(value: str, *, limit: int = 1200) -> str:
    text = (value or "").strip()
    if len(text) > limit:
        text = text[:limit] + "... [truncated]"
    text = re.sub(r"sk-ant-[A-Za-z0-9._-]+", "sk-ant-[redacted]", text)
    text = re.sub(r"(CLAUDE_CODE_OAUTH_TOKEN=)\S+", r"\1[redacted]", text)
    text = re.sub(r"(ANTHROPIC_API_KEY=)\S+", r"\1[redacted]", text)
    return text


def _is_true(value: Any) -> bool:
    if value is True:
        return True
    if isinstance(value, str):
        return value.strip().lower() in TRUE_VALUES
    return False


def _extract_rate_limit_info(event: dict[str, Any]) -> dict[str, Any] | None:
    """Return Claude Code rate-limit telemetry from known stream shapes."""
    nested = event.get("rate_limit_event")
    if isinstance(nested, dict):
        info = nested.get("rate_limit_info")
        return info if isinstance(info, dict) else nested

    if event.get("type") == "rate_limit_event" or "rate_limit_info" in event:
        info = event.get("rate_limit_info")
        return info if isinstance(info, dict) else event

    return None


def _parse_stream_json(stdout: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Parse Claude Code stream-json JSONL into final payload + rate-limit events."""
    final_payload: dict[str, Any] | None = None
    rate_limit_events: list[dict[str, Any]] = []

    for line_no, line in enumerate((stdout or "").splitlines(), start=1):
        raw = line.strip()
        if not raw:
            continue
        try:
            event = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ClaudeCodeCLIError(
                f"Claude Code CLI returned invalid stream JSON on line {line_no}."
            ) from exc
        if not isinstance(event, dict):
            raise ClaudeCodeCLIError(
                f"Claude Code CLI returned non-object stream JSON on line {line_no}."
            )

        rate_info = _extract_rate_limit_info(event)
        if rate_info is not None:
            rate_limit_events.append(rate_info)

        if _extract_content(event):
            final_payload = event
        elif event.get("type") in {"result", "assistant_message", "message"}:
            final_payload = event

    if final_payload is None:
        raise ClaudeCodeCLIError("Claude Code CLI stream ended without a final response.")

    return final_payload, rate_limit_events


def _parse_cli_output(stdout: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Parse current stream-json output, with legacy single-object JSON tolerated."""
    stripped = (stdout or "").strip()
    if not stripped:
        raise ClaudeCodeCLIError("Claude Code CLI returned empty output.")
    if "\n" in stripped:
        return _parse_stream_json(stripped)

    try:
        payload = json.loads(stripped)
    except json.JSONDecodeError:
        return _parse_stream_json(stripped)
    if not isinstance(payload, dict):
        raise ClaudeCodeCLIError("Claude Code CLI returned non-object JSON.")

    rate_info = _extract_rate_limit_info(payload)
    rate_limit_events = [rate_info] if rate_info is not None else []
    return payload, rate_limit_events


def enforce_plan_lane(
    rate_limit_events: list[dict[str, Any]],
    *,
    require_plan_limits: bool,
    allow_missing_rate_event: bool,
) -> None:
    """Fail closed when Claude Code telemetry is missing or indicates overage."""
    if not require_plan_limits:
        return
    if not rate_limit_events:
        if allow_missing_rate_event:
            return
        raise ClaudeCodeCLIError(
            "Claude Code CLI did not emit rate-limit telemetry; refusing to run "
            "without verified plan-limit accounting."
        )

    for info in rate_limit_events:
        if _is_true(info.get("isUsingOverage")):
            rate_type = info.get("rateLimitType") or info.get("rate_limit_type") or "unknown"
            status = info.get("status") or "unknown"
            raise ClaudeCodeCLIError(
                "Claude Code CLI reports Anthropic overage usage; refusing native "
                f"fallback or extra-usage route. rateLimitType={rate_type}, status={status}"
            )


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
    require_plan_limits = _bool_kwarg(
        kwargs,
        "require_plan_limits",
        env_name="HERMES_CLAUDE_CODE_REQUIRE_PLAN_LIMITS",
        default=True,
    )
    allow_missing_rate_event = _bool_kwarg(
        kwargs,
        "allow_missing_rate_event",
        env_name="HERMES_CLAUDE_CODE_ALLOW_MISSING_RATE_EVENT",
        default=False,
    )
    mcp_config_path = ""
    mcp_schemas_path = ""
    mcp_tool_names: list[str] = []
    allowed_tool_names: list[str] = []
    raw_tools = kwargs.get("tools") or []
    if raw_tools:
        from agent.claude_code_runtime_mcp import (
            claude_mcp_tool_names,
            supported_tool_names_from_schemas,
        )

        allowed_tool_names = supported_tool_names_from_schemas(raw_tools)
        if allowed_tool_names:
            mcp_tool_names = claude_mcp_tool_names(allowed_tool_names)
            # Prefer the persistent warm bridge (connected-at-init, warm dispatch)
            # when enabled and reachable; otherwise fall back to the per-run stdio
            # bridge served from the schema sidecar.
            warm_cfg = build_warm_bridge_config(allowed_tool_names)
            if warm_cfg is not None:
                mcp_config_path = _write_temp_mcp_config(warm_cfg)
            else:
                mcp_schemas_path = write_runtime_mcp_schemas(allowed_tool_names, raw_tools)
                mcp_config_path = write_runtime_mcp_config(allowed_tool_names, schemas_path=mcp_schemas_path)

    argv = build_argv(
        claude_bin=claude_bin,
        model=model,
        effort=effort,
        system_prompt=system_prompt,
        mcp_config_path=mcp_config_path,
        mcp_tool_names=mcp_tool_names,
    )
    claude_config_dir = str(kwargs.get("claude_config_dir") or os.getenv("CLAUDE_CONFIG_DIR") or "").strip()
    # The claude CLI authenticates natively via its own Max-plan OAuth and must
    # reach api.anthropic.com directly. The Hermes runtime exports ANTHROPIC_BASE_URL
    # (the claude-sub-proxy at :8787) + ANTHROPIC_* keys for the *anthropic* provider;
    # if the spawned claude subprocess inherits them it redirects its OWN API calls
    # into the proxy and 404s on every model (apiKeySource=none -> "model may not
    # exist or you may not have access"). Strip them so claude uses native
    # subscription auth, which also preserves the plan-lane / no-overage invariant.
    env = os.environ.copy()
    for _redirect_var in (
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_TOKEN",
        "ANTHROPIC_AUTH_TOKEN",
    ):
        env.pop(_redirect_var, None)
    if claude_config_dir:
        env["CLAUDE_CONFIG_DIR"] = claude_config_dir
    try:
        completed = subprocess.run(
            argv,
            input=prompt_text,
            text=True,
            capture_output=True,
            timeout=timeout,
            check=False,
            env=env,
        )
    except subprocess.TimeoutExpired as exc:
        raise TimeoutError(f"Claude Code CLI timed out after {timeout:.0f}s") from exc
    finally:
        for _tmp in (mcp_config_path, mcp_schemas_path):
            if _tmp:
                try:
                    os.unlink(_tmp)
                except OSError:
                    pass

    if completed.returncode != 0:
        stderr = _redacted_excerpt(completed.stderr or "")
        stdout = _redacted_excerpt(completed.stdout or "")
        detail = stderr or stdout or f"exit code {completed.returncode}"
        raise ClaudeCodeCLIError(f"Claude Code CLI failed: {detail}")

    payload, rate_limit_events = _parse_cli_output(completed.stdout or "")
    enforce_plan_lane(
        rate_limit_events,
        require_plan_limits=require_plan_limits,
        allow_missing_rate_event=allow_missing_rate_event,
    )
    return response_from_payload(payload, model=model)
