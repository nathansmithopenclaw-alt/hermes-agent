# Seamless Hermes Continuity Implementation Plan

> For Stitch/Codex: Build automatic /new handoff continuity so a fresh Hermes CLI session feels like an endless conversation. Preserve the current Stitch context by making this plan self-contained.

Generated: 2026-05-08T09:22:45Z
Primary repo: /Users/titusclaw/.hermes/hermes-agent
Safe implementation worktree target: /Users/titusclaw/.hermes/worktrees/hermes-continuity
Smith Crafts workspace: /Users/titusclaw/smith-crafts

## Goal

Make Hermes support seamless context transitions around compression and /new by automatically writing a continuity capsule before reset/new/compression risk and automatically rehydrating fresh sessions from durable local/project state.

## Current conversation context

Nathan saw:

- "⚠ Compression summary failed: Connection error.. Inserted a fallback context marker."
- "⚠️ Session compressed 3 times — accuracy may degrade. Consider /new to start fresh."

Nathan asked whether /new wipes work. Stitch explained /new clears active conversation context but does not undo files/config/tmux/MCP/memory.

Nathan then asked for a design to automate handoff so a new conversation feels endless. Stitch proposed:

1. Automatic pre-/new handoff capsule.
2. Automatic post-/new boot sequence.
3. `/new --continue`, `/fresh`, or similar continue mode.
4. Selective Memory Kernel integration for Smith Crafts.
5. Fix Memory Kernel boot fragility separately.
6. Continuity service in Hermes Gateway/CLI.
7. Incremental session-close discipline.
8. State verifier on rehydration.
9. Separate user memory, project memory, conversation continuity.
10. Stitch Fresh Boot Protocol.
11. Better CLI UX when compression count >= 2 or summary fails.

Important live finding from Stitch:

- `mcp_smith_crafts_local_memory_boot` and `mcp_smith_crafts_local_memory_current` currently fail because Memory Kernel has a malformed provenance event:
  `evt_20260508045350996_9f333659: provenance.tool_surface is invalid: hermes_agent`
- `mcp_smith_crafts_local_simulate_fresh_boot({mode:"compact"})` works and returned active_session=78.
- `mcp_smith_crafts_local_outstanding_work({kind:"all", limit:10})` works.

Current Hermes repo has unrelated uncommitted changes in main working tree:

- `cli.py`
- `hermes_cli/commands.py`
- `tests/cli/test_cli_loading_indicator.py`

Those changes implement `/reload-mcp now|always|force` behavior. Do not overwrite or depend on them. Build in a separate git worktree from HEAD.

## Desired UX

User can type either:

- `/new --continue`
- `/fresh`
- `/handoff`
- `/continue`

Minimum MVP should include:

1. `/handoff` writes a durable continuity capsule without starting a new session.
2. `/new --continue` writes a capsule before creating a fresh session, then marks the next session for rehydration.
3. New CLI session startup detects a pending/latest continuity capsule and injects or displays a concise rehydration summary.
4. Compression warning text should suggest `/new --continue` rather than plain `/new` after repeated compressions or fallback summary failure.

If full automatic injection into model context is too invasive for MVP, implement a robust local artifact + startup display/append-to-first-user-message path with tests and clear TODO hooks.

## Architecture proposal

Add a small continuity module, likely under `hermes_cli/continuity.py` or `agent/continuity.py`, with no Smith Crafts hard dependency.

Data location:

- Default home: `${HERMES_HOME:-~/.hermes}/continuity/`
- Machine JSON: `latest.json`
- Human Markdown: `latest.md`
- Per-session archive: `sessions/<session_id-or-timestamp>.json`
- Pending marker: `pending_rehydrate.json`

Config knobs:

```yaml
continuity:
  enabled: true
  auto_handoff_on_new: true
  auto_rehydrate_on_start: true
  max_capsule_chars: 12000
  include_recent_messages: false
  project_paths:
    - /Users/titusclaw/smith-crafts
```

Keep defaults conservative if needed, but for Nathan's dedicated workspace seamless mode should be easy to enable.

Capsule JSON shape:

```json
{
  "schema_version": 1,
  "created_at": "ISO8601",
  "agent": "Stitch or profile display",
  "session_id": "current session id if available",
  "cwd": "/path",
  "objective": "short text",
  "recent_actions": [],
  "files_changed": [],
  "configs_changed": [],
  "active_processes": [],
  "open_questions": [],
  "warnings": [],
  "next_best_action": "short text",
  "tool_mcp_state": {
    "mcp_servers_visible": [],
    "tool_count": null
  },
  "project_boot_hint": {
    "smith_crafts": true,
    "recommended_tools": ["simulate_fresh_boot", "outstanding_work"]
  },
  "markdown": "rendered compact handoff"
}
```

## Implementation tasks

### Task 1: Discover exact CLI session reset/new path

Objective: Find where `/new`, `/reset`, compression summaries, and session startup prompt/context assembly live.

