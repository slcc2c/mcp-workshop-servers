#!/bin/bash
set -euo pipefail
cd /Users/spencer/repos/mcp-server

export BUZZ_BIN="/Users/spencer/.local/bin/buzz"
export BUZZ_RELAY_URL="${BUZZ_RELAY_URL:-https://buzz.slcc2c.com}"
export BUZZ_KEY_FILE="${BUZZ_KEY_FILE:-/Users/spencer/.local/share/buzz/keys/owner.json}"
export MLFLOW_TRACKING_URI="${MLFLOW_TRACKING_URI:-http://127.0.0.1:5002}"
export BUZZ_MLFLOW_EXPERIMENT="${BUZZ_MLFLOW_EXPERIMENT:-buzz-agents}"
export MLFLOW_DISABLE_AGENT_HINT=1
export BUZZ_MCP_HOST="127.0.0.1"
export BUZZ_MCP_PORT="9014"

/Users/spencer/repos/mcp-server/.venv/bin/mcp-stack service rotate-logs --max-mb 10 >/dev/null 2>&1 || true

exec /Users/spencer/repos/mcp-server/.venv/bin/python /Users/spencer/repos/mcp-server/scripts/buzz_mcp_server.py
