from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from hermes_cli import config as hermes_config
from hermes_cli import main as hermes_main
from hermes_cli.update_protection import (
    CheckResult,
    DerivedManifestResult,
    LocalPatchManifest,
    ProtectedUpdateResult,
    UpdateProtectionError,
    derive_manifest,
    ensure_rerere,
    harvest_local_changes,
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
    (cwd / filename).parent.mkdir(parents=True, exist_ok=True)
    (cwd / filename).write_text(body, encoding="utf-8")
    _git(cwd, "add", filename)
    _git(cwd, "commit", "-m", message)
    return _git(cwd, "rev-parse", "--short", "HEAD")


def _assert_no_protected_update_worktree_residue(
    cwd: Path,
    hermes_home: Path | None = None,
) -> None:
    worktrees = _git(cwd, "worktree", "list", "--porcelain")
    branches = _git(cwd, "branch", "--format=%(refname:short)")
    assert "update-worktrees" not in worktrees
    assert "hermes/protected-update/" not in branches
    if hermes_home is not None:
        update_worktrees = hermes_home / "update-worktrees"
        if update_worktrees.exists():
            assert list(update_worktrees.iterdir()) == []


def test_filter_protected_update_status_ignores_managed_install_marker():
    status = "?? .install_method\n"

    assert hermes_main._filter_protected_update_status(status) == ()


def test_filter_protected_update_status_keeps_real_source_changes():
    status = "?? .install_method\n M hermes_cli/main.py\n?? local-feature.py\n"

    assert hermes_main._filter_protected_update_status(status) == (
        " M hermes_cli/main.py",
        "?? local-feature.py",
    )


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


def test_load_manifest_rejects_empty_scalar_check(tmp_path):
    manifest_path = tmp_path / "update-protection.yaml"
    manifest_path.write_text('required_commits: ""\n', encoding="utf-8")

    with pytest.raises(UpdateProtectionError, match="non-empty strings"):
        load_manifest(manifest_path)


@pytest.mark.parametrize(
    "body, field",
    [
        ("protected_branch: --help\n", "protected_branch"),
        ("upstream_branch: bad..ref\n", "upstream_branch"),
        ("upstream_branch: origin/--upload-pack=evil\n", "upstream_branch"),
        ("required_commits: [abc123]\n", "required_commits"),
        ("required_commits: [not-a-commit]\n", "required_commits"),
    ],
)
def test_load_manifest_rejects_unsafe_refs_and_commit_prefixes(tmp_path, body, field):
    manifest_path = tmp_path / "update-protection.yaml"
    manifest_path.write_text(body, encoding="utf-8")

    with pytest.raises(UpdateProtectionError, match=field):
        load_manifest(manifest_path)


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


def test_protected_update_worktree_matches_in_place_fast_forward(tmp_path, monkeypatch):
    origin, in_place = _make_repo_with_origin(tmp_path)
    hermes_home = tmp_path / "home"
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    base = _git(in_place, "rev-parse", "HEAD")
    _git(in_place, "checkout", "-b", "smith-crafts/live", base)
    _git(in_place, "checkout", "main")
    _commit(in_place, "upstream.txt", "UPSTREAM = 1\n", "upstream")
    _git(in_place, "push", "origin", "main")
    _git(in_place, "fetch", "origin")
    _git(in_place, "checkout", "smith-crafts/live")

    isolated = tmp_path / "isolated"
    _git(tmp_path, "clone", str(origin), str(isolated))
    _git(isolated, "config", "user.email", "test@example.com")
    _git(isolated, "config", "user.name", "Hermes Test")
    _git(isolated, "checkout", "-b", "smith-crafts/live", base)

    manifest = LocalPatchManifest(
        protected_branch="smith-crafts/live",
        upstream_branch="origin/main",
        strategy="merge",
        required_files=("upstream.txt",),
    )

    in_place_result = run_protected_update(manifest, in_place, fetch=False)
    isolated_result = run_protected_update(
        manifest,
        isolated,
        isolation="worktree",
        fetch=False,
    )

    assert in_place_result.isolation == "in_place"
    assert isolated_result.isolation == "worktree"
    assert isolated_result.snapshot_ref is not None
    assert _git(isolated, "rev-parse", isolated_result.snapshot_ref) == base
    assert _git(isolated, "rev-parse", "HEAD") == _git(in_place, "rev-parse", "HEAD")
    assert _git(isolated, "status", "--porcelain") == ""
    assert _git(in_place, "status", "--porcelain") == ""
    _assert_no_protected_update_worktree_residue(isolated, hermes_home)


def test_protected_update_worktree_conflict_leaves_live_tree_unchanged(
    tmp_path,
    monkeypatch,
):
    _origin, work = _make_repo_with_origin(tmp_path)
    hermes_home = tmp_path / "home"
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    _git(work, "checkout", "-b", "smith-crafts/live")
    before_local_head = _commit(work, "README.md", "local\n", "local edit")
    _git(work, "checkout", "main")
    _commit(work, "README.md", "upstream\n", "upstream edit")
    _git(work, "checkout", "smith-crafts/live")
    before_head = _git(work, "rev-parse", "HEAD")
    before_status = _git(work, "status", "--porcelain")
    before_readme = (work / "README.md").read_text(encoding="utf-8")
    manifest = LocalPatchManifest(
        protected_branch="smith-crafts/live",
        upstream_branch="main",
        strategy="merge",
    )

    with pytest.raises(UpdateProtectionError) as exc:
        run_protected_update(manifest, work, isolation="worktree", fetch=False)

    assert _git(work, "rev-parse", "HEAD") == before_head
    assert _git(work, "rev-parse", "--short", "HEAD") == before_local_head
    assert _git(work, "status", "--porcelain") == before_status
    assert (work / "README.md").read_text(encoding="utf-8") == before_readme
    assert "live checkout was not changed" in str(exc.value)
    _assert_no_protected_update_worktree_residue(work, hermes_home)


def test_derive_manifest_from_git_history_preserves_allowlists_and_backup(tmp_path):
    _origin, work = _make_repo_with_origin(tmp_path)
    _git(work, "checkout", "-b", "smith-crafts/live")
    first_sha = _commit(work, "hermes_cli/local_feature.py", "VALUE = 1\n", "local feature")
    second_sha = _commit(work, "tests/test_local_feature.py", "def test_ok(): pass\n", "local test")
    _commit(work, "website/ignored.md", "ignore\n", "ignored website doc")
    _commit(work, "execution-reports/ignored.txt", "ignore\n", "ignored report")
    _commit(work, "deleted.txt", "deleted\n", "deleted file")
    _git(work, "rm", "deleted.txt")
    _git(work, "commit", "-m", "remove deleted file")

    manifest_path = tmp_path / "update-protection.yaml"
    manifest_path.write_text(
        """# Existing Smith Crafts manifest
# Keep this header.
protected_branch: old
upstream_branch: origin/main
strategy: merge
required_commits:
  - deadbeef
required_files:
  - old.py
required_imports:
  - hermes_cli.local_feature
required_commands:
  - handoff
required_tests: []
""",
        encoding="utf-8",
    )

    result = derive_manifest(
        work,
        protected_branch="smith-crafts/live",
        upstream_branch="origin/main",
        strategy="merge",
        manifest_path=manifest_path,
        import_allowlist=("hermes_cli.local_feature",),
        commands=("handoff",),
    )

    assert result.backup_path is not None
    assert result.backup_path.exists()
    assert result.before_counts["commits"] == 1
    assert result.after_counts["commits"] == 6
    assert result.manifest.required_commits[:2] == (first_sha, second_sha)
    assert result.manifest.required_files == (
        "hermes_cli/local_feature.py",
        "tests/test_local_feature.py",
    )
    assert result.manifest.required_tests == ("tests/test_local_feature.py",)
    assert result.manifest.required_imports == ("hermes_cli.local_feature",)
    assert result.manifest.required_commands == ("handoff",)
    rendered = manifest_path.read_text(encoding="utf-8")
    assert "# Existing Smith Crafts manifest" in rendered
    assert "# local feature" in rendered
    assert "website/ignored.md" not in rendered
    assert "execution-reports/ignored.txt" not in rendered
    assert "deleted.txt" not in rendered


def test_derive_manifest_dry_run_does_not_write(tmp_path):
    _origin, work = _make_repo_with_origin(tmp_path)
    _git(work, "checkout", "-b", "smith-crafts/live")
    _commit(work, "local.py", "VALUE = 1\n", "local")
    manifest_path = tmp_path / "update-protection.yaml"

    result = derive_manifest(
        work,
        protected_branch="smith-crafts/live",
        upstream_branch="origin/main",
        strategy="merge",
        manifest_path=manifest_path,
        dry_run=True,
    )

    assert result.dry_run is True
    assert not manifest_path.exists()
    assert "local.py" in result.yaml_text


def test_harvest_local_changes_returns_none_when_clean(tmp_path):
    _origin, work = _make_repo_with_origin(tmp_path)
    _git(work, "checkout", "-b", "smith-crafts/live")

    assert harvest_local_changes(work, branch="smith-crafts/live") is None


def test_harvest_local_changes_commits_tracked_and_untracked_files(tmp_path):
    _origin, work = _make_repo_with_origin(tmp_path)
    _git(work, "checkout", "-b", "smith-crafts/live")
    (work / "README.md").write_text("changed\n", encoding="utf-8")
    (work / "new.txt").write_text("new\n", encoding="utf-8")

    sha = harvest_local_changes(work, branch="smith-crafts/live")

    assert sha == _git(work, "rev-parse", "HEAD")
    assert _git(work, "status", "--porcelain") == ""
    assert "chore(harvest): pre-update harvest" in _git(work, "log", "-1", "--format=%s")
    assert "README.md" in _git(work, "show", "--name-only", "--format=", "HEAD")
    assert "new.txt" in _git(work, "show", "--name-only", "--format=", "HEAD")


def test_ensure_rerere_enables_config_idempotently(tmp_path):
    _origin, work = _make_repo_with_origin(tmp_path)

    ensure_rerere(work)
    ensure_rerere(work)

    assert _git(work, "config", "--get", "rerere.enabled") == "true"
    assert _git(work, "config", "--get", "rerere.autoupdate") == "true"


def test_protected_update_rolls_back_when_verification_fails(tmp_path, monkeypatch):
    _origin, work = _make_repo_with_origin(tmp_path)
    hermes_home = tmp_path / "home"
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    _git(work, "checkout", "-b", "smith-crafts/live")
    pre_update_head = _commit(work, "local.py", "VALUE = 1\n", "local")
    _git(work, "checkout", "main")
    _commit(work, "upstream.py", "UPSTREAM = 1\n", "upstream")
    _git(work, "checkout", "smith-crafts/live")
    manifest = LocalPatchManifest(
        protected_branch="smith-crafts/live",
        upstream_branch="main",
        strategy="merge",
        required_files=("missing-after-update.py",),
    )

    with pytest.raises(UpdateProtectionError) as exc:
        run_protected_update(manifest, work, fetch=False)

    assert _git(work, "rev-parse", "--short", "HEAD") == pre_update_head
    assert _git(work, "status", "--porcelain") == ""
    assert "rolled back" in str(exc.value)
    refs = _git(work, "for-each-ref", "--format=%(refname)", "refs/snapshots")
    assert "refs/snapshots/pre-update-" in refs
    snapshot_dirs = list((hermes_home / "update-snapshots").glob("*"))
    assert len(snapshot_dirs) == 1
    assert (snapshot_dirs[0] / "local-diff.patch").exists()
    assert (snapshot_dirs[0] / "protected-commits.patch").exists()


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


def test_cmd_update_preserve_local_worktree_dry_run_does_not_fetch(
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
            worktree=True,
            dry_run=True,
            local_branch="smith-crafts/live",
            upstream_branch="origin/main",
            update_strategy="merge",
        )
    )

    assert ["git", "fetch", "origin"] not in recorded
    out = capsys.readouterr().out
    assert "Protected update dry run" in out
    assert "git worktree add -b <temp-merge-branch> <temp-worktree-dir> smith-crafts/live" in out
    assert "git merge --ff-only <temp-merge-branch>" in out


