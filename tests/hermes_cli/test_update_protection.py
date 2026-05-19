from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from hermes_cli import main as hermes_main
from hermes_cli.update_protection import (
    LocalPatchManifest,
    inspect_git_state,
    load_manifest,
    run_manifest_checks,
    run_protected_update,
    should_block_destructive_update,
)


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def _commit(cwd: Path, filename: str, body: str, message: str) -> str:
    (cwd / filename).write_text(body, encoding="utf-8")
    _git(cwd, "add", filename)
    _git(cwd, "commit", "-m", message)
    return _git(cwd, "rev-parse", "--short", "HEAD")


def _make_repo_with_origin(tmp_path: Path) -> tuple[Path, Path]:
    if shutil.which("git") is None:
        pytest.skip("git is required for update protection tests")

    origin = tmp_path / "origin.git"
    work = tmp_path / "work"
    _git(tmp_path, "init", "--bare", str(origin))
    _git(tmp_path, "clone", str(origin), str(work))
    _git(work, "config", "user.email", "test@example.com")
    _git(work, "config", "user.name", "Hermes Test")
    _commit(work, "README.md", "base\n", "base")
    _git(work, "branch", "-M", "main")
    _git(work, "push", "-u", "origin", "main")
    return origin, work


def test_load_manifest_parses_supported_fields(tmp_path):
    manifest_path = tmp_path / "update-protection.yaml"
    manifest_path.write_text(
        """
protected_branch: smith-crafts/live
upstream_branch: origin/main
strategy: merge
required_commits:
  - 25c1da411
required_files:
  - hermes_cli/continuity.py
required_imports:
  - hermes_cli.continuity
required_commands:
  - handoff
required_tests:
  - tests/cli/test_continuity.py
""",
        encoding="utf-8",
    )

    manifest = load_manifest(manifest_path)

    assert manifest is not None
    assert manifest.protected_branch == "smith-crafts/live"
    assert manifest.upstream_branch == "origin/main"
    assert manifest.strategy == "merge"
    assert manifest.required_files == ("hermes_cli/continuity.py",)
    assert manifest.required_imports == ("hermes_cli.continuity",)
    assert manifest.required_commands == ("handoff",)


def test_run_manifest_checks_files_imports_and_commands(tmp_path, monkeypatch):
    (tmp_path / "present.py").write_text("VALUE = 1\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    manifest = LocalPatchManifest(
        required_files=("present.py", "missing.py"),
        required_imports=("present", "does_not_exist"),
        required_commands=("help", "does-not-exist"),
    )

    results = run_manifest_checks(manifest, tmp_path, include_tests=False)
    by_name = {result.name: result for result in results}

    assert by_name["file:present.py"].ok is True
    assert by_name["file:missing.py"].ok is False
    assert by_name["import:present"].ok is True
    assert by_name["import:does_not_exist"].ok is False
    assert by_name["command:help"].ok is True
    assert by_name["command:does-not-exist"].ok is False


def test_inspect_git_state_detects_ahead_and_divergent_history(tmp_path):
    origin, work = _make_repo_with_origin(tmp_path)
    _commit(work, "local.txt", "local\n", "local change")
    _git(work, "fetch", "origin")

    ahead_state = inspect_git_state(work, ["git"], "origin/main")
    assert ahead_state.ahead == 1
    assert ahead_state.behind == 0
    assert ahead_state.divergent is False

    other = tmp_path / "other"
    _git(tmp_path, "clone", str(origin), str(other))
    _git(other, "config", "user.email", "test@example.com")
    _git(other, "config", "user.name", "Hermes Test")
    _commit(other, "remote.txt", "remote\n", "remote change")
    _git(other, "push", "origin", "main")
    _git(work, "fetch", "origin")

    divergent_state = inspect_git_state(work, ["git"], "origin/main")
    assert divergent_state.ahead == 1
    assert divergent_state.behind == 1
    assert divergent_state.divergent is True


