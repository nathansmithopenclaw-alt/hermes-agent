"""Local patch protection for ``hermes update``.

The normal updater tracks upstream ``origin/main``.  This module adds a small
manifest-driven guard for installs that intentionally carry local commits, plus
a protected update path that rebases or merges those commits onto upstream and
verifies they still exist afterward.
"""

from __future__ import annotations

import os
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Optional

import yaml


DEFAULT_MANIFEST_NAMES = ("update-protection.yaml", "local-patches.yaml")


class UpdateProtectionError(RuntimeError):
    """Raised when protected update setup or verification fails."""


@dataclass(frozen=True)
class LocalPatchManifest:
    """Required local features that must survive updates."""

    path: Optional[Path] = None
    protected_branch: Optional[str] = None
    upstream_branch: str = "origin/main"
    strategy: str = "rebase"
    required_commits: tuple[str, ...] = ()
    required_files: tuple[str, ...] = ()
    required_imports: tuple[str, ...] = ()
    required_commands: tuple[str, ...] = ()
    required_tests: tuple[str, ...] = ()
    shell_checks: tuple[str, ...] = ()
    allow_shell_checks: bool = False

    @property
    def has_checks(self) -> bool:
        return bool(
            self.required_commits
            or self.required_files
            or self.required_imports
            or self.required_commands
            or self.required_tests
            or (self.shell_checks and self.allow_shell_checks)
        )


@dataclass(frozen=True)
class GitUpdateState:
    branch: str
    upstream: str
    dirty: bool
    ahead: int
    behind: int

    @property
    def divergent(self) -> bool:
        return self.ahead > 0 and self.behind > 0


@dataclass(frozen=True)
class CheckResult:
    name: str
    ok: bool
    detail: str = ""


@dataclass(frozen=True)
class ProtectedUpdateResult:
    branch: str
    upstream: str
    strategy: str
    dry_run: bool
    commands: tuple[tuple[str, ...], ...] = ()
    checks: tuple[CheckResult, ...] = ()


def _as_tuple(value: Any, field_name: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,)
    if not isinstance(value, list):
        raise UpdateProtectionError(f"{field_name} must be a string or list")
    result: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise UpdateProtectionError(f"{field_name} entries must be non-empty strings")
        result.append(item.strip())
    return tuple(result)


def _as_optional_str(value: Any, field_name: str) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise UpdateProtectionError(f"{field_name} must be a non-empty string")
    return value.strip()


def _as_str(value: Any, field_name: str, default: str) -> str:
    result = _as_optional_str(value, field_name)
    return result if result is not None else default


