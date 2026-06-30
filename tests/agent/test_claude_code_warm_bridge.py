import os

import pytest

from agent import claude_code_warm_bridge as wb
from agent import claude_code_cli_adapter as adapter


def test_grant_store_create_get_and_expiry():
    store = wb.GrantStore(ttl=1000.0)
    g = store.create(["read_file", "web_search"], task_id="t1", user_task="do x")
    assert g.token and store.get(g.token) is g
    assert store.get("nope") is None
    assert store.get(None) is None

    # zero-TTL store expires immediately
    expired = wb.GrantStore(ttl=0.0)
    g2 = expired.create(["read_file"], None, None)
    assert expired.get(g2.token) is None


def test_warm_registry_filters_to_allowed():
    reg = wb.WarmRegistry()
    reg._schemas = {
        "read_file": {"description": "read", "parameters": {"type": "object"}},
        "web_search": {"description": "search", "parameters": {"type": "object"}},
        "exec_bash": {"description": "bash", "parameters": {"type": "object"}},
    }
    reg.ready = True
    names = sorted(t.name for t in reg.tool_objects({"read_file", "web_search"}))
    assert names == ["read_file", "web_search"]
    # a tool not in the grant must never be exposed
    assert reg.tool_objects({"exec_bash"})[0].name == "exec_bash"
    assert reg.tool_objects(set()) == []


def test_warm_registry_defaults_missing_params_schema():
    reg = wb.WarmRegistry()
    reg._schemas = {"x": {"description": "d", "parameters": None}}
    reg.ready = True
    tool = reg.tool_objects({"x"})[0]
    assert tool.inputSchema == {"type": "object", "properties": {}}


def test_build_warm_bridge_config_disabled_returns_none(monkeypatch):
    monkeypatch.delenv("HERMES_CLAUDE_CODE_WARM_BRIDGE", raising=False)
    assert adapter.build_warm_bridge_config(["read_file"]) is None
    monkeypatch.setenv("HERMES_CLAUDE_CODE_WARM_BRIDGE", "0")
    assert adapter.build_warm_bridge_config(["read_file"]) is None


def test_build_warm_bridge_config_no_endpoint_returns_none(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_CLAUDE_CODE_WARM_BRIDGE", "1")
    # Point HERMES_HOME at an empty dir so endpoint.json is absent.
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    assert adapter.build_warm_bridge_config(["read_file"]) is None


def test_endpoint_and_admin_paths_under_hermes_home(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    assert wb.admin_token_path() == tmp_path / "cc-bridge" / "admin.token"
    assert wb.endpoint_path() == tmp_path / "cc-bridge" / "endpoint.json"


def test_main_refuses_non_loopback_bind(monkeypatch):
    rc = wb.main(["--host", "0.0.0.0", "--port", "8765"])
    assert rc == 2
