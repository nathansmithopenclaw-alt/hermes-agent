"""Continuity capsule helpers for fresh-session handoffs.

The module is deliberately file-based and CLI-agnostic: it writes bounded,
redacted handoff artifacts under HERMES_HOME and exposes small helpers for
loading a one-shot pending rehydrate marker.
"""

from __future__ import annotations

import json
import os
import re
import shutil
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
    matched_projects = _matched_project_paths(cwd_text, cfg.get("project_paths") or [])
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
        "project_boot_hint": {
            "matched_project_paths": matched_projects,
            "instructions": "Project boot checks may be required before project-specific work.",
        },
        "terminal": {"columns": terminal_cols},
    }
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
    next_best = str(capsule.get("next_best_action") or "").strip()
    if next_best:
        lines.extend(["", "## Next Best Action", "", _truncate(next_best, max_chars // 4)])
    warnings = capsule.get("warnings") or []
    if warnings:
        lines.extend(["", "## Warnings"])
        for warning in warnings:
            lines.append(f"- {_truncate(warning, 500)}")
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
    capsule = create_capsule(
        session_id=session_id,
        cwd=cwd,
        agent=agent,
        objective=objective,
        conversation_history=conversation_history,
        config=config,
        tool_mcp_state=tool_mcp_state,
    )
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