def test_should_block_destructive_update_for_manifest_and_local_commits():
    state = SimpleNamespace(
        branch="smith-crafts/live",
        upstream="origin/main",
        dirty=False,
        ahead=2,
        divergent=True,
    )
    manifest = LocalPatchManifest(
        path=Path("/tmp/update-protection.yaml"),
        protected_branch="smith-crafts/live",
        required_files=("hermes_cli/continuity.py",),
    )

    blocked, reasons = should_block_destructive_update(manifest, state)

    assert blocked is True
    assert any("2 commit" in reason for reason in reasons)
    assert any("protected" in reason for reason in reasons)
    assert any("manifest declares required local checks" in reason for reason in reasons)


def test_protected_update_dry_run_lists_safe_sequence(tmp_path):
    manifest = LocalPatchManifest(
        protected_branch="smith-crafts/live",
        upstream_branch="origin/main",
        strategy="rebase",
    )

    result = run_protected_update(manifest, tmp_path, dry_run=True)

    assert result.dry_run is True
    assert result.commands == (
        ("git", "fetch", "origin"),
        ("git", "checkout", "smith-crafts/live"),
        ("git", "rebase", "origin/main"),
        ("manifest-checks",),
    )


def test_cmd_update_refuses_reset_when_ff_only_fails_with_local_commits(
    monkeypatch,
    tmp_path,
    capsys,
):
    (tmp_path / ".git").mkdir()
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(hermes_main, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(hermes_main, "_run_pre_update_backup", lambda args: None)
    monkeypatch.setattr(hermes_main, "_stash_local_changes_if_needed", lambda *a, **kw: None)
    monkeypatch.setattr("shutil.which", lambda name: None)

    recorded = []

    def fake_run(cmd, **kwargs):
        recorded.append(cmd)
        # Upstream now fetches the branch explicitly: ["git", "fetch", "origin", "main"].
        if cmd[:3] == ["git", "fetch", "origin"]:
            return SimpleNamespace(stdout="", stderr="", returncode=0)
        if cmd == ["git", "rev-parse", "--abbrev-ref", "HEAD"]:
            return SimpleNamespace(stdout="main\n", stderr="", returncode=0)
        # Upstream captures the pre-pull SHA before pulling (auto-rollback guard).
        if cmd == ["git", "rev-parse", "HEAD"]:
            return SimpleNamespace(stdout="abc123def456\n", stderr="", returncode=0)
        if cmd == ["git", "status", "--porcelain"]:
            return SimpleNamespace(stdout="", stderr="", returncode=0)
        if cmd == ["git", "rev-list", "HEAD..origin/main", "--count"]:
            return SimpleNamespace(stdout="3\n", stderr="", returncode=0)
        if cmd == ["git", "rev-parse", "HEAD"]:
            return SimpleNamespace(stdout="localhead1234567890\n", stderr="", returncode=0)
        if cmd == ["git", "pull", "--ff-only", "origin", "main"]:
            return SimpleNamespace(stdout="", stderr="fatal: diverged\n", returncode=128)
        if cmd == ["git", "rev-list", "origin/main..HEAD", "--count"]:
            return SimpleNamespace(stdout="2\n", stderr="", returncode=0)
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr(hermes_main.subprocess, "run", fake_run)

    with pytest.raises(SystemExit):
        hermes_main.cmd_update(SimpleNamespace())

    assert ["git", "reset", "--hard", "origin/main"] not in recorded
    out = capsys.readouterr().out
    assert "Refusing raw update" in out
    assert "--preserve-local" in out


def test_cmd_update_preserve_local_dry_run_does_not_fetch(
    monkeypatch,
    tmp_path,
    capsys,
):
    (tmp_path / ".git").mkdir()
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(hermes_main, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(hermes_main, "_run_pre_update_backup", lambda args: None)

    recorded = []

    def fake_run(cmd, **kwargs):
        recorded.append(cmd)
        if cmd == ["git", "remote", "get-url", "origin"]:
            return SimpleNamespace(stdout="", stderr="", returncode=1)
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr(hermes_main.subprocess, "run", fake_run)

    hermes_main.cmd_update(
        SimpleNamespace(
            preserve_local=True,
            dry_run=True,
            local_branch="smith-crafts/live",
            upstream_branch="origin/main",
            update_strategy="rebase",
        )
    )

    assert ["git", "fetch", "origin"] not in recorded
    out = capsys.readouterr().out
    assert "Protected update dry run" in out
    assert "git checkout smith-crafts/live" in out
