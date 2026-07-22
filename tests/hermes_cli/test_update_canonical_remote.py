from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from hermes_cli import config as hermes_config
from hermes_cli import main as hermes_main
import hermes_cli.update_protection as update_protection
from hermes_cli.update_protection import (
    LocalPatchManifest,
    ProtectedFleetPolicy,
    ProtectedUpdateResult,
    UpdateProtectionError,
    assert_manifest_covers_local_commits,
    parse_protected_fleet_policy,
    prepare_canonical_authority,
    publish_canonical_authority,
    run_canonical_consumer_update,
)


def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=check,
        capture_output=True,
        text=True,
    )


def _configure_repo(cwd: Path) -> None:
    _git(cwd, "config", "user.email", "tests@example.com")
    _git(cwd, "config", "user.name", "Hermes Tests")


def _commit(cwd: Path, path: str, body: str, message: str) -> str:
    target = cwd / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(body, encoding="utf-8")
    _git(cwd, "add", path)
    _git(cwd, "commit", "-m", message)
    return _git(cwd, "rev-parse", "HEAD").stdout.strip()


def _seed_canonical_fleet(tmp_path: Path) -> tuple[Path, Path, Path, str]:
    canonical = tmp_path / "canonical.git"
    authority = tmp_path / "authority"
    consumer = tmp_path / "consumer"
    _git(tmp_path, "init", "--bare", str(canonical))
    _git(tmp_path, "init", "-b", "main", str(authority))
    _configure_repo(authority)
    _commit(authority, "base.txt", "base\n", "base")
    _git(authority, "remote", "add", "canonical", str(canonical))
    _git(authority, "push", "canonical", "main")
    _git(authority, "checkout", "-b", "smith-crafts/live")
    protected_sha = _commit(authority, "local.py", "LOCAL = True\n", "local feature")
    _git(authority, "push", "canonical", "smith-crafts/live")

    _git(tmp_path, "clone", str(canonical), str(consumer))
    _configure_repo(consumer)
    _git(consumer, "remote", "rename", "origin", "canonical")
    _git(consumer, "fetch", "canonical", "main")
    _git(consumer, "checkout", "-b", "smith-crafts/live", "canonical/smith-crafts/live")
    return canonical, authority, consumer, protected_sha


def test_parse_protected_fleet_policy_defaults_to_standalone():
    assert parse_protected_fleet_policy(None, protected_branch="smith-crafts/live") == ProtectedFleetPolicy()


def test_parse_protected_fleet_policy_requires_safe_remote_and_branch():
    policy = parse_protected_fleet_policy(
        {"role": "authority", "remote": "fork", "branch": "smith-crafts/live"},
        protected_branch="ignored",
    )
    assert policy == ProtectedFleetPolicy(
        role="authority",
        remote="fork",
        branch="smith-crafts/live",
    )

    for raw in (
        {"role": "authority", "remote": "--upload-pack=evil"},
        {"role": "consumer", "remote": "fork", "branch": "--help"},
        {"role": "consumer", "remote": "fork", "branch": "bad..branch"},
        {"role": "unknown", "remote": "fork"},
    ):
        with pytest.raises(UpdateProtectionError):
            parse_protected_fleet_policy(raw, protected_branch="smith-crafts/live")


def test_manifest_must_cover_every_non_merge_local_commit(tmp_path):
    _, authority, _, protected_sha = _seed_canonical_fleet(tmp_path)
    manifest = LocalPatchManifest(
        protected_branch="smith-crafts/live",
        upstream_branch="main",
        required_commits=(protected_sha[:12],),
    )

    assert_manifest_covers_local_commits(manifest, authority)

    with pytest.raises(UpdateProtectionError, match="not covered"):
        assert_manifest_covers_local_commits(
            LocalPatchManifest(
                protected_branch="smith-crafts/live",
                upstream_branch="main",
            ),
            authority,
        )


def test_consumer_fast_forwards_to_verified_canonical_commit(tmp_path, monkeypatch):
    _, authority, consumer, protected_sha = _seed_canonical_fleet(tmp_path)
    next_sha = _commit(authority, "next.py", "NEXT = True\n", "next protected feature")
    _git(authority, "push", "canonical", "smith-crafts/live")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "consumer-home"))
    manifest = LocalPatchManifest(
        protected_branch="smith-crafts/live",
        upstream_branch="canonical/main",
        required_commits=(protected_sha[:12], next_sha[:12]),
        required_files=("local.py", "next.py"),
    )

    result = run_canonical_consumer_update(
        manifest,
        consumer,
        remote="canonical",
        canonical_branch="smith-crafts/live",
    )

    assert result.strategy == "ff-only"
    assert result.isolation == "worktree"
    assert _git(consumer, "rev-parse", "HEAD").stdout.strip() == next_sha
    assert _git(consumer, "status", "--porcelain").stdout.strip() == ""


