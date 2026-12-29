"""Omnigent hub REST/SSE MCP server."""

from __future__ import annotations

import asyncio
import contextlib
import json
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote

import httpx
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError

from mcp_stack import __version__
from mcp_stack.core.config import MCPStackSettings
from mcp_stack.core.secrets import SecretResolver
from mcp_stack.core.tracing import MLflowTracingMiddleware
from mcp_stack.servers.memory import score_omnigent_memory_entry


def _extract_item_text(item: dict[str, Any]) -> str:
    data = item.get("data")
    if isinstance(data, dict):
        content = data.get("content")
        if isinstance(content, list):
            parts = [
                str(block.get("text", ""))
                for block in content
                if isinstance(block, dict) and block.get("text")
            ]
            if parts:
                return "\n".join(parts)
        if isinstance(content, str) and content:
            return content
        if isinstance(data.get("text"), str) and data["text"]:
            return data["text"]
    if isinstance(item.get("text"), str):
        return item["text"]
    return ""


def _compact_session_row(row: dict[str, Any], public_base: str) -> dict[str, Any]:
    sid = str(row.get("id", ""))
    return {
        "id": sid,
        "title": row.get("title"),
        "status": row.get("status"),
        "agentName": row.get("agent_name"),
        "projectId": row.get("project_id"),
        "workspace": row.get("workspace"),
        "pendingApprovals": row.get("pending_elicitations_count", 0),
        "archived": bool(row.get("archived", False)),
        "updatedAt": row.get("updated_at"),
        "sessionUrl": f"{public_base}/c/{sid}" if sid else None,
    }


OMNIGENT_OPS_SCRIPT = Path("/Users/spencer/repos/atelier/scripts/omnigent/omnigent_ops.py")


async def _default_agy_ops_runner(args: list[str]) -> dict[str, Any]:
    """Invoke `omnigent_ops.py agy-bleed ...` asynchronously and parse JSON stdout."""
    if not OMNIGENT_OPS_SCRIPT.is_file():
        raise ToolError(f"omnigent_ops.py not found at {OMNIGENT_OPS_SCRIPT}")
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        str(OMNIGENT_OPS_SCRIPT),
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=20.0)
    out = stdout_b.decode("utf-8", errors="replace").strip()
    err = stderr_b.decode("utf-8", errors="replace").strip()
    if proc.returncode != 0:
        raise ToolError(f"omnigent-ops {' '.join(args)} failed ({proc.returncode}): {err or out}")
    parsed = json.loads(out) if out else {}
    return parsed if isinstance(parsed, dict) else {"result": parsed}