def test_cmd_update_manifest_policy_enables_dry_run_without_preserve_flag(
    monkeypatch,
    tmp_path,
    capsys,
):
    (tmp_path / ".git").mkdir()
    home = tmp_path / "home"
    home.mkdir()
    manifest_path = home / "update-protection.yaml"
    manifest_path.write_text(
        "protected_branch: smith-crafts/live\n"
        "upstream_branch: origin/main\n"
        "strategy: merge\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(hermes_main, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(
        hermes_main,
        "_run_pre_update_backup",
        lambda args: pytest.fail("dry-run must not create a backup"),
    )

    import hermes_cli.update_protection as update_protection

    protected_calls = []

    def fake_protected_update(*args, **kwargs):
        protected_calls.append(kwargs)
        return ProtectedUpdateResult(
            branch="smith-crafts/live",
            upstream="origin/main",
            strategy="merge",
            dry_run=True,
            isolation=kwargs["isolation"],
        )

    monkeypatch.setattr(update_protection, "run_protected_update", fake_protected_update)

    hermes_main.cmd_update(
        SimpleNamespace(
            preserve_local=False,
            harvest=False,
            dry_run=True,
            worktree=False,
            force_destructive_update=False,
        )
    )

    assert protected_calls == [
        {
            "git_cmd": ["git"],
            "branch": None,
            "upstream": None,
            "strategy": None,
            "isolation": "worktree",
            "dry_run": True,
            "fetch": False,
            "python_executable": sys.executable,
        }
    ]
    assert "Protected update dry run" in capsys.readouterr().out


