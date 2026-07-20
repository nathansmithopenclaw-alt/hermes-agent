"""Parser for the ``hermes edge-relay`` command."""
from __future__ import annotations

from typing import Callable


def build_edge_relay_parser(subparsers, *, cmd_edge_relay: Callable) -> None:
    parser = subparsers.add_parser(
        "edge-relay",
        help="Expose a remote Hermes backend through a resilient localhost SSH relay",
        description=(
            "Run a loopback-only HTTP/WebSocket relay backed by a supervised SSH "
            "local-forward. Intended for Hermes Desktop remote connections."
        ),
    )
    parser.add_argument("--remote-host", required=True, help="Remote Hermes/SSH host")
    parser.add_argument("--remote-user", required=True, help="Remote SSH username")
    parser.add_argument("--remote-port", type=int, default=9119, help="Remote Hermes port (default 9119)")
    parser.add_argument(
        "--remote-backend-host",
        default="127.0.0.1",
        help="Remote loopback bind address (default 127.0.0.1)",
    )
    parser.add_argument("--listen-host", default="127.0.0.1", help="Loopback listen host")
    parser.add_argument("--listen-port", type=int, default=49119, help="Local Desktop endpoint port")
    parser.add_argument("--ssh-path", default="/usr/bin/ssh", help="Path to OpenSSH client")
    parser.set_defaults(func=cmd_edge_relay)