def create_omnigent_server(
    settings: MCPStackSettings,
    *,
    secret_resolver: SecretResolver | None = None,
    http_client: httpx.AsyncClient | None = None,
    auth: Any | None = None,
    agy_ops_runner: Callable[[list[str]], Awaitable[dict[str, Any]]] | None = None,
) -> FastMCP:
    """Create the async Omnigent REST/SSE bridge MCP server."""
    resolver = secret_resolver or SecretResolver(settings.secrets)
    run_agy_ops = agy_ops_runner or _default_agy_ops_runner
    mcp = FastMCP("omnigent", auth=auth)
    mcp.add_middleware(MLflowTracingMiddleware(settings, "omnigent"))

    def _base_url() -> str:
        return settings.omnigent.base_url.rstrip("/")

    def _public_base_url() -> str:
        return (settings.omnigent.public_url or _base_url()).rstrip("/")

    def _session_url(session_id: str) -> str:
        return f"{_public_base_url()}/c/{session_id}"

    def _require_mutations(action: str) -> None:
        if not settings.omnigent.allow_mutations:
            raise ToolError(
                "Omnigent mutations are disabled (OMNIGENT_ALLOW_MUTATIONS=false); "
                f"cannot {action}."
            )

    async def _omni_request(
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> Any:
        base = _base_url()
        url = f"{base}/{path.lstrip('/')}"
        headers: dict[str, str] = {
            "Accept": "application/json",
            "User-Agent": f"mcp-workshop-stack/{__version__}",
        }
        if json_body is not None:
            headers["Content-Type"] = "application/json"
        if method.upper() != "GET":
            headers["Origin"] = base
        token = resolver.resolve(settings.omnigent.token)
        if token:
            headers["Authorization"] = f"Bearer {token}"

        clean_params = {k: v for k, v in (params or {}).items() if v is not None}
        effective_timeout = timeout if timeout is not None else settings.omnigent.timeout_seconds

        try:
            if http_client is not None:
                resp = await http_client.request(
                    method, url, params=clean_params, json=json_body, headers=headers
                )
            else:
                async with httpx.AsyncClient(timeout=effective_timeout) as client:
                    resp = await client.request(
                        method, url, params=clean_params, json=json_body, headers=headers
                    )
        except httpx.HTTPError as exc:
            raise ToolError(f"Omnigent request {method} {path} failed: {exc}") from exc

        if resp.status_code >= 400:
            detail = resp.text[:400]
            with contextlib.suppress(Exception):
                body = resp.json()
                err = body.get("error")
                if isinstance(err, dict) and err.get("message"):
                    detail = str(err["message"])
                elif body.get("detail") or body.get("message"):
                    detail = str(body.get("detail") or body.get("message"))
            raise ToolError(f"Omnigent API {method} {path} failed ({resp.status_code}): {detail}")
        return resp.json() if resp.content else {}

    async def _omni_upload(
        path: str,
        *,
        filename: str,
        content: bytes,
        content_type: str = "text/markdown",
        form_fields: dict[str, str] | None = None,
    ) -> Any:
        base = _base_url()
        url = f"{base}/{path.lstrip('/')}"
        headers: dict[str, str] = {
            "Accept": "application/json",
            "Origin": base,
            "User-Agent": f"mcp-workshop-stack/{__version__}",
        }
        token = resolver.resolve(settings.omnigent.token)
        if token:
            headers["Authorization"] = f"Bearer {token}"
        files_payload = {"file": (filename, content, content_type)}
        data_payload = {k: v for k, v in (form_fields or {}).items() if v}
        try:
            if http_client is not None:
                resp = await http_client.post(
                    url, files=files_payload, data=data_payload, headers=headers
                )
            else:
                async with httpx.AsyncClient(timeout=settings.omnigent.timeout_seconds) as client:
                    resp = await client.post(
                        url, files=files_payload, data=data_payload, headers=headers
                    )
        except httpx.HTTPError as exc:
            raise ToolError(f"Omnigent upload POST {path} failed: {exc}") from exc
        if resp.status_code >= 400:
            detail = resp.text[:400]
            with contextlib.suppress(Exception):
                body = resp.json()
                err = body.get("error")
                if isinstance(err, dict) and err.get("message"):
                    detail = str(err["message"])
                elif body.get("detail") or body.get("message"):
                    detail = str(body.get("detail") or body.get("message"))
            raise ToolError(f"Omnigent API POST {path} failed ({resp.status_code}): {detail}")
        return resp.json() if resp.content else {}

    async def _resolve_project(project_name_or_id: str) -> dict[str, Any]:
        needle = project_name_or_id.strip()
        rows = (await _omni_request("GET", "/v1/projects")).get("data", [])
        for row in rows:
            if row.get("id") == needle:
                return row
        lowered = needle.lower()
        for row in rows:
            if str(row.get("name", "")).strip().lower() == lowered:
                return row
        raise ToolError(f"Unknown Omnigent project: {project_name_or_id!r}")

    async def _resolve_default_agent_id() -> str:
        if settings.omnigent.default_agent_id:
            return settings.omnigent.default_agent_id
        rows = (await _omni_request("GET", "/v1/agents", params={"limit": 100})).get("data", [])
        for row in rows:
            if row.get("name") == "polly" and row.get("id"):
                return str(row["id"])
        raise ToolError(
            "Default agent 'polly' was not found and OMNIGENT_DEFAULT_AGENT_ID is unset."
        )

    async def _resolve_default_host_id() -> str:
        if settings.omnigent.default_host_id:
            return settings.omnigent.default_host_id
        payload = await _omni_request("GET", "/v1/hosts")
        hosts = payload.get("hosts") or payload.get("data") or []
        for host in hosts:
            host_id = host.get("id") or host.get("host_id")
            if host.get("status") == "online" and host_id:
                return str(host_id)
        raise ToolError("No online Omnigent host found and OMNIGENT_DEFAULT_HOST_ID is unset.")

    async def _create_session_internal(
        *,
        prompt: str,
        project: str | None = None,
        title: str | None = None,
        agent_id: str | None = None,
        host_id: str | None = None,
        workspace: str | None = None,
        model_override: str | None = None,
        workflow_id: str | None = None,
        smart_routing: bool | None = None,
    ) -> dict[str, Any]:
        proj_id: str | None = None
        proj_cfg: dict[str, Any] = {}
        if project:
            proj = await _resolve_project(project)
            proj_id = proj.get("id")
            proj_cfg = proj.get("config") or {}

        resolved_agent = agent_id or proj_cfg.get("agent_id") or await _resolve_default_agent_id()
        resolved_host = host_id or proj_cfg.get("host_id") or await _resolve_default_host_id()
        resolved_workspace = workspace or proj_cfg.get("workspace")
        effective_smart_routing = (
            smart_routing
            if smart_routing is not None
            else bool(proj_cfg.get("smart_routing", proj_cfg.get("cost_control_mode") != "off"))
        )

        payload: dict[str, Any] = {
            "agent_id": resolved_agent,
            "initial_items": [],
            "host_id": resolved_host,
        }
        if proj_id:
            payload["project_id"] = proj_id
        if resolved_workspace:
            payload["workspace"] = resolved_workspace
        if title:
            payload["title"] = title
        if model_override:
            payload["model_override"] = model_override
        elif effective_smart_routing:
            payload["cost_control_mode_override"] = "on"
            payload["subagent_routing_override"] = "on"
            if prompt.strip():
                payload["smart_routing_message"] = prompt
        elif proj_cfg.get("subagent_routing") is True:
            payload["cost_control_mode_override"] = "off"
            payload["subagent_routing_override"] = "on"
        if workflow_id:
            payload["workflow_id"] = workflow_id

        created = await _omni_request("POST", "/v1/sessions", json_body=payload)
        sid = str(created.get("id", ""))
        if sid and prompt.strip():
            await _omni_request(
                "POST",
                f"/v1/sessions/{sid}/events",
                json_body={
                    "type": "message",
                    "data": {"role": "user", "content": [{"type": "input_text", "text": prompt}]},
                },
            )
        return {
            "id": sid,
            "title": created.get("title"),
            "status": created.get("status"),
            "projectId": created.get("project_id", proj_id),
            "workspace": created.get("workspace", resolved_workspace),
            "sessionUrl": _session_url(sid),
        }

    @mcp.tool()
    async def omnigent_get_status() -> dict[str, Any]:
        """Get Omnigent hub health, host online state, Inbox unread count, and automation counts."""
        health = await _omni_request("GET", "/health")
        info = await _omni_request("GET", "/v1/info")
        hosts_payload = await _omni_request("GET", "/v1/hosts")
        inbox = await _omni_request("GET", "/v1/inbox/items", params={"limit": 1})
        sched = await _omni_request("GET", "/v1/scheduled-tasks")

        hosts = hosts_payload.get("hosts") or hosts_payload.get("data") or []
        online_hosts = [
            {
                "id": h.get("id") or h.get("host_id"),
                "name": h.get("name"),
                "status": h.get("status"),
            }
            for h in hosts
            if h.get("status") == "online"
        ]
        tasks = sched.get("scheduled_tasks") or sched.get("data") or []
        active_count = sum(1 for t in tasks if t.get("state") == "active")
        paused_count = sum(1 for t in tasks if t.get("state") == "paused")

        agy_bleed_summary: dict[str, Any] | None = None
        is_local_hub = _base_url().startswith(("http://127.0.0.1", "http://localhost"))
        if agy_ops_runner is not None or (is_local_hub and OMNIGENT_OPS_SCRIPT.is_file()):
            with contextlib.suppress(Exception):
                snap = await asyncio.wait_for(
                    run_agy_ops(["agy-bleed", "status", "--active-only", "--json"]),
                    timeout=4.0,
                )
                if isinstance(snap.get("summary"), dict):
                    agy_bleed_summary = {
                        "autoStopArmed": bool(snap.get("auto_stop_armed", False)),
                        **snap["summary"],
                    }

        out_status: dict[str, Any] = {
            "ok": health.get("status") == "ok" and len(online_hosts) > 0,
            "serverVersion": info.get("server_version"),
            "singleUser": bool(info.get("single_user", False)),
            "smartRoutingEnabled": bool(info.get("smart_routing_enabled", False)),
            "smartRoutingSources": info.get("smart_routing_sources") or {},
            "onlineHosts": online_hosts,
            "unreadInboxCount": inbox.get("unread_count", 0),
            "automationsTotal": len(tasks),
            "automationsActive": active_count,
            "automationsPaused": paused_count,
            "baseUrl": _base_url(),
            "publicUrl": _public_base_url(),
            "mutationsEnabled": settings.omnigent.allow_mutations,
        }
        if agy_bleed_summary is not None:
            out_status["antigravityBleed"] = agy_bleed_summary
        return out_status

    def _compact_project_row(row: dict[str, Any], *, created: bool | None = None) -> dict[str, Any]:
        cfg = row.get("config") or {}
        smart_routing = cfg.get("smart_routing")
        if not isinstance(smart_routing, bool):
            smart_routing = cfg.get("cost_control_mode") == "on"
        out: dict[str, Any] = {
            "id": row.get("id"),
            "name": row.get("name"),
            "workspace": cfg.get("workspace"),
            "agentId": cfg.get("agent_id"),
            "hostId": cfg.get("host_id"),
            "useWorktree": cfg.get("use_worktree"),
            "smartRouting": bool(smart_routing),
            "baseBranch": cfg.get("base_branch"),
            "icon": cfg.get("icon"),
        }
        if created is not None:
            out["created"] = created
        return out

    @mcp.tool()
    async def omnigent_list_projects() -> list[dict[str, Any]]:
        """List Omnigent projects with their workspace and worktree defaults."""
        rows = (await _omni_request("GET", "/v1/projects")).get("data", [])
        return [_compact_project_row(row) for row in rows]

    @mcp.tool()
    async def omnigent_create_project(
        name: str,
        workspace: str,
        host_id: str | None = None,
        agent_id: str | None = None,
        icon: str | None = None,
        use_worktree: bool = False,
        base_branch: str | None = None,
        smart_routing: bool = True,
    ) -> dict[str, Any]:
        """Create an Omnigent project for a repo or playground workspace (case-insensitive)."""
        _require_mutations("create a project")
        clean_name = name.strip()
        if not clean_name:
            raise ToolError("Project name must not be empty.")
        clean_workspace = workspace.strip()
        if not clean_workspace:
            raise ToolError("Project workspace must not be empty.")

        rows = (await _omni_request("GET", "/v1/projects")).get("data", [])
        lowered = clean_name.lower()
        existing = next(
            (r for r in rows if str(r.get("name", "")).strip().lower() == lowered),
            None,
        )
        if existing is not None:
            return _compact_project_row(existing, created=False)

        resolved_host = host_id or await _resolve_default_host_id()
        resolved_agent = agent_id or await _resolve_default_agent_id()
        config: dict[str, Any] = {
            "host_id": resolved_host,
            "workspace": clean_workspace,
            "agent_id": resolved_agent,
            "use_worktree": use_worktree,
            "smart_routing": smart_routing,
            "cost_control_mode": "on" if smart_routing else "off",
        }
        if icon is not None:
            config["icon"] = icon
        if base_branch is not None:
            config["base_branch"] = base_branch

        created = await _omni_request(
            "POST",
            "/v1/projects",
            json_body={"name": clean_name, "config": config},
        )
        return _compact_project_row(created, created=True)

    @mcp.tool()
    async def omnigent_list_sessions(
        project_id: str | None = None,
        status: str | None = None,
        include_archived: bool = False,
        limit: int = 30,
    ) -> list[dict[str, Any]]:
        """List Omnigent sessions with optional project_id and status filtering."""
        clamped = min(max(1, limit), 100)
        params: dict[str, Any] = {"limit": clamped}
        if include_archived:
            params["include_archived"] = "true"
        rows = (await _omni_request("GET", "/v1/sessions", params=params)).get("data", [])
        pub = _public_base_url()
        out: list[dict[str, Any]] = []
        for row in rows:
            if project_id is not None and row.get("project_id") != project_id:
                continue
            if status is not None and row.get("status") != status:
                continue
            out.append(_compact_session_row(row, pub))
        return out

    @mcp.tool()
    async def omnigent_get_session(session_id: str, tail_items: int = 10) -> dict[str, Any]:
        """Get an Omnigent session snapshot, approvals, workflow stages, and recent messages."""
        limit = min(max(1, tail_items), 50)
        sess: dict[str, Any] = {}
        sess_err: str | None = None
        try:
            fetched = await _omni_request("GET", f"/v1/sessions/{session_id}")
            if isinstance(fetched, dict):
                sess = fetched
        except Exception as exc:
            sess_err = str(exc)

        labels = sess.get("labels") if isinstance(sess.get("labels"), dict) else {}
        is_workflow = (
            bool(sess_err)
            or sess.get("agent_id") is None
            or sess.get("kind") == "workflow"
            or "omnigent.workflow_id" in labels
        )
        journal_entries: list[dict[str, Any]] = []
        if is_workflow:
            try:
                j_payload = await _omni_request("GET", f"/v1/sessions/{session_id}/journal")
                if isinstance(j_payload, dict) and isinstance(j_payload.get("data"), list):
                    journal_entries = [e for e in j_payload["data"] if isinstance(e, dict)]
                elif isinstance(j_payload, list):
                    journal_entries = [e for e in j_payload if isinstance(e, dict)]
            except Exception:
                if sess_err and not sess:
                    raise

        if not sess and not journal_entries and sess_err:
            raise RuntimeError(sess_err)

        items = sess.get("items") or []
        messages: list[dict[str, Any]] = []
        for it in items:
            if it.get("type") != "message":
                continue
            data = it.get("data") if isinstance(it.get("data"), dict) else {}
            text = _extract_item_text(it)
            messages.append(
                {
                    "id": it.get("id"),
                    "role": data.get("role") or it.get("role"),
                    "text": text,
                    "createdAt": it.get("created_at"),
                }
            )

        eff_kind = (
            "workflow"
            if (journal_entries or sess.get("kind") == "workflow")
            else sess.get("kind", "default")
        )
        out: dict[str, Any] = {
            "id": sess.get("id", session_id),
            "title": sess.get("title"),
            "status": sess.get("status"),
            "kind": eff_kind,
            "agentName": sess.get("agent_name"),
            "llmModel": sess.get("llm_model"),
            "projectId": sess.get("project_id"),
            "workspace": sess.get("workspace"),
            "gitBranch": sess.get("git_branch"),
            "archived": bool(sess.get("archived", False)),
            "totalTokens": sess.get("last_total_tokens"),
            "totalCostUsd": sess.get("total_cost_usd")
            if sess.get("total_cost_usd") is not None
            else sess.get("api_equivalent_usd"),
            "pendingElicitations": sess.get("pending_elicitations") or [],
            "sessionUrl": _session_url(str(sess.get("id", session_id))),
            "recentMessages": messages[-limit:],
        }

        if journal_entries:
            stages_by_id: dict[str, dict[str, Any]] = {}
            child_sids: list[str] = []
            plan_name: str | None = None
            wf_status = out.get("status")
            for entry in journal_entries:
                ekind = str(entry.get("kind") or "")
                estep = str(entry.get("step") or "")
                ec = entry.get("content") if isinstance(entry.get("content"), dict) else {}
                if ekind == "plan":
                    plan_name = str(ec.get("name") or "") or plan_name
                    for st in ec.get("steps") or ():
                        if isinstance(st, dict) and st.get("id"):
                            sid = str(st["id"])
                            stages_by_id.setdefault(
                                sid, {"id": sid, "name": st.get("name"), "status": "pending"}
                            )
                elif ekind == "plan_status":
                    wf_status = str(ec.get("status") or wf_status or "running")
                elif estep:
                    b = stages_by_id.setdefault(estep, {"id": estep, "status": "pending"})
                    if ekind == "dispatch":
                        b["attempt"] = ec.get("attempt", 1)
                    elif ekind == "dispatch_result":
                        if isinstance(ec.get("duration_ms"), (int, float)):
                            b["durationS"] = round(float(ec["duration_ms"]) / 1000.0, 2)
                        if ec.get("session_id"):
                            csid = str(ec["session_id"])
                            b["childSessionId"] = csid
                            if csid not in child_sids:
                                child_sids.append(csid)
                        m = ec.get("metrics") if isinstance(ec.get("metrics"), dict) else {}
                        if m.get("model"):
                            b["model"] = f"{m.get('harness', '')}:{m.get('model')}".strip(":")
                    elif ekind == "status":
                        b["status"] = ec.get("status") or b.get("status")
                        if ec.get("text"):
                            b["summary"] = str(ec["text"])[:400]
            if not out.get("title") and plan_name:
                out["title"] = f"Workflow: {plan_name}"
            if not out.get("status") and wf_status:
                out["status"] = wf_status
            out["workflowStages"] = list(stages_by_id.values())
            out["childSessionIds"] = child_sids

        return out

    @mcp.tool()
    async def omnigent_list_workflows() -> list[dict[str, Any]]:
        """List saved multi-step workflows in Omnigent."""
        payload = await _omni_request("GET", "/v1/workflows")
        rows = payload.get("workflows") or payload.get("data") or []
        return [
            {
                "id": row.get("id"),
                "name": row.get("name"),
                "description": row.get("description"),
            }
            for row in rows
        ]

    @mcp.tool()
    async def omnigent_list_automations() -> list[dict[str, Any]]:
        """List scheduled tasks and trigger automations in Omnigent."""
        payload = await _omni_request("GET", "/v1/scheduled-tasks")
        rows = payload.get("scheduled_tasks") or payload.get("data") or []
        return [
            {
                "id": row.get("id"),
                "name": row.get("name"),
                "state": row.get("state"),
                "rrule": row.get("rrule"),
                "timezone": row.get("timezone"),
                "modelOverride": row.get("model_override"),
                "lastRunStatus": row.get("last_run_status"),
                "lastRunAt": row.get("last_run_at"),
                "lastRunConversationId": row.get("last_run_conversation_id"),
            }
            for row in rows
        ]

    @mcp.tool()
    async def omnigent_list_inbox(
        status: Literal["all", "unread", "read"] = "unread",
        limit: int = 30,
    ) -> dict[str, Any]:
        """List Omnigent Inbox items and sessions currently waiting on user approval."""
        clamped = min(max(1, limit), 100)
        params: dict[str, Any] = {"limit": clamped}
        if status != "all":
            params["status"] = status
        inbox = await _omni_request("GET", "/v1/inbox/items", params=params)
        raw_items = inbox.get("data") or inbox.get("items") or []
        items = [
            {
                "id": it.get("id"),
                "status": it.get("status"),
                "kind": it.get("kind"),
                "title": it.get("title"),
                "topic": it.get("topic"),
                "bodyMd": it.get("body_md"),
                "sourceSessionId": it.get("source_session_id"),
                "createdAt": it.get("created_at"),
            }
            for it in raw_items
        ]
        sessions = (await _omni_request("GET", "/v1/sessions", params={"limit": 100})).get(
            "data", []
        )
        pub = _public_base_url()
        pending_approvals = [
            _compact_session_row(row, pub)
            for row in sessions
            if (row.get("pending_elicitations_count") or 0) > 0
        ]
        return {
            "unreadCount": inbox.get("unread_count", 0),
            "items": items,
            "pendingApprovalSessions": pending_approvals,
        }

    @mcp.tool()
    async def omnigent_start_session(
        prompt: str,
        project: str | None = None,
        title: str | None = None,
        agent_id: str | None = None,
        host_id: str | None = None,
        workspace: str | None = None,
        model_override: str | None = None,
        workflow_id: str | None = None,
        smart_routing: bool | None = None,
    ) -> dict[str, Any]:
        """Start a new Omnigent session, inheriting defaults from an optional project name or ID.

        Guidelines for callers:
        - For a new repo or playground, call `omnigent_create_project` first (or pass an
          explicit `workspace` directory such as `/Users/spencer/repos/<repo-name>`); do NOT
          attach unrelated coding sessions to `Ops & Digests` (reserved for scheduled digests/ops).
        - Leave `model_override` unset so Smart Routing (`smart_routing=True`) selects the
          top-level model automatically (while sub-agents keep their native subscription
          defaults) instead of defaulting straight to Fable.
        - Use `omnigent_update_session` to move, rename, archive, or update Smart Routing on
          an existing session.
        """
        _require_mutations("start a session")
        return await _create_session_internal(
            prompt=prompt,
            project=project,
            title=title,
            agent_id=agent_id,
            host_id=host_id,
            workspace=workspace,
            model_override=model_override,
            workflow_id=workflow_id,
            smart_routing=smart_routing,
        )

    @mcp.tool()
    async def omnigent_update_session(
        session_id: str,
        project: str | None = None,
        title: str | None = None,
        archived: bool | None = None,
        smart_routing: bool | None = None,
        model_override: str | None = None,
    ) -> dict[str, Any]:
        """Update an existing Omnigent session (project, title, archive, or model/Smart Routing)."""
        _require_mutations("update a session")
        body: dict[str, Any] = {}
        if project is not None:
            proj = await _resolve_project(project)
            body["project_id"] = proj["id"]
        if title is not None:
            body["title"] = title
        if archived is not None:
            body["archived"] = archived
        if model_override is not None:
            body["model_override"] = model_override
        if smart_routing is True:
            body["cost_control_mode_override"] = "on"
            body["subagent_routing_override"] = "on"
        elif smart_routing is False:
            body["cost_control_mode_override"] = "off"
            body["subagent_routing_override"] = "off"
        if not body:
            raise ToolError("Provide at least one field to update.")

        updated = await _omni_request(
            "PATCH",
            f"/v1/sessions/{session_id}",
            json_body=body,
        )
        sid = str(updated.get("id", session_id))
        return {
            "id": sid,
            "title": updated.get("title"),
            "projectId": updated.get("project_id"),
            "workspace": updated.get("workspace"),
            "archived": bool(updated.get("archived", False)),
            "costControlMode": updated.get("cost_control_mode_override"),
            "subagentRouting": updated.get("subagent_routing_override"),
            "modelOverride": updated.get("model_override"),
            "sessionUrl": _session_url(sid),
        }

    @mcp.tool()
    async def omnigent_send_message(session_id: str, message: str) -> dict[str, Any]:
        """Send a user message into an existing Omnigent session."""
        _require_mutations("send a session message")
        resp = await _omni_request(
            "POST",
            f"/v1/sessions/{session_id}/events",
            json_body={
                "type": "message",
                "data": {"role": "user", "content": [{"type": "input_text", "text": message}]},
            },
        )
        return {
            "sessionId": session_id,
            "accepted": True,
            "sessionUrl": _session_url(session_id),
            "response": resp,
        }

    @mcp.tool()
    async def omnigent_run_workflow(
        workflow: str,
        details: str = "",
        project: str | None = None,
        title: str | None = None,
        model_override: str | None = None,
        smart_routing: bool = True,
    ) -> dict[str, Any]:
        """Launch a saved Omnigent workflow by exact ID or case-insensitive name."""
        _require_mutations("run a workflow")
        payload = await _omni_request("GET", "/v1/workflows")
        rows = payload.get("workflows") or payload.get("data") or []
        needle = workflow.strip()
        match = next((w for w in rows if w.get("id") == needle), None)
        if match is None:
            lowered = needle.lower()
            match = next(
                (w for w in rows if str(w.get("name", "")).strip().lower() == lowered),
                None,
            )
        if match is None:
            raise ToolError(f"Unknown Omnigent workflow: {workflow!r}")

        wf_id = str(match["id"])
        wf_name = str(match.get("name") or wf_id)
        prompt = f'/workflow Run the saved workflow "{wf_name}" (ID {wf_id}).'
        if details.strip():
            prompt = f"{prompt}\n\n{details.strip()}"

        created = await _create_session_internal(
            prompt=prompt,
            project=project,
            title=title,
            model_override=model_override,
            workflow_id=wf_id,
            smart_routing=smart_routing,
        )
        return {
            **created,
            "workflowId": wf_id,
            "workflowName": wf_name,
        }

    @mcp.tool()
    async def omnigent_mark_inbox_item(
        item_id: str, status: Literal["read", "unread"] = "read"
    ) -> dict[str, Any]:
        """Mark an Omnigent Inbox item as read or unread."""
        _require_mutations("update an inbox item")
        resp = await _omni_request(
            "PATCH", f"/v1/inbox/items/{item_id}", json_body={"status": status}
        )
        item_obj = resp.get("item") if isinstance(resp.get("item"), dict) else {}
        return {
            "itemId": item_id,
            "status": item_obj.get("status", status),
            "unreadCount": resp.get("unread_count"),
        }

    @mcp.tool()
    async def omnigent_resolve_approval(
        session_id: str,
        elicitation_id: str,
        action: Literal["accept", "decline", "cancel"],
        content: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Resolve a pending Omnigent elicitation/approval prompt for a session."""
        _require_mutations("resolve a pending approval")
        body: dict[str, Any] = {"action": action}
        if content is not None:
            body["content"] = content
        resp = await _omni_request(
            "POST",
            f"/v1/sessions/{session_id}/elicitations/{elicitation_id}/resolve",
            json_body=body,
        )
        return {
            "sessionId": session_id,
            "elicitationId": elicitation_id,
            "action": action,
            "resolved": True,
            "response": resp,
        }

    @mcp.tool()
    async def omnigent_memory_list(path_prefix: str = "") -> dict[str, Any]:
        """List entries in Omnigent unified memory (/v1/memory)."""
        clean_prefix = ("/" + path_prefix.strip().lstrip("/")) if path_prefix.strip() else ""
        params = {"prefix": clean_prefix} if clean_prefix else None
        resp = await _omni_request("GET", "/v1/memory/entries", params=params)
        entries = resp.get("entries") if isinstance(resp.get("entries"), list) else []
        return {"count": len(entries), "entries": entries}

    @mcp.tool()
    async def omnigent_memory_get(path: str) -> dict[str, Any]:
        """Read a single Omnigent unified memory entry by path (e.g. /feedback/workflow-rules)."""
        clean = "/" + path.strip().lstrip("/")
        return await _omni_request("GET", "/v1/memory/entry", params={"path": clean})

    @mcp.tool()
    async def omnigent_memory_search(
        query: str, path_prefix: str = "", limit: int = 10
    ) -> dict[str, Any]:
        """Search Omnigent unified memory by keyword query and optional path prefix."""
        clean_q = query.strip()
        clamped = max(1, min(limit, 50))
        clean_prefix = ("/" + path_prefix.strip().lstrip("/")) if path_prefix.strip() else ""
        body: dict[str, Any] = {"query": clean_q, "limit": clamped}
        if clean_prefix:
            body["path_prefix"] = clean_prefix
        try:
            return await _omni_request("POST", "/v1/memory/search", json_body=body)
        except ToolError as exc:
            msg = str(exc).lower()
            if "(404)" not in msg and "not available" not in msg:
                raise

        list_params = {"prefix": clean_prefix} if clean_prefix else None
        listing_resp = await _omni_request("GET", "/v1/memory/entries", params=list_params)
        raw_entries = listing_resp.get("entries")
        entries = raw_entries if isinstance(raw_entries, list) else []
        scored: list[tuple[int, str, dict[str, Any]]] = []
        for item in entries:
            item_path = str(item.get("path") or "")
            if not item_path:
                continue
            try:
                ent = await _omni_request("GET", "/v1/memory/entry", params={"path": item_path})
            except ToolError as get_exc:
                if "(404)" in str(get_exc):
                    continue
                raise
            score = score_omnigent_memory_entry(ent, clean_q)
            if score > 0:
                scored.append((score, item_path, ent))
        scored.sort(key=lambda row: (-row[0], row[1]))
        return {
            "hits": [{"entry": row[2], "score": row[0]} for row in scored[:clamped]],
            "searchMode": "client_scan",
        }

    @mcp.tool()
    async def omnigent_memory_write(
        path: str, content: str, description: str = ""
    ) -> dict[str, Any]:
        """Create or update an Omnigent unified memory entry."""
        _require_mutations("write unified memory")
        clean = "/" + path.strip().lstrip("/")
        return await _omni_request(
            "PUT",
            "/v1/memory/entry",
            json_body={
                "path": clean,
                "content": content,
                "description": description.strip() or None,
            },
        )

    @mcp.tool()
    async def omnigent_memory_delete(path: str) -> dict[str, Any]:
        """Delete an Omnigent unified memory entry by path."""
        _require_mutations("delete unified memory")
        clean = "/" + path.strip().lstrip("/")
        return await _omni_request("DELETE", "/v1/memory/entry", params={"path": clean})

    @mcp.tool()
    async def omnigent_agy_bleed_status(
        include_idle: bool = True,
        limit: int = 40,
    ) -> dict[str, Any]:
        """Inspect Antigravity threads for XHigh bleed and Tier 1 protection (read-only)."""
        clamped = max(1, min(limit, 100))
        cmd = ["agy-bleed", "status", "--json", "--limit", str(clamped)]
        if not include_idle:
            cmd.append("--active-only")
        return await run_agy_ops(cmd)

    @mcp.tool()
    async def omnigent_agy_configure_guardrail(
        add_tier1_title: str | None = None,
        remove_tier1_title: str | None = None,
        add_tier1_id: str | None = None,
        remove_tier1_id: str | None = None,
        auto_stop_armed: bool | None = None,
    ) -> dict[str, Any]:
        """Update Antigravity Tier 1 threads or toggle auto_stop_armed (Tier 1 stays exempt)."""
        _require_mutations("configure Antigravity bleed guardrails")
        result: dict[str, Any] = {}
        tier1_fields = (add_tier1_title, remove_tier1_title, add_tier1_id, remove_tier1_id)
        if any(v is not None for v in tier1_fields):
            t1_cmd = ["agy-bleed", "tier1"]
            if add_tier1_title:
                t1_cmd.extend(["--add-title", add_tier1_title])
            if remove_tier1_title:
                t1_cmd.extend(["--remove-title", remove_tier1_title])
            if add_tier1_id:
                t1_cmd.extend(["--add-id", add_tier1_id])
            if remove_tier1_id:
                t1_cmd.extend(["--remove-id", remove_tier1_id])
            result = await run_agy_ops(t1_cmd)
        if auto_stop_armed is not None:
            arm_flag = "--enable" if auto_stop_armed else "--disable"
            result = await run_agy_ops(["agy-bleed", "arm", arm_flag])
        if not result:
            raise ToolError("Provide at least one Tier 1 or auto_stop_armed change.")
        return result

    @mcp.tool()
    async def omnigent_agy_remediate(
        target: str,
        action: Literal["stop", "compact", "handoff"],
        dry_run: bool = True,
        target_tier: Literal["medium", "flash"] = "medium",
        project: str | None = None,
        start_turn: bool = False,
        override_tier1: bool = False,
    ) -> dict[str, Any]:
        """Dry-run (default) or run stop, compact, or idle Omnigent handoff for a thread."""
        if not dry_run:
            _require_mutations(f"execute Antigravity {action}")
        clean_target = target.strip()
        if not clean_target:
            raise ToolError("Target conversation ID or title must not be empty.")
        cmd = ["agy-bleed", action, clean_target]
        if action == "compact":
            cmd.extend(["--tier", target_tier])
        if action in ("stop", "compact") and override_tier1:
            cmd.append("--override-tier1")
        if action == "handoff":
            if project:
                cmd.extend(["--project", project])
            if start_turn:
                cmd.append("--start-turn")
        if not dry_run:
            cmd.append("--execute")
        return await run_agy_ops(cmd)

    @mcp.tool()
    async def omnigent_factory_get_board(project_id_or_name: str) -> dict[str, Any]:
        """Get a Factory project's stages, mandate excerpt, team roles, and ticket counts."""
        proj = await _resolve_project(project_id_or_name)
        pid = str(proj["id"])
        pname = str(proj.get("name") or pid)
        settings_doc = await _omni_request("GET", f"/v1/projects/{pid}/factory")
        identities_doc = await _omni_request("GET", f"/v1/projects/{pid}/identities")
        tickets_doc = await _omni_request(
            "GET", f"/v1/projects/{pid}/tickets", params={"limit": 100}
        )
        tickets_rows = tickets_doc.get("data", []) if isinstance(tickets_doc, dict) else []
        counts_by_stage: dict[str, int] = {}
        for ticket in tickets_rows:
            sid = str(ticket.get("stage_id") or "unknown")
            counts_by_stage[sid] = counts_by_stage.get(sid, 0) + 1
        mandate = str(settings_doc.get("mandate") or "")
        return {
            "projectId": pid,
            "projectName": pname,
            "boardUrl": f"{_public_base_url()}/projects/{quote(pname, safe='')}",
            "enabled": bool(settings_doc.get("enabled")),
            "reviewStage": settings_doc.get("review_stage"),
            "stages": (settings_doc.get("stages") or {}).get("stages", []),
            "mandateExcerpt": mandate[:600],
            "mandateLength": len(mandate),
            "identities": [
                {
                    "id": i.get("id"),
                    "name": i.get("name"),
                    "isLead": bool(i.get("is_lead")),
                    "agentId": i.get("agent_id"),
                }
                for i in (identities_doc.get("data") or [])
                if not i.get("retired_at")
            ],
            "routerIdentity": identities_doc.get("router_identity_id")
            or identities_doc.get("router_identity"),
            "reviewerIdentity": identities_doc.get("reviewer_identity_id")
            or identities_doc.get("reviewer_identity"),
            "ticketCountsByStage": counts_by_stage,
            "ticketCountSampled": len(tickets_rows),
        }

    @mcp.tool()
    async def omnigent_factory_list_tickets(
        project_id_or_name: str,
        stage_id: str | None = None,
        query: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        """List or search tickets on a Factory project board."""
        proj = await _resolve_project(project_id_or_name)
        pid = str(proj["id"])
        clamped = max(1, min(limit, 100))
        if query and query.strip():
            return await _omni_request(
                "GET",
                f"/v1/projects/{pid}/tickets/search",
                params={"q": query.strip(), "stage_id": stage_id, "limit": clamped},
            )
        return await _omni_request(
            "GET",
            f"/v1/projects/{pid}/tickets",
            params={"stage_id": stage_id, "limit": clamped},
        )

    async def _is_runner_online(session_id: str) -> bool:
        """Return False only when /health explicitly reports runner_online=False for session_id."""
        try:
            health = await _omni_request(
                "GET", "/health", params={"session_ids": session_id}, timeout=10.0
            )
        except ToolError:
            return True
        sessions = health.get("sessions") if isinstance(health, dict) else None
        if isinstance(sessions, dict):
            entry = sessions.get(session_id)
            if isinstance(entry, dict) and "runner_online" in entry:
                return bool(entry["runner_online"])
        return True

    async def _ensure_role_session(
        pid: str, role_id_or_name: str = "orchestrator"
    ) -> dict[str, Any]:
        """Ensure a Factory role identity has a live active session, starting or reviving it."""
        identities_doc = await _omni_request("GET", f"/v1/projects/{pid}/identities")
        identities = [
            i for i in (identities_doc.get("data") or []) if not i.get("retired_at")
        ]
        needle = role_id_or_name.strip().lower()
        target: dict[str, Any] | None = None
        if needle in {"orchestrator", "lead"}:
            target = next(
                (i for i in identities if i.get("id") == "orchestrator" or i.get("is_lead")),
                None,
            )
        elif needle == "reviewer":
            rev_id = identities_doc.get("reviewer_identity_id") or identities_doc.get(
                "reviewer_identity"
            )
            if rev_id:
                target = next((i for i in identities if i.get("id") == rev_id), None)
        if target is None:
            target = next(
                (
                    i
                    for i in identities
                    if str(i.get("id", "")).lower() == needle
                    or str(i.get("name", "")).strip().lower() == needle
                ),
                None,
            )
        if target is None:
            raise ToolError(
                f"Factory role {role_id_or_name!r} not found in project {pid}."
            )
        iid = str(target["id"])
        existing_sid = target.get("active_session_id")
        revived = False
        if existing_sid:
            if await _is_runner_online(str(existing_sid)):
                return {
                    "identityId": iid,
                    "name": target.get("name"),
                    "sessionId": existing_sid,
                    "started": False,
                    "sessionUrl": _session_url(str(existing_sid)),
                }
            revived = True
        started_doc = await _omni_request(
            "POST",
            f"/v1/projects/{pid}/identities/{iid}/session",
            json_body={},
            timeout=45.0,
        )
        sid = started_doc.get("session_id") or started_doc.get("id")
        if (
            revived
            and sid
            and str(sid) == str(existing_sid)
            and iid == "orchestrator"
            and not await _is_runner_online(str(sid))
        ):
            await _omni_request(
                "POST",
                f"/v1/projects/{pid}/identities/{iid}/session/stop",
                json_body={},
                timeout=45.0,
            )
            started_doc = await _omni_request(
                "POST",
                f"/v1/projects/{pid}/identities/{iid}/session",
                json_body={},
                timeout=45.0,
            )
            sid = started_doc.get("session_id") or started_doc.get("id")
        result: dict[str, Any] = {
            "identityId": iid,
            "name": target.get("name"),
            "sessionId": sid,
            "started": True,
            "sessionUrl": _session_url(str(sid)) if sid else None,
        }
        if revived:
            result["revived"] = True
        return result

    @mcp.tool()
    async def omnigent_factory_ensure_role_session(
        project_id_or_name: str,
        role_id_or_name: str = "orchestrator",
    ) -> dict[str, Any]:
        """Ensure a Factory role (e.g. Lead/orchestrator or Reviewer) has a live active session."""
        _require_mutations("start factory role session")
        proj = await _resolve_project(project_id_or_name)
        pid = str(proj["id"])
        result = await _ensure_role_session(pid, role_id_or_name)
        return {"projectId": pid, "projectName": proj.get("name"), **result}

    @mcp.tool()
    async def omnigent_factory_create_ticket(
        project_id_or_name: str,
        title: str,
        description: str = "",
        stage_id: str | None = None,
        labels: list[dict[str, str]] | None = None,
        external_ref: str | None = None,
    ) -> dict[str, Any]:
        """Create a scoped ticket on a Factory project board and auto-wake Lead."""
        _require_mutations("create factory ticket")
        proj = await _resolve_project(project_id_or_name)
        pid = str(proj["id"])
        body: dict[str, Any] = {"title": title.strip(), "description": description}
        if stage_id:
            body["stage_id"] = stage_id
        if labels:
            body["labels"] = labels
        if external_ref:
            body["external_ref"] = external_ref
        lead_session: dict[str, Any] | None = None
        with contextlib.suppress(ToolError):
            lead_session = await _ensure_role_session(pid, "orchestrator")
        created = await _omni_request("POST", f"/v1/projects/{pid}/tickets", json_body=body)
        if isinstance(created, dict) and created.get("completed_at") is None and lead_session:
            created["leadSession"] = lead_session
        return created

    @mcp.tool()
    async def omnigent_factory_update_ticket(
        project_id_or_name: str,
        ticket_id: str,
        stage_id: str | None = None,
        title: str | None = None,
        description: str | None = None,
        add_labels: list[dict[str, str]] | None = None,
        remove_labels: list[str] | None = None,
        comment: str | None = None,
        audience: Literal["human", "agents"] | None = None,
        final: bool = False,
    ) -> dict[str, Any]:
        """Update a Factory ticket's stage, labels, description, or post a final update."""
        _require_mutations("update factory ticket")
        proj = await _resolve_project(project_id_or_name)
        pid = str(proj["id"])
        body: dict[str, Any] = {}
        if stage_id is not None:
            body["stage_id"] = stage_id
        if title is not None:
            body["title"] = title
        if description is not None:
            body["description"] = description
        if add_labels:
            body["add_labels"] = add_labels
        if remove_labels:
            body["remove_labels"] = remove_labels
        if comment is not None:
            body["comment"] = comment
        if audience is not None:
            body["audience"] = audience
        if final:
            body["final"] = True
        if not body:
            raise ToolError("Provide at least one field to update on the ticket.")
        reviewer_session: dict[str, Any] | None = None
        if stage_id == "review":
            with contextlib.suppress(ToolError):
                reviewer_session = await _ensure_role_session(pid, "reviewer")
        updated = await _omni_request(
            "PATCH", f"/v1/projects/{pid}/tickets/{ticket_id}", json_body=body
        )
        if isinstance(updated, dict) and reviewer_session:
            updated["reviewerSession"] = reviewer_session
        return updated

    @mcp.tool()
    async def omnigent_factory_upload_markdown_file(
        project_id_or_name: str,
        filename: str,
        content: str,
        folder: str = "02-Specs-Wireframes",
        ticket_id: str | None = None,
    ) -> dict[str, Any]:
        """Upload a Markdown PRD, wireframe, or deliverable into Factory Project Files."""
        _require_mutations("upload factory file")
        proj = await _resolve_project(project_id_or_name)
        pid = str(proj["id"])
        clean_name = filename.strip()
        if not clean_name:
            raise ToolError("Filename must not be empty.")
        if not clean_name.endswith(".md"):
            clean_name += ".md"
        path = (
            f"/v1/projects/{pid}/tickets/{ticket_id}/attachments"
            if ticket_id
            else f"/v1/projects/{pid}/files"
        )
        form_fields = {"folder": folder.strip()} if folder and folder.strip() else {}
        return await _omni_upload(
            path,
            filename=clean_name,
            content=content.encode("utf-8"),
            content_type="text/markdown",
            form_fields=form_fields,
        )

    @mcp.tool()
    async def omnigent_factory_list_files(
        project_id_or_name: str,
        folder: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        """List files in a Factory project's Deliverables Registry (Files rail)."""
        proj = await _resolve_project(project_id_or_name)
        pid = str(proj["id"])
        clamped = max(1, min(limit, 100))
        return await _omni_request(
            "GET",
            f"/v1/projects/{pid}/files",
            params={"folder": folder, "limit": clamped},
        )

    return mcp
