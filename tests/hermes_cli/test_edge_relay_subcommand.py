from __future__ import annotations

import argparse
import unittest

from hermes_cli.subcommands.edge_relay import build_edge_relay_parser


class EdgeRelaySubcommandTests(unittest.TestCase):
    def test_parser_routes_edge_relay_with_remote_endpoint(self):
        parser = argparse.ArgumentParser()
        subparsers = parser.add_subparsers(dest="command")
        handler = object()
        build_edge_relay_parser(subparsers, cmd_edge_relay=handler)

        args = parser.parse_args(
            [
                "edge-relay",
                "--remote-host",
                "100.91.137.100",
                "--remote-user",
                "titusclaw",
                "--listen-port",
                "19119",
            ]
        )

        self.assertEqual(args.command, "edge-relay")
        self.assertEqual(args.remote_host, "100.91.137.100")
        self.assertEqual(args.remote_user, "titusclaw")
        self.assertEqual(args.listen_port, 19119)
        self.assertIs(args.func, handler)


if __name__ == "__main__":
    unittest.main()
