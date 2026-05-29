# Smith Crafts Hermes update protection

This document records the local workflow for Smith Crafts installs that carry
Hermes patches ahead of upstream `main`.

## Why this exists

A previous live install at `/Users/titusclaw/.hermes/hermes-agent` was updated
with the raw `hermes update` path. That path reset the checkout back to upstream
`main` at `81928f03a`, which removed local continuity code including
`hermes_cli/continuity.py`. The rolling continuity journal file
`~/.hermes/continuity/rolling.json` still existed, but the source code that
maintained it was no longer deployed.

The local worktree `feature/rolling-continuity` still had the continuity commits:

- `25c1da411 feat: add seamless session continuity handoff`
- `50710a6b9 feat: add rolling continuity journal`

The protection implemented here prevents future raw updates from silently
discarding that kind of local source history.

## Protected branch workflow

Use a long-lived local branch for deployed Smith Crafts patches:

```bash
cd /Users/titusclaw/.hermes/hermes-agent
git checkout smith-crafts/live
```

Install a manifest at `~/.hermes/update-protection.yaml`. A starter example:

```yaml
protected_branch: smith-crafts/live
upstream_branch: origin/main
strategy: rebase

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

The durable workflow is:

```bash
cd /Users/titusclaw/.hermes/hermes-agent
git checkout smith-crafts/live

# If the tree is dirty, convert the worktree into a protected commit first.
hermes update --harvest
```

`--harvest` commits tracked and untracked working-tree changes onto the
protected branch as `chore(harvest): pre-update harvest <UTCstamp>`, re-derives
the manifest so the new commit is covered, snapshots the protected history, then
runs the protected update and verification flow.

If the tree is already clean and only the manifest needs refreshing, regenerate
it without updating code:

```bash
hermes update --derive-manifest
```

Preview the protected update without changing files:

```bash
hermes update --preserve-local --dry-run
```

Apply the protected update:

```bash
hermes update --preserve-local
```

That command fetches upstream, refuses dirty working-tree changes, checks out
`smith-crafts/live`, enables `git rerere`, snapshots the current protected
history, rebases or merges the configured upstream ref, and runs manifest checks
before dependency and gateway restart handling continue.

## Dirty-tree rule

When an update-protection manifest is active, a dirty tree is never silently
stashed and restored as uncommitted edits on the protected path. A dirty
protected update refuses with guidance unless `--harvest` is supplied.

The raw update path is also refused while protection is active because it would
reset the checkout to upstream `main`. `--force-destructive-update` remains an
explicit break-glass option, but it is intentionally outside the Smith Crafts
runbook.

## Manifest derivation

`hermes update --derive-manifest` regenerates
`~/.hermes/update-protection.yaml` from:

```bash
git rev-list --reverse origin/main..smith-crafts/live
git log --reverse origin/main..smith-crafts/live --name-only --format=
```

It preserves the existing manifest header, strategy, import allowlist, and
command list. Required files are the union of touched files that still exist on
disk, excluding generated/report-heavy paths such as `execution-reports/*` and
`website/*`. Required tests are the existing required files under `tests/`.
Existing manifests are copied to
`<manifest>.pre-rederive-<UTCstamp>.bak` before being rewritten.

Use dry run to check counts before writing:

```bash
hermes update --derive-manifest --dry-run
```

The summary prints before/after counts for commits, files, tests, imports, and
commands.

## Snapshot and rollback

Before a protected merge or rebase, Hermes creates:

- A backup ref: `refs/snapshots/pre-update-<UTCstamp>`
- A patch: `~/.hermes/update-snapshots/<UTCstamp>/local-diff.patch`
- A protected commit bundle as format-patch output:
  `~/.hermes/update-snapshots/<UTCstamp>/protected-commits.patch`

If the merge/rebase fails, or if post-update verification fails, Hermes aborts
the in-progress operation, resets back to the snapshot ref, and reports the
restore command. The live tree should not be left half-merged.

The full recommended runbook is:

```bash
cd /Users/titusclaw/.hermes/hermes-agent
git checkout smith-crafts/live
git status --short
hermes update --harvest              # only when dirty
hermes update --derive-manifest      # when clean and manifest needs refresh
hermes update --preserve-local --dry-run
hermes update --preserve-local
```

## Manifest checks

The manifest supports:

- `protected_branch`: local branch that carries deployed patches.
- `upstream_branch`: upstream ref to apply, normally `origin/main`.
- `strategy`: `rebase` or `merge`.
- `required_commits`: commits that must remain reachable from `HEAD`.
- `required_files`: files that must exist after update.
- `required_imports`: Python modules that must import successfully.
- `required_commands`: slash commands that must be present in the command registry.
- `required_tests`: pytest paths to run after the branch update.
- `shell_checks`: optional shell commands, disabled unless `allow_shell_checks: true`.

Prefer file, import, command, and pytest checks. Shell checks are intentionally
off by default because they execute arbitrary commands from the manifest.

## Recovery after a reset

If raw update already removed local code, the manifest cannot restore it by
itself. Recover the local commits first, then enable the protected workflow:

```bash
cd /Users/titusclaw/.hermes/hermes-agent
git reflog --date=iso
git branch --contains 25c1da411
git branch --contains 50710a6b9
```

After the branch is restored, run:

```bash
python -c 'import hermes_cli.continuity'
hermes update --preserve-local --dry-run
```

This work protects future updates. It does not deploy or restore rolling
continuity in the live checkout until a human reviews and applies the recovered
Smith Crafts branch there.
