"""Unit tests for daemon-safe OAuth 2.1 upstream transport support."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from mcp_stack.core.config import MCPStackSettings, UpstreamServerConfig, serialize_upstream_config
from mcp_stack.gateway.upstreams import GatewayOAuth, build_oauth_storage, build_upstream_proxy


def test_serialize_upstream_config_includes_oauth_fields() -> None:
    cfg = UpstreamServerConfig(
        transport="http",
        url="https://api.mobbin.com/mcp",
        oauth=True,
        oauth_scopes=["openid"],
        oauth_callback_port=53682,
    )
    payload = serialize_upstream_config(cfg)
    assert payload["oauth"] is True
    assert payload["oauth_scopes"] == ["openid"]
    assert payload["oauth_callback_port"] == 53682


@pytest.mark.asyncio
async def test_gateway_oauth_blocks_browser_in_daemon_mode(tmp_path: Path) -> None:
    oauth = GatewayOAuth(
        "https://api.mobbin.com/mcp",
        scopes=["openid"],
        token_storage=build_oauth_storage(tmp_path / "oauth"),
        callback_port=53682,
        allow_browser=False,
    )
    with patch("webbrowser.open") as mock_open:
        with pytest.raises(RuntimeError, match="mcp-stack upstream oauth-login"):
            await oauth.redirect_handler("https://example.com/auth")
        with pytest.raises(RuntimeError, match="mcp-stack upstream oauth-login"):
            await oauth.callback_handler()
    mock_open.assert_not_called()


def test_build_upstream_proxy_supports_oauth(tmp_path: Path) -> None:
    settings = MCPStackSettings()
    cfg = UpstreamServerConfig(
        transport="http",
        url="https://api.mobbin.com/mcp",
        oauth=True,
        oauth_scopes=["openid"],
        oauth_callback_port=53682,
        profiles=["macos"],
    )
    with patch(
        "mcp_stack.gateway.upstreams.DEFAULT_OAUTH_STORAGE_DIR",
        tmp_path / "oauth",
    ):
        proxy, info = build_upstream_proxy("mobbin", cfg, settings)
    assert proxy is not None
    assert info["status"] == "proxy"
    assert info["target"] == "https://api.mobbin.com/mcp"
