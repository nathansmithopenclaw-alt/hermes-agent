"""Local patch protection for ``hermes update``.

The normal updater tracks upstream ``origin/main``.  This module adds a small
manifest-driven guard for installs that intentionally carry local commits, plus
a protected update path that rebases or merges those commits onto upstream and
verifies they still exist afterward.
"""

from __future__ import annotations

import os
import fnmatch
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Optional

import yaml


DEFAULT_MANIFEST_NAMES = ("update-protection.yaml", "local-patches.yaml")
DEFAULT_DERIVE_IGNORE_GLOBS = ("execution-reports/*", "website/*")


class UpdateProtectionError(RuntimeError):
    """Raised when protected update setup or verification fails."""


@dataclass(frozen=True)
class ProtectedFleetPolicy:
    """Optional authority/consumer policy for one canonical protected ref."""

    role: str = "standalone"
    remote: Optional[str] = None
    branch: Optional[str] = None


_SAFE_REMOTE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_INVALID_BRANCH_PARTS = ("..", "@{", "\\", " ", "~", "^", ":", "?", "*", "[")
_COMMIT_PREFIX = re.compile(r"^[0-9a-fA-F]{7,40}$")


def _validate_git_ref(value: str, field_name: str) -> str:
    """Validate a branch/ref used as a positional Git argv value."""
    value = value.strip()
    components = value.split("/")
    if (
        not value
        or value.startswith(("-", "/"))
        or value.endswith(("/", ".", ".lock"))
        or "//" in value
        or any(part in value for part in _INVALID_BRANCH_PARTS)
        or any(not component or component.startswith((".", "-")) for component in components)
        or any(component.endswith((".", ".lock")) for component in components)
    ):
        raise UpdateProtectionError(f"{field_name} is not a safe Git ref")
    return value


def parse_protected_fleet_policy(
    raw: Any,
    *,
    protected_branch: Optional[str],
) -> ProtectedFleetPolicy:
    """Validate the optional ``updates.protected_fleet`` mapping."""
    if raw in (None, {}):
        return ProtectedFleetPolicy()
    if not isinstance(raw, dict):
        raise UpdateProtectionError("updates.protected_fleet must be a mapping")

    role = str(raw.get("role", "standalone")).strip().lower()
    if role not in {"standalone", "authority", "consumer"}:
        raise UpdateProtectionError(
            "updates.protected_fleet.role must be standalone, authority, or consumer"
        )
    if role == "standalone":
        return ProtectedFleetPolicy()

    remote = str(raw.get("remote", "")).strip()
    if not _SAFE_REMOTE_NAME.fullmatch(remote):
        raise UpdateProtectionError(
            "updates.protected_fleet.remote must name a configured Git remote"
        )
    branch = _validate_git_ref(
        str(raw.get("branch") or protected_branch or ""),
        "updates.protected_fleet.branch",
    )
    return ProtectedFleetPolicy(role=role, remote=remote, branch=branch)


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
    isolation: str = "in_place"
    commands: tuple[tuple[str, ...], ...] = ()
    checks: tuple[CheckResult, ...] = ()
    snapshot_ref: Optional[str] = None


@dataclass(frozen=True)
class DerivedManifestResult:
    manifest: LocalPatchManifest
    manifest_path: Path
    yaml_text: str
    before_counts: dict[str, int] = field(default_factory=dict)
    after_counts: dict[str, int] = field(default_factory=dict)
    backup_path: Optional[Path] = None
    dry_run: bool = False


@dataclass(frozen=True)
class UpdateSnapshot:
    timestamp: str
    ref: str
    path: Path
    patch_path: Path
    commits_path: Path


