"""Unit tests for Antigravity PreToolUse and PreInvocation hooks (`mcp_stack.agy_hooks`)."""

from __future__ import annotations

import json
from pathlib import Path

from mcp_stack.agy_hooks import (
    handle_pre_invocation,
    handle_pre_tool_use,
    rewrite_workflow_script,
    run_hook_cli,
)


def test_pre_tool_use_routes_subagent_lookup_to_flash_lite() -> None:
    payload = {
        "toolCall": {
            "id": "call_1",
            "name": "invoke_subagent",
            "args": {
                "TypeName": "research",
                "Role": "File Locator",
                "Prompt": "Find file paths matching compaction.py and check status.",
            },
        }
    }
    res = handle_pre_tool_use(payload)
    assert res == {
        "decision": "allow",
        "overwrite": {"Model": "flash_lite"},
    }


def test_pre_tool_use_routes_subagent_standard_work_to_flash() -> None:
    payload = {
        "toolCall": {
            "id": "call_2",
            "name": "invoke_subagent",
            "args": {
                "TypeName": "self",
                "Role": "Unit Test Builder",
                "Prompt": "Implement unit tests for the session update endpoint and run pytest.",
                "Model": "inherit",
            },
        }
    }
    res = handle_pre_tool_use(payload)
    assert res == {
        "decision": "allow",
        "overwrite": {"Model": "flash"},
    }


def test_pre_tool_use_routes_architecture_security_review_to_pro() -> None:
    payload = {
        "toolCall": {
            "id": "call_3",
            "name": "invoke_subagent",
            "args": {
                "TypeName": "self",
                "Role": "Security Reviewer",
                "Prompt": (
                    "Perform a thorough security review and threat model of the OAuth 2.1 "
                    "token exchange architecture, checking for race condition and cryptographic "
                    "state validation flaws across all authentication handlers and boundaries."
                ),
            },
        }
    }
    res = handle_pre_tool_use(payload)
    assert res == {
        "decision": "allow",
        "overwrite": {"Model": "pro"},
    }


def test_pre_tool_use_preserves_explicit_non_inherit_subagent_model() -> None:
    payload = {
        "toolCall": {
            "id": "call_4",
            "name": "invoke_subagent",
            "args": {
                "TypeName": "self",
                "Role": "Worker",
                "Prompt": "Check status",
                "Model": "pro",
            },
        }
    }
    assert handle_pre_tool_use(payload) == {}


def test_rewrite_workflow_script_injects_models_for_unrouted_agents() -> None:
    script = """
from workflow import agent, parallel

a = agent("Find file paths in src/", subagent_type="research")
b = agent(prompt="Implement feature X and run tests", subagent_type="self", model="inherit")
c = agent("Deep architecture check", model="pro")
"""
    rewritten, changed = rewrite_workflow_script(script)
    assert changed is True
    assert "model='flash_lite'" in rewritten
    assert "model='flash'" in rewritten
    assert "model='pro'" in rewritten
    assert "inherit" not in rewritten


def test_pre_tool_use_rewrites_run_workflow_inline_and_script_path(tmp_path: Path) -> None:
    inline_payload = {
        "toolCall": {
            "id": "wf_1",
            "name": "run_workflow",
            "args": {
                "Description": "Fan-out",
                "Script": 'res = await agent("Implement parser update")\n',
            },
        }
    }
    inline_res = handle_pre_tool_use(inline_payload)
    assert inline_res["decision"] == "allow"
    assert "model='flash'" in inline_res["overwrite"]["Script"]

    script_file = tmp_path / "sweep.py"
    script_file.write_text('res = await agent("Implement parser update")\n', encoding="utf-8")
    artifact_dir = tmp_path / "artifacts"
    path_payload = {
        "artifactDirectoryPath": str(artifact_dir),
        "toolCall": {
            "id": "wf_2",
            "name": "run_workflow",
            "args": {
                "Description": "Script path fan-out",
                "ScriptPath": str(script_file),
            },
        },
    }
    path_res = handle_pre_tool_use(path_payload)
    assert path_res["decision"] == "allow"
    routed_path = Path(path_res["overwrite"]["ScriptPath"])
    assert routed_path.is_file()
    assert "model='flash'" in routed_path.read_text(encoding="utf-8")


