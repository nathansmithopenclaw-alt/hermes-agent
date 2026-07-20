"""Resilient loopback SSH transport for a remote Hermes backend.

OpenSSH local forwarding is a transparent TCP relay, so it carries Hermes HTTP
and WebSocket traffic without an application-level proxy. Both the MacBook
listener and Mac mini backend target are required to be loopback addresses.
"""
from __future__ import annotations

import argparse
import asyncio
import ipaddress
import re
import sys
from dataclasses import dataclass
from typing import Awaitable, Callable, Sequence


@dataclass(frozen=True, slots=True)
class EdgeRelayConfig:
    """Configuration for one transparent SSH local forward."""

    remote_host: str
    remote_user: str
    remote_port: int = 9119
    remote_backend_host: str = "127.0.0.1"
    listen_host: str = "127.0.0.1"
    listen_port: int = 49119
    ssh_path: str = "/usr/bin/ssh"
    server_alive_interval: int = 15
    server_alive_count_max: int = 3

    def __post_init__(self) -> None:
        for field_name, value in (
            ("listen_host", self.listen_host),
            ("remote_backend_host", self.remote_backend_host),
        ):
            try:
                address = ipaddress.ip_address(value)
            except ValueError as exc:
                raise ValueError(f"{field_name} must be a numeric loopback address") from exc
            if not address.is_loopback:
                raise ValueError(f"{field_name} must be a loopback address")

        for name, port in (
            ("remote_port", self.remote_port),
            ("listen_port", self.listen_port),
        ):
            if not 1 <= port <= 65535:
                raise ValueError(f"{name} must be between 1 and 65535")

        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9._-]*", self.remote_user):
            raise ValueError("remote_user is not a valid SSH username")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]*", self.remote_host):
            raise ValueError("remote_host is not a valid hostname or address")

    @property
    def local_base_url(self) -> str:
        return f"http://{_format_forward_host(self.listen_host)}:{self.listen_port}"


def _format_forward_host(host: str) -> str:
    """Bracket numeric IPv6 hosts for OpenSSH forwards and URLs."""
    return f"[{host}]" if ipaddress.ip_address(host).version == 6 else host


def build_ssh_command(config: EdgeRelayConfig) -> list[str]:
    """Return the hardened OpenSSH argument vector; no shell is involved."""
    return [
        config.ssh_path,
        # Do not load ~/.ssh/config: inherited forwarding directives can widen
        # the relay beyond loopback. Default identities and known-hosts paths
        # still work; callers provide the concrete host rather than an alias.
        "-F",
        "/dev/null",
        "-T",
        "-N",
        "-o",
        "BatchMode=yes",
        "-o",
        "ExitOnForwardFailure=yes",
        "-o",
        f"ServerAliveInterval={config.server_alive_interval}",
        "-o",
        f"ServerAliveCountMax={config.server_alive_count_max}",
        "-o",
        "TCPKeepAlive=yes",
        "-o",
        "ForwardAgent=no",
        "-o",
        "RequestTTY=no",
        "-L",
        (
            f"{_format_forward_host(config.listen_host)}:{config.listen_port}:"
            f"{_format_forward_host(config.remote_backend_host)}:{config.remote_port}"
        ),
        f"{config.remote_user}@{config.remote_host}",
    ]


class SshTunnelSupervisor:
    """Keep the SSH process alive with bounded exponential restart backoff."""

    def __init__(
        self,
        config: EdgeRelayConfig,
        *,
        create_process: Callable[..., Awaitable] = asyncio.create_subprocess_exec,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.config = config
        self._create_process = create_process
        self._sleep = sleep
        self._stopping = asyncio.Event()
        self._process = None
        self._process_cleanup_lock = asyncio.Lock()

    @property
    def is_running(self) -> bool:
        return self._process is not None and self._process.returncode is None

    async def run(self) -> None:
        delay = 0.25
        while not self._stopping.is_set():
            process = None
            try:
                process = await self._create_process(*build_ssh_command(self.config))
                self._process = process
                # stop() may have run while process creation was in flight.
                if self._stopping.is_set():
                    await self._terminate_process(process)
                    break
                await process.wait()
            except asyncio.CancelledError:
                if process is not None:
                    await asyncio.shield(self._terminate_process(process))
                raise
            except OSError as exc:
                print(f"edge relay: could not start SSH: {exc}", file=sys.stderr)
            finally:
                if (
                    process is not None
                    and process.returncode is not None
                    and self._process is process
                ):
                    self._process = None
            if self._stopping.is_set():
                break
            sleep_task = asyncio.ensure_future(self._sleep(delay))
            stop_task = asyncio.create_task(self._stopping.wait())
            _done, pending = await asyncio.wait(
                {sleep_task, stop_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
            for task in pending:
                try:
                    await task
                except asyncio.CancelledError:
                    pass
            delay = min(delay * 2, 15.0)

    async def stop(self) -> None:
        self._stopping.set()
        process = self._process
        if process is None:
            return
        await self._terminate_process(process)

    async def _terminate_process(self, process) -> None:
        """Terminate and reap one owned child exactly once."""
        async with self._process_cleanup_lock:
            try:
                if process.returncode is None:
                    try:
                        process.terminate()
                    except ProcessLookupError:
                        pass
                try:
                    await asyncio.wait_for(process.wait(), timeout=5)
                except asyncio.TimeoutError:
                    try:
                        process.kill()
                    except ProcessLookupError:
                        pass
                    await process.wait()
            finally:
                if self._process is process:
                    self._process = None


def parse_cli_args(argv: Sequence[str] | None = None) -> EdgeRelayConfig:
    parser = argparse.ArgumentParser(
        prog="hermes-edge-relay",
        description="Forward a localhost port to a loopback-bound remote Hermes backend over SSH.",
    )
    parser.add_argument("--remote-host", required=True)
    parser.add_argument("--remote-user", required=True)
    parser.add_argument("--remote-port", type=int, default=9119)
    parser.add_argument("--remote-backend-host", default="127.0.0.1")
    parser.add_argument("--listen-host", default="127.0.0.1")
    parser.add_argument("--listen-port", type=int, default=49119)
    parser.add_argument("--ssh-path", default="/usr/bin/ssh")
    args = parser.parse_args(argv)
    return EdgeRelayConfig(
        remote_host=args.remote_host,
        remote_user=args.remote_user,
        remote_port=args.remote_port,
        remote_backend_host=args.remote_backend_host,
        listen_host=args.listen_host,
        listen_port=args.listen_port,
        ssh_path=args.ssh_path,
    )


async def run_edge_relay(config: EdgeRelayConfig) -> None:
    """Run the supervised transparent SSH forward until cancelled."""
    supervisor = SshTunnelSupervisor(config)
    try:
        await supervisor.run()
    finally:
        await supervisor.stop()


def main(argv: Sequence[str] | None = None) -> int:
    config = parse_cli_args(argv)
    try:
        asyncio.run(run_edge_relay(config))
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