Files to inspect:

- `cli.py`
- `run_agent.py`
- `agent/*compression*` or equivalent
- `hermes_cli/commands.py`
- tests under `tests/cli/` and `tests/agent/`

Deliverable: brief notes in code comments or implementation summary; no production behavior yet.

### Task 2: Add continuity capsule writer with tests

Objective: Implement pure functions for creating/writing/loading continuity capsules.

Likely files:

- Create: `hermes_cli/continuity.py` or `agent/continuity.py`
- Create tests: `tests/cli/test_continuity.py`

Requirements:

- Uses Hermes home resolution; do not hardcode `~/.hermes`.
- Writes JSON and Markdown.
- Creates parent directories.
- Truncates large fields to configured max.
- Handles missing session id gracefully.
- Redacts obvious secrets if existing redaction utility is available; otherwise avoid capturing env/secrets entirely.

TDD required:

- Test writes `latest.json`, `latest.md`, and archive.
- Test load latest missing returns None/empty safely.
- Test malformed JSON does not crash startup.

### Task 3: Add `/handoff` slash command

Objective: User can manually generate handoff capsule at any time.

Files:

- Modify `hermes_cli/commands.py` command registry.
- Modify `cli.py` command handler.
- Tests for command behavior.

Behavior:

- `/handoff` writes capsule.
- Prints path to latest Markdown and JSON.
- Does not start a new session.
- Does not use external network.

### Task 4: Add `/new --continue` and/or `/fresh`

Objective: Before starting a fresh session, write continuity capsule and create pending rehydrate marker.

Behavior:

- `/new` existing behavior remains unchanged unless config says auto handoff.
- `/new --continue` writes capsule, sets pending marker, then performs normal new/reset flow.
- `/fresh` may be alias for `/new --continue` if alias architecture supports it.
- If capsule write fails, warn but still allow the new session unless failure is catastrophic.

Tests:

- `/new --continue` calls capsule writer before reset.
- Failure path warns and proceeds or aborts according to existing command conventions.

### Task 5: Add startup/pending rehydrate support

Objective: New session can automatically surface latest capsule.

Options, in descending preference:

A. Inject compact continuity summary into the initial system prompt/context in a bounded section.
B. If system prompt injection is too risky, display it in CLI startup and queue it into next model turn using an internal context marker.
C. If both are invasive, implement loading/display plus TODO hook and tests.

Requirements:

- Bounded size.
- Only loads if `continuity.auto_rehydrate_on_start` is true and pending marker exists, or if user explicitly runs `/continue`.
- Consumes/clears pending marker after successful load, but does not delete latest capsule.
- Malformed capsule cannot break startup.

### Task 6: Improve compression warning UX

Objective: Warning should suggest seamless path.

Change text from plain "Consider /new" to something like:

"Consider `/new --continue` to start fresh with an automatic handoff."

If `/new --continue` not fully implemented, do not advertise it yet; advertise `/handoff` then `/new`.

Tests if warning text is covered.

### Task 7: Smith Crafts boot hook extension point

Objective: Do not hardwire Smith Crafts MCP calls into generic Hermes core, but add a clean extension point.

MVP acceptable:

- Capsule includes `cwd` and project hints.
- Rehydrate summary says: "Project boot checks may be required."
- Optional config `continuity.project_boot_commands` not executed automatically unless safe.

If implementing Smith Crafts-specific hook, keep it config-driven and safe:

```yaml
continuity:
  project_boot:
    smith_crafts:
      match_paths: ["/Users/titusclaw/smith-crafts"]
      instructions: "Call simulate_fresh_boot compact and outstanding_work before project work."
```

Do not directly import Smith Crafts MCP tool names into generic Hermes code unless there is already an extension/plugin mechanism.

### Task 8: Verification

Run focused tests first, then broader relevant tests:

```bash
python -m pytest tests/cli/test_continuity.py -q -o 'addopts='
python -m pytest tests/cli/test_cli_loading_indicator.py -q -o 'addopts='
python -m pytest tests/cli -q -o 'addopts='
```

If full tests are too slow, at least report which tests were run and why.

## Non-goals for MVP

- Do not solve Memory Kernel malformed provenance inside Hermes repo unless this build explicitly moves into Smith Crafts Gateway code.
- Do not restart gateway.
- Do not modify Nathan's live main Hermes working tree directly; use a worktree.
- Do not delete or overwrite existing uncommitted `/reload-mcp` changes.
- Do not capture secrets/env vars in capsules.

## Final deliverable expected from Codex/subagent

- Worktree path used.
- Files changed.
- Exact behavior implemented.
- Tests run and results.
- Any gaps/TODOs.
- Whether changes are committed on a branch.

## Stitch orchestration note

Stitch is intentionally delegating this build to preserve current context and avoid another compaction. The delegate should make the build self-contained and verifiable, then return a concise summary. If context is lost, use this plan as the authoritative handoff.
