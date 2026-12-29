#!/bin/bash
set -euo pipefail
# Export MCP_*_AUTH_TOKEN values from .env into the macOS GUI launchd session
# without printing or logging any secret values.
source /Users/spencer/repos/mcp-server/deploy/launchd/load_mcp_tokens.sh

for key in \
    MCP_ANTIGRAVITY_AUTH_TOKEN \
    MCP_GEMINI_AUTH_TOKEN \
    MCP_CLAUDE_AUTH_TOKEN \
    MCP_CURSOR_AUTH_TOKEN \
    MCP_CODEX_AUTH_TOKEN \
    MCP_OMNIGENT_AUTH_TOKEN \
    MCP_OPENAI_AUTH_TOKEN \
    MCP_OPENAI_TUNNEL_AUTH_TOKEN \
    MCP_DEFAULT_AUTH_TOKEN; do
    val="${!key:-}"
    if [ -n "$val" ]; then
        /bin/launchctl setenv "$key" "$val"
    fi
done
unset key val