def test_cmd_update_preserve_local_refuses_dirty_tree_without_harvest(
    monkeypatch,
    tmp_path,
    capsys,
):
    (tmp_path / ".git").mkdir()
    manifest_path = tmp_path / "update-protection.yaml"
    manifest_path.write_text(
        "protected_branch: smith-crafts/live\nupstream_branch: origin/main\nstrategy: merge\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(hermes_main, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(hermes_main, "_run_pre_update_backup", lambda args: None)
    monkeypatch.setattr(hermes_main, "_invalidate_update_cache", lambda: None)
    monkeypatch.setattr(hermes_main, "_clear_bytecode_cache", lambda root: 0)
    monkeypatch.setattr(hermes_main, "_install_python_dependencies_with_optional_fallback", lambda *a, **kw: None)
    monkeypatch.setattr(hermes_main, "_refresh_active_lazy_features", lambda: None)
    monkeypatch.setattr(hermes_main, "_update_node_dependencies", lambda: None)
    monkeypatch.setattr(hermes_main, "_build_web_ui", lambda *a, **kw: True)
    monkeypatch.setattr(hermes_main, "_kill_stale_dashboard_processes", lambda *a, **kw: None)
    monkeypatch.setattr(hermes_main, "_print_curator_first_run_notice", lambda: None)
    monkeypatch.setattr(hermes_main, "_print_curator_recent_run_notice", lambda: None)
    monkeypatch.setattr(hermes_main, "_ensure_fhs_path_guard", lambda: None)
    monkeypatch.setattr(hermes_config, "get_missing_env_vars", lambda required_only=True: [])
    monkeypatch.setattr(hermes_config, "get_missing_config_fields", lambda: [])
    monkeypatch.setattr(hermes_config, "check_config_version", lambda: (5, 5))
    monkeypatch.setattr(hermes_config, "migrate_config", lambda **kw: {"env_added": [], "config_added": []})
    monkeypatch.setattr("shutil.which", lambda name: None)

    recorded = []

    def fake_run(cmd, **kwargs):
        recorded.append(cmd)
        if cmd == ["git", "remote", "get-url", "origin"]:
            return SimpleNamespace(stdout="", stderr="", returncode=1)
        # Upstream now fetches the branch explicitly: ["git", "fetch", "origin", <branch>].
        if cmd[:3] == ["git", "fetch", "origin"]:
            return SimpleNamespace(stdout="", stderr="", returncode=0)
        if cmd == ["git", "rev-parse", "--abbrev-ref", "HEAD"]:
            return SimpleNamespace(stdout="smith-crafts/live\n", stderr="", returncode=0)
        if cmd == ["git", "status", "--porcelain"]:
            return SimpleNamespace(stdout=" M local.py\n", stderr="", returncode=0)
        if cmd == [sys.executable, "-m", "pip", "--version"]:
            return SimpleNamespace(stdout="pip 0\n", stderr="", returncode=0)
        if cmd[:2] == ["ps", "-A"]:
            return SimpleNamespace(stdout="", stderr="", returncode=0)
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr(hermes_main.subprocess, "run", fake_run)

    with pytest.raises(SystemExit):
        hermes_main.cmd_update(
            SimpleNamespace(
                preserve_local=False,
                dry_run=False,
                harvest=False,
                update_protection_manifest=str(manifest_path),
            )
        )

    assert ["git", "merge", "--no-edit", "origin/main"] not in recorded
    out = capsys.readouterr().out
    assert "refuses to run with uncommitted changes" in out
    assert "hermes update --harvest" in out


def test_cmd_update_harvest_commits_derives_then_runs_protected_update(
    monkeypatch,
    tmp_path,
    capsys,
):
    (tmp_path / ".git").mkdir()
    manifest_path = tmp_path / "update-protection.yaml"
    manifest = LocalPatchManifest(
        path=manifest_path,
        protected_branch="smith-crafts/live",
        upstream_branch="origin/main",
        strategy="merge",
        required_imports=("hermes_cli.local_feature",),
        required_commands=("handoff",),
    )
    manifest_path.write_text(
        "protected_branch: smith-crafts/live\nupstream_branch: origin/main\nstrategy: merge\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(hermes_main, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(hermes_main, "_run_pre_update_backup", lambda args: None)
    monkeypatch.setattr(hermes_main, "_is_fork", lambda origin_url: True)
    post_update_calls = []
    monkeypatch.setattr(hermes_main, "_invalidate_update_cache", lambda: post_update_calls.append("cache"))
    monkeypatch.setattr(
        hermes_main,
        "_clear_bytecode_cache",
        lambda root: post_update_calls.append("bytecode") or 0,
    )
    monkeypatch.setattr(hermes_main, "_install_python_dependencies_with_optional_fallback", lambda *a, **kw: None)
    monkeypatch.setattr(hermes_main, "_refresh_active_lazy_features", lambda: None)
    monkeypatch.setattr(hermes_main, "_update_node_dependencies", lambda: None)
    monkeypatch.setattr(hermes_main, "_build_web_ui", lambda *a, **kw: True)
    monkeypatch.setattr(
        hermes_main,
        "_kill_stale_dashboard_processes",
        lambda *a, **kw: post_update_calls.append("dashboard-restart"),
    )
    monkeypatch.setattr(
        hermes_main,
        "_sync_with_upstream_if_needed",
        lambda *a, **kw: post_update_calls.append("fork-sync"),
    )
    monkeypatch.setattr(hermes_main, "_print_curator_first_run_notice", lambda: None)
    monkeypatch.setattr(hermes_main, "_print_curator_recent_run_notice", lambda: None)
    monkeypatch.setattr(hermes_main, "_ensure_fhs_path_guard", lambda: None)
    monkeypatch.setattr(hermes_config, "get_missing_env_vars", lambda required_only=True: [])
    monkeypatch.setattr(hermes_config, "get_missing_config_fields", lambda: [])
    monkeypatch.setattr(hermes_config, "check_config_version", lambda: (5, 5))
    monkeypatch.setattr(hermes_config, "migrate_config", lambda **kw: {"env_added": [], "config_added": []})
    monkeypatch.setattr("shutil.which", lambda name: None)

    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        if cmd == ["git", "remote", "get-url", "origin"]:
            return SimpleNamespace(stdout="", stderr="", returncode=1)
        # Upstream now fetches the branch explicitly: ["git", "fetch", "origin", <branch>].
        if cmd[:3] == ["git", "fetch", "origin"]:
            return SimpleNamespace(stdout="", stderr="", returncode=0)
        if cmd == ["git", "rev-parse", "--abbrev-ref", "HEAD"]:
            return SimpleNamespace(stdout="smith-crafts/live\n", stderr="", returncode=0)
        if cmd == ["git", "status", "--porcelain"]:
            return SimpleNamespace(stdout=" M local.py\n", stderr="", returncode=0)
        if cmd == [sys.executable, "-m", "pip", "--version"]:
            return SimpleNamespace(stdout="pip 0\n", stderr="", returncode=0)
        if cmd[:2] == ["ps", "-A"]:
            return SimpleNamespace(stdout="", stderr="", returncode=0)
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr(hermes_main.subprocess, "run", fake_run)

    import hermes_cli.update_protection as update_protection

    monkeypatch.setattr(update_protection, "load_manifest", lambda path=None, **kw: manifest)
    monkeypatch.setattr(
        update_protection,
        "harvest_local_changes",
        lambda *a, **kw: "1234567890abcdef",
    )
    derived = DerivedManifestResult(
        manifest=manifest,
        manifest_path=manifest_path,
        yaml_text="",
        before_counts={"commits": 1, "files": 1, "tests": 0, "imports": 1, "commands": 1},
        after_counts={"commits": 2, "files": 2, "tests": 1, "imports": 1, "commands": 1},
    )
    monkeypatch.setattr(update_protection, "derive_manifest", lambda *a, **kw: derived)
    protected_calls = []

    def fake_protected_update(*args, **kwargs):
        protected_calls.append(kwargs)
        return ProtectedUpdateResult(
            branch="smith-crafts/live",
            upstream="origin/main",
            strategy="merge",
            dry_run=False,
            checks=(CheckResult("file:local.py", True, "exists"),),
        )

    monkeypatch.setattr(
        update_protection,
        "run_protected_update",
        fake_protected_update,
    )

    hermes_main.cmd_update(
        SimpleNamespace(
            preserve_local=False,
            harvest=True,
            dry_run=False,
            update_protection_manifest=str(manifest_path),
        )
    )

    out = capsys.readouterr().out
    assert "Harvested local changes: 1234567890ab" in out
    assert "Derived update-protection manifest" in out
    assert "Protected branch 'smith-crafts/live' updated" in out
    assert post_update_calls[:2] == ["cache", "bytecode"]
    assert "dashboard-restart" in post_update_calls
    assert "fork-sync" not in post_update_calls
    assert protected_calls[0]["isolation"] == "worktree"
    assert ["git", "fetch", "origin", "--", "main"] in calls
    assert ["git", "fetch", "origin", "smith-crafts/live"] not in calls
