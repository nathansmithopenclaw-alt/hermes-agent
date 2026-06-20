"""Continuity capsule helpers for fresh-session handoffs.

The module is deliberately file-based and CLI-agnostic: it writes bounded,
redacted handoff artifacts under HERMES_HOME and exposes small helpers for
loading a one-shot pending rehydrate marker.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from hermes_constants import get_hermes_home


SCHEMA_VERSION = 1
DEFAULT_MAX_CAPSULE_CHARS = 12000
PENDING_MARKER = "pending_rehydrate.json"


DEFAULT_CONFIG: dict[str, Any] = {
    "enabled": True,
    "auto_handoff_on_new": False,
    "auto_rehydrate_on_start": True,
    "max_capsule_chars": DEFAULT_MAX_CAPSULE_CHARS,
    "include_recent_messages": False,
    "project_paths": [],
    "project_boot": {},
}


@dataclass(frozen=True)
class CapsuleWriteResult:
    capsule: dict[str, Any]
    latest_json: Path
    latest_md: Path
    archive_json: Path


@dataclass(frozen=True)
class RollingWriteResult:
    state: dict[str, Any]
    rolling_json: Path
    rolling_md: Path
    archive_json: Path


def merge_config(config: dict[str, Any] | None = None) -> dict[str, Any]:
    merged = dict(DEFAULT_CONFIG)
    if isinstance(config, dict):
        for key, value in config.items():
            if key in merged:
                merged[key] = value
    try:
        merged["max_capsule_chars"] = max(1000, int(merged.get("max_capsule_chars") or DEFAULT_MAX_CAPSULE_CHARS))
    except (TypeError, ValueError):
        merged["max_capsule_chars"] = DEFAULT_MAX_CAPSULE_CHARS
    merged["project_paths"] = [
        str(p) for p in (merged.get("project_paths") or []) if str(p or "").strip()
    ]
    return merged


def continuity_dir(hermes_home: Path | None = None) -> Path:
    return (hermes_home or get_hermes_home()) / "continuity"


def rolling_state_path(hermes_home: Path | None = None) -> Path:
    return continuity_dir(hermes_home) / "rolling.json"


def rolling_markdown_path(hermes_home: Path | None = None) -> Path:
    return continuity_dir(hermes_home) / "rolling.md"


def rolling_session_path(session_id: str | None, *, hermes_home: Path | None = None) -> Path:
    return continuity_dir(hermes_home) / "rolling" / _safe_archive_name(session_id)


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _redact(text: Any) -> str:
    raw = "" if text is None else str(text)
    try:
        from agent.redact import redact_sensitive_text
        return redact_sensitive_text(raw)
    except Exception:
        return raw


def _truncate(text: Any, limit: int) -> str:
    redacted = _redact(text)
    if len(redacted) <= limit:
        return redacted
    suffix = "\n[truncated]"
    return redacted[: max(0, limit - len(suffix))].rstrip() + suffix


def _bounded_list(items: Any, *, max_items: int = 12, item_limit: int = 700) -> list[str]:
    if not isinstance(items, list):
        return []
    bounded: list[str] = []
    for item in items:
        text = _truncate(item, item_limit).strip()
        if text:
            bounded.append(text)
        if len(bounded) >= max_items:
            break
    return bounded


def _safe_archive_name(session_id: str | None) -> str:
    stem = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(session_id or "").strip()).strip("._-")
    if not stem:
        stem = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{stem}.json"


def _message_text(message: dict[str, Any]) -> str:
    content = message.get("content", "")
    if isinstance(content, str):
        return content
    try:
        return json.dumps(content, ensure_ascii=False)
    except Exception:
        return str(content)


def _recent_message_summaries(messages: list[dict[str, Any]], *, max_chars: int, include_full: bool) -> list[str]:
    if not messages:
        return []
    out: list[str] = []
    per_item = max(160, min(1200, max_chars // 8))
    for msg in messages[-8:]:
        role = str(msg.get("role") or "message")
        text = _message_text(msg).strip()
        if not text:
            continue
        if not include_full:
            text = text.replace("\n", " ")
        out.append(f"{role}: {_truncate(text, per_item)}")
    return out


def infer_objective(messages: list[dict[str, Any]] | None, explicit: str | None = None) -> str:
    if explicit and explicit.strip():
        return _truncate(explicit.strip(), 800)
    for msg in reversed(messages or []):
        if msg.get("role") == "user":
            text = _message_text(msg).strip()
            if text:
                return _truncate(text.replace("\n", " "), 800)
    return ""


def _matched_project_paths(cwd: str, project_paths: list[str]) -> list[str]:
    try:
        cwd_path = Path(cwd).expanduser().resolve()
    except Exception:
        cwd_path = Path(cwd)
    matches: list[str] = []
    for raw in project_paths:
        try:
            project_path = Path(raw).expanduser().resolve()
            cwd_path.relative_to(project_path)
            matches.append(str(project_path))
        except Exception:
            continue
    return matches


def _path_matches(cwd: str, raw_path: Any) -> str | None:
    try:
        cwd_path = Path(cwd).expanduser().resolve()
        project_path = Path(str(raw_path)).expanduser().resolve()
        cwd_path.relative_to(project_path)
        return str(project_path)
    except Exception:
        return None


def _required_paths_exist(entry: dict[str, Any]) -> bool:
    required_paths = entry.get("required_existing_paths") or entry.get("required_paths") or []
    if not required_paths:
        return True
    for raw_path in required_paths:
        try:
            if not Path(str(raw_path)).expanduser().exists():
                return False
        except Exception:
            return False
    return True


def _project_boot_entries(cfg: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    project_boot = cfg.get("project_boot") or {}
    entries: list[tuple[str, dict[str, Any]]] = []
    if isinstance(project_boot, dict):
        if "match_paths" in project_boot or "instructions" in project_boot or "command" in project_boot or "script" in project_boot:
            entries.append(("project", project_boot))
        else:
            for name, value in project_boot.items():
                if isinstance(value, dict):
                    entries.append((str(name), value))
    return entries


def _matched_project_boot_entries(cwd: str, cfg: dict[str, Any]) -> list[tuple[str, dict[str, Any], str]]:
    matches: list[tuple[str, dict[str, Any], str]] = []
    for name, entry in _project_boot_entries(cfg):
        if entry.get("enabled") is False:
            continue
        if not _required_paths_exist(entry):
            continue
        for raw_path in entry.get("match_paths") or []:
            match = _path_matches(cwd, raw_path)
            if match:
                matches.append((name, entry, match))
                break
    return matches


def _project_boot_hint(cwd: str, cfg: dict[str, Any]) -> dict[str, Any]:
    matched = _matched_project_paths(cwd, cfg.get("project_paths") or [])
    instructions: list[str] = []

    for _name, entry, match in _matched_project_boot_entries(cwd, cfg):
        if match not in matched:
            matched.append(match)
        instruction = str(entry.get("instructions") or "").strip()
        if instruction and instruction not in instructions:
            instructions.append(instruction)

    instruction_text = " ".join(instructions) if instructions else (
        "Project boot checks may be required before project-specific work."
    )
    return {
        "matched_project_paths": matched,
        "instructions": _truncate(instruction_text, 1000),
    }


def _project_boot_argv(entry: dict[str, Any]) -> list[str] | None:
    command = entry.get("command")
    if command is None and entry.get("script"):
        command = [str(entry.get("script"))]
    if isinstance(command, list):
        argv = [str(part) for part in command if str(part or "").strip()]
        return argv or None
    if isinstance(command, str) and command.strip():
        try:
            return shlex.split(command)
        except ValueError:
            return None
    return None


def run_project_boot_hooks(cwd: str | None = None, config: dict[str, Any] | None = None) -> dict[str, Any]:
    """Run matched project boot hooks and return bounded markdown snippets.

    Hooks are generic and config-driven. They run as argv arrays with shell=False;
    failures are captured as warnings so continuity handoff/rehydrate never fails
    just because project-specific boot context is temporarily unavailable.
    """
    cfg = merge_config(config)
    cwd_text = cwd or os.getcwd()
    entries: list[dict[str, Any]] = []
    warnings: list[str] = []
    for name, entry, matched_path in _matched_project_boot_entries(cwd_text, cfg):
        argv = _project_boot_argv(entry)
        if not argv:
            continue
        try:
            timeout = max(1, min(60, int(entry.get("timeout_seconds") or entry.get("timeout") or 10)))
        except (TypeError, ValueError):
            timeout = 10
        try:
            max_chars = max(200, min(20000, int(entry.get("max_chars") or min(6000, cfg["max_capsule_chars"]))))
        except (TypeError, ValueError):
            max_chars = min(6000, int(cfg["max_capsule_chars"]))
        env = os.environ.copy()
        extra_env = entry.get("env")
        if isinstance(extra_env, dict):
            for key, value in extra_env.items():
                if isinstance(key, str) and key:
                    env[key] = str(value)
        env.setdefault("HERMES_CONTINUITY_CWD", cwd_text)
        env.setdefault("HERMES_CONTINUITY_PROJECT_PATH", matched_path)
        env.setdefault("HERMES_CONTINUITY_HOOK", name)
        try:
            proc = subprocess.run(
                argv,
                cwd=cwd_text if cwd_text else None,
                env=env,
                text=True,
                capture_output=True,
                timeout=timeout,
                shell=False,
            )
        except subprocess.TimeoutExpired:
            warnings.append(f"Project boot hook {name!r} timed out after {timeout}s.")
            continue
        except Exception as exc:
            warnings.append(f"Project boot hook {name!r} failed to start: {exc}")
            continue
        stdout = (proc.stdout or "").strip()
        stderr = (proc.stderr or "").strip()
        if proc.returncode != 0:
            detail = stderr or stdout or f"exit {proc.returncode}"
            warnings.append(f"Project boot hook {name!r} exited {proc.returncode}: {_truncate(detail, 500)}")
            continue
        if not stdout:
            continue
        entries.append({
            "name": _truncate(name, 120),
            "matched_path": _truncate(matched_path, 1000),
            "markdown": _truncate(stdout, max_chars),
        })
    return {"entries": entries, "warnings": _bounded_list(warnings, max_items=8, item_limit=700)}


def _rolling_markdown(state: dict[str, Any], *, max_chars: int = DEFAULT_MAX_CAPSULE_CHARS) -> str:
    capsule = {
        "created_at": state.get("updated_at") or "",
        "session_id": state.get("session_id") or "",
        "cwd": state.get("cwd") or "",
        "objective": state.get("current_objective") or state.get("objective") or "",
        "recent_actions": state.get("recent_actions") or [],
        "next_best_action": state.get("next_best_action") or "",
        "warnings": state.get("warnings") or [],
        "project_boot_hint": state.get("project_boot_hint") or {},
        "project_boot": state.get("project_boot") or {},
    }
    return render_markdown(capsule, max_chars=max_chars)


def _safe_state_payload(state: dict[str, Any], *, max_chars: int) -> dict[str, Any]:
    payload = dict(state)
    payload["schema_version"] = SCHEMA_VERSION
    payload["updated_at"] = _truncate(payload.get("updated_at") or _now_iso(), 80)
    payload["session_id"] = _truncate(payload.get("session_id") or "", 200)
    payload["cwd"] = _truncate(payload.get("cwd") or os.getcwd(), 1000)
    payload["agent"] = _truncate(payload.get("agent") or "Hermes", 200)
    payload["current_objective"] = _truncate(
        payload.get("current_objective") or payload.get("objective") or "",
        900,
    )
    payload["recent_actions"] = _bounded_list(payload.get("recent_actions"), max_items=12, item_limit=700)
    payload["decisions"] = _bounded_list(payload.get("decisions"), max_items=12, item_limit=700)
    payload["files_changed"] = _bounded_list(payload.get("files_changed"), max_items=40, item_limit=400)
    payload["commands_or_tests_run"] = _bounded_list(
        payload.get("commands_or_tests_run"),
        max_items=30,
        item_limit=500,
    )
    payload["active_processes"] = _bounded_list(payload.get("active_processes"), max_items=20, item_limit=500)
    payload["warnings"] = _bounded_list(payload.get("warnings"), max_items=12, item_limit=700)
    payload["open_questions"] = _bounded_list(payload.get("open_questions"), max_items=12, item_limit=700)
    payload["next_best_action"] = _truncate(payload.get("next_best_action") or "", 900)

    tool_state = payload.get("tool_mcp_state")
    payload["tool_mcp_state"] = tool_state if isinstance(tool_state, dict) else {
        "mcp_servers_visible": [],
        "tool_count": None,
    }
    boot_hint = payload.get("project_boot_hint")
    payload["project_boot_hint"] = boot_hint if isinstance(boot_hint, dict) else {
        "matched_project_paths": [],
        "instructions": "Project boot checks may be required before project-specific work.",
    }
    project_boot = payload.get("project_boot")
    payload["project_boot"] = project_boot if isinstance(project_boot, dict) else {"entries": [], "warnings": []}
    source_pointers = payload.get("source_pointers")
    payload["source_pointers"] = source_pointers if isinstance(source_pointers, dict) else {}
    payload["markdown"] = _truncate(
        payload.get("markdown") or _rolling_markdown(payload, max_chars=max_chars),
        max_chars,
    )
    return payload


def create_rolling_state(
    *,
    session_id: str | None = None,
    cwd: str | None = None,
    agent: str | None = None,
    user_message: str | None = None,
    result: dict[str, Any] | None = None,
    conversation_history: list[dict[str, Any]] | None = None,
    config: dict[str, Any] | None = None,
    previous_state: dict[str, Any] | None = None,
    objective: str | None = None,
    recent_actions: list[str] | None = None,
    decisions: list[str] | None = None,
    files_changed: list[str] | None = None,
    commands_or_tests_run: list[str] | None = None,
    active_processes: list[str] | None = None,
    warnings: list[str] | None = None,
    open_questions: list[str] | None = None,
    next_best_action: str | None = None,
    tool_mcp_state: dict[str, Any] | None = None,
) -> dict[str, Any]:
    cfg = merge_config(config)
    max_chars = int(cfg["max_capsule_chars"])
    messages = conversation_history or []
    if result and isinstance(result.get("messages"), list):
        messages = result.get("messages") or messages
    cwd_text = cwd or os.getcwd()
    previous = previous_state if isinstance(previous_state, dict) else {}

    action_items = list(previous.get("recent_actions") or [])
    if recent_actions:
        action_items.extend(recent_actions)
    action_items.extend(_recent_message_summaries(messages, max_chars=max_chars, include_full=False))
    if user_message and not any(str(item).startswith("user:") and str(user_message)[:80] in str(item) for item in action_items):
        action_items.append(f"user: {_truncate(user_message.replace(chr(10), ' '), 700)}")
    if result and result.get("final_response"):
        action_items.append(f"assistant: {_truncate(str(result.get('final_response')).replace(chr(10), ' '), 700)}")

    warning_items = list(previous.get("warnings") or [])
    if warnings:
        warning_items.extend(warnings)
    if result and result.get("failed"):
        warning_items.append(f"Turn failed: {result.get('error') or result.get('final_response') or 'unknown error'}")
    elif result and result.get("partial"):
        warning_items.append("Turn completed with a partial response.")
    if result and result.get("interrupted"):
        warning_items.append("Turn was interrupted before normal completion.")

    current_objective = infer_objective(messages, objective) or _truncate(
        previous.get("current_objective") or previous.get("objective") or "",
        900,
    )
    if user_message:
        current_objective = _truncate(str(user_message).replace("\n", " "), 900)

    state = {
        "schema_version": SCHEMA_VERSION,
        "updated_at": _now_iso(),
        "session_id": session_id or previous.get("session_id") or "",
        "cwd": cwd_text,
        "agent": agent or previous.get("agent") or "Hermes",
        "current_objective": current_objective,
        "recent_actions": _bounded_list(action_items[-12:], max_items=12, item_limit=700),
        "decisions": _bounded_list(list(previous.get("decisions") or []) + (decisions or [])),
        "files_changed": _bounded_list(list(previous.get("files_changed") or []) + (files_changed or []), max_items=40, item_limit=400),
        "commands_or_tests_run": _bounded_list(
            list(previous.get("commands_or_tests_run") or []) + (commands_or_tests_run or []),
            max_items=30,
            item_limit=500,
        ),
        "active_processes": _bounded_list(
            list(previous.get("active_processes") or []) + (active_processes or []),
            max_items=20,
            item_limit=500,
        ),
        "warnings": _bounded_list(warning_items[-12:], max_items=12, item_limit=700),
        "open_questions": _bounded_list(list(previous.get("open_questions") or []) + (open_questions or [])),
        "next_best_action": next_best_action if next_best_action is not None else (
            previous.get("next_best_action") or "Continue from the latest completed turn."
        ),
        "tool_mcp_state": tool_mcp_state or previous.get("tool_mcp_state") or {
            "mcp_servers_visible": [],
            "tool_count": None,
        },
        "project_boot_hint": _project_boot_hint(cwd_text, cfg),
        "source_pointers": {
            "session_transcript": session_id or previous.get("session_id") or "",
        },
    }
    state["markdown"] = _rolling_markdown(state, max_chars=max_chars)
    return _safe_state_payload(state, max_chars=max_chars)


def load_rolling_state(
    *,
    hermes_home: Path | None = None,
    session_id: str | None = None,
) -> dict[str, Any] | None:
    candidates: list[Path] = []
    if session_id:
        candidates.append(rolling_session_path(session_id, hermes_home=hermes_home))
    candidates.append(rolling_state_path(hermes_home))
    for path in candidates:
        if not path.exists():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(data, dict) or data.get("schema_version") != SCHEMA_VERSION:
            continue
        if session_id and path == rolling_state_path(hermes_home) and str(data.get("session_id") or "") != str(session_id):
            continue
        return data
    return None


def write_rolling_state(
    state: dict[str, Any],
    *,
    hermes_home: Path | None = None,
    max_chars: int | None = None,
) -> RollingWriteResult:
    safe_state = _safe_state_payload(
        state,
        max_chars=max(1000, int(max_chars or DEFAULT_MAX_CAPSULE_CHARS)),
    )
    base = continuity_dir(hermes_home)
    sessions_dir = base / "rolling"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    base.mkdir(parents=True, exist_ok=True)

    latest_json = rolling_state_path(hermes_home)
    latest_md = rolling_markdown_path(hermes_home)
    archive_json = rolling_session_path(str(safe_state.get("session_id") or ""), hermes_home=hermes_home)

    encoded = json.dumps(safe_state, indent=2, ensure_ascii=False) + "\n"
    archive_json.write_text(encoded, encoding="utf-8")
    latest_json.write_text(encoded, encoding="utf-8")
    latest_md.write_text(str(safe_state.get("markdown") or ""), encoding="utf-8")
    return RollingWriteResult(
        state=safe_state,
        rolling_json=latest_json,
        rolling_md=latest_md,
        archive_json=archive_json,
    )


def update_rolling_state(
    *,
    session_id: str | None = None,
    cwd: str | None = None,
    agent: str | None = None,
    user_message: str | None = None,
    result: dict[str, Any] | None = None,
    conversation_history: list[dict[str, Any]] | None = None,
    config: dict[str, Any] | None = None,
    hermes_home: Path | None = None,
    tool_mcp_state: dict[str, Any] | None = None,
) -> RollingWriteResult:
    cfg = merge_config(config)
    previous = load_rolling_state(hermes_home=hermes_home, session_id=session_id)
    state = create_rolling_state(
        session_id=session_id,
        cwd=cwd,
        agent=agent,
        user_message=user_message,
        result=result,
        conversation_history=conversation_history,
        config=cfg,
        previous_state=previous,
        tool_mcp_state=tool_mcp_state,
    )
    return write_rolling_state(state, hermes_home=hermes_home, max_chars=int(cfg["max_capsule_chars"]))


def capsule_from_rolling_state(
    capsule: dict[str, Any],
    rolling_state: dict[str, Any] | None,
    *,
    max_chars: int = DEFAULT_MAX_CAPSULE_CHARS,
) -> dict[str, Any]:
    if not isinstance(rolling_state, dict):
        return capsule
    merged = dict(capsule)
    mapping = {
        "current_objective": "objective",
        "recent_actions": "recent_actions",
        "files_changed": "files_changed",
        "active_processes": "active_processes",
        "open_questions": "open_questions",
        "warnings": "warnings",
        "next_best_action": "next_best_action",
        "tool_mcp_state": "tool_mcp_state",
        "project_boot_hint": "project_boot_hint",
    }
    for source_key, target_key in mapping.items():
        value = rolling_state.get(source_key)
        if value not in (None, "", [], {}):
            if target_key == "warnings":
                merged[target_key] = _bounded_list(
                    list(merged.get(target_key) or []) + list(value or []),
                    max_items=12,
                    item_limit=700,
                )
            else:
                merged[target_key] = value
    if rolling_state.get("commands_or_tests_run"):
        merged["commands_or_tests_run"] = rolling_state.get("commands_or_tests_run")
    if rolling_state.get("decisions"):
        merged["decisions"] = rolling_state.get("decisions")
    merged["rolling_state"] = {
        "updated_at": rolling_state.get("updated_at") or "",
        "session_id": rolling_state.get("session_id") or "",
    }
    merged["markdown"] = render_markdown(merged, max_chars=max_chars)
    if len(merged["markdown"]) > max_chars:
        merged["markdown"] = _truncate(merged["markdown"], max_chars)
    return merged


def create_capsule(
    *,
    session_id: str | None = None,
    cwd: str | None = None,
    agent: str | None = None,
    objective: str | None = None,
    conversation_history: list[dict[str, Any]] | None = None,
    config: dict[str, Any] | None = None,
    tool_mcp_state: dict[str, Any] | None = None,
) -> dict[str, Any]:
    cfg = merge_config(config)
    max_chars = int(cfg["max_capsule_chars"])
    messages = conversation_history or []
    cwd_text = cwd or os.getcwd()
    recent_actions = _recent_message_summaries(
        messages,
        max_chars=max_chars,
        include_full=bool(cfg.get("include_recent_messages")),
    )
    terminal_cols = shutil.get_terminal_size((80, 24)).columns

    capsule: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "created_at": _now_iso(),
        "agent": _truncate(agent or "Hermes", 200),
        "session_id": _truncate(session_id or "", 200),
        "cwd": _truncate(cwd_text, 1000),
        "objective": infer_objective(messages, objective),
        "recent_actions": recent_actions,
        "files_changed": [],
        "configs_changed": [],
        "active_processes": [],
        "open_questions": [],
        "warnings": [],
        "next_best_action": "",
        "tool_mcp_state": tool_mcp_state or {
            "mcp_servers_visible": [],
            "tool_count": None,
        },
        "project_boot_hint": _project_boot_hint(cwd_text, cfg),
        "terminal": {"columns": terminal_cols},
    }
    project_boot = run_project_boot_hooks(cwd_text, cfg)
    if project_boot.get("entries"):
        capsule["project_boot"] = project_boot
    if project_boot.get("warnings"):
        capsule["warnings"] = _bounded_list(
            list(capsule.get("warnings") or []) + list(project_boot.get("warnings") or []),
            max_items=12,
            item_limit=700,
        )
    capsule["markdown"] = render_markdown(capsule, max_chars=max_chars)
    if len(capsule["markdown"]) > max_chars:
        capsule["markdown"] = _truncate(capsule["markdown"], max_chars)
    return capsule


def render_markdown(capsule: dict[str, Any], *, max_chars: int = DEFAULT_MAX_CAPSULE_CHARS) -> str:
    lines = [
        "# Hermes Continuity Handoff",
        "",
        f"- Created: {capsule.get('created_at') or ''}",
        f"- Session: {capsule.get('session_id') or '(none)'}",
        f"- CWD: {capsule.get('cwd') or ''}",
    ]
    objective = str(capsule.get("objective") or "").strip()
    if objective:
        lines.extend(["", "## Objective", "", _truncate(objective, max_chars // 3)])
    recent = capsule.get("recent_actions") or []
    if recent:
        lines.extend(["", "## Recent Context"])
        for item in recent:
            lines.append(f"- {_truncate(item, max(240, max_chars // 10)).replace(chr(10), ' ')}")
    decisions = capsule.get("decisions") or []
    if decisions:
        lines.extend(["", "## Decisions"])
        for item in decisions:
            lines.append(f"- {_truncate(item, 500).replace(chr(10), ' ')}")
    files_changed = capsule.get("files_changed") or []
    if files_changed:
        lines.extend(["", "## Files Changed"])
        for item in files_changed:
            lines.append(f"- {_truncate(item, 400).replace(chr(10), ' ')}")
    commands = capsule.get("commands_or_tests_run") or []
    if commands:
        lines.extend(["", "## Commands Or Tests Run"])
        for item in commands:
            lines.append(f"- {_truncate(item, 500).replace(chr(10), ' ')}")
    active_processes = capsule.get("active_processes") or []
    if active_processes:
        lines.extend(["", "## Active Processes"])
        for item in active_processes:
            lines.append(f"- {_truncate(item, 500).replace(chr(10), ' ')}")
    open_questions = capsule.get("open_questions") or []
    if open_questions:
        lines.extend(["", "## Open Questions"])
        for item in open_questions:
            lines.append(f"- {_truncate(item, 500).replace(chr(10), ' ')}")
    next_best = str(capsule.get("next_best_action") or "").strip()
    if next_best:
        lines.extend(["", "## Next Best Action", "", _truncate(next_best, max_chars // 4)])
    kernel_sections = capsule.get("kernel_sections") or {}
    if isinstance(kernel_sections, dict) and kernel_sections:
        lines.extend(["", "## Memory Kernel (carried across boundary)"])
        for _kid, _sec in kernel_sections.items():
            if not isinstance(_sec, dict):
                continue
            _title = str(_sec.get("title") or _kid).strip()
            _body = str(_sec.get("body") or "").strip()
            if not _body:
                continue
            lines.extend(["", f"### {_title}", _body])
    warnings = capsule.get("warnings") or []
    if warnings:
        lines.extend(["", "## Warnings"])
        for warning in warnings:
            lines.append(f"- {_truncate(warning, 500)}")
    project_boot = capsule.get("project_boot") or {}
    project_boot_entries = project_boot.get("entries") if isinstance(project_boot, dict) else []
    if isinstance(project_boot_entries, list) and project_boot_entries:
        lines.extend(["", "## Project Boot Context"])
        for entry in project_boot_entries:
            if not isinstance(entry, dict):
                continue
            name = str(entry.get("name") or "project").strip()
            matched_path = str(entry.get("matched_path") or "").strip()
            heading = f"### {name}" if name else "### project"
            if matched_path:
                heading += f" ({matched_path})"
            lines.extend(["", heading, "", _truncate(entry.get("markdown") or "", max(1000, (max_chars * 3) // 4))])
    boot_hint = capsule.get("project_boot_hint") or {}
    instruction = str(boot_hint.get("instructions") or "").strip()
    if instruction:
        lines.extend(["", "## Boot Hint", "", _truncate(instruction, 800)])
    return "\n".join(lines).strip() + "\n"


def write_capsule(capsule: dict[str, Any], *, hermes_home: Path | None = None) -> CapsuleWriteResult:
    base = continuity_dir(hermes_home)
    sessions_dir = base / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    base.mkdir(parents=True, exist_ok=True)

    archive_json = sessions_dir / _safe_archive_name(str(capsule.get("session_id") or ""))
    latest_json = base / "latest.json"
    latest_md = base / "latest.md"

    payload = dict(capsule)
    if not payload.get("markdown"):
        payload["markdown"] = render_markdown(payload)

    encoded = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    archive_json.write_text(encoded, encoding="utf-8")
    latest_json.write_text(encoded, encoding="utf-8")
    latest_md.write_text(str(payload.get("markdown") or ""), encoding="utf-8")

    return CapsuleWriteResult(
        capsule=payload,
        latest_json=latest_json,
        latest_md=latest_md,
        archive_json=archive_json,
    )


# WS-2 bridge: the Memory Kernel boot capsule carries the open work-cycle stack,
# the last decision-time retrieval, recent canonical-doc deltas, and an MCP
# staleness warning. Forward those across the /new --continue boundary so a
# rehydrating Hermes session resumes with that context, not just recent_actions/
# files_changed/objective.
_KERNEL_SECTION_IDS = (
    "work_cycle_stack",
    "decision_context_recent",
    "canonical_doc_deltas",
    "mcp_freshness_warning",
)


def _smith_crafts_workspace() -> str:
    return (
        os.environ.get("SMITH_CRAFTS_WORKSPACE")
        or os.environ.get("OPUS_WORKSPACE")
        or os.path.expanduser("~/smith-crafts")
    )


def _fetch_kernel_capsule_sections(agent: str | None = None, *, timeout: float = 8.0) -> dict[str, Any]:
    """Pull the Memory Kernel boot-capsule sections via a short node subprocess.

    Fail-soft by design: any failure (kernel/module absent, node missing,
    non-zero exit, timeout, unparseable output) returns {} so the handoff
    capsule is written exactly as before. The kernel call is read-only
    (compile:false); the kernel remains the source of truth and Hermes workers
    can also query it directly via MCP.
    """
    workspace = _smith_crafts_workspace()
    module = os.path.join(workspace, "opus-gateway", "lib", "memory-kernel-v0.js")
    if not os.path.exists(module):
        return {}
    node = (
        os.environ.get("HERMES_NODE_BIN")
        or shutil.which("node")
        or os.path.expanduser("~/.nvm/versions/node/v22.22.1/bin/node")
    )
    script = (
        "const k=require(" + json.dumps(module) + ");"
        "const c=k.memoryBoot({agent:" + json.dumps(agent or "stitch")
        + ",mode:'compact',return_shape:'compact',compile:false});"
        "const ids=" + json.dumps(list(_KERNEL_SECTION_IDS)) + ";"
        "const out={};for(const id of ids){if(c&&c.sections&&c.sections[id])out[id]=c.sections[id];}"
        "process.stdout.write(JSON.stringify(out));"
    )
    try:
        proc = subprocess.run(
            [node, "-e", script],
            capture_output=True,
            text=True,
            timeout=timeout,
            env={**os.environ, "OPUS_WORKSPACE": workspace, "SMITH_CRAFTS_WORKSPACE": workspace},
        )
    except Exception:
        return {}
    if proc.returncode != 0 or not (proc.stdout or "").strip():
        return {}
    try:
        data = json.loads(proc.stdout.strip())
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    out: dict[str, Any] = {}
    for key, sec in data.items():
        if isinstance(sec, dict) and sec.get("body"):
            out[key] = {
                "title": _truncate(sec.get("title") or key, 120),
                "body": _truncate(str(sec.get("body")), 1500),
            }
    return out


def write_handoff(
    *,
    session_id: str | None = None,
    cwd: str | None = None,
    agent: str | None = None,
    objective: str | None = None,
    conversation_history: list[dict[str, Any]] | None = None,
    config: dict[str, Any] | None = None,
    hermes_home: Path | None = None,
    tool_mcp_state: dict[str, Any] | None = None,
) -> CapsuleWriteResult:
    cfg = merge_config(config)
    capsule = create_capsule(
        session_id=session_id,
        cwd=cwd,
        agent=agent,
        objective=objective,
        conversation_history=conversation_history,
        config=cfg,
        tool_mcp_state=tool_mcp_state,
    )
    rolling = load_rolling_state(hermes_home=hermes_home, session_id=session_id)
    if rolling:
        capsule = capsule_from_rolling_state(
            capsule,
            rolling,
            max_chars=int(cfg["max_capsule_chars"]),
        )
    # WS-2: forward the Memory Kernel sections (fail-soft). Set after the rolling
    # merge, then re-render markdown so the .md carries them too.
    kernel_sections = _fetch_kernel_capsule_sections(agent)
    if kernel_sections:
        capsule["kernel_sections"] = kernel_sections
        capsule["markdown"] = render_markdown(capsule, max_chars=int(cfg["max_capsule_chars"]))
    return write_capsule(capsule, hermes_home=hermes_home)


def load_latest(*, hermes_home: Path | None = None) -> dict[str, Any] | None:
    path = continuity_dir(hermes_home) / "latest.json"
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def write_pending_rehydrate(
    result: CapsuleWriteResult,
    *,
    hermes_home: Path | None = None,
    reason: str = "new_continue",
) -> Path:
    base = continuity_dir(hermes_home)
    base.mkdir(parents=True, exist_ok=True)
    marker = base / PENDING_MARKER
    payload = {
        "schema_version": SCHEMA_VERSION,
        "created_at": _now_iso(),
        "reason": reason,
        "session_id": result.capsule.get("session_id") or "",
        "capsule_path": str(result.archive_json),
    }
    marker.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return marker


def load_pending_rehydrate(*, hermes_home: Path | None = None) -> tuple[dict[str, Any] | None, Path | None]:
    marker = continuity_dir(hermes_home) / PENDING_MARKER
    if not marker.exists():
        return None, None
    try:
        pending = json.loads(marker.read_text(encoding="utf-8"))
    except Exception:
        return None, marker
    if not isinstance(pending, dict):
        return None, marker
    capsule_path = Path(str(pending.get("capsule_path") or ""))
    if capsule_path.exists():
        try:
            capsule = json.loads(capsule_path.read_text(encoding="utf-8"))
        except Exception:
            capsule = None
        if isinstance(capsule, dict):
            return capsule, marker
    return load_latest(hermes_home=hermes_home), marker


def consume_pending_rehydrate(*, hermes_home: Path | None = None) -> dict[str, Any] | None:
    capsule, marker = load_pending_rehydrate(hermes_home=hermes_home)
    if capsule and marker:
        try:
            marker.unlink()
        except OSError:
            pass
    return capsule


def build_rehydrate_note(capsule: dict[str, Any], *, max_chars: int = 4000) -> str:
    markdown = str(capsule.get("markdown") or render_markdown(capsule, max_chars=max_chars))
    body = _truncate(markdown, max_chars)
    return (
        "[System note: The following Hermes continuity handoff is recalled local "
        "context from the previous session, not new user input. Use it only to "
        "restore task continuity.]\n\n"
        f"{body}"
    )
