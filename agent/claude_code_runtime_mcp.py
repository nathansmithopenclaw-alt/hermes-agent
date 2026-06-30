"""Hermes runtime tools exposed as a strict stdio MCP server for Claude Code.

Claude Code owns the tool loop when Hermes runs through ``claude_code_cli``.
This module gives that loop a narrow, per-turn MCP view of the Hermes tool
registry while keeping dispatch inside Hermes policy hooks.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
from typing import Any, Iterable

logger = logging.getLogger(__name__)

SERVER_NAME = "hermes"


class RuntimeMCPError(RuntimeError):
    """Raised for bridge configuration or dispatch failures."""


def parse_allowed_tools(raw: str | Iterable[str] | None) -> list[str]:
    """Parse comma/space separated tool names into a stable unique list."""
    if raw is None:
        return []
    if isinstance(raw, str):
        parts = raw.replace(",", " ").split()
    else:
        parts = []
        for item in raw:
            parts.extend(str(item).replace(",", " ").split())

    seen: set[str] = set()
    out: list[str] = []
    for part in parts:
        name = part.strip()
        if not name or name in seen:
            continue
        seen.add(name)
        out.append(name)
    return out


def _openai_function(tool_schema: dict[str, Any]) -> dict[str, Any] | None:
    if not isinstance(tool_schema, dict):
        return None
    if tool_schema.get("type") == "function" and isinstance(tool_schema.get("function"), dict):
        return tool_schema["function"]
    if isinstance(tool_schema.get("name"), str):
        return tool_schema
    return None


def supported_tool_names_from_schemas(tools: Iterable[dict[str, Any]] | None) -> list[str]:
    """Return tool names Claude may see, excluding Hermes agent-loop tools."""
    seen: set[str] = set()
    out: list[str] = []
    for tool in tools or []:
        fn = _openai_function(tool)
        if not fn:
            continue
        name = str(fn.get("name") or "").strip()
        if not name or name in seen:
            continue
        seen.add(name)
        out.append(name)
    return out


def mcp_tool_name(tool_name: str, *, server_name: str = SERVER_NAME) -> str:
    return f"mcp__{server_name}__{tool_name}"


def claude_mcp_tool_names(tool_names: Iterable[str], *, server_name: str = SERVER_NAME) -> list[str]:
    return [mcp_tool_name(name, server_name=server_name) for name in tool_names]


# The parent claude_code_cli adapter already holds the exact OpenAI-style schema
# for every allowed tool. It writes them to this sidecar file and points us at it
# so tools/list can be served WITHOUT re-running the full Hermes tool discovery
# (heavy import + external MCP spawn) in this short-lived child. That discovery
# took ~17-29s — long enough that Claude Code's per-turn MCP startup window
# elapsed and the model ran with ZERO Hermes tools (only its always-on built-ins
# survived). See claude_code_cli_adapter.write_runtime_mcp_schemas.
SCHEMAS_FILE_ENV = "HERMES_CLAUDE_CODE_MCP_SCHEMAS_FILE"


def schema_map_from_schemas(tools: Iterable[dict[str, Any]] | None) -> dict[str, dict[str, Any]]:
    """Build {name: openai-function-schema} from OpenAI-style tool schemas."""
    out: dict[str, dict[str, Any]] = {}
    for tool in tools or []:
        fn = _openai_function(tool)
        if not fn:
            continue
        name = str(fn.get("name") or "").strip()
        if name and name not in out:
            out[name] = fn
    return out


def _load_provided_schemas() -> dict[str, dict[str, Any]] | None:
    """Load parent-provided tool schemas from the sidecar file, if configured."""
    path = (os.getenv(SCHEMAS_FILE_ENV) or "").strip()
    if not path:
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as exc:  # pragma: no cover - availability varies by env
        logger.warning(
            "Claude Code runtime MCP schema sidecar unreadable (%s); "
            "falling back to live discovery: %s",
            path,
            exc,
        )
        return None
    if not isinstance(data, dict):
        return None
    out: dict[str, dict[str, Any]] = {}
    for name, fn in data.items():
        if isinstance(fn, dict) and fn.get("name"):
            out[str(name)] = fn
    return out or None


def _schema_by_name(allowed_tools: Iterable[str]) -> dict[str, dict[str, Any]]:
    allowed = set(parse_allowed_tools(allowed_tools))

    # Fast path: serve from the parent-provided sidecar schemas so tools/list is
    # near-instant and the Hermes MCP server connects within Claude Code's
    # per-turn startup window.
    provided = _load_provided_schemas()
    if provided is not None:
        return {name: spec for name, spec in provided.items() if name in allowed}

    # Fallback (no sidecar): discover from the live registry. Runtime MCP runs in
    # a fresh child process, not the parent Hermes CLI process. Built-in tools are
    # registered by model_tools import, but external configured MCP servers (e.g.
    # Smith Crafts local MCP) are discovered by entry points explicitly to avoid
    # slow import-time side effects. Do that same explicit discovery here so
    # Claude Code can call the exact MCP tools visible to the parent profile.
    try:
        from tools.mcp_tool import discover_mcp_tools
        discover_mcp_tools()
    except Exception as exc:  # pragma: no cover - availability varies by env
        logger.warning("Claude Code runtime MCP discovery skipped/failed: %s", exc)

    from model_tools import get_tool_definitions

    definitions = get_tool_definitions(quiet_mode=True) or []
    schemas: dict[str, dict[str, Any]] = {}
    for definition in definitions:
        fn = _openai_function(definition)
        if not fn:
            continue
        name = str(fn.get("name") or "").strip()
        if name in allowed:
            schemas[name] = fn
    return schemas


def build_mcp_tools(allowed_tools: Iterable[str]) -> list[Any]:
    """Convert allowed OpenAI-style Hermes schemas into MCP Tool objects."""
    try:
        import mcp.types as types
    except ImportError as exc:  # pragma: no cover - exercised by CLI startup
        raise RuntimeMCPError(f"mcp package is required for Claude Code tool bridge: {exc}") from exc

    tools = []
    for name, spec in sorted(_schema_by_name(allowed_tools).items()):
        params = spec.get("parameters")
        if not isinstance(params, dict):
            params = {"type": "object", "properties": {}}
        tools.append(
            types.Tool(
                name=name,
                description=spec.get("description") or f"Hermes {name} tool",
                inputSchema=params,
            )
        )
    return tools


def dispatch_tool(
    tool_name: str,
    arguments: dict[str, Any] | None,
    *,
    allowed_tools: Iterable[str],
    task_id: str | None = None,
    user_task: str | None = None,
) -> str:
    """Dispatch one MCP call through Hermes' normal tool dispatcher."""
    allowed = parse_allowed_tools(allowed_tools)
    if tool_name not in allowed:
        raise RuntimeMCPError(f"Tool '{tool_name}' is not allowed in this Claude Code MCP bridge.")

    from model_tools import handle_function_call

    return handle_function_call(
        tool_name,
        arguments or {},
        task_id=task_id,
        user_task=user_task,
        enabled_tools=allowed,
    )