def load_manifest(
    path: Optional[Path | str] = None,
    *,
    hermes_home: Optional[Path | str] = None,
) -> Optional[LocalPatchManifest]:
    """Load an update-protection manifest.

    If ``path`` is omitted, ``hermes_home`` is searched for the supported
    manifest names.  Missing manifests return ``None``.
    """

    manifest_path: Optional[Path]
    if path is not None:
        manifest_path = Path(path).expanduser()
        if not manifest_path.exists():
            raise UpdateProtectionError(f"Manifest not found: {manifest_path}")
    else:
        if hermes_home is None:
            from hermes_constants import get_hermes_home

            home = get_hermes_home()
        else:
            home = Path(hermes_home).expanduser()
        manifest_path = next(
            (home / name for name in DEFAULT_MANIFEST_NAMES if (home / name).exists()),
            None,
        )
        if manifest_path is None:
            return None

    try:
        raw = yaml.safe_load(manifest_path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise UpdateProtectionError(f"Invalid YAML in {manifest_path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise UpdateProtectionError("Update protection manifest must be a mapping")

    strategy = _as_str(raw.get("strategy"), "strategy", "rebase").lower()
    if strategy not in {"rebase", "merge"}:
        raise UpdateProtectionError("strategy must be 'rebase' or 'merge'")

    return LocalPatchManifest(
        path=manifest_path,
        protected_branch=_as_optional_str(raw.get("protected_branch"), "protected_branch"),
        upstream_branch=_as_str(raw.get("upstream_branch"), "upstream_branch", "origin/main"),
        strategy=strategy,
        required_commits=_as_tuple(raw.get("required_commits"), "required_commits"),
        required_files=_as_tuple(raw.get("required_files"), "required_files"),
        required_imports=_as_tuple(raw.get("required_imports"), "required_imports"),
        required_commands=_as_tuple(raw.get("required_commands"), "required_commands"),
        required_tests=_as_tuple(raw.get("required_tests"), "required_tests"),
        shell_checks=_as_tuple(raw.get("shell_checks"), "shell_checks"),
        allow_shell_checks=bool(raw.get("allow_shell_checks", False)),
    )


def _run_git(
    git_cmd: list[str],
    cwd: Path,
    args: Iterable[str],
    *,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        git_cmd + list(args),
        cwd=cwd,
        capture_output=True,
        text=True,
        check=check,
    )


def _count_rev_list(git_cmd: list[str], cwd: Path, rev_range: str) -> int:
    result = _run_git(git_cmd, cwd, ["rev-list", rev_range, "--count"], check=True)
    try:
        return int(result.stdout.strip() or "0")
    except ValueError:
        return 0


def inspect_git_state(
    cwd: Path,
    git_cmd: Optional[list[str]] = None,
    upstream: str = "origin/main",
) -> GitUpdateState:
    git_cmd = git_cmd or ["git"]
    branch_result = _run_git(git_cmd, cwd, ["rev-parse", "--abbrev-ref", "HEAD"])
    status_result = _run_git(git_cmd, cwd, ["status", "--porcelain"])
    return GitUpdateState(
        branch=branch_result.stdout.strip(),
        upstream=upstream,
        dirty=bool(status_result.stdout.strip()),
        ahead=_count_rev_list(git_cmd, cwd, f"{upstream}..HEAD"),
        behind=_count_rev_list(git_cmd, cwd, f"HEAD..{upstream}"),
    )


def _check_required_commits(
    cwd: Path,
    git_cmd: list[str],
    commits: Iterable[str],
) -> list[CheckResult]:
    results: list[CheckResult] = []
    for commit in commits:
        probe = _run_git(git_cmd, cwd, ["merge-base", "--is-ancestor", commit, "HEAD"], check=False)
        if probe.returncode == 0:
            results.append(CheckResult(f"commit:{commit}", True, "reachable from HEAD"))
        else:
            results.append(CheckResult(f"commit:{commit}", False, "not reachable from HEAD"))
    return results


def _check_required_files(cwd: Path, files: Iterable[str]) -> list[CheckResult]:
    return [
        CheckResult(f"file:{path}", (cwd / path).is_file(), "exists" if (cwd / path).is_file() else "missing")
        for path in files
    ]


def _check_required_imports(
    imports: Iterable[str],
    cwd: Path,
    *,
    python_executable: Optional[str] = None,
) -> list[CheckResult]:
    python_executable = python_executable or sys.executable
    results: list[CheckResult] = []
    for module_name in imports:
        code = (
            "import importlib; "
            f"importlib.import_module({module_name!r})"
        )
        env = os.environ.copy()
        existing_pythonpath = env.get("PYTHONPATH")
        env["PYTHONPATH"] = (
            str(cwd)
            if not existing_pythonpath
            else f"{cwd}{os.pathsep}{existing_pythonpath}"
        )
        result = subprocess.run(
            [python_executable, "-c", code],
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
        )
        detail = (result.stderr or result.stdout).strip().splitlines()
        results.append(
            CheckResult(
                f"import:{module_name}",
                result.returncode == 0,
                "imported" if result.returncode == 0 else (detail[-1] if detail else "import failed"),
            )
        )
    return results


def _check_required_commands(commands: Iterable[str]) -> list[CheckResult]:
    try:
        from hermes_cli.commands import resolve_command
    except Exception as exc:
        return [CheckResult("commands", False, f"registry unavailable: {exc}")]

    results: list[CheckResult] = []
    for command in commands:
        name = command.lstrip("/")
        resolved = resolve_command(name)
        results.append(
            CheckResult(
                f"command:{name}",
                resolved is not None,
                f"resolved to {resolved}" if resolved is not None else "not registered",
            )
        )
    return results


def _check_required_tests(
    cwd: Path,
    tests: Iterable[str],
    *,
    python_executable: Optional[str] = None,
) -> list[CheckResult]:
    tests = tuple(tests)
    if not tests:
        return []
    python_executable = python_executable or sys.executable
    cmd = [python_executable, "-m", "pytest", *tests]
    result = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
    detail = (result.stdout or result.stderr).strip().splitlines()
    return [
        CheckResult(
            "pytest",
            result.returncode == 0,
            detail[-1] if detail else f"exit code {result.returncode}",
        )
    ]


def _check_shell_checks(cwd: Path, checks: Iterable[str]) -> list[CheckResult]:
    results: list[CheckResult] = []
    for check in checks:
        result = subprocess.run(check, cwd=cwd, shell=True, capture_output=True, text=True)
        detail = (result.stdout or result.stderr).strip().splitlines()
        results.append(
            CheckResult(
                f"shell:{check}",
                result.returncode == 0,
                detail[-1] if detail else f"exit code {result.returncode}",
            )
        )
    return results


def run_manifest_checks(
    manifest: LocalPatchManifest,
    cwd: Path,
    *,
    git_cmd: Optional[list[str]] = None,
    python_executable: Optional[str] = None,
    include_tests: bool = True,
) -> list[CheckResult]:
    """Run the configured post-update verification checks."""

    git_cmd = git_cmd or ["git"]
    results: list[CheckResult] = []
    results.extend(_check_required_commits(cwd, git_cmd, manifest.required_commits))
    results.extend(_check_required_files(cwd, manifest.required_files))
    results.extend(
        _check_required_imports(
            manifest.required_imports,
            cwd,
            python_executable=python_executable,
        )
    )
    results.extend(_check_required_commands(manifest.required_commands))
    if include_tests:
        results.extend(
            _check_required_tests(
                cwd,
                manifest.required_tests,
                python_executable=python_executable,
            )
        )
    if manifest.shell_checks and manifest.allow_shell_checks:
        results.extend(_check_shell_checks(cwd, manifest.shell_checks))
    elif manifest.shell_checks:
        results.append(
            CheckResult(
                "shell_checks",
                False,
                "configured but disabled; set allow_shell_checks: true to run",
            )
        )
    return results


def should_block_destructive_update(
    manifest: Optional[LocalPatchManifest],
    state: GitUpdateState,
    *,
    force: bool = False,
) -> tuple[bool, list[str]]:
    """Return whether a raw update/reset should be refused."""

    if force:
        return False, []

    reasons: list[str] = []
    if state.dirty:
        reasons.append("working tree has uncommitted changes")
    if state.ahead:
        reasons.append(f"local HEAD is {state.ahead} commit(s) ahead of {state.upstream}")
    if state.divergent:
        reasons.append(f"local history has diverged from {state.upstream}")

    if manifest is not None:
        if manifest.path:
            reasons.append(f"update protection manifest is active: {manifest.path}")
        else:
            reasons.append("update protection manifest is active")
        if manifest.protected_branch and state.branch == manifest.protected_branch:
            reasons.append(f"current branch is protected: {manifest.protected_branch}")
        elif manifest.protected_branch:
            reasons.append(f"protected branch is configured: {manifest.protected_branch}")
        if manifest.has_checks:
            reasons.append("manifest declares required local checks")

    return bool(reasons), reasons


def planned_protected_update_commands(
    branch: str,
    upstream: str,
    strategy: str,
) -> tuple[tuple[str, ...], ...]:
    update_cmd = ("git", "rebase", upstream) if strategy == "rebase" else ("git", "merge", "--no-edit", upstream)
    return (
        ("git", "fetch", "origin"),
        ("git", "checkout", branch),
        update_cmd,
        ("manifest-checks",),
    )


def run_protected_update(
    manifest: LocalPatchManifest,
    cwd: Path,
    *,
    git_cmd: Optional[list[str]] = None,
    branch: Optional[str] = None,
    upstream: Optional[str] = None,
    strategy: Optional[str] = None,
    dry_run: bool = False,
    fetch: bool = True,
    python_executable: Optional[str] = None,
) -> ProtectedUpdateResult:
    """Fetch upstream, update the protected branch, then verify the manifest."""

    git_cmd = git_cmd or ["git"]
    target_branch = branch or manifest.protected_branch
    if not target_branch:
        raise UpdateProtectionError(
            "Protected update requires protected_branch in the manifest or --local-branch"
        )
    upstream_ref = upstream or manifest.upstream_branch
    update_strategy = (strategy or manifest.strategy).lower()
    if update_strategy not in {"rebase", "merge"}:
        raise UpdateProtectionError("strategy must be 'rebase' or 'merge'")

    commands = planned_protected_update_commands(target_branch, upstream_ref, update_strategy)
    if dry_run:
        return ProtectedUpdateResult(
            branch=target_branch,
            upstream=upstream_ref,
            strategy=update_strategy,
            dry_run=True,
            commands=commands,
        )

    if fetch:
        _run_git(git_cmd, cwd, ["fetch", "origin"], check=True)
    _run_git(git_cmd, cwd, ["checkout", target_branch], check=True)
    if update_strategy == "rebase":
        update = _run_git(git_cmd, cwd, ["rebase", upstream_ref], check=False)
    else:
        update = _run_git(git_cmd, cwd, ["merge", "--no-edit", upstream_ref], check=False)
    if update.returncode != 0:
        detail = (update.stderr or update.stdout).strip()
        raise UpdateProtectionError(
            f"Protected {update_strategy} failed. Resolve conflicts in {cwd} and rerun. {detail}"
        )

    checks = tuple(
        run_manifest_checks(
            manifest,
            cwd,
            git_cmd=git_cmd,
            python_executable=python_executable,
        )
    )
    failed = [check for check in checks if not check.ok]
    if failed:
        summary = "; ".join(f"{check.name}: {check.detail}" for check in failed)
        raise UpdateProtectionError(f"Post-update verification failed: {summary}")

    return ProtectedUpdateResult(
        branch=target_branch,
        upstream=upstream_ref,
        strategy=update_strategy,
        dry_run=False,
        commands=commands,
        checks=checks,
    )