def test_consumer_rejects_divergent_local_history(tmp_path, monkeypatch):
    _, authority, consumer, protected_sha = _seed_canonical_fleet(tmp_path)
    _commit(consumer, "consumer-only.py", "NO = True\n", "consumer divergence")
    canonical_sha = _commit(authority, "authority-only.py", "YES = True\n", "authority update")
    _git(authority, "push", "canonical", "smith-crafts/live")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "consumer-home"))
    manifest = LocalPatchManifest(
        protected_branch="smith-crafts/live",
        upstream_branch="canonical/main",
        required_commits=(protected_sha[:12], canonical_sha[:12]),
    )

    with pytest.raises(UpdateProtectionError, match="fast-forward"):
        run_canonical_consumer_update(
            manifest,
            consumer,
            remote="canonical",
            canonical_branch="smith-crafts/live",
        )


def test_consumer_rejects_noop_and_requires_backend_first(tmp_path, monkeypatch):
    _, _, consumer, protected_sha = _seed_canonical_fleet(tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "consumer-home"))
    manifest = LocalPatchManifest(
        protected_branch="smith-crafts/live",
        upstream_branch="canonical/main",
        required_commits=(protected_sha[:12],),
    )

    with pytest.raises(UpdateProtectionError, match="connected backend first"):
        run_canonical_consumer_update(
            manifest,
            consumer,
            remote="canonical",
            canonical_branch="smith-crafts/live",
        )


def test_consumer_pins_verified_sha_if_remote_tracking_ref_moves(tmp_path, monkeypatch):
    _, authority, consumer, protected_sha = _seed_canonical_fleet(tmp_path)
    verified_sha = _commit(authority, "verified.py", "VERIFIED = True\n", "verified update")
    _git(authority, "push", "canonical", "smith-crafts/live")
    unverified_sha = _commit(authority, "unverified.py", "UNVERIFIED = True\n", "unverified update")
    _git(authority, "push", "canonical", f"{unverified_sha}:refs/heads/unverified")
    _git(consumer, "fetch", "canonical", "unverified")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "consumer-home"))
    manifest = LocalPatchManifest(
        protected_branch="smith-crafts/live",
        upstream_branch="canonical/main",
        required_commits=(protected_sha[:12], verified_sha[:12]),
        required_files=("local.py", "verified.py"),
    )
    original_run_git = update_protection._run_git
    moved = False

    def racing_run_git(git_cmd, cwd, args, **kwargs):
        nonlocal moved
        result = original_run_git(git_cmd, cwd, args, **kwargs)
        if not moved and args[:2] == ["worktree", "add"]:
            _git(
                consumer,
                "update-ref",
                "refs/remotes/canonical/smith-crafts/live",
                unverified_sha,
            )
            moved = True
        return result

    monkeypatch.setattr(update_protection, "_run_git", racing_run_git)
    run_canonical_consumer_update(
        manifest,
        consumer,
        remote="canonical",
        canonical_branch="smith-crafts/live",
    )

    assert moved is True
    assert _git(consumer, "rev-parse", "HEAD").stdout.strip() == verified_sha


def test_authority_preflight_and_lease_protected_publish(tmp_path):
    canonical, authority, _, protected_sha = _seed_canonical_fleet(tmp_path)
    manifest = LocalPatchManifest(
        protected_branch="smith-crafts/live",
        upstream_branch="main",
        required_commits=(protected_sha[:12],),
    )
    expected = prepare_canonical_authority(
        manifest,
        authority,
        remote="canonical",
        canonical_branch="smith-crafts/live",
    )
    next_sha = _commit(authority, "published.py", "OK = True\n", "published update")

    published = publish_canonical_authority(
        authority,
        remote="canonical",
        canonical_branch="smith-crafts/live",
        expected_remote_sha=expected,
        candidate_sha=next_sha,
    )

    assert published == next_sha
    remote_sha = _git(tmp_path, "--git-dir", str(canonical), "rev-parse", "smith-crafts/live").stdout.strip()
    assert remote_sha == next_sha


