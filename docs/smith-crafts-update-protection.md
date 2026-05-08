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

Preview the protected update:

```bash
hermes update --preserve-local --dry-run
```

Apply the protected update:

```bash
hermes update --preserve-local
```

That command fetches upstream, checks out `smith-crafts/live`, rebases or merges
the configured upstream ref, then runs manifest checks before dependencies and
gateway restart handling continue.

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
