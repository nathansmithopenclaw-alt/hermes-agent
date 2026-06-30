"""Persistent warm MCP bridge for the Hermes ``claude_code_cli`` runtime.

The per-turn stdio bridge (``claude_code_runtime_mcp``) must boot a fresh Python
process and (first call) import the whole Hermes dispatch stack — so the MCP
server is still "pending" at Claude Code's ``init`` snapshot and the first tool
call pays a cold import. This daemon removes both costs: it stays running with the
Hermes tool registry already warm, and Claude Code connects to it over
streamable-HTTP (``--mcp-config`` ``{type:"http"}``), which reports
``status:"connected"`` at ``init`` with tools visible immediately.

Per-turn scoping: every agent turn enables a different tool subset (and carries
its own task context for policy). The adapter registers a short-lived *grant*
(``POST /grant``, admin-token gated) and receives an opaque bearer token; the
per-run ``--mcp-config`` carries that token in the ``Authorization`` header. A
tiny ASGI shim resolves the token to the grant and stashes it in a contextvar
that ``list_tools``/``call_tool`` read, so the warm registry is filtered and
dispatched exactly like the stdio bridge (same ``dispatch_tool`` path → same
Hermes policy hooks).

Security: binds 127.0.0.1 only; ``/grant`` requires the admin token (random,
written 0600 at startup); every MCP request requires a live grant token; the
allowlist is re-enforced at dispatch. This is a local, single-user service that
executes Hermes tools — it must never be exposed off-loopback.

Default-off: nothing uses this daemon unless the adapter is explicitly opted in
(``HERMES_CLAUDE_CODE_WARM_BRIDGE=1``); importing this module has no effect.
"""

from __future__ import annotations

import argparse
import logging
import os
import secrets
import stat
import sys
import time
from contextvars import ContextVar
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

SERVER_NAME = "hermes"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
GRANT_TTL_SECONDS = 3600.0  # a grant outlives the longest plan-lane turn
MCP_PATH = "/mcp"


def _hermes_home() -> Path:
    return Path(os.environ.get("HERMES_HOME") or os.path.expanduser("~/.hermes"))


def _bridge_dir() -> Path:
    d = _hermes_home() / "cc-bridge"
    d.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(d, 0o700)
    except OSError:
        pass
    return d


def admin_token_path() -> Path:
    return _bridge_dir() / "admin.token"


def endpoint_path() -> Path:
    """Where the daemon advertises its live host/port + admin token for clients."""
    return _bridge_dir() / "endpoint.json"


def _write_secret_file(path: Path, content: str) -> None:
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(content)
    os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)


# --------------------------------------------------------------------------- #
# Warm registry
# --------------------------------------------------------------------------- #
class WarmRegistry:
    """Holds the Hermes tool schemas, discovered once and kept warm."""

    def __init__(self) -> None:
        self._schemas: dict[str, dict[str, Any]] = {}
        self.ready = False

    def warm(self) -> None:
        from agent.claude_code_runtime_mcp import schema_map_from_schemas

        try:
            from tools.mcp_tool import discover_mcp_tools

            discover_mcp_tools()
        except Exception as exc:  # pragma: no cover - availability varies by env
            logger.warning("warm bridge: MCP discovery skipped/failed: %s", exc)

        from model_tools import get_tool_definitions

        definitions = get_tool_definitions(quiet_mode=True) or []
        self._schemas = schema_map_from_schemas(definitions)
        self.ready = True
        logger.info("warm bridge: registry warmed with %d tools", len(self._schemas))

    def tool_objects(self, allowed: set[str]):
        import mcp.types as types

        tools = []
        for name, spec in sorted(self._schemas.items()):
            if name not in allowed:
                continue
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

    def count(self) -> int:
        return len(self._schemas)


# --------------------------------------------------------------------------- #
# Grant store
# --------------------------------------------------------------------------- #
class Grant:
    __slots__ = ("token", "allowed", "task_id", "user_task", "created")

    def __init__(self, token: str, allowed: set[str], task_id: str | None, user_task: str | None) -> None:
        self.token = token
        self.allowed = allowed
        self.task_id = task_id
        self.user_task = user_task
        self.created = time.monotonic()


class GrantStore:
    def __init__(self, ttl: float = GRANT_TTL_SECONDS) -> None:
        self._grants: dict[str, Grant] = {}
        self._ttl = ttl

    def _prune(self) -> None:
        now = time.monotonic()
        stale = [t for t, g in self._grants.items() if now - g.created > self._ttl]
        for t in stale:
            self._grants.pop(t, None)

    def create(self, allowed: list[str], task_id: str | None, user_task: str | None) -> Grant:
        self._prune()
        token = secrets.token_urlsafe(32)
        grant = Grant(token, set(allowed or []), task_id or None, user_task or None)
        self._grants[token] = grant
        return grant

    def get(self, token: str | None) -> Grant | None:
        if not token:
            return None
        grant = self._grants.get(token)
        if grant is None:
            return None
        if time.monotonic() - grant.created > self._ttl:
            self._grants.pop(token, None)
            return None
        return grant


# --------------------------------------------------------------------------- #
# App
# --------------------------------------------------------------------------- #
_current_grant: ContextVar[Grant | None] = ContextVar("cc_warm_grant", default=None)


