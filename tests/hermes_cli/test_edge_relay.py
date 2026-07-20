from __future__ import annotations

import asyncio
import shutil
import subprocess
import unittest

from hermes_cli.edge_relay import (
    EdgeRelayConfig,
    SshTunnelSupervisor,
    build_ssh_command,
    parse_cli_args,
)


class EdgeRelayConfigTests(unittest.TestCase):
    def test_rejects_non_loopback_listener_or_target(self):
        with self.assertRaisesRegex(ValueError, "loopback"):
            EdgeRelayConfig(
                remote_host="100.91.137.100",
                remote_user="titusclaw",
                listen_host="0.0.0.0",
            )
        with self.assertRaisesRegex(ValueError, "loopback"):
            EdgeRelayConfig(
                remote_host="100.91.137.100",
                remote_user="titusclaw",
                remote_backend_host="100.91.137.100",
            )

    def test_rejects_ssh_option_injection_in_endpoint(self):
        with self.assertRaisesRegex(ValueError, "remote_user"):
            EdgeRelayConfig(
                remote_host="100.91.137.100",
                remote_user="-oProxyCommand=malicious",
            )
        with self.assertRaisesRegex(ValueError, "remote_host"):
            EdgeRelayConfig(
                remote_host="-oProxyCommand=malicious",
                remote_user="titusclaw",
            )

    def test_build_ssh_command_is_transparent_hardened_forward(self):
        config = EdgeRelayConfig(
            remote_host="100.91.137.100",
            remote_user="titusclaw",
            remote_port=9119,
            listen_port=49119,
        )

        self.assertEqual(
            build_ssh_command(config),
            [
                "/usr/bin/ssh",
                "-F",
                "/dev/null",
                "-T",
                "-N",
                "-o",
                "BatchMode=yes",
                "-o",
                "ExitOnForwardFailure=yes",
                "-o",
                "ServerAliveInterval=15",
                "-o",
                "ServerAliveCountMax=3",
                "-o",
                "TCPKeepAlive=yes",
                "-o",
                "ForwardAgent=no",
                "-o",
                "RequestTTY=no",
                "-L",
                "127.0.0.1:49119:127.0.0.1:9119",
                "titusclaw@100.91.137.100",
            ],
        )

    @unittest.skipUnless(shutil.which("ssh"), "OpenSSH is required")
    def test_real_openssh_keeps_the_explicit_forward(self):
        config = EdgeRelayConfig(remote_host="example.invalid", remote_user="hermes")
        command = build_ssh_command(config)
        command.insert(1, "-G")

        resolved = subprocess.run(command, check=True, capture_output=True, text=True)
        forwards = [line for line in resolved.stdout.splitlines() if line.startswith("localforward ")]

        self.assertEqual(len(forwards), 1)
        self.assertIn("49119", forwards[0])
        self.assertIn("9119", forwards[0])

    def test_ipv6_forwarding_and_url_are_bracketed(self):
        config = EdgeRelayConfig(
            remote_host="mini.tailnet",
            remote_user="hermes",
            listen_host="::1",
            remote_backend_host="::1",
        )

        command = build_ssh_command(config)

        self.assertEqual(config.local_base_url, "http://[::1]:49119")
        self.assertEqual(command[command.index("-L") + 1], "[::1]:49119:[::1]:9119")

    def test_cli_args_create_expected_config(self):
        config = parse_cli_args(
            [
                "--remote-host",
                "100.91.137.100",
                "--remote-user",
                "titusclaw",
                "--listen-port",
                "49119",
            ]
        )

        self.assertEqual(config.remote_host, "100.91.137.100")
        self.assertEqual(config.remote_user, "titusclaw")
        self.assertEqual(config.listen_port, 49119)
        self.assertEqual(config.remote_backend_host, "127.0.0.1")