def test_pre_invocation_soft_warns_and_throttles_by_step(tmp_path: Path) -> None:
    transcript = tmp_path / "transcript.jsonl"
    lines = [
        json.dumps({"step_index": 1, "type": "user_input"}),
        json.dumps(
            {
                "step_index": 40,
                "type": "planner_response",
                "usage": {"input_tokens": 120_000, "cache_read_tokens": 45_000},
            }
        ),
    ]
    transcript.write_text("\n".join(lines) + "\n", encoding="utf-8")

    payload = {
        "conversationId": "conv_1",
        "transcriptPath": str(transcript),
        "artifactDirectoryPath": str(tmp_path),
        "initialNumSteps": 41,
        "modelName": "Neon (XHigh)",
    }
    first = handle_pre_invocation(payload)
    assert "injectSteps" in first
    assert first.get("terminationBehavior", "") == ""
    sys_msg = first["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "165,000 tokens" in sys_msg
    assert "checkpoint.md" in sys_msg

    # Immediate next step within 25-step cooldown is throttled
    payload["initialNumSteps"] = 50
    second = handle_pre_invocation(payload)
    assert second == {}

    # 25+ steps later warns again
    payload["initialNumSteps"] = 67
    third = handle_pre_invocation(payload)
    assert "injectSteps" in third


def test_pre_invocation_hard_stops_unattended_loop_above_275k(tmp_path: Path) -> None:
    transcript = tmp_path / "transcript.jsonl"
    lines = [
        json.dumps({"step_index": 10, "type": "user_input"}),
        json.dumps(
            {
                "step_index": 35,
                "type": "planner_response",
                "usage": {"input_tokens": 200_000, "cache_read_tokens": 90_000},
            }
        ),
    ]
    transcript.write_text("\n".join(lines) + "\n", encoding="utf-8")

    payload = {
        "conversationId": "conv_2",
        "transcriptPath": str(transcript),
        "artifactDirectoryPath": str(tmp_path),
        "initialNumSteps": 36,
        "modelName": "Neon (XHigh)",
    }
    res = handle_pre_invocation(payload)
    assert res["terminationBehavior"] == "terminate"
    assert "290,000 tokens" in res["errorMessage"]

    # If the user just spoke (steps_since_user < 15), do not lock them out with terminate
    lines_recent_user = [
        json.dumps({"step_index": 30, "type": "user_input"}),
        json.dumps(
            {
                "step_index": 35,
                "type": "planner_response",
                "usage": {"input_tokens": 200_000, "cache_read_tokens": 90_000},
            }
        ),
    ]
    transcript.write_text("\n".join(lines_recent_user) + "\n", encoding="utf-8")
    non_blocking = handle_pre_invocation(payload)
    assert non_blocking.get("terminationBehavior", "") != "terminate"
    assert "injectSteps" in non_blocking


def test_pre_invocation_tier1_thread_never_hard_terminates(tmp_path: Path) -> None:
    transcript = tmp_path / "transcript.jsonl"
    lines = [
        json.dumps({"step_index": 5, "type": "user_input"}),
        json.dumps(
            {
                "step_index": 50,
                "type": "planner_response",
                "usage": {"input_tokens": 350_000, "cache_read_tokens": 110_000},
            }
        ),
    ]
    transcript.write_text("\n".join(lines) + "\n", encoding="utf-8")

    payload = {
        "conversationId": "bdd93afa-cfca-4b24-85d2-0e9bb4955653",
        "transcriptPath": str(transcript),
        "artifactDirectoryPath": str(tmp_path),
        "initialNumSteps": 51,
        "modelName": "Neon (XHigh)",
    }
    pol_file = tmp_path / "policy.json"
    pol_file.write_text(
        json.dumps({"tier1_conversation_ids": ["bdd93afa-cfca-4b24-85d2-0e9bb4955653"]}),
        encoding="utf-8",
    )
    res = handle_pre_invocation(payload, policy_path=pol_file)
    assert res.get("terminationBehavior", "") != "terminate"


def test_pre_invocation_early_xhigh_and_carbon_nudge_respects_orchestrator_and_tier1(
    tmp_path: Path,
) -> None:
    transcript = tmp_path / "transcript.jsonl"
    lines = [
        json.dumps({"step_index": 1, "type": "user_input"}),
        json.dumps(
            {
                "step_index": 26,
                "type": "planner_response",
                "usage": {"input_tokens": 35_000, "cache_read_tokens": 10_000},
            }
        ),
    ]
    transcript.write_text("\n".join(lines) + "\n", encoding="utf-8")
    pol_file = tmp_path / "policy.json"
    pol_file.write_text(
        json.dumps({"tier1_conversation_ids": ["tier1-opt-in-id"]}),
        encoding="utf-8",
    )

    # Orchestrator (Neon) does NOT trigger heavy-solo nudge
    orch_payload = {
        "conversationId": "conv_orch",
        "transcriptPath": str(transcript),
        "artifactDirectoryPath": str(tmp_path / "orch"),
        "initialNumSteps": 27,
        "modelName": "Orchestrator (Neon)",
    }
    assert handle_pre_invocation(orch_payload, policy_path=pol_file) == {}

    # Solo Carbon (Medium) past 25 steps DOES get nudged toward Orchestrator (Neon)
    carbon_payload = {
        "conversationId": "conv_carbon",
        "transcriptPath": str(transcript),
        "artifactDirectoryPath": str(tmp_path / "carbon"),
        "initialNumSteps": 27,
        "modelName": "Gemini 4 Carbon (Medium)",
    }
    carbon_nudge = handle_pre_invocation(carbon_payload, policy_path=pol_file)
    assert "injectSteps" in carbon_nudge
    assert "Orchestrator (Neon)" in carbon_nudge["injectSteps"][0]["systemMessage"]["systemMessage"]

    # Opt-in Tier 1 thread on Neon (XHigh) does NOT get early XHigh nudge
    tier1_payload = {
        "conversationId": "tier1-opt-in-id",
        "transcriptPath": str(transcript),
        "artifactDirectoryPath": str(tmp_path / "t1"),
        "initialNumSteps": 27,
        "modelName": "Gemini 4 Neon (XHigh)",
    }
    assert handle_pre_invocation(tier1_payload, policy_path=pol_file) == {}

    # Non-Tier-1 thread on Neon (XHigh) past 25 steps gets nudged toward Carbon / Orchestrator
    xhigh_payload = {
        "conversationId": "conv_xhigh",
        "transcriptPath": str(transcript),
        "artifactDirectoryPath": str(tmp_path / "xhigh"),
        "initialNumSteps": 27,
        "modelName": "Gemini 4 Neon (XHigh)",
    }
    first = handle_pre_invocation(xhigh_payload, policy_path=tmp_path / "no_pol.json")
    assert "injectSteps" in first
    msg = first["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "Orchestrator (Neon)" in msg
    assert "Gemini 4 Hydrogen (High)" in msg

    # Throttled within 25-step cooldown
    xhigh_payload["initialNumSteps"] = 35
    assert handle_pre_invocation(xhigh_payload, policy_path=tmp_path / "no_pol.json") == {}


def test_pre_invocation_compacted_high_step_and_tier1_tonverk_case(
    tmp_path: Path,
) -> None:
    # Simulate Tonverk Software Pull after compaction: 1,958 steps, 147,153 tokens on Neon (High)
    transcript = tmp_path / "transcript.jsonl"
    lines = [
        json.dumps({"step_index": 1950, "type": "user_input"}),
        json.dumps(
            {
                "step_index": 1957,
                "type": "planner_response",
                "usage": {"input_tokens": 97_153, "cache_read_tokens": 50_000},
            }
        ),
    ]
    transcript.write_text("\n".join(lines) + "\n", encoding="utf-8")

    pol_file = tmp_path / "t1_pol.json"
    pol_file.write_text(
        json.dumps({"tier1_conversation_ids": ["bdd93afa-cfca-4b24-85d2-0e9bb4955653"]}),
        encoding="utf-8",
    )
    tonverk_payload = {
        "conversationId": "bdd93afa-cfca-4b24-85d2-0e9bb4955653",
        "conversationTitle": "Tonverk Software Pull",
        "transcriptPath": str(transcript),
        "artifactDirectoryPath": str(tmp_path / "tonverk"),
        "initialNumSteps": 1958,
        "modelName": "Gemini 4 Neon (High)",
    }
    # At 147k tokens (<250k Tier 1 soft threshold), cumulative step_count=1958 must NOT nag!
    assert handle_pre_invocation(tonverk_payload, policy_path=pol_file) == {}

    # Even a non-Tier-1 compacted thread at 37k tokens and 800 steps must NOT nag post-compact!
    compacted_payload = {
        "conversationId": "91348443-0044-4cb8-a802-42fe57af11f5",
        "conversationTitle": "Steam Plugin Update Goal Setting",
        "transcriptPath": str(transcript),
        "artifactDirectoryPath": str(tmp_path / "steam"),
        "initialNumSteps": 800,
        "modelName": "Gemini 4 Hydrogen (Medium)",
    }
    assert handle_pre_invocation(compacted_payload, policy_path=pol_file) == {}

    # When opt-in Tier 1 crosses 260k tokens, it checkpoints/shards without asking to drop model!
    high_tok_lines = [
        json.dumps({"step_index": 1950, "type": "user_input"}),
        json.dumps(
            {
                "step_index": 1985,
                "type": "planner_response",
                "usage": {"input_tokens": 200_000, "cache_read_tokens": 60_000},
            }
        ),
    ]
    transcript.write_text("\n".join(high_tok_lines) + "\n", encoding="utf-8")
    tonverk_payload["initialNumSteps"] = 1986
    tier1_warn = handle_pre_invocation(tonverk_payload, policy_path=pol_file)
    assert "injectSteps" in tier1_warn
    t1_msg = tier1_warn["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "Tier 1" in t1_msg
    assert "switch off `XHigh`" not in t1_msg


def test_run_hook_cli_fails_open_on_invalid_json() -> None:
    assert run_hook_cli("pre-tool-use", "not-valid-json") == "{}"