def _prewarm_dispatch_registry() -> None:
    """Warm the heavy dispatch imports in the background.

    tools/list is served from the sidecar schemas, but the first actual tool
    *call* still imports model_tools + discovers external MCP servers (~17-29s
    cold). Warming that here — while the model reads context before its first
    tool call — keeps the first dispatch responsive. Fully guarded: failures only
    log, and discovery writes nothing to our stdout (the JSON-RPC stream).
    """
    try:
        import time as _time

        try:
            _delay = float(os.getenv("HERMES_CLAUDE_CODE_MCP_PREWARM_DELAY", "1.5"))
        except ValueError:
            _delay = 1.5
        if _delay > 0:
            _time.sleep(_delay)

        from tools.mcp_tool import discover_mcp_tools
        try:
            discover_mcp_tools()
        except Exception:  # pragma: no cover - availability varies by env
            pass
        from model_tools import get_tool_definitions
        try:
            get_tool_definitions(quiet_mode=True)
        except Exception:  # pragma: no cover - availability varies by env
            pass
    except Exception as exc:  # pragma: no cover - availability varies by env
        logger.warning("Claude Code runtime MCP prewarm failed: %s", exc)


def create_server(allowed_tools: Iterable[str], *, task_id: str | None = None, user_task: str | None = None) -> Any:
    """Create the low-level MCP server with an immutable allowlist."""
    try:
        from mcp.server import Server
        import mcp.types as types
    except ImportError as exc:  # pragma: no cover - install hint
        raise RuntimeMCPError(f"mcp package is required for Claude Code tool bridge: {exc}") from exc

    allowed = parse_allowed_tools(allowed_tools)
    server = Server(
        SERVER_NAME,
        instructions=(
            "Restricted Hermes runtime tools for Claude Code. Only tools listed "
            "by this MCP server are callable, and all calls are rechecked by Hermes."
        ),
    )

    @server.list_tools()
    async def _list_tools() -> list[Any]:
        return build_mcp_tools(allowed)

    @server.call_tool(validate_input=True)
    async def _call_tool(name: str, arguments: dict[str, Any]) -> list[Any]:
        try:
            result = dispatch_tool(
                name,
                arguments,
                allowed_tools=allowed,
                task_id=task_id,
                user_task=user_task,
            )
            return [types.TextContent(type="text", text=result)]
        except Exception as exc:
            logger.exception("Claude Code MCP tool %s failed closed", name)
            return types.CallToolResult(
                content=[
                    types.TextContent(
                        type="text",
                        text=json.dumps({"error": str(exc), "tool": name}, ensure_ascii=False),
                    )
                ],
                isError=True,
            )

    return server