def test_authority_publish_rejects_stale_lease(tmp_path):
    canonical, authority, _, protected_sha = _seed_canonical_fleet(tmp_path)
    manifest = LocalPatchManifest(
        protected_branch="smith-crafts/live",
        upstream_branch="main",
        required_commits=(protected_sha[:12],),
    )
    expected = prepare_canonical_authority(
        manifest,
        authority,
        remote="canonical",
        canonical_branch="smith-crafts/live",
    )
    candidate_sha = _commit(authority, "local-next.py", "LOCAL = True\n", "local next")

    racer = tmp_path / "racer"
    _git(tmp_path, "clone", str(canonical), str(racer))
    _configure_repo(racer)
    _git(racer, "checkout", "-b", "smith-crafts/live", "origin/smith-crafts/live")
    raced_sha = _commit(racer, "raced.py", "RACED = True\n", "raced update")
    _git(racer, "push", "origin", "smith-crafts/live")

    with pytest.raises(UpdateProtectionError, match="lease"):
        publish_canonical_authority(
            authority,
            remote="canonical",
            canonical_branch="smith-crafts/live",
            expected_remote_sha=expected,
            candidate_sha=candidate_sha,
        )

    remote_sha = _git(tmp_path, "--git-dir", str(canonical), "rev-parse", "smith-crafts/live").stdout.strip()
    assert remote_sha == raced_sha


def test_authority_publish_rejects_branch_move_after_candidate_capture(tmp_path):
    canonical, authority, _, protected_sha = _seed_canonical_fleet(tmp_path)
    manifest = LocalPatchManifest(
        protected_branch="smith-crafts/live",
        upstream_branch="main",
        required_commits=(protected_sha[:12],),
    )
    expected = prepare_canonical_authority(
        manifest,
        authority,
        remote="canonical",
        canonical_branch="smith-crafts/live",
    )
    candidate_sha = _commit(authority, "candidate.py", "SAFE = True\n", "candidate")
    _commit(authority, "moved.py", "MOVED = True\n", "branch moved")

    with pytest.raises(UpdateProtectionError, match="moved after verification"):
        publish_canonical_authority(
            authority,
            remote="canonical",
            canonical_branch="smith-crafts/live",
            expected_remote_sha=expected,
            candidate_sha=candidate_sha,
        )

    remote_sha = _git(tmp_path, "--git-dir", str(canonical), "rev-parse", "smith-crafts/live").stdout.strip()
    assert remote_sha == protected_sha


def test_authority_publish_reconciles_lost_success_response(tmp_path, monkeypatch):
    canonical, authority, _, protected_sha = _seed_canonical_fleet(tmp_path)
    manifest = LocalPatchManifest(
        protected_branch="smith-crafts/live",
        upstream_branch="main",
        required_commits=(protected_sha[:12],),
    )
    expected = prepare_canonical_authority(
        manifest,
        authority,
        remote="canonical",
        canonical_branch="smith-crafts/live",
    )
    candidate_sha = _commit(authority, "candidate.py", "SAFE = True\n", "candidate")
    original_run_git = update_protection._run_git

    def lost_response(git_cmd, cwd, args, **kwargs):
        if args and args[0] == "push":
            accepted = original_run_git(git_cmd, cwd, args, **kwargs)
            assert accepted.returncode == 0
            return subprocess.CompletedProcess(args, 1, stdout="", stderr="connection lost")
        return original_run_git(git_cmd, cwd, args, **kwargs)

    monkeypatch.setattr(update_protection, "_run_git", lost_response)
    published = publish_canonical_authority(
        authority,
        remote="canonical",
        canonical_branch="smith-crafts/live",
        expected_remote_sha=expected,
        candidate_sha=candidate_sha,
    )

    assert published == candidate_sha
    remote_sha = _git(tmp_path, "--git-dir", str(canonical), "rev-parse", "smith-crafts/live").stdout.strip()
    assert remote_sha == candidate_sha


def test_cmd_update_consumer_dry_run_uses_canonical_fast_forward(
    tmp_path,
    monkeypatch,
    capsys,
):
    (tmp_path / ".git").mkdir()
    home = tmp_path / "home"
    home.mkdir()
    (home / "update-protection.yaml").write_text(
        "protected_branch: smith-crafts/live\n"
        "upstream_branch: origin/main\n"
        "strategy: merge\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(hermes_main, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(
        hermes_config,
        "load_config",
        lambda: {
            "updates": {
                "protected_fleet": {
                    "role": "consumer",
                    "remote": "fork",
                    "branch": "smith-crafts/live",
                }
            }
        },
    )
    calls = []

    def fake_consumer(*args, **kwargs):
        calls.append(kwargs)
        return ProtectedUpdateResult(
            branch="smith-crafts/live",
            upstream="fork/smith-crafts/live",
            strategy="ff-only",
            dry_run=True,
            isolation="worktree",
            commands=(("git", "merge", "--ff-only", "fork/smith-crafts/live"),),
        )

    monkeypatch.setattr(update_protection, "run_canonical_consumer_update", fake_consumer)
    monkeypatch.setattr(
        update_protection,
        "run_protected_update",
        lambda *a, **kw: pytest.fail("consumer must not create a protected merge"),
    )

    hermes_main.cmd_update(
        SimpleNamespace(
            preserve_local=False,
            harvest=False,
            dry_run=True,
            worktree=False,
            force_destructive_update=False,
        )
    )

    assert calls == [
        {
            "remote": "fork",
            "canonical_branch": "smith-crafts/live",
            "git_cmd": ["git"],
            "dry_run": True,
            "fetch": False,
            "python_executable": hermes_main.sys.executable,
        }
    ]
    assert "git merge --ff-only fork/smith-crafts/live" in capsys.readouterr().out


