"""FastMCP Streamable-HTTP server exposing self-hosted Block Buzz workspace tools with MLflow 3.x tracing."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

from fastmcp import FastMCP
from starlette.requests import Request
from starlette.responses import JSONResponse

BUZZ_BIN = os.environ.get("BUZZ_BIN", "/Users/spencer/.local/bin/buzz")
BUZZ_RELAY_URL = os.environ.get("BUZZ_RELAY_URL", "https://buzz.slcc2c.com")
BUZZ_KEY_FILE = Path(os.environ.get("BUZZ_KEY_FILE", "/Users/spencer/.local/share/buzz/keys/owner.json"))
MLFLOW_TRACKING_URI = os.environ.get("MLFLOW_TRACKING_URI", "http://127.0.0.1:5002")
MLFLOW_EXPERIMENT = os.environ.get("BUZZ_MLFLOW_EXPERIMENT", "buzz-agents")

_MLFLOW_READY = False
try:
    import mlflow  # type: ignore[import-untyped]

    os.environ.setdefault("MLFLOW_DISABLE_AGENT_HINT", "1")
    mlflow.set_tracking_uri(MLFLOW_TRACKING_URI)
    mlflow.set_experiment(MLFLOW_EXPERIMENT)
    _MLFLOW_READY = True
except Exception:
    mlflow = None  # type: ignore[assignment]


def _trace_tool(fn: Any) -> Any:
    if _MLFLOW_READY and mlflow is not None:
        return mlflow.trace(span_type="TOOL")(fn)
    return fn


def _load_private_key() -> str:
    env_key = os.environ.get("BUZZ_PRIVATE_KEY", "").strip()
    if env_key:
        return env_key
    if BUZZ_KEY_FILE.is_file():
        data = json.loads(BUZZ_KEY_FILE.read_text(encoding="utf-8"))
        sec = str(data.get("secret_hex") or "").strip()
        if sec:
            return sec
    raise RuntimeError(f"Buzz private key not found in BUZZ_PRIVATE_KEY or {BUZZ_KEY_FILE}")


def _run_buzz(args: list[str], *, timeout_s: float = 15.0) -> Any:
    env = os.environ.copy()
    env["BUZZ_RELAY_URL"] = BUZZ_RELAY_URL
    env["BUZZ_PRIVATE_KEY"] = _load_private_key()
    proc = subprocess.run(
        [BUZZ_BIN, "--format", "compact", "--relay", BUZZ_RELAY_URL, *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout_s,
    )
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
        raise RuntimeError(f"buzz {' '.join(args[:2])} failed: {detail}")
    raw = proc.stdout.strip()
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return {"raw": raw}


def resolve_channel_id(channel: str) -> str:
    """Resolve a channel UUID or human-readable name (with optional leading '#') to a channel UUID."""
    target = channel.strip()
    if not target:
        raise ValueError("channel must not be empty")
    if len(target) == 36 and target.count("-") == 4:
        return target
    slug = target.lstrip("#").lower()
    channels = _run_buzz(["channels", "list"])
    if isinstance(channels, list):
        for row in channels:
            if str(row.get("name") or "").strip().lower() == slug:
                cid = str(row.get("id") or row.get("channel_id") or "").strip()
                if cid:
                    return cid
    raise ValueError(f"Channel not found: {channel}")


mcp = FastMCP(
    "buzz",
    instructions="Self-hosted Block Buzz workspace channels, messages, threads, and member queries.",
)


@mcp.custom_route("/health", methods=["GET"])
async def health(_request: Request) -> JSONResponse:
    return JSONResponse(
        {
            "status": "ok",
            "service": "buzz-mcp",
            "relay_url": BUZZ_RELAY_URL,
            "mlflow_tracing": _MLFLOW_READY,
        }
    )


@mcp.tool()
@_trace_tool
def buzz_list_channels() -> Any:
    """List channels visible in the Buzz workspace."""
    return _run_buzz(["channels", "list"])


@mcp.tool()
@_trace_tool
def buzz_create_channel(
    name: str,
    description: str = "",
    visibility: str = "open",
    channel_type: str = "stream",
) -> Any:
    """Create a new Buzz channel (visibility: open|private, channel_type: stream|forum)."""
    args = [
        "channels",
        "create",
        "--name",
        name.strip(),
        "--type",
        channel_type,
        "--visibility",
        visibility,
    ]
    if description.strip():
        args.extend(["--description", description.strip()])
    return _run_buzz(args)


@mcp.tool()
@_trace_tool
def buzz_read_messages(channel: str, limit: int = 25) -> Any:
    """Read recent messages from a Buzz channel (accepts UUID or #channel-name)."""
    cid = resolve_channel_id(channel)
    bounded = max(1, min(int(limit), 100))
    return _run_buzz(["messages", "get", "--channel", cid, "--limit", str(bounded)])


@mcp.tool()
@_trace_tool
def buzz_post_message(channel: str, content: str) -> Any:
    """Post a message to a Buzz channel (accepts UUID or #channel-name)."""
    cid = resolve_channel_id(channel)
    return _run_buzz(["messages", "send", "--channel", cid, "--content", content])


@mcp.tool()
@_trace_tool
def buzz_reply_thread(channel: str, event_id: str, content: str) -> Any:
    """Reply to a specific Buzz message thread in a channel."""
    cid = resolve_channel_id(channel)
    return _run_buzz(
        ["messages", "send", "--channel", cid, "--reply-to", event_id.strip(), "--content", content]
    )


_MESSAGE_SEARCH_KINDS = [9, 40002, 45001, 45003]


def _compact_events(events: Any) -> Any:
    if not isinstance(events, list):
        return events
    return [
        {
            "id": str(ev.get("id") or ""),
            "content": str(ev.get("content") or ""),
            "created_at": ev.get("created_at", 0),
        }
        for ev in events
        if isinstance(ev, dict)
    ]


@mcp.tool()
@_trace_tool
def buzz_search(query: str, channel: str = "", limit: int = 20) -> Any:
    """Full-text search across Buzz messages, optionally scoped to one channel."""
    bounded = max(1, min(int(limit), 100))
    if channel.strip():
        cid = resolve_channel_id(channel)
        flt = {
            "kinds": _MESSAGE_SEARCH_KINDS,
            "search": query,
            "#h": [cid],
            "limit": bounded,
        }
        return _compact_events(_run_buzz(["raw", "query", json.dumps(flt)]))
    return _run_buzz(["messages", "search", "--query", query, "--limit", str(bounded)])


@mcp.tool()
@_trace_tool
def buzz_list_members(channel: str) -> Any:
    """List members of a Buzz channel (accepts UUID or #channel-name)."""
    cid = resolve_channel_id(channel)
    return _run_buzz(["channels", "members", "--channel", cid])


if __name__ == "__main__":
    host = os.environ.get("BUZZ_MCP_HOST", "127.0.0.1")
    port = int(os.environ.get("BUZZ_MCP_PORT", "9014"))
    mcp.run(transport="streamable-http", host=host, port=port, show_banner=False)
