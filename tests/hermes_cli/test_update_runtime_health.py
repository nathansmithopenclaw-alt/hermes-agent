from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from types import SimpleNamespace
from urllib.error import HTTPError

import pytest

from hermes_cli import config as hermes_config
from hermes_cli import main as hermes_main


def test_update_health_gate_accepts_loopback_json(monkeypatch, capsys):
    monkeypatch.setattr(
        hermes_config,
        "load_config",
        lambda: {"updates": {"health_urls": ["http://127.0.0.1:9119/api/status"]}},
    )

    class Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self):
            return b'{"gateway_running": true}'

    calls = []

    def fake_urlopen(url, timeout):
        calls.append((url, timeout))
        return Response()

    monkeypatch.setattr(hermes_main, "_open_update_health_url", fake_urlopen)

    hermes_main._verify_configured_update_health_urls(timeout=1)

    assert calls == [("http://127.0.0.1:9119/api/status", 1)]
    assert "Runtime health check passed" in capsys.readouterr().out


@pytest.mark.parametrize(
    "redirect_target",
    [
        "http://192.0.2.1/status",
        "http://[2001:db8::1]/status",
        "http://localhost:9/status",
        "https://example.com/status",
    ],
)
def test_update_health_probe_never_follows_redirects(redirect_target):
    class RedirectHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(302)
            self.send_header("Location", redirect_target)
            self.end_headers()

        def log_message(self, format, *args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), RedirectHandler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with pytest.raises(HTTPError) as exc_info:
            hermes_main._open_update_health_url(
                f"http://127.0.0.1:{server.server_port}/status",
                timeout=1,
            )
        assert exc_info.value.code == 302
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=1)


@pytest.mark.parametrize(
    "health_urls",
    [
        "http://127.0.0.1:9119/api/status",
        ["file:///tmp/status"],
        ["http://example.com/status"],
        ["http://user:password@127.0.0.1:9119/status"],
    ],
)
def test_update_health_gate_rejects_unsafe_config(monkeypatch, health_urls):
    monkeypatch.setattr(
        hermes_config,
        "load_config",
        lambda: {"updates": {"health_urls": health_urls}},
    )

    with pytest.raises(RuntimeError):
        hermes_main._verify_configured_update_health_urls(timeout=1)


def test_protected_activation_rollback_restores_snapshot(monkeypatch, tmp_path):
    calls: list[tuple] = []
    monkeypatch.setattr(hermes_main, "PROJECT_ROOT", tmp_path)

    def fake_run(command, **kwargs):
        calls.append((command, kwargs))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(hermes_main.subprocess, "run", fake_run)
    monkeypatch.setattr(
        hermes_main,
        "_clear_bytecode_cache",
        lambda root: calls.append(("clear-bytecode", root)) or 0,
    )
    monkeypatch.setattr(
        hermes_main,
        "_write_update_incomplete_marker",
        lambda: calls.append(("mark-incomplete",)),
    )
    monkeypatch.setattr(
        hermes_main,
        "_kill_stale_dashboard_processes",
        lambda **kwargs: calls.append(("kill-dashboard", kwargs)),
    )
    monkeypatch.setattr("hermes_cli.gateway.is_macos", lambda: False)

    restored = hermes_main._rollback_failed_protected_activation(
        SimpleNamespace(snapshot_ref="refs/snapshots/pre-update-test"),
        ["git"],
    )

    assert restored is True
    assert calls[0][0] == ["git", "reset", "--hard", "refs/snapshots/pre-update-test"]
    assert ("mark-incomplete",) in calls
    assert any(call[0] == "kill-dashboard" for call in calls)


def test_windows_protected_post_activation_failure_never_uses_zip_fallback(monkeypatch):
    rollback_calls = []
    zip_calls = []
    protected_result = SimpleNamespace(snapshot_ref="refs/snapshots/pre-update-test")
    error = hermes_main.subprocess.CalledProcessError(1, ["dependency-install"])

    monkeypatch.setattr(hermes_main.sys, "platform", "win32")
    monkeypatch.setattr(
        hermes_main,
        "_rollback_failed_protected_activation",
        lambda result, git_cmd: rollback_calls.append((result, git_cmd)) or True,
    )
    monkeypatch.setattr(hermes_main, "_update_via_zip", lambda args: zip_calls.append(args))

    with pytest.raises(SystemExit) as exc_info:
        hermes_main._handle_update_subprocess_failure(
            error,
            SimpleNamespace(),
            protected_result,
            ["git"],
        )

    assert exc_info.value.code == 1
    assert rollback_calls == [(protected_result, ["git"])]
    assert zip_calls == []


def test_windows_pre_activation_git_failure_can_use_zip_fallback(monkeypatch):
    args = SimpleNamespace()
    zip_calls = []
    error = hermes_main.subprocess.CalledProcessError(1, ["git", "fetch"])

    monkeypatch.setattr(hermes_main.sys, "platform", "win32")
    monkeypatch.setattr(hermes_main, "_update_via_zip", lambda received: zip_calls.append(received))

    hermes_main._handle_update_subprocess_failure(error, args, None, ["git"])

    assert zip_calls == [args]
