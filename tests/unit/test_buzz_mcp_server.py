"""Unit tests for the Buzz MCP server."""
from __future__ import annotations

import importlib.util
from pathlib import Path
from unittest.mock import patch

import pytest

SCRIPT_PATH = Path(__file__).resolve().parents[2] / "scripts" / "buzz_mcp_server.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("buzz_mcp_server", SCRIPT_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_resolve_channel_id_passthrough_uuid():
    mod = _load_module()
    cid = "12345678-1234-1234-1234-1234567890ab"
    assert mod.resolve_channel_id(cid) == cid


def test_resolve_channel_id_by_name():
    mod = _load_module()
    sample = [
        {"id": "11111111-1111-1111-1111-111111111111", "name": "general"},
        {"id": "22222222-2222-2222-2222-222222222222", "name": "agents"},
    ]
    with patch.object(mod, "_run_buzz", return_value=sample):
        assert mod.resolve_channel_id("#agents") == "22222222-2222-2222-2222-222222222222"
        assert mod.resolve_channel_id("general") == "11111111-1111-1111-1111-111111111111"
        with pytest.raises(ValueError):
            mod.resolve_channel_id("nonexistent")


def test_buzz_post_and_reply_invoke_cli():
    mod = _load_module()
    with patch.object(mod, "_run_buzz", return_value={"accepted": True}) as mock_run:
        res = mod.buzz_post_message("11111111-1111-1111-1111-111111111111", "hello")
        assert res == {"accepted": True}
        mock_run.assert_called_once_with(
            [
                "messages",
                "send",
                "--channel",
                "11111111-1111-1111-1111-111111111111",
                "--content",
                "hello",
            ]
        )

    with patch.object(mod, "_run_buzz", return_value={"accepted": True}) as mock_run:
        res = mod.buzz_reply_thread("11111111-1111-1111-1111-111111111111", "abc123", "reply")
        assert res == {"accepted": True}
        mock_run.assert_called_once_with(
            [
                "messages",
                "send",
                "--channel",
                "11111111-1111-1111-1111-111111111111",
                "--reply-to",
                "abc123",
                "--content",
                "reply",
            ]
        )


def test_buzz_search_unscoped_uses_messages_search():
    mod = _load_module()
    expected = [{"id": "e1", "content": "factory ok", "created_at": 100}]
    with patch.object(mod, "_run_buzz", return_value=expected) as mock_run:
        res = mod.buzz_search("factory", limit=15)
        assert res == expected
        mock_run.assert_called_once_with(
            ["messages", "search", "--query", "factory", "--limit", "15"]
        )


def test_buzz_search_channel_scoped_uses_raw_query_and_compacts():
    import json

    mod = _load_module()
    cid = "11111111-1111-1111-1111-111111111111"
    raw_events = [
        {
            "id": "ev1",
            "pubkey": "pk1",
            "kind": 9,
            "content": "factory hit",
            "created_at": 123,
            "tags": [],
            "sig": "s",
        },
        "ignored-non-dict",
    ]

    def fake_run(args):
        if args == ["channels", "list"]:
            return [{"id": cid, "name": "infra"}]
        assert args[0:2] == ["raw", "query"]
        flt = json.loads(args[2])
        assert flt == {
            "kinds": [9, 40002, 45001, 45003],
            "search": "factory",
            "#h": [cid],
            "limit": 5,
        }
        return raw_events

    with patch.object(mod, "_run_buzz", side_effect=fake_run):
        res_by_name = mod.buzz_search("factory", channel="#infra", limit=5)
        res_by_uuid = mod.buzz_search("factory", channel=cid, limit=5)
    assert res_by_name == [{"id": "ev1", "content": "factory hit", "created_at": 123}]
    assert res_by_uuid == [{"id": "ev1", "content": "factory hit", "created_at": 123}]


def test_buzz_search_clamps_limit():
    mod = _load_module()
    with patch.object(mod, "_run_buzz", return_value=[]) as mock_run:
        mod.buzz_search("q", limit=0)
        assert mock_run.call_args[0][0] == ["messages", "search", "--query", "q", "--limit", "1"]
        mod.buzz_search("q", limit=500)
        assert mock_run.call_args[0][0] == ["messages", "search", "--query", "q", "--limit", "100"]
