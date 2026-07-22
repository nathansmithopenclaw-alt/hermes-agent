"""Detached action wrapper with restart-surviving terminal status."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import subprocess
import time
from typing import Sequence

from utils import atomic_json_write


def _write_status(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_json_write(path, payload, indent=None, separators=(",", ":"))


def run_durable_action(
    *,
    operation_id: str,
    status_path: Path,
    command: Sequence[str],
) -> int:
    """Run one command and persist its exact terminal result atomically."""
    if not command:
        raise ValueError("durable action command must not be empty")

    started_at = time.time()
    base = {
        "operation_id": operation_id,
        "pid": os.getpid(),
        "started_at": started_at,
    }
    _write_status(
        status_path,
        {
            **base,
            "state": "running",
            "exit_code": None,
            "completed_at": None,
        },
    )

    error = None
    try:
        completed = subprocess.run(list(command), check=False)
        exit_code = int(completed.returncode)
    except OSError as exc:
        exit_code = 127
        error = str(exc)

    payload = {
        **base,
        "state": "succeeded" if exit_code == 0 else "failed",
        "exit_code": exit_code,
        "completed_at": time.time(),
    }
    if error:
        payload["error"] = error[:1000]
    _write_status(status_path, payload)
    return exit_code


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--operation-id", required=True)
    parser.add_argument("--status-path", required=True)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    command = list(args.command)
    if command and command[0] == "--":
        command = command[1:]
    if not command:
        raise SystemExit("durable action command must follow --")
    return run_durable_action(
        operation_id=args.operation_id,
        status_path=Path(args.status_path),
        command=command,
    )


if __name__ == "__main__":
    raise SystemExit(main())
