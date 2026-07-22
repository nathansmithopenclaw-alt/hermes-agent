import json
import subprocess

from hermes_cli import durable_action


def test_run_durable_action_persists_success(tmp_path, monkeypatch):
    status_path = tmp_path / "actions" / "status.json"
    seen = []

    def fake_run(command, check=False):
        seen.append((command, check))
        running = json.loads(status_path.read_text(encoding="utf-8"))
        assert running["operation_id"] == "a" * 32
        assert running["state"] == "running"
        assert running["exit_code"] is None
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(durable_action.subprocess, "run", fake_run)

    exit_code = durable_action.run_durable_action(
        operation_id="a" * 32,
        status_path=status_path,
        command=["python", "-m", "hermes_cli.main", "update"],
    )

    assert exit_code == 0
    assert seen == [(["python", "-m", "hermes_cli.main", "update"], False)]
    completed = json.loads(status_path.read_text(encoding="utf-8"))
    assert completed["operation_id"] == "a" * 32
    assert completed["state"] == "succeeded"
    assert completed["exit_code"] == 0
    assert completed["completed_at"] >= completed["started_at"]


def test_run_durable_action_persists_nonzero_exit(tmp_path, monkeypatch):
    status_path = tmp_path / "status.json"
    monkeypatch.setattr(
        durable_action.subprocess,
        "run",
        lambda command, check=False: subprocess.CompletedProcess(command, 17),
    )

    exit_code = durable_action.run_durable_action(
        operation_id="b" * 32,
        status_path=status_path,
        command=["hermes", "update"],
    )

    assert exit_code == 17
    completed = json.loads(status_path.read_text(encoding="utf-8"))
    assert completed["state"] == "failed"
    assert completed["exit_code"] == 17


def test_run_durable_action_persists_spawn_failure(tmp_path, monkeypatch):
    status_path = tmp_path / "status.json"

    def fail_run(command, check=False):
        raise OSError("cannot spawn")

    monkeypatch.setattr(durable_action.subprocess, "run", fail_run)

    exit_code = durable_action.run_durable_action(
        operation_id="c" * 32,
        status_path=status_path,
        command=["missing"],
    )

    assert exit_code == 127
    completed = json.loads(status_path.read_text(encoding="utf-8"))
    assert completed["state"] == "failed"
    assert completed["exit_code"] == 127
    assert completed["error"] == "cannot spawn"
