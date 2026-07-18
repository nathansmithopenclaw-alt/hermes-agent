"""``hermes update`` subcommand parser.

Extracted verbatim from ``hermes_cli/main.py:main()`` (god-file Phase 2).
Handler injected to avoid importing ``main``.
"""

from __future__ import annotations

from typing import Callable


def build_update_parser(subparsers, *, cmd_update: Callable) -> None:
    """Attach the ``update`` subcommand to ``subparsers``."""
    # =========================================================================
    # update command
    # =========================================================================
    update_parser = subparsers.add_parser(
        "update",
        help="Update Hermes Agent to the latest version",
        description="Pull the latest changes from git and reinstall dependencies",
    )
    update_parser.add_argument(
        "--gateway",
        action="store_true",
        default=False,
        help="Gateway mode: use file-based IPC for prompts instead of stdin (used internally by /update)",
    )
    update_parser.add_argument(
        "--check",
        action="store_true",
        default=False,
        help="Check whether an update is available without installing anything",
    )
    update_parser.add_argument(
        "--no-backup",
        action="store_true",
        default=False,
        help="Skip ALL pre-update backups for this run (both the quick state snapshot and the full zip; overrides updates.pre_update_backup)",
    )
    update_parser.add_argument(
        "--backup",
        action="store_true",
        default=False,
        help="Force a FULL pre-update backup (quick state snapshot + HERMES_HOME zip) for this run, regardless of updates.pre_update_backup",
    )
    update_parser.add_argument(
        "--yes",
        "-y",
        action="store_true",
        default=False,
        help="Assume yes for interactive prompts (config migration, stash restore). API-key entry is skipped; run 'hermes config migrate' separately for those.",
    )
    update_parser.add_argument(
        "--branch",
        default=None,
        metavar="NAME",
        help=(
            "Update against this branch instead of the default (main). "
            "If the local checkout is on a different branch, hermes will "
            "switch to the requested branch first (auto-stashing any "
            "uncommitted changes)."
        ),
    )
    update_parser.add_argument(
        "--force",
        action="store_true",
        default=False,
        help="Windows: proceed with the update even when another hermes.exe is detected. The concurrent process will likely cause WinError 32 warnings and may leave a reboot-deferred .exe replacement. Does NOT bypass the venv-process guard (see --force-venv).",
    )
    update_parser.add_argument(
        "--force-venv",
        action="store_true",
        default=False,
        help="Windows: mutate the venv even while other processes are running from its interpreter (desktop backend, gateway, terminals). Those processes keep native .pyd files locked, so the dependency sync will likely fail partway and strand the install half-updated. Use only if you know the detected holders are false positives.",
    )
    # --- Smith Crafts local-patch protection flags -----------------------
    update_parser.add_argument(
        "--preserve-local",
        action="store_true",
        default=False,
        help="Update a protected local branch instead of resetting to origin/main.",
    )
    update_parser.add_argument(
        "--worktree",
        action="store_true",
        default=False,
        help="Resolve --preserve-local updates in a temporary worktree, then fast-forward the live checkout.",
    )
    update_parser.add_argument(
        "--derive-manifest",
        action="store_true",
        default=False,
        help="Regenerate the update-protection manifest from local commits and exit.",
    )
    update_parser.add_argument(
        "--harvest",
        action="store_true",
        default=False,
        help="Commit dirty working-tree changes before a protected update and rederive the manifest.",
    )
    update_parser.add_argument(
        "--local-branch",
        default=None,
        help="Protected local branch for --preserve-local (defaults to manifest protected_branch).",
    )
    update_parser.add_argument(
        "--upstream-branch",
        default=None,
        help="Upstream ref for --preserve-local (defaults to manifest upstream_branch or origin/main).",
    )
    update_parser.add_argument(
        "--update-strategy",
        choices=("rebase", "merge"),
        default=None,
        help="How --preserve-local applies upstream onto the protected branch.",
    )
    update_parser.add_argument(
        "--update-protection-manifest",
        default=None,
        help="Path to update-protection.yaml or local-patches.yaml.",
    )
    update_parser.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Preview the protected update commands; intended for --preserve-local.",
    )
    update_parser.add_argument(
        "--force-destructive-update",
        action="store_true",
        default=False,
        help="Allow the legacy raw update reset path even when local protection would refuse it.",
    )
    update_parser.set_defaults(func=cmd_update)
