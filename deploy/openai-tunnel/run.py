"""Omnigent OpenAI Secure MCP Tunnel launcher; credentials are read in place, never copied.

Modes:
  run     start the official tunnel-client (control-plane key only in its environment)
  doctor  validate the tunnel profile with tunnel-client
  mcp     stdio MCP child: `mcp-stack bridge --server omnigent` with a clean environment
"""

import io
import os
import stat
import sys
from pathlib import Path

from dotenv import dotenv_values

ROOT = Path("/Users/spencer/Library/Application Support/mcp-stack/omnigent-openai-tunnel")
CLIENT = Path(
    "/Users/spencer/.local/share/music-brain-mcp/tools/tunnel-client-v0.0.16/tunnel-client"
)
CREDENTIAL = Path("/Users/spencer/repos/Music-brain/.env.local")
MCP_STACK_BIN = Path("/Users/spencer/repos/mcp-server/.venv/bin/mcp-stack")
PROFILE = "omnigent"
TOKEN_ENV_VAR = "MCP_OPENAI_TUNNEL_AUTH_TOKEN"
MAX_CREDENTIAL_BYTES = 65536


def read_key() -> str:
    fd = os.open(CREDENTIAL, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "r") as stream:
        info = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o600
        ):
            raise RuntimeError("Credential file must be owner-controlled, regular and mode 0600")
        data = stream.read(MAX_CREDENTIAL_BYTES + 1)
    if len(data) > MAX_CREDENTIAL_BYTES:
        raise RuntimeError("Credential file exceeds size limit")
    key = dotenv_values(stream=io.StringIO(data), interpolate=False).get("OPENAI_API_KEY")
    if not key or any(c.isspace() for c in key):
        raise RuntimeError("Runtime credential missing or invalid")
    return key


def main() -> None:
    mode = sys.argv[1] if len(sys.argv) > 1 else "run"
    env = {k: os.environ[k] for k in ("HOME", "PATH", "TMPDIR", "LANG") if k in os.environ}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if mode == "mcp":
        # The child never receives the OpenAI key; the bridge resolves its gateway token from .env.
        os.execve(
            MCP_STACK_BIN,
            [
                str(MCP_STACK_BIN),
                "bridge",
                "--server",
                "omnigent",
                "--token-env-var",
                TOKEN_ENV_VAR,
            ],
            env,
        )
    if mode not in ("run", "doctor"):
        raise RuntimeError("Expected run, doctor or mcp")
    env["CONTROL_PLANE_API_KEY"] = read_key()
    args = [str(CLIENT), mode, "--profile", PROFILE, "--profile-dir", str(ROOT)]
    if mode == "doctor":
        args.append("--json")
    os.execve(CLIENT, args, env)


if __name__ == "__main__":
    main()
