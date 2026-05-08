# Hermes Seamless Continuity Phase 2: Rolling Write Journal

Generated: 2026-05-08T10:24:49Z
Primary repo: /Users/titusclaw/.hermes/hermes-agent
Recommended isolated worktree: /Users/titusclaw/.hermes/worktrees/hermes-rolling-continuity
Smith Crafts workspace: /Users/titusclaw/smith-crafts

## Why this task exists

Nathan tested the new Hermes `/new --continue` continuity feature. The mechanism works: it writes `latest.json`, `latest.md`, `pending_rehydrate.json`, consumes the pending marker, and injects a system-note handoff into the next model turn. However, the first real capsule was sparse because it depended mostly on current in-memory conversation history at handoff time. It contained only a boot hint and no useful task state.

Nathan and Stitch discussed an Opus-style rolling write process: durable state is updated throughout the conversation so compaction or late-session context loss does not make the final handoff sparse. Opus recovers well because it has rolling session logs / memory discipline. Hermes continuity currently has explicit handoff, not continuous rolling continuity journaling.

Build Phase 2 to add a generic, file-backed rolling continuity journal for Hermes CLI. Keep Smith Crafts specifics as config/project hints only; do not hardwire Smith Crafts MCP tools into generic Hermes core.

## Current implemented Phase 1 state

Commit in live main: `25c1da411 feat: add seamless session continuity handoff`.

Existing files/features:

- `hermes_cli/continuity.py`
  - `write_handoff(...)`
  - `create_capsule(...)`
  - `write_capsule(...)`
  - `load_latest(...)`
  - `write_pending_rehydrate(...)`
  - `consume_pending_rehydrate(...)`
  - `build_rehydrate_note(...)`
- `cli.py`
  - `/handoff`
  - `/continue`
  - `/new --continue`
  - `/fresh`
  - startup pending rehydrate consumption
  - one-shot `_pending_continuity_note` injection into the next model turn
- `tests/cli/test_continuity.py`
- Known prior verification:
  - `tests/cli/test_continuity.py`: 8 passed
  - `tests/cli/test_cli_loading_indicator.py`: 4 passed
  - `tests/cli`: 637 passed

Current config at `/Users/titusclaw/.hermes/config.yaml` has no explicit `continuity:` section, so code defaults apply:

```yaml
continuity:
  enabled: true
  auto_handoff_on_new: false
  auto_rehydrate_on_start: true
  max_capsule_chars: 12000
  include_recent_messages: false
  project_paths: []
  project_boot: {}
```

## Goal

Implement rolling continuity state so `/handoff`, `/new --continue`, and `/fresh` can produce a rich capsule even after compaction or sparse in-memory history.

## Desired behavior

1. Hermes maintains a best-effort rolling state file during the session:
   - `${HERMES_HOME}/continuity/rolling.json`
   - `${HERMES_HOME}/continuity/rolling.md`
   - optional archive/session-specific file: `${HERMES_HOME}/continuity/rolling/<session_id>.json`

2. Rolling state is updated after each completed user/assistant turn, or at another safe post-turn point where final response, tool calls, and conversation history are available.

3. Rolling write must be best-effort:
   - failures log warnings but never break chat
   - never capture environment variables or secrets
   - use existing redaction utility where possible
   - bounded output; do not let files grow unbounded

4. `/handoff` and `/new --continue` should prefer rolling state over raw in-memory conversation history:
   - if rolling state exists for the current session, merge it into the capsule as primary truth
   - include recent in-memory messages as supplemental context if available
   - if rolling state is missing, keep existing Phase 1 behavior

5. Add tests that reproduce the observed failure mode:
   - current conversation history is empty/sparse/compacted
   - rolling state contains objective/recent actions/next best action
   - `/new --continue` still produces a rich handoff
   - pending marker is consumed
   - next model turn receives rich note

## Suggested rolling JSON schema

Keep schema small and generic. Suggested shape:

```json
{
  "schema_version": 1,
  "updated_at": "ISO8601",
  "session_id": "current session id",
  "cwd": "/path",
  "agent": "Hermes",
  "current_objective": "short bounded objective",
  "recent_actions": ["bounded bullet strings"],
  "decisions": ["bounded bullet strings"],
  "files_changed": ["relative/or absolute paths if safely known"],
  "commands_or_tests_run": ["bounded strings"],
  "active_processes": ["bounded strings if safely known"],
  "warnings": ["bounded strings"],
  "open_questions": ["bounded strings"],
  "next_best_action": "short bounded next action",
  "tool_mcp_state": {
    "mcp_servers_visible": [],
    "tool_count": null
  },
  "project_boot_hint": {
    "matched_project_paths": [],
    "instructions": "Project boot checks may be required before project-specific work."
  },
  "source_pointers": {
    "session_transcript": "session id or path if available"
  },
  "markdown": "rendered concise handoff"
}
```

