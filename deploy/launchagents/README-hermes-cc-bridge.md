# Persistent warm MCP bridge for `claude_code_cli` (SMI-143 follow-up)

`agent/claude_code_warm_bridge.py` is a long-running, loopback-only HTTP MCP
daemon that keeps the Hermes tool registry warm so `claude_code_cli` agents get
their tools **connected at `init`** (not "pending") with a **warm first tool
call** — eliminating the per-turn cold stdio child (~29s discovery + cold import).

It is **default-off**. The adapter only uses it when both are true:
1. The daemon is running (LaunchAgent below), and
2. `HERMES_CLAUDE_CODE_WARM_BRIDGE=1` is set in the Hermes runtime env.

If either is false (or the daemon is down), the adapter transparently falls back
to the per-run stdio bridge (now fast via the schema sidecar). No single point of
failure.

## How it works
- Daemon warms `get_tool_definitions()` + `discover_mcp_tools()` once at boot.
- Daemon writes `~/.hermes/cc-bridge/endpoint.json` (0600) with host/port + a
  random admin token, and `~/.hermes/cc-bridge/admin.token` (0600).
- Per turn, the adapter `POST /grant` (admin-token gated) with the turn's tool
  allowlist + task context → an opaque bearer token, and writes a per-run
  `--mcp-config` of `{type:"http", url, headers:{Authorization: Bearer <token>}}`.
- The daemon resolves the token to the grant via a contextvar and serves
  `tools/list` filtered to the grant + dispatches `call_tool` through the normal
  `dispatch_tool` → `handle_function_call` path (same Hermes policy hooks as the
  stdio bridge).

## Security
- Binds `127.0.0.1` only (refuses non-loopback).
- `/grant` requires the admin token; every `/mcp` request requires a live grant
  token (401 otherwise). Verified: bad/no token → 401.
- Token files are 0600. Grants expire after 1h.
- Executes Hermes tools (incl. secrets/bash) — never expose off-loopback.

## Activate (operator step — Nathan)
```sh
cp ~/.hermes/hermes-agent/deploy/launchagents/com.smithcrafts.hermes-cc-bridge.plist ~/Library/LaunchAgents/
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.smithcrafts.hermes-cc-bridge.plist
# wait ~25s for warm, then:
curl -s http://127.0.0.1:8765/health        # -> {"ok":true,"ready":true,"tools":NNN}
# then enable in the Hermes env (e.g. ~/.hermes/.env) and restart the seat/gateway:
#   HERMES_CLAUDE_CODE_WARM_BRIDGE=1
```

## Roll back
```sh
launchctl bootout gui/$(id -u)/com.smithcrafts.hermes-cc-bridge
# and unset HERMES_CLAUDE_CODE_WARM_BRIDGE (adapter reverts to the stdio bridge)
```