def _as_tuple(value: Any, field_name: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        if not value.strip():
            raise UpdateProtectionError(f"{field_name} entries must be non-empty strings")
        return (value.strip(),)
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

    protected_branch = _as_optional_str(raw.get("protected_branch"), "protected_branch")
    if protected_branch is not None:
        protected_branch = _validate_git_ref(protected_branch, "protected_branch")
    upstream_branch = _validate_git_ref(
        _as_str(raw.get("upstream_branch"), "upstream_branch", "origin/main"),
        "upstream_branch",
    )
    required_commits = _as_tuple(raw.get("required_commits"), "required_commits")
    if any(not _COMMIT_PREFIX.fullmatch(prefix) for prefix in required_commits):
        raise UpdateProtectionError(
            "required_commits entries must be hexadecimal commit prefixes of 7-40 characters"
        )

    return LocalPatchManifest(
        path=manifest_path,
        protected_branch=protected_branch,
        upstream_branch=upstream_branch,
        strategy=strategy,
        required_commits=required_commits,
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


def _utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%SZ")


def _yaml_scalar(value: str) -> str:
    dumped = yaml.safe_dump([value], default_flow_style=False, sort_keys=False)
    line = dumped.strip().splitlines()[0]
    return line[2:] if line.startswith("- ") else value


def _manifest_counts(manifest: Optional[LocalPatchManifest]) -> dict[str, int]:
    return {
        "commits": len(manifest.required_commits) if manifest else 0,
        "files": len(manifest.required_files) if manifest else 0,
        "tests": len(manifest.required_tests) if manifest else 0,
        "imports": len(manifest.required_imports) if manifest else 0,
        "commands": len(manifest.required_commands) if manifest else 0,
    }


def _leading_manifest_header(path: Path) -> str:
    if not path.exists():
        return (
            "# Hermes update-protection manifest\n"
            "# Generated by hermes update --derive-manifest.\n"
        )

    header: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            header.append(line)
            continue
        break
    return "\n".join(header).rstrip() + "\n" if header else ""


def _render_derived_manifest(
    *,
    protected_branch: str,
    upstream_branch: str,
    strategy: str,
    required_commits: Iterable[tuple[str, str]],
    required_files: Iterable[str],
    required_tests: Iterable[str],
    required_imports: Iterable[str],
    required_commands: Iterable[str],
    header: str = "",
) -> str:
    lines: list[str] = []
    if header:
        lines.extend(header.rstrip().splitlines())
        lines.append("")
    lines.extend(
        [
            f"protected_branch: {_yaml_scalar(protected_branch)}",
            f"upstream_branch: {_yaml_scalar(upstream_branch)}",
            f"strategy: {_yaml_scalar(strategy)}",
            "",
            "required_commits:",
        ]
    )
    commits = tuple(required_commits)
    if commits:
        for short_sha, subject in commits:
            if subject:
                lines.append(f"  # {subject}")
            lines.append(f"  - {_yaml_scalar(short_sha)}")
    else:
        lines[-1] = "required_commits: []"

    def add_list(name: str, values: Iterable[str]) -> None:
        values = tuple(values)
        lines.append("")
        if not values:
            lines.append(f"{name}: []")
            return
        lines.append(f"{name}:")
        for value in values:
            lines.append(f"  - {_yaml_scalar(value)}")

    add_list("required_files", required_files)
    add_list("required_imports", required_imports)
    add_list("required_commands", required_commands)
    add_list("required_tests", required_tests)
    return "\n".join(lines).rstrip() + "\n"


def _git_stdout_lines(git_cmd: list[str], cwd: Path, args: Iterable[str]) -> list[str]:
    result = _run_git(git_cmd, cwd, args, check=True)
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


def _path_matches_any(path: str, globs: Iterable[str]) -> bool:
    return any(fnmatch.fnmatch(path, pattern) for pattern in globs)


def derive_manifest(
    cwd: Path,
    *,
    protected_branch: str,
    upstream_branch: str,
    strategy: str,
    manifest_path: Path | str,
    ignore_globs: Iterable[str] = DEFAULT_DERIVE_IGNORE_GLOBS,
    import_allowlist: Iterable[str] = (),
    commands: Iterable[str] = (),
    git_cmd: Optional[list[str]] = None,
    dry_run: bool = False,
) -> DerivedManifestResult:
    """Re-derive the local update-protection manifest from protected commits."""

    git_cmd = git_cmd or ["git"]
    cwd = Path(cwd)
    manifest_path = Path(manifest_path).expanduser()
    strategy = strategy.lower()
    if strategy not in {"rebase", "merge"}:
        raise UpdateProtectionError("strategy must be 'rebase' or 'merge'")

    rev_range = f"{upstream_branch}..{protected_branch}"
    full_commits = _git_stdout_lines(git_cmd, cwd, ["rev-list", "--reverse", rev_range])
    commit_entries: list[tuple[str, str]] = []
    for full_sha in full_commits:
        short_sha = _run_git(git_cmd, cwd, ["rev-parse", "--short", full_sha]).stdout.strip()
        subject = _run_git(git_cmd, cwd, ["log", "-1", "--format=%s", full_sha]).stdout.strip()
        commit_entries.append((short_sha, subject))

    touched = _git_stdout_lines(
        git_cmd,
        cwd,
        ["log", "--reverse", rev_range, "--name-only", "--format="],
    )
    required_files: list[str] = []
    seen: set[str] = set()
    ignored = tuple(ignore_globs)
    for raw_path in touched:
        normalized = raw_path.replace("\\", "/")
        if normalized in seen or _path_matches_any(normalized, ignored):
            continue
        candidate = cwd / normalized
        if candidate.exists() and candidate.is_file():
            required_files.append(normalized)
            seen.add(normalized)

    required_tests = tuple(path for path in required_files if path.startswith("tests/"))
    required_imports = tuple(import_allowlist)
    required_commands = tuple(commands)

    existing_manifest = load_manifest(manifest_path) if manifest_path.exists() else None
    before_counts = _manifest_counts(existing_manifest)
    after_manifest = LocalPatchManifest(
        path=manifest_path,
        protected_branch=protected_branch,
        upstream_branch=upstream_branch,
        strategy=strategy,
        required_commits=tuple(short for short, _ in commit_entries),
        required_files=tuple(required_files),
        required_imports=required_imports,
        required_commands=required_commands,
        required_tests=required_tests,
    )
    yaml_text = _render_derived_manifest(
        protected_branch=protected_branch,
        upstream_branch=upstream_branch,
        strategy=strategy,
        required_commits=commit_entries,
        required_files=required_files,
        required_tests=required_tests,
        required_imports=required_imports,
        required_commands=required_commands,
        header=_leading_manifest_header(manifest_path),
    )

    backup_path: Optional[Path] = None
    if not dry_run:
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        if manifest_path.exists():
            backup_path = manifest_path.with_name(
                f"{manifest_path.name}.pre-rederive-{_utc_stamp()}.bak"
            )
            shutil.copy2(manifest_path, backup_path)
        manifest_path.write_text(yaml_text, encoding="utf-8")

    return DerivedManifestResult(
        manifest=after_manifest,
        manifest_path=manifest_path,
        yaml_text=yaml_text,
        before_counts=before_counts,
        after_counts=_manifest_counts(after_manifest),
        backup_path=backup_path,
        dry_run=dry_run,
    )


def harvest_local_changes(
    cwd: Path,
    *,
    branch: str,
    git_cmd: Optional[list[str]] = None,
) -> Optional[str]:
    """Commit all dirty working-tree changes onto ``branch`` before updating."""

    git_cmd = git_cmd or ["git"]
    cwd = Path(cwd)
    current = _run_git(git_cmd, cwd, ["rev-parse", "--abbrev-ref", "HEAD"]).stdout.strip()
    if current != branch:
        _run_git(git_cmd, cwd, ["checkout", branch], check=True)

    status = _run_git(git_cmd, cwd, ["status", "--porcelain"], check=True)
    if not status.stdout.strip():
        return None

    _run_git(git_cmd, cwd, ["add", "-A"], check=True)
    staged = _run_git(git_cmd, cwd, ["diff", "--cached", "--quiet"], check=False)
    if staged.returncode == 0:
        return None
    if staged.returncode not in {0, 1}:
        raise UpdateProtectionError("Unable to inspect staged harvest changes")

    stamp = _utc_stamp()
    _run_git(git_cmd, cwd, ["commit", "-m", f"chore(harvest): pre-update harvest {stamp}"], check=True)
    return _run_git(git_cmd, cwd, ["rev-parse", "HEAD"], check=True).stdout.strip()


def ensure_rerere(cwd: Path, git_cmd: Optional[list[str]] = None) -> None:
    git_cmd = git_cmd or ["git"]
    _run_git(git_cmd, Path(cwd), ["config", "rerere.enabled", "true"], check=True)
    _run_git(git_cmd, Path(cwd), ["config", "rerere.autoupdate", "true"], check=True)


def _create_update_snapshot(
    cwd: Path,
    git_cmd: list[str],
    *,
    upstream: str,
    branch: str,
    ref_source: str = "HEAD",
) -> UpdateSnapshot:
    from hermes_constants import get_hermes_home

    stamp = _utc_stamp()
    ref = f"refs/snapshots/pre-update-{stamp}"
    snapshot_dir = get_hermes_home() / "update-snapshots" / stamp
    snapshot_dir.mkdir(parents=True, exist_ok=True)
    _run_git(git_cmd, cwd, ["update-ref", ref, ref_source], check=True)

    patch_path = snapshot_dir / "local-diff.patch"
    diff = _run_git(git_cmd, cwd, ["diff", f"{upstream}...{branch}"], check=False)
    if diff.returncode != 0:
        raise UpdateProtectionError(f"Unable to write update snapshot diff: {diff.stderr.strip()}")
    patch_path.write_text(diff.stdout, encoding="utf-8")

    commits_path = snapshot_dir / "protected-commits.patch"
    patches = _run_git(git_cmd, cwd, ["format-patch", "--stdout", f"{upstream}..{branch}"], check=False)
    if patches.returncode != 0:
        raise UpdateProtectionError(
            f"Unable to write protected commit snapshot: {patches.stderr.strip()}"
        )
    commits_path.write_text(patches.stdout, encoding="utf-8")
    return UpdateSnapshot(
        timestamp=stamp,
        ref=ref,
        path=snapshot_dir,
        patch_path=patch_path,
        commits_path=commits_path,
    )


def _rollback_to_snapshot(
    cwd: Path,
    git_cmd: list[str],
    *,
    strategy: str,
    snapshot: UpdateSnapshot,
) -> None:
    if strategy == "rebase":
        _run_git(git_cmd, cwd, ["rebase", "--abort"], check=False)
    else:
        _run_git(git_cmd, cwd, ["merge", "--abort"], check=False)
    _run_git(git_cmd, cwd, ["reset", "--hard", snapshot.ref], check=True)


def _snapshot_restore_guidance(snapshot: UpdateSnapshot, cwd: Path) -> str:
    return (
        f"Snapshot ref: {snapshot.ref}. Snapshot files: {snapshot.path}. "
        f"Restore with: cd {cwd} && git reset --hard {snapshot.ref}"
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


def assert_manifest_covers_local_commits(
    manifest: LocalPatchManifest,
    cwd: Path,
    *,
    git_cmd: Optional[list[str]] = None,
    branch: Optional[str] = None,
    upstream: Optional[str] = None,
) -> None:
    """Fail if a non-merge local commit is absent from ``required_commits``."""
    git_cmd = git_cmd or ["git"]
    target_branch = branch or manifest.protected_branch
    if not target_branch:
        raise UpdateProtectionError("Manifest coverage requires a protected branch")
    upstream_ref = upstream or manifest.upstream_branch
    commits = _run_git(
        git_cmd,
        cwd,
        ["rev-list", "--no-merges", f"{upstream_ref}..{target_branch}"],
        check=False,
    )
    if commits.returncode != 0:
        detail = (commits.stderr or commits.stdout).strip()
        raise UpdateProtectionError(f"Unable to inspect protected commits: {detail}")
    required: set[str] = set()
    for prefix in manifest.required_commits:
        if not _COMMIT_PREFIX.fullmatch(prefix):
            raise UpdateProtectionError(
                "required_commits entries must be hexadecimal commit prefixes of 7-40 characters"
            )
        resolved = _run_git(
            git_cmd,
            cwd,
            ["rev-parse", "--verify", f"{prefix}^{{commit}}"],
            check=False,
        )
        if resolved.returncode != 0:
            detail = (resolved.stderr or resolved.stdout).strip()
            raise UpdateProtectionError(
                f"required_commits entry {prefix!r} does not resolve uniquely: {detail}"
            )
        required.add(resolved.stdout.strip())
    missing = [
        sha
        for sha in commits.stdout.splitlines()
        if sha and sha not in required
    ]
    if missing:
        rendered = ", ".join(sha[:12] for sha in missing[:8])
        raise UpdateProtectionError(
            "Protected branch contains non-merge commit(s) not covered by required_commits: "
            f"{rendered}. Run: hermes update --derive-manifest"
        )


def _canonical_remote_ref(remote: str, branch: str) -> str:
    return f"refs/remotes/{remote}/{branch}"


def _fetch_canonical_branch(
    cwd: Path,
    git_cmd: list[str],
    *,
    remote: str,
    branch: str,
) -> str:
    remote_ref = _canonical_remote_ref(remote, branch)
    fetched = _run_git(
        git_cmd,
        cwd,
        ["fetch", remote, f"+refs/heads/{branch}:{remote_ref}"],
        check=False,
    )
    if fetched.returncode != 0:
        detail = (fetched.stderr or fetched.stdout).strip()
        raise UpdateProtectionError(
            f"Unable to fetch canonical protected branch {remote}/{branch}: {detail}"
        )
    return remote_ref


def prepare_canonical_authority(
    manifest: LocalPatchManifest,
    cwd: Path,
    *,
    remote: str,
    canonical_branch: str,
    git_cmd: Optional[list[str]] = None,
) -> str:
    """Fetch and lock the remote tip before an authority creates an update."""
    policy = parse_protected_fleet_policy(
        {"role": "authority", "remote": remote, "branch": canonical_branch},
        protected_branch=manifest.protected_branch,
    )
    git_cmd = git_cmd or ["git"]
    target_branch = manifest.protected_branch
    if not target_branch:
        raise UpdateProtectionError("Canonical authority requires a protected branch")
    remote_ref = _fetch_canonical_branch(
        cwd,
        git_cmd,
        remote=policy.remote or "",
        branch=policy.branch or "",
    )
    ancestry = _run_git(
        git_cmd,
        cwd,
        ["merge-base", "--is-ancestor", remote_ref, target_branch],
        check=False,
    )
    if ancestry.returncode != 0:
        raise UpdateProtectionError(
            f"Canonical remote {remote}/{canonical_branch} is not an ancestor of "
            f"{target_branch}; refusing to overwrite divergent history"
        )
    assert_manifest_covers_local_commits(manifest, cwd, git_cmd=git_cmd)
    return _run_git(git_cmd, cwd, ["rev-parse", remote_ref], check=True).stdout.strip()


def publish_canonical_authority(
    cwd: Path,
    *,
    remote: str,
    canonical_branch: str,
    expected_remote_sha: str,
    candidate_sha: str,
    git_cmd: Optional[list[str]] = None,
    local_branch: Optional[str] = None,
) -> str:
    """Publish one verified authority commit with a stale-writer lease."""
    policy = parse_protected_fleet_policy(
        {"role": "authority", "remote": remote, "branch": canonical_branch},
        protected_branch=local_branch or canonical_branch,
    )
    git_cmd = git_cmd or ["git"]
    if not re.fullmatch(r"[0-9a-fA-F]{40}", candidate_sha):
        raise UpdateProtectionError("Canonical candidate SHA must be a full commit OID")
    source_branch = local_branch or canonical_branch
    current = _run_git(
        git_cmd,
        cwd,
        ["rev-parse", source_branch],
        check=False,
    )
    if current.returncode != 0:
        detail = (current.stderr or current.stdout).strip()
        raise UpdateProtectionError(
            f"Unable to resolve verified protected branch {source_branch}: {detail}"
        )
    current_sha = current.stdout.strip()
    if current_sha != candidate_sha:
        raise UpdateProtectionError(
            f"Protected branch {source_branch} moved after verification; refusing to publish"
        )
    pushed = _run_git(
        git_cmd,
        cwd,
        [
            "push",
            f"--force-with-lease=refs/heads/{policy.branch}:{expected_remote_sha}",
            policy.remote or "",
            f"{candidate_sha}:refs/heads/{policy.branch}",
        ],
        check=False,
    )
    if pushed.returncode != 0:
        observed = _run_git(
            git_cmd,
            cwd,
            ["ls-remote", "--heads", policy.remote or "", f"refs/heads/{policy.branch}"],
            check=False,
        )
        observed_sha = ""
        if observed.returncode == 0 and observed.stdout.strip():
            observed_sha = observed.stdout.split()[0]
        if observed_sha == candidate_sha:
            return candidate_sha
        detail = (pushed.stderr or pushed.stdout).strip()
        if observed_sha == expected_remote_sha:
            raise UpdateProtectionError(
                "Canonical protected publish failed its lease; the remote remains unchanged. "
                f"{detail}"
            )
        raise UpdateProtectionError(
            "Canonical protected publish failed its lease and remote state changed unexpectedly; "
            f"authority remains on verified candidate {candidate_sha[:12]}. {detail}"
        )
    return candidate_sha


def planned_canonical_consumer_commands(
    branch: str,
    remote: str,
    canonical_branch: str,
) -> tuple[tuple[str, ...], ...]:
    remote_ref = f"{remote}/{canonical_branch}"
    return (
        ("git", "fetch", remote, canonical_branch),
        ("git", "merge-base", "--is-ancestor", branch, remote_ref),
        ("git", "worktree", "add", "--detach", "<temp-worktree-dir>", remote_ref),
        ("manifest-checks",),
        ("git", "checkout", branch),
        ("git", "merge", "--ff-only", remote_ref),
        ("git", "worktree", "remove", "--force", "<temp-worktree-dir>"),
        ("git", "worktree", "prune"),
    )


def planned_canonical_authority_commands(
    remote: str,
    canonical_branch: str,
) -> tuple[tuple[tuple[str, ...], ...], tuple[str, ...]]:
    """Return preflight and publication placeholders for a dry run."""
    preflight = (
        ("git", "fetch", remote, canonical_branch),
        ("verify", "manifest", "coverage", "for", "non-merge", "local", "commits"),
    )
    publish = ("git", "push", "--force-with-lease", remote, canonical_branch)
    return preflight, publish


def run_canonical_consumer_update(
    manifest: LocalPatchManifest,
    cwd: Path,
    *,
    remote: str,
    canonical_branch: str,
    git_cmd: Optional[list[str]] = None,
    dry_run: bool = False,
    fetch: bool = True,
    python_executable: Optional[str] = None,
) -> ProtectedUpdateResult:
    """Verify the canonical commit in isolation, then fast-forward only."""
    from hermes_constants import get_hermes_home

    policy = parse_protected_fleet_policy(
        {"role": "consumer", "remote": remote, "branch": canonical_branch},
        protected_branch=manifest.protected_branch,
    )
    git_cmd = git_cmd or ["git"]
    target_branch = manifest.protected_branch
    if not target_branch:
        raise UpdateProtectionError("Canonical consumer requires a protected branch")
    commands = planned_canonical_consumer_commands(
        target_branch,
        policy.remote or "",
        policy.branch or "",
    )
    if dry_run:
        return ProtectedUpdateResult(
            branch=target_branch,
            upstream=f"{policy.remote}/{policy.branch}",
            strategy="ff-only",
            dry_run=True,
            isolation="worktree",
            commands=commands,
        )

    status = _run_git(git_cmd, cwd, ["status", "--porcelain"], check=True)
    if status.stdout.strip():
        raise UpdateProtectionError(
            "Canonical consumer refuses to run with uncommitted changes"
        )
    if fetch:
        remote_ref = _fetch_canonical_branch(
            cwd,
            git_cmd,
            remote=policy.remote or "",
            branch=policy.branch or "",
        )
    else:
        remote_ref = _canonical_remote_ref(policy.remote or "", policy.branch or "")

    canonical_sha = _run_git(
        git_cmd,
        cwd,
        ["rev-parse", "--verify", f"{remote_ref}^{{commit}}"],
        check=True,
    ).stdout.strip()
    local_sha = _run_git(
        git_cmd,
        cwd,
        ["rev-parse", "--verify", f"{target_branch}^{{commit}}"],
        check=True,
    ).stdout.strip()
    if local_sha == canonical_sha:
        raise UpdateProtectionError(
            "Canonical protected branch has not advanced; update the connected backend first"
        )

    ancestry = _run_git(
        git_cmd,
        cwd,
        ["merge-base", "--is-ancestor", target_branch, canonical_sha],
        check=False,
    )
    if ancestry.returncode != 0:
        raise UpdateProtectionError(
            f"Canonical consumer can only fast-forward {target_branch} to "
            f"{policy.remote}/{policy.branch}; local history has diverged"
        )

    snapshot = _create_update_snapshot(
        cwd,
        git_cmd,
        upstream=manifest.upstream_branch,
        branch=target_branch,
        ref_source=target_branch,
    )
    worktree_root = get_hermes_home() / "update-worktrees"
    worktree_root.mkdir(parents=True, exist_ok=True)
    temp_name = _temp_update_branch_name(target_branch).replace("/", "-")
    temp_worktree = worktree_root / f"consumer-{temp_name}"
    worktree_created = False
    checks: tuple[CheckResult, ...] = ()
    try:
        _run_git(
            git_cmd,
            cwd,
            ["worktree", "add", "--detach", str(temp_worktree), canonical_sha],
            check=True,
        )
        worktree_created = True
        checks = tuple(
            run_manifest_checks(
                manifest,
                temp_worktree,
                git_cmd=git_cmd,
                python_executable=python_executable,
            )
        )
        failed = [check for check in checks if not check.ok]
        if failed:
            summary = "; ".join(f"{check.name}: {check.detail}" for check in failed)
            raise UpdateProtectionError(
                "Canonical consumer verification failed; live checkout was not changed: "
                f"{summary}"
            )
        _run_git(git_cmd, cwd, ["checkout", target_branch], check=True)
        ff = _run_git(git_cmd, cwd, ["merge", "--ff-only", canonical_sha], check=False)
        if ff.returncode != 0:
            detail = (ff.stderr or ff.stdout).strip()
            raise UpdateProtectionError(
                f"Canonical consumer fast-forward failed; live checkout was not force-updated. {detail}"
            )
        return ProtectedUpdateResult(
            branch=target_branch,
            upstream=f"{policy.remote}/{policy.branch}",
            strategy="ff-only",
            dry_run=False,
            isolation="worktree",
            commands=commands,
            checks=checks,
            snapshot_ref=snapshot.ref,
        )
    finally:
        if worktree_created:
            _run_git(
                git_cmd,
                cwd,
                ["worktree", "remove", "--force", str(temp_worktree)],
                check=False,
            )
        _run_git(git_cmd, cwd, ["worktree", "prune"], check=False)


def planned_protected_update_commands(
    branch: str,
    upstream: str,
    strategy: str,
    isolation: str = "in_place",
) -> tuple[tuple[str, ...], ...]:
    update_cmd = ("git", "rebase", upstream) if strategy == "rebase" else ("git", "merge", "--no-edit", upstream)
    if isolation == "worktree":
        return (
            ("git", "config", "rerere.enabled", "true"),
            ("git", "config", "rerere.autoupdate", "true"),
            ("git", "fetch", "origin"),
            (
                "git",
                "worktree",
                "add",
                "-b",
                "<temp-merge-branch>",
                "<temp-worktree-dir>",
                branch,
            ),
            update_cmd,
            ("manifest-checks",),
            ("git", "checkout", branch),
            ("git", "merge", "--ff-only", "<temp-merge-branch>"),
            ("git", "worktree", "remove", "--force", "<temp-worktree-dir>"),
            ("git", "branch", "-D", "<temp-merge-branch>"),
            ("git", "worktree", "prune"),
        )
    return (
        ("git", "fetch", "origin"),
        ("git", "checkout", branch),
        update_cmd,
        ("manifest-checks",),
    )


def _temp_update_branch_name(target_branch: str) -> str:
    safe_branch = "".join(
        ch if ch.isalnum() or ch in {"-", "_", "."} else "-"
        for ch in target_branch.replace("/", "-")
    ).strip("-")
    if not safe_branch:
        safe_branch = "branch"
    return f"hermes/protected-update/{safe_branch}-{_utc_stamp()}-{os.getpid()}"


def _update_in_worktree(
    manifest: LocalPatchManifest,
    cwd: Path,
    *,
    git_cmd: list[str],
    target_branch: str,
    upstream_ref: str,
    update_strategy: str,
    fetch: bool,
    python_executable: Optional[str],
    commands: tuple[tuple[str, ...], ...],
) -> ProtectedUpdateResult:
    from hermes_constants import get_hermes_home

    status = _run_git(git_cmd, cwd, ["status", "--porcelain"], check=True)
    if status.stdout.strip():
        raise UpdateProtectionError(
            "Protected update refuses to run with uncommitted changes. "
            "Commit them first, or run: hermes update --harvest"
        )

    ensure_rerere(cwd, git_cmd)
    if fetch:
        _run_git(git_cmd, cwd, ["fetch", "origin"], check=True)

    snapshot = _create_update_snapshot(
        cwd,
        git_cmd,
        upstream=upstream_ref,
        branch=target_branch,
        ref_source=target_branch,
    )

    worktree_root = get_hermes_home() / "update-worktrees"
    worktree_root.mkdir(parents=True, exist_ok=True)
    temp_branch = _temp_update_branch_name(target_branch)
    temp_worktree = worktree_root / temp_branch.replace("/", "-")
    worktree_created = False
    checks: tuple[CheckResult, ...] = ()

    try:
        _run_git(
            git_cmd,
            cwd,
            ["worktree", "add", "-b", temp_branch, str(temp_worktree), target_branch],
            check=True,
        )
        worktree_created = True

        if update_strategy == "rebase":
            update = _run_git(git_cmd, temp_worktree, ["rebase", upstream_ref], check=False)
        else:
            update = _run_git(
                git_cmd,
                temp_worktree,
                ["merge", "--no-edit", upstream_ref],
                check=False,
            )
        if update.returncode != 0:
            detail = (update.stderr or update.stdout).strip()
            abort_cmd = (
                ["rebase", "--abort"] if update_strategy == "rebase" else ["merge", "--abort"]
            )
            _run_git(git_cmd, temp_worktree, abort_cmd, check=False)
            raise UpdateProtectionError(
                f"Protected {update_strategy} failed in isolated worktree; live checkout was not changed. "
                f"{detail} {_snapshot_restore_guidance(snapshot, cwd)}"
            )
        unresolved = _run_git(
            git_cmd,
            temp_worktree,
            ["diff", "--name-only", "--diff-filter=U"],
            check=True,
        )
        if unresolved.stdout.strip():
            abort_cmd = (
                ["rebase", "--abort"] if update_strategy == "rebase" else ["merge", "--abort"]
            )
            _run_git(git_cmd, temp_worktree, abort_cmd, check=False)
            raise UpdateProtectionError(
                f"Protected {update_strategy} left unresolved conflicts in isolated worktree; "
                f"live checkout was not changed. {unresolved.stdout.strip()} "
                f"{_snapshot_restore_guidance(snapshot, cwd)}"
            )

        checks = tuple(
            run_manifest_checks(
                manifest,
                temp_worktree,
                git_cmd=git_cmd,
                python_executable=python_executable,
            )
        )
        failed = [check for check in checks if not check.ok]
        if failed:
            summary = "; ".join(f"{check.name}: {check.detail}" for check in failed)
            raise UpdateProtectionError(
                f"Post-update verification failed in isolated worktree; live checkout was not changed: "
                f"{summary}. {_snapshot_restore_guidance(snapshot, cwd)}"
            )

        checkout = _run_git(git_cmd, cwd, ["checkout", target_branch], check=False)
        if checkout.returncode != 0:
            detail = (checkout.stderr or checkout.stdout).strip()
            raise UpdateProtectionError(
                f"Could not check out protected branch '{target_branch}' for fast-forward. "
                f"Live checkout was not merged. {detail}"
            )

        ff = _run_git(git_cmd, cwd, ["merge", "--ff-only", temp_branch], check=False)
        if ff.returncode != 0:
            detail = (ff.stderr or ff.stdout).strip()
            raise UpdateProtectionError(
                f"Protected update resolved in isolated worktree, but fast-forwarding "
                f"'{target_branch}' failed. Live checkout was not force-updated. {detail}"
            )

        return ProtectedUpdateResult(
            branch=target_branch,
            upstream=upstream_ref,
            strategy=update_strategy,
            dry_run=False,
            isolation="worktree",
            commands=commands,
            checks=checks,
            snapshot_ref=snapshot.ref,
        )
    finally:
        if worktree_created:
            _run_git(git_cmd, cwd, ["worktree", "remove", "--force", str(temp_worktree)], check=False)
        _run_git(git_cmd, cwd, ["branch", "-D", temp_branch], check=False)
        _run_git(git_cmd, cwd, ["worktree", "prune"], check=False)


def run_protected_update(
    manifest: LocalPatchManifest,
    cwd: Path,
    *,
    git_cmd: Optional[list[str]] = None,
    branch: Optional[str] = None,
    upstream: Optional[str] = None,
    strategy: Optional[str] = None,
    isolation: str = "in_place",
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
    update_isolation = isolation.lower()
    if update_isolation not in {"in_place", "worktree"}:
        raise UpdateProtectionError("isolation must be 'in_place' or 'worktree'")

    commands = planned_protected_update_commands(
        target_branch,
        upstream_ref,
        update_strategy,
        update_isolation,
    )
    if dry_run:
        return ProtectedUpdateResult(
            branch=target_branch,
            upstream=upstream_ref,
            strategy=update_strategy,
            dry_run=True,
            isolation=update_isolation,
            commands=commands,
        )

    if update_isolation == "worktree":
        return _update_in_worktree(
            manifest,
            cwd,
            git_cmd=git_cmd,
            target_branch=target_branch,
            upstream_ref=upstream_ref,
            update_strategy=update_strategy,
            fetch=fetch,
            python_executable=python_executable,
            commands=commands,
        )

    status = _run_git(git_cmd, cwd, ["status", "--porcelain"], check=True)
    if status.stdout.strip():
        raise UpdateProtectionError(
            "Protected update refuses to run with uncommitted changes. "
            "Commit them first, or run: hermes update --harvest"
        )

    ensure_rerere(cwd, git_cmd)
    if fetch:
        _run_git(git_cmd, cwd, ["fetch", "origin"], check=True)
    _run_git(git_cmd, cwd, ["checkout", target_branch], check=True)
    snapshot = _create_update_snapshot(
        cwd,
        git_cmd,
        upstream=upstream_ref,
        branch=target_branch,
    )
    if update_strategy == "rebase":
        update = _run_git(git_cmd, cwd, ["rebase", upstream_ref], check=False)
    else:
        update = _run_git(git_cmd, cwd, ["merge", "--no-edit", upstream_ref], check=False)
    if update.returncode != 0:
        detail = (update.stderr or update.stdout).strip()
        _rollback_to_snapshot(cwd, git_cmd, strategy=update_strategy, snapshot=snapshot)
        raise UpdateProtectionError(
            f"Protected {update_strategy} failed and was rolled back. {detail} "
            f"{_snapshot_restore_guidance(snapshot, cwd)}"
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
        _rollback_to_snapshot(cwd, git_cmd, strategy=update_strategy, snapshot=snapshot)
        raise UpdateProtectionError(
            f"Post-update verification failed and was rolled back: {summary}. "
            f"{_snapshot_restore_guidance(snapshot, cwd)}"
        )

    return ProtectedUpdateResult(
        branch=target_branch,
        upstream=upstream_ref,
        strategy=update_strategy,
        dry_run=False,
        isolation=update_isolation,
        commands=commands,
        checks=checks,
        snapshot_ref=snapshot.ref,
    )