class SshTunnelSupervisorTests(unittest.IsolatedAsyncioTestCase):
    async def test_restarts_failed_tunnel_until_stopped(self):
        calls: list[tuple[str, ...]] = []
        second_started = asyncio.Event()

        class FakeProcess:
            def __init__(self, *, exits_immediately: bool):
                self.returncode = None
                self._done = asyncio.Event()
                if exits_immediately:
                    self.returncode = 255
                    self._done.set()

            async def wait(self):
                await self._done.wait()
                return self.returncode

            def terminate(self):
                self.returncode = 0
                self._done.set()

            def kill(self):
                self.terminate()

        async def create_process(*args):
            calls.append(tuple(args))
            if len(calls) == 1:
                return FakeProcess(exits_immediately=True)
            second_started.set()
            return FakeProcess(exits_immediately=False)

        async def no_delay(_seconds):
            await asyncio.sleep(0)

        config = EdgeRelayConfig(
            remote_host="100.91.137.100",
            remote_user="titusclaw",
            listen_port=49119,
        )
        supervisor = SshTunnelSupervisor(
            config,
            create_process=create_process,
            sleep=no_delay,
        )
        task = asyncio.create_task(supervisor.run())
        await asyncio.wait_for(second_started.wait(), timeout=2)
        self.assertTrue(supervisor.is_running)

        await supervisor.stop()
        await asyncio.wait_for(task, timeout=2)

        self.assertEqual(len(calls), 2)
        self.assertEqual(list(calls[0]), build_ssh_command(config))
        self.assertFalse(supervisor.is_running)

    async def test_stop_interrupts_restart_backoff(self):
        sleep_started = asyncio.Event()
        never_wake = asyncio.Event()

        class FailedProcess:
            returncode = 255

            async def wait(self):
                return self.returncode

        async def create_process(*_args):
            return FailedProcess()

        async def long_sleep(_seconds):
            sleep_started.set()
            await never_wake.wait()

        supervisor = SshTunnelSupervisor(
            EdgeRelayConfig(remote_host="mini", remote_user="hermes"),
            create_process=create_process,
            sleep=long_sleep,
        )
        task = asyncio.create_task(supervisor.run())
        await asyncio.wait_for(sleep_started.wait(), timeout=1)

        await supervisor.stop()
        await asyncio.wait_for(task, timeout=1)

    async def test_process_creation_error_is_retried(self):
        calls = 0
        second_started = asyncio.Event()

        class WaitingProcess:
            returncode = None

            def __init__(self):
                self.done = asyncio.Event()

            async def wait(self):
                await self.done.wait()
                return self.returncode

            def terminate(self):
                self.returncode = 0
                self.done.set()

            def kill(self):
                self.terminate()

        async def create_process(*_args):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise FileNotFoundError("ssh missing")
            second_started.set()
            return WaitingProcess()

        async def no_delay(_seconds):
            await asyncio.sleep(0)

        supervisor = SshTunnelSupervisor(
            EdgeRelayConfig(remote_host="mini", remote_user="hermes"),
            create_process=create_process,
            sleep=no_delay,
        )
        task = asyncio.create_task(supervisor.run())
        await asyncio.wait_for(second_started.wait(), timeout=1)

        await supervisor.stop()
        await asyncio.wait_for(task, timeout=1)
        self.assertEqual(calls, 2)

    async def test_cancelling_run_terminates_and_reaps_child(self):
        started = asyncio.Event()

        class WaitingProcess:
            returncode = None

            def __init__(self):
                self.done = asyncio.Event()
                self.terminated = 0
                self.killed = 0

            async def wait(self):
                await self.done.wait()
                return self.returncode

            def terminate(self):
                self.terminated += 1
                self.returncode = 0
                self.done.set()

            def kill(self):
                self.killed += 1
                self.returncode = -9
                self.done.set()

        process = WaitingProcess()

        async def create_process(*_args):
            started.set()
            return process

        supervisor = SshTunnelSupervisor(
            EdgeRelayConfig(remote_host="mini", remote_user="hermes"),
            create_process=create_process,
        )
        task = asyncio.create_task(supervisor.run())
        await asyncio.wait_for(started.wait(), timeout=1)
        await asyncio.sleep(0)

        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

        self.assertEqual(process.terminated, 1)
        self.assertEqual(process.killed, 0)
        self.assertFalse(supervisor.is_running)

    async def test_stop_during_process_creation_cleans_up_late_child(self):
        create_started = asyncio.Event()
        allow_create = asyncio.Event()

        class WaitingProcess:
            returncode = None

            def __init__(self):
                self.done = asyncio.Event()
                self.terminated = 0

            async def wait(self):
                await self.done.wait()
                return self.returncode

            def terminate(self):
                self.terminated += 1
                self.returncode = 0
                self.done.set()

            def kill(self):
                self.terminate()

        process = WaitingProcess()

        async def create_process(*_args):
            create_started.set()
            await allow_create.wait()
            return process

        supervisor = SshTunnelSupervisor(
            EdgeRelayConfig(remote_host="mini", remote_user="hermes"),
            create_process=create_process,
        )
        task = asyncio.create_task(supervisor.run())
        await asyncio.wait_for(create_started.wait(), timeout=1)

        await supervisor.stop()
        allow_create.set()
        await asyncio.wait_for(task, timeout=1)

        self.assertEqual(process.terminated, 1)
        self.assertFalse(supervisor.is_running)


if __name__ == "__main__":
    unittest.main()