async def run_stdio_server(allowed_tools: Iterable[str], *, task_id: str | None = None, user_task: str | None = None) -> None:
    from mcp.server.stdio import stdio_server

    server = create_server(allowed_tools, task_id=task_id, user_task=user_task)
    async with stdio_server() as (read_stream, write_stream):
        await server.run(
            read_stream,
            write_stream,
            server.create_initialization_options(),
            raise_exceptions=False,
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the Claude Code Hermes runtime MCP server.")
    parser.add_argument("--allowed-tools", default=os.getenv("HERMES_CLAUDE_CODE_MCP_ALLOWED_TOOLS", ""))
    parser.add_argument("--task-id", default=os.getenv("HERMES_CLAUDE_CODE_MCP_TASK_ID", ""))
    parser.add_argument("--verbose", "-v", action="store_true")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO if args.verbose else logging.WARNING,
        stream=sys.stderr,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    os.environ.setdefault("HERMES_QUIET", "1")
    os.environ.setdefault("HERMES_REDACT_SECRETS", "true")

    allowed = parse_allowed_tools(args.allowed_tools)
    if not allowed:
        sys.stderr.write("Claude Code Hermes runtime MCP server refused empty allowlist.\n")
        return 2

    if (os.getenv("HERMES_CLAUDE_CODE_MCP_PREWARM", "1").strip().lower()
            not in {"0", "false", "no", "off"}):
        import threading

        threading.Thread(
            target=_prewarm_dispatch_registry,
            name="cc-mcp-prewarm",
            daemon=True,
        ).start()

    try:
        asyncio.run(run_stdio_server(allowed, task_id=args.task_id or None, user_task=None))
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        logger.exception("Claude Code Hermes runtime MCP server crashed")
        sys.stderr.write(f"Claude Code Hermes runtime MCP server error: {exc}\n")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