Do not overfit the schema in v1. If high-confidence extraction of files/commands is hard, start with objective, recent_actions, warnings, open_questions, next_best_action, cwd, session_id, tool_count, project hint.

## Implementation guidance

### 1. Extend `hermes_cli/continuity.py`

Add pure helpers with tests:

- `rolling_state_path(hermes_home=None) -> Path`
- `rolling_markdown_path(hermes_home=None) -> Path`
- `create_rolling_state(...) -> dict`
- `load_rolling_state(hermes_home=None, session_id=None) -> dict | None`
- `write_rolling_state(state, hermes_home=None) -> Path/result`
- `update_rolling_state(...) -> result`
- `capsule_from_rolling_state(...)` or merge helper used by `create_capsule(...)`

Keep helpers CLI-agnostic and unit-testable.

### 2. Wire CLI post-turn update

Inspect `cli.py` around the main `run_conversation` result handling. Add a method like:

```python
def _update_rolling_continuity(self, *, user_message: str, result: dict | None = None) -> None:
    ...
```

Call it after a completed assistant turn when `conversation_history` has been updated or the final response is available. If the exact placement is tricky, choose the lowest-risk post-result location and document it.

Do not call LLMs for summarization in this phase unless there is already a safe auxiliary summarization path. Prefer deterministic extraction from recent messages and known result fields.

### 3. Make handoff prefer rolling state

Modify `_write_continuity_handoff()` / `write_handoff()` path so:

- load rolling state for current session if present
- merge into capsule fields:
  - objective/current_objective
  - recent_actions
  - files_changed
  - configs_changed if implemented
  - active_processes
  - open_questions
  - warnings
  - next_best_action
  - project_boot_hint
- re-render markdown
- preserve Phase 1 behavior if rolling state absent/malformed

### 4. Project hints / config

Do not automatically edit Nathan's live config unless explicitly asked. But support existing config keys:

```yaml
continuity:
  project_paths:
    - /Users/titusclaw/smith-crafts
  project_boot:
    smith_crafts:
      match_paths:
        - /Users/titusclaw/smith-crafts
      instructions: "Call simulate_fresh_boot compact and outstanding_work before Smith Crafts project work."
```

If this is easier as generic `project_boot` logic, implement generic matching. Do not import Smith Crafts MCP names.

### 5. Tests

At minimum add/extend tests in `tests/cli/test_continuity.py`:

- rolling state write/read roundtrip
- malformed rolling state returns None safely
- rolling state is bounded/redacted
- capsule creation merges rolling state and renders objective/recent context
- `/handoff` writes rich capsule from rolling state even when `conversation_history=[]`
- `/new --continue` writes rich pending capsule from rolling state even with sparse history
- startup/manual `/continue` behavior remains unchanged

Run:

```bash
PY=/Users/titusclaw/.hermes/hermes-agent/venv/bin/python
$PY -m py_compile hermes_cli/continuity.py cli.py hermes_cli/commands.py hermes_cli/config.py
$PY -m pytest tests/cli/test_continuity.py -q -o 'addopts='
$PY -m pytest tests/cli/test_cli_loading_indicator.py -q -o 'addopts='
$PY -m pytest tests/cli -q -o 'addopts='
```

If full `tests/cli` is too slow, still run focused tests and report exactly what was skipped.

## Non-goals

- Do not hardwire Smith Crafts MCP calls into Hermes core.
- Do not solve Memory Kernel provenance issues in this Hermes repo.
- Do not restart Hermes gateway.
- Do not change model/provider config.
- Do not capture secrets, env vars, raw auth tokens, or huge transcripts.
- Do not make rolling writes fatal to normal chat.

## Worktree / safety instructions

Use an isolated git worktree, not the live checkout:

```bash
git -C /Users/titusclaw/.hermes/hermes-agent worktree add -B feature/rolling-continuity /Users/titusclaw/.hermes/worktrees/hermes-rolling-continuity HEAD
```

Implement and test there. Commit only in the worktree if tests pass. Do not cherry-pick into live main unless Stitch/Nathan explicitly asks after review.

## Final deliverable expected

Return a concise report containing:

- worktree path
- branch/commit hash if committed
- files changed
- behavior implemented
- tests run with exact pass/fail counts
- known gaps/TODOs
- whether live main was untouched

## Context for Codex

Nathan approved this recommended order:

1. Implement rolling continuity writer in Hermes.
2. Wire it into CLI after each completed turn.
3. Make `/handoff` and `/new --continue` prefer rolling state.
4. Add config/project-path support if needed but do not edit live config.
5. Run focused tests.
6. Run broader CLI tests.
7. Let Stitch/Nathan verify `/new --continue` again.

Stitch is delegating this to Codex specifically to preserve Stitch's current context window while Codex performs the implementation in isolation.