def build_app(registry: WarmRegistry, grants: GrantStore, admin_token: str):
    import contextlib

    import anyio
    import mcp.types as types
    from mcp.server.lowlevel import Server
    from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
    from starlette.applications import Starlette
    from starlette.requests import Request
    from starlette.responses import JSONResponse
    from starlette.routing import Mount, Route

    server = Server(SERVER_NAME)

    @server.list_tools()
    async def _list_tools() -> list[Any]:
        grant = _current_grant.get()
        if grant is None:
            return []
        return registry.tool_objects(grant.allowed)

    @server.call_tool(validate_input=True)
    async def _call_tool(name: str, arguments: dict[str, Any]) -> list[Any]:
        from agent.claude_code_runtime_mcp import dispatch_tool

        grant = _current_grant.get()
        if grant is None:
            return types.CallToolResult(
                content=[types.TextContent(type="text", text='{"error":"no active grant"}')],
                isError=True,
            )
        try:
            # dispatch_tool re-checks the allowlist and routes through the normal
            # Hermes dispatcher — run it off the event loop since it is blocking.
            result = await anyio.to_thread.run_sync(
                lambda: dispatch_tool(
                    name,
                    arguments,
                    allowed_tools=list(grant.allowed),
                    task_id=grant.task_id,
                    user_task=grant.user_task,
                )
            )
            return [types.TextContent(type="text", text=result)]
        except Exception as exc:  # pragma: no cover - dispatch failures vary
            logger.exception("warm bridge tool %s failed", name)
            import json

            return types.CallToolResult(
                content=[types.TextContent(type="text", text=json.dumps({"error": str(exc), "tool": name}))],
                isError=True,
            )

    manager = StreamableHTTPSessionManager(app=server, json_response=True, stateless=True)

    async def mcp_asgi(scope, receive, send):
        headers = {k.decode().lower(): v.decode() for k, v in scope.get("headers", [])}
        auth = headers.get("authorization", "")
        token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        grant = grants.get(token)
        if grant is None:
            from starlette.responses import PlainTextResponse

            await PlainTextResponse("invalid or expired grant", status_code=401)(scope, receive, send)
            return
        reset = _current_grant.set(grant)
        try:
            await manager.handle_request(scope, receive, send)
        finally:
            _current_grant.reset(reset)

    async def health(_request: Request) -> JSONResponse:
        return JSONResponse({"ok": True, "ready": registry.ready, "tools": registry.count()})

    async def create_grant(request: Request) -> JSONResponse:
        auth = request.headers.get("authorization", "")
        token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        if not secrets.compare_digest(token, admin_token):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        if not registry.ready:
            return JSONResponse({"error": "registry not warm yet"}, status_code=503)
        body = await request.json()
        allowed = body.get("allowed_tools") or []
        if not isinstance(allowed, list) or not allowed:
            return JSONResponse({"error": "allowed_tools must be a non-empty list"}, status_code=400)
        grant = grants.create(
            [str(a) for a in allowed],
            body.get("task_id"),
            body.get("user_task"),
        )
        return JSONResponse({"token": grant.token, "mcp_path": MCP_PATH})

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        async with manager.run():
            yield

    return Starlette(
        routes=[
            Route("/health", health, methods=["GET"]),
            Route("/grant", create_grant, methods=["POST"]),
            Mount(MCP_PATH, app=mcp_asgi),
        ],
        lifespan=lifespan,
    )


def _warm_loop(registry: WarmRegistry, *, attempts: int = 5, base_delay: float = 5.0) -> None:
    """Warm the registry with retry/backoff; leaves ready=False if it never succeeds."""
    import time

    for i in range(1, attempts + 1):
        try:
            registry.warm()
            return
        except Exception as exc:  # pragma: no cover - failure modes vary by env
            logger.warning("warm bridge: warm attempt %d/%d failed: %s", i, attempts, exc)
            time.sleep(min(base_delay * i, 60.0))
    logger.error(
        "warm bridge: registry never warmed after %d attempts; serving stdio-fallback only",
        attempts,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the Hermes claude_code_cli warm MCP bridge.")
    parser.add_argument("--host", default=os.getenv("HERMES_CC_BRIDGE_HOST", DEFAULT_HOST))
    parser.add_argument("--port", type=int, default=int(os.getenv("HERMES_CC_BRIDGE_PORT", str(DEFAULT_PORT))))
    parser.add_argument("--verbose", "-v", action="store_true")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO if args.verbose else logging.WARNING,
        stream=sys.stderr,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    os.environ.setdefault("HERMES_QUIET", "1")
    os.environ.setdefault("HERMES_REDACT_SECRETS", "true")

    if args.host not in {"127.0.0.1", "localhost", "::1"}:
        sys.stderr.write("warm bridge refuses to bind a non-loopback host.\n")
        return 2

    import uvicorn

    admin_token = secrets.token_urlsafe(32)
    _write_secret_file(admin_token_path(), admin_token)
    import json as _json

    _write_secret_file(
        endpoint_path(),
        _json.dumps({"host": args.host, "port": args.port, "mcp_path": MCP_PATH, "admin_token": admin_token}),
    )

    registry = WarmRegistry()
    grants = GrantStore()
    app = build_app(registry, grants, admin_token)

    # Warm in the background so the port binds immediately. Until the registry is
    # ready, /health reports ready:false and /grant returns 503, so the adapter
    # transparently uses the stdio bridge. A slow warm (e.g. ~20s discovery under
    # heavy system load) or a transient failure therefore never blocks the port
    # or the runtime — it only delays when the warm bridge starts being used.
    import threading

    threading.Thread(target=_warm_loop, args=(registry,), name="cc-bridge-warm", daemon=True).start()

    logger.info("warm bridge listening on http://%s:%d (warming in background)", args.host, args.port)
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")
    return 0


if __name__ == "__main__":
    sys.exit(main())
