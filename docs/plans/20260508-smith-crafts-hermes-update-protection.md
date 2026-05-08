# Smith Crafts Hermes Update Protection

## Background

Nathan asked: "How do we prevent future Hermes updates from breaking things that we have built and deployed in the previous session?"

Recent incident:

- Phase 1/2 continuity work was implemented in local worktrees:
  - `/Users/titusclaw/.hermes/worktrees/hermes-continuity`
  - `/Users/titusclaw/.hermes/worktrees/hermes-rolling-continuity`
- Rolling continuity is committed in worktree branch `feature/rolling-continuity` at commit `50710a6b9 feat: add rolling continuity journal` after `25c1da411 feat: add seamless session continuity handoff`.
- Live install is `/Users/titusclaw/.hermes/hermes-agent`.
- A later `hermes update` reset the live install back to upstream `main` (`81928f03a`), removing the deployed continuity files from live source.
- Evidence: live import `import hermes_cli.continuity` fails because `/Users/titusclaw/.hermes/hermes-agent/hermes_cli/continuity.py` is missing, while the worktree has it.
- `~/.hermes/continuity/rolling.json` exists but is stale from a prior pre-update run.

We need Codex to build durable protection so future updates do not silently delete Smith Crafts local deployed changes.

## Goal

Implement a robust Hermes local-patch/update protection workflow in this worktree so that:

1. Hermes can track required local Smith Crafts patches/features.
2. Updating upstream does not silently reset or erase local deployed patches.
3. There is a safe update command/path that rebases or merges upstream onto a protected local live branch, runs verification, and refuses deployment if expected local features disappear.
4. There are tests and docs so future agents know the workflow.

## Constraints

- Work in this isolated worktree only:
  `/Users/titusclaw/.hermes/worktrees/hermes-update-protection`
- Do not mutate `/Users/titusclaw/.hermes/hermes-agent` live checkout unless the user/Stitch later explicitly deploys after review.
- Do not restart Hermes/gateway from Codex unless explicitly necessary for tests; prefer unit tests and CLI dry-runs.
- Preserve upstream compatibility. This should be suitable as a local feature and possibly upstreamable.
- Avoid commands that destructively wipe working trees. If cleanup is needed, explain instead of running dangerous commands.

## Desired Design

Please inspect the current Hermes update implementation first. Find where `hermes update` is implemented and how it handles divergent local history/snapshots.

Then implement one of these, choosing the least invasive robust option:

### Option A: Extend `hermes update` with local patch protection

Add configuration/manifest support so update detects local protected patches and refuses hard reset unless explicitly forced.

### Option B: Add a dedicated Smith/local update command

Example command names could be:

- `hermes update --preserve-local`
- `hermes update --local-branch smith-crafts/live`
- `hermes local-update`
- `hermes patch-stack ...`

Prefer fitting into existing CLI patterns rather than inventing a large subsystem.

## Required Capabilities

### 1. Local patch manifest

Add support for a manifest file outside or inside the repo. Prefer a path under `HERMES_HOME` or config-driven default, e.g.:

- `~/.hermes/local-patches.yaml`
- `~/.hermes/update-protection.yaml`

Manifest should be able to declare required features/checks, e.g.:

```yaml
protected_branch: smith-crafts/live
upstream_branch: origin/main
required_commits:
  - 25c1da411
  - 50710a6b9
required_files:
  - hermes_cli/continuity.py
required_imports:
  - hermes_cli.continuity
required_commands:
  - handoff
  - fresh
  - continue
required_tests:
  - tests/cli/test_continuity.py
  - tests/agent/test_context_compressor_summary_continuity.py
```

The exact schema can differ, but it must handle:

- required files
- required imports
- required tests or shell checks
- expected local branch
- upstream branch/base
- optional required commits/patch refs

Include an example manifest for Smith Crafts in docs or templates, but do not put Nathan-specific absolute paths into upstream default behavior except in local docs/examples.

### 2. Pre-update guard

Before an update that might hard reset or discard local commits:

- Detect dirty working tree.
- Detect local commits ahead of upstream.
- Detect divergent history.
- Detect whether current branch is the protected branch.
- Detect manifest checks that currently pass before update.
- Create/report snapshot metadata.

If protected local state exists, default behavior should refuse destructive reset and instruct user to use the protected workflow or pass an explicit force flag.

### 3. Protected update workflow

Implement a workflow equivalent to:

```bash
git fetch origin
git checkout smith-crafts/live
git rebase origin/main   # or merge, choose based on config/default
run manifest checks
```

It should:

- Preserve local commits.
- Fail safely on conflicts.
- Run required verification checks after merge/rebase.
- Produce a concise terminal summary.
- Not restart gateway automatically unless existing update behavior already does and checks have passed.

### 4. Post-update verification

Implement/check:

- file existence checks
- Python import checks using the active venv/interpreter
- command registry checks for slash commands, if configured
- pytest checks, if configured
- arbitrary shell checks only if already consistent with Hermes security model; if added, document risk and keep disabled by default

For our incident, a post-update verification would have caught:

```bash
python -c 'import hermes_cli.continuity'
```

### 5. Tests

Add tests covering:

- manifest parsing/validation
- detecting ahead/divergent local commits
- refusing a destructive update when local commits or protected manifest checks exist
- passing/failing required file/import/command checks
- protected update command dry-run behavior if applicable

Use temp git repos in tests. Do not touch real `~/.hermes` in tests.

### 6. Docs

Add docs explaining:

- Why raw `hermes update` can be dangerous with locally deployed patches.
- Recommended `smith-crafts/live` branch workflow.
- How to write the manifest.
- How to recover if update reset local changes, including looking at pre-update snapshots.
- How this relates to rolling continuity.

## Specific Current State to Mention in Docs/Tests Where Useful

- Live upstream reset removed `hermes_cli/continuity.py`.
- Worktree `feature/rolling-continuity` still contains commits:
  - `25c1da411 feat: add seamless session continuity handoff`
  - `50710a6b9 feat: add rolling continuity journal`
- A protected update would have refused reset or reapplied these commits/checks before declaring success.

## Deliverable

- Implement code and tests in this worktree.
- Commit changes on branch `feature/smith-crafts-update-protection` if tests pass.
- Final report should include:
  - files changed
  - command(s) added/changed
  - tests run and results
  - any manual deployment steps for Stitch/Nathan
  - whether this also restores/deploys rolling continuity or only protects future updates

## Suggested Verification Commands

At minimum, run targeted tests for the new module/CLI behavior. If feasible, also run relevant existing update/config tests.

Do not run the full suite if it would take excessive time unless necessary; targeted tests are fine for first pass.