def test_cmd_update_authority_dry_run_includes_canonical_publish(
    tmp_path,
    monkeypatch,
    capsys,
):
    (tmp_path / ".git").mkdir()
    home = tmp_path / "home"
    home.mkdir()
    (home / "update-protection.yaml").write_text(
        "protected_branch: smith-crafts/live\n"
        "upstream_branch: origin/main\n"
        "strategy: merge\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(hermes_main, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(
        hermes_config,
        "load_config",
        lambda: {
            "updates": {
                "protected_fleet": {
                    "role": "authority",
                    "remote": "fork",
                    "branch": "smith-crafts/live",
                },
                "health_urls": ["http://127.0.0.1:9119/api/status"],
            }
        },
    )
    monkeypatch.setattr(
        update_protection,
        "run_protected_update",
        lambda *a, **kw: ProtectedUpdateResult(
            branch="smith-crafts/live",
            upstream="origin/main",
            strategy="merge",
            dry_run=True,
            isolation="worktree",
            commands=(("manifest-checks",),),
        ),
    )

    hermes_main.cmd_update(
        SimpleNamespace(
            preserve_local=False,
            harvest=False,
            dry_run=True,
            worktree=False,
            force_destructive_update=False,
        )
    )

    output = capsys.readouterr().out
    assert "git fetch fork smith-crafts/live" in output
    assert "verify manifest coverage for non-merge local commits" in output
    assert "git push --force-with-lease fork smith-crafts/live" in output


def test_authority_role_requires_health_url(tmp_path, monkeypatch, capsys):
    home = tmp_path / "home"
    home.mkdir()
    (home / "update-protection.yaml").write_text(
        "protected_branch: smith-crafts/live\n"
        "upstream_branch: origin/main\n"
        "strategy: merge\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(
        hermes_config,
        "load_config",
        lambda: {
            "updates": {
                "protected_fleet": {
                    "role": "authority",
                    "remote": "fork",
                    "branch": "smith-crafts/live",
                },
                "health_urls": [],
            }
        },
    )

    with pytest.raises(SystemExit) as exc_info:
        hermes_main._resolve_protected_update_policy(
            SimpleNamespace(
                preserve_local=False,
                harvest=False,
                force_destructive_update=False,
            )
        )

    assert exc_info.value.code == 1
    assert "requires at least one updates.health_urls" in capsys.readouterr().out


def test_configured_fleet_role_without_manifest_fails_closed(
    tmp_path,
    monkeypatch,
    capsys,
):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(
        hermes_config,
        "load_config",
        lambda: {
            "updates": {
                "protected_fleet": {
                    "role": "authority",
                    "remote": "fork",
                    "branch": "smith-crafts/live",
                }
            }
        },
    )

    with pytest.raises(SystemExit) as exc_info:
        hermes_main._resolve_protected_update_policy(
            SimpleNamespace(
                preserve_local=False,
                harvest=False,
                force_destructive_update=False,
            )
        )

    assert exc_info.value.code == 1
    assert "requires update-protection.yaml" in capsys.readouterr().out


def test_explicit_destructive_override_can_bypass_missing_fleet_manifest(
    tmp_path,
    monkeypatch,
):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(
        hermes_config,
        "load_config",
        lambda: {
            "updates": {
                "protected_fleet": {
                    "role": "authority",
                    "remote": "fork",
                    "branch": "smith-crafts/live",
                }
            }
        },
    )

    manifest, protected, policy = hermes_main._resolve_protected_update_policy(
        SimpleNamespace(
            preserve_local=False,
            harvest=False,
            force_destructive_update=True,
        )
    )

    assert manifest is None
    assert protected is False
    assert policy.role == "authority"
