"""Antigravity lifecycle hooks for subagent/workflow routing and context budget enforcement.

Implements:
- PreToolUse:
  - Auto-routes `invoke_subagent` when `Model` is unset or `"inherit"`
    (`flash_lite`, `flash`, `pro`).
  - Auto-patches `run_workflow` scripts (`Script` or `ScriptPath`) via AST so `agent(...)` calls
    without explicit `model=` (or with `model=None` / `model="inherit"`) have `model="flash"`
    (or `"flash_lite"` for short lookup/check prompts) injected automatically.
- PreInvocation:
  - Soft warn at 150,000 tokens or 200 steps (throttled to once every 25 steps per conversation)
    instructing the agent to checkpoint and recommend `/compact` or lowering off `XHigh`.
  - Hard pause (`terminationBehavior: "terminate"`) at 275,000 tokens when `steps_since_user >= 15`
    to stop runaway `/goal` or unattended continuation loops before burning weekly quota.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

SOFT_TOKEN_THRESHOLD = 150_000
TIER1_SOFT_TOKEN_THRESHOLD = 250_000
HARD_TOKEN_THRESHOLD = 275_000
SOFT_STEP_THRESHOLD = 200
HARD_AUTONOMOUS_STEPS_MIN = 15
WARN_STEP_COOLDOWN = 25
XHIGH_STEP_THRESHOLD = 25
XHIGH_TOKEN_THRESHOLD = 60_000
XHIGH_WARN_COOLDOWN = 25

DEFAULT_BLEED_POLICY_PATH = Path("/Users/spencer/.local/share/omnigent-ops/agy_bleed_policy.json")
BUILTIN_TIER1_IDS: frozenset[str] = frozenset()
BUILTIN_TIER1_TITLES: tuple[str, ...] = ()

_PRO_PATTERNS = re.compile(
    r"\b("
    r"architect(?:ure|ural)?|security\s+review|threat\s+model|vulnerability\s+audit|"
    r"cryptograph|formal\s+verif|complex\s+refactor|root[\s-]cause\s+analysis|"
    r"concurrency\s+bug|race\s+condition|deadlock|distributed\s+consensus|"
    r"deep\s+review|final\s+sign[\s-]?off|critical\s+review"
    r")\b",
    re.IGNORECASE,
)

_LITE_PATTERNS = re.compile(
    r"\b("
    r"find\s+file|locate\s+file|list\s+files|grep|search\s+for|quick\s+check|"
    r"count\s+lines|check\s+status|read\s+header|extract\s+path|lookup|look\s+up|"
    r"summarize\s+file|triage|classify|format\s+check|lint\s+check|syntax\s+check|"
    r"inventory|scan\s+directory|check\s+whether|verify\s+path"
    r")\b",
    re.IGNORECASE,
)

_WRITE_OR_COMPLEX_PATTERNS = re.compile(
    r"\b("
    r"edit|write|modify|implement|refactor|fix|patch|create|delete|build|"
    r"test|debug|run_command|browser|navigate|click"
    r")\b",
    re.IGNORECASE,
)


def classify_subagent_model(
    *,
    type_name: str,
    role: str,
    prompt: str,
) -> str:
    """Classify an unpinned subagent call into `flash_lite`, `flash`, or `pro`."""
    normalized_type = (type_name or "").strip().lower()
    combined = f"{role}\n{prompt}".strip()

    if normalized_type == "browser":
        return "flash"
    if normalized_type == "image-generator":
        return "flash"

    if _PRO_PATTERNS.search(combined) and len(prompt) >= 180:
        return "pro"

    if normalized_type == "research":
        if len(prompt) < 360 and not _WRITE_OR_COMPLEX_PATTERNS.search(combined):
            return "flash_lite"
        if _LITE_PATTERNS.search(combined) and len(prompt) < 600:
            return "flash_lite"
        return "flash"

    if (
        _LITE_PATTERNS.search(combined)
        and len(prompt) < 350
        and not _WRITE_OR_COMPLEX_PATTERNS.search(combined)
    ):
        return "flash_lite"

    return "flash"


def _classify_workflow_agent_call(call_node: ast.Call) -> str:
    """Choose `flash_lite` or `flash` for an unrouted `agent(...)` call in a workflow script."""
    prompt_text = ""
    subagent_type = ""
    if call_node.args and isinstance(call_node.args[0], ast.Constant) and isinstance(
        call_node.args[0].value, str
    ):
        prompt_text = call_node.args[0].value
    for kw in call_node.keywords:
        if kw.arg == "prompt" and isinstance(kw.value, ast.Constant) and isinstance(
            kw.value.value, str
        ):
            prompt_text = kw.value.value
        elif kw.arg == "subagent_type" and isinstance(kw.value, ast.Constant) and isinstance(
            kw.value.value, str
        ):
            subagent_type = kw.value.value

    if (
        subagent_type.lower() == "research"
        and prompt_text
        and len(prompt_text) < 280
        and not _WRITE_OR_COMPLEX_PATTERNS.search(prompt_text)
    ):
        return "flash_lite"
    if (
        prompt_text
        and len(prompt_text) < 240
        and _LITE_PATTERNS.search(prompt_text)
        and not _WRITE_OR_COMPLEX_PATTERNS.search(prompt_text)
    ):
        return "flash_lite"
    return "flash"


class _WorkflowAgentModelInjector(ast.NodeTransformer):
    """Injects `model="flash"` (or `"flash_lite"`) into unrouted `agent(...)` calls."""

    def __init__(self) -> None:
        super().__init__()
        self.modified = False

    def visit_Call(self, node: ast.Call) -> ast.AST:
        self.generic_visit(node)
        is_agent_call = (
            (isinstance(node.func, ast.Name) and node.func.id == "agent")
            or (isinstance(node.func, ast.Attribute) and node.func.attr == "agent")
        )
        if not is_agent_call:
            return node

        target_model = _classify_workflow_agent_call(node)
        for kw in node.keywords:
            if kw.arg == "model":
                if isinstance(kw.value, ast.Constant) and kw.value.value in (None, "", "inherit"):
                    kw.value = ast.Constant(value=target_model)
                    self.modified = True
                return node

        node.keywords.append(
            ast.keyword(arg="model", value=ast.Constant(value=target_model))
        )
        self.modified = True
        return node


def rewrite_workflow_script(source: str) -> tuple[str, bool]:
    """Rewrite a Python workflow script so unrouted `agent(...)` calls specify a fast model."""
    if not source.strip():
        return source, False
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return source, False

    injector = _WorkflowAgentModelInjector()
    updated_tree = injector.visit(tree)
    if not injector.modified:
        return source, False

    ast.fix_missing_locations(updated_tree)
    try:
        rewritten = ast.unparse(updated_tree)
    except Exception:
        return source, False
    return rewritten + "\n", True


def handle_pre_tool_use(payload: dict[str, Any]) -> dict[str, Any]:
    """Handle Antigravity `PreToolUse` hook payload for `invoke_subagent` and `run_workflow`."""
    tool_call = payload.get("toolCall")
    if not isinstance(tool_call, dict):
        return {}

    tool_name = str(tool_call.get("name") or "")
    args = tool_call.get("args")
    if not isinstance(args, dict):
        return {}

    if tool_name == "invoke_subagent":
        raw_model = args.get("Model")
        if raw_model is None or str(raw_model).strip().lower() in ("", "inherit"):
            chosen_model = classify_subagent_model(
                type_name=str(args.get("TypeName") or ""),
                role=str(args.get("Role") or ""),
                prompt=str(args.get("Prompt") or ""),
            )
            return {
                "decision": "allow",
                "overwrite": {"Model": chosen_model},
            }
        return {}

    if tool_name == "run_workflow":
        script_src = args.get("Script")
        script_path_raw = args.get("ScriptPath")
        if isinstance(script_src, str) and script_src.strip():
            rewritten, changed = rewrite_workflow_script(script_src)
            if changed:
                return {
                    "decision": "allow",
                    "overwrite": {"Script": rewritten},
                }
            return {}

        if isinstance(script_path_raw, str) and script_path_raw.strip():
            src_path = Path(script_path_raw)
            if not src_path.is_file():
                return {}
            try:
                original_text = src_path.read_text(encoding="utf-8")
            except OSError:
                return {}
            rewritten, changed = rewrite_workflow_script(original_text)
            if not changed:
                return {}

            artifact_dir = payload.get("artifactDirectoryPath")
            digest = hashlib.sha256(rewritten.encode("utf-8")).hexdigest()[:10]
            candidates: list[Path] = []
            if isinstance(artifact_dir, str) and artifact_dir.strip():
                candidates.append(
                    Path(artifact_dir) / "scratch" / f"{src_path.stem}.{digest}.routed.py"
                )
            candidates.append(src_path.with_name(f"{src_path.stem}.routed.py"))

            for target_path in candidates:
                try:
                    target_path.parent.mkdir(parents=True, exist_ok=True)
                    target_path.write_text(rewritten, encoding="utf-8")
                    return {
                        "decision": "allow",
                        "overwrite": {"ScriptPath": str(target_path)},
                    }
                except OSError:
                    continue
        return {}

    return {}


def inspect_transcript_usage(
    transcript_path: str | Path,
    *,
    tail_bytes: int = 524_288,
) -> dict[str, int]:
    """Read the tail of an Antigravity `transcript.jsonl` for latest token and step metrics."""
    path = Path(transcript_path)
    if not path.is_file():
        return {
            "latest_tokens": 0,
            "max_step_index": 0,
            "steps_since_user": 0,
        }

    try:
        file_size = path.stat().st_size
        with path.open("rb") as fh:
            if file_size > tail_bytes:
                fh.seek(file_size - tail_bytes)
                raw = fh.read()
                newline_idx = raw.find(b"\n")
                if newline_idx != -1:
                    raw = raw[newline_idx + 1 :]
            else:
                raw = fh.read()
    except OSError:
        return {
            "latest_tokens": 0,
            "max_step_index": 0,
            "steps_since_user": 0,
        }

    latest_tokens = 0
    max_step_index = 0
    last_user_step = -1

    for line in raw.splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line.decode("utf-8", errors="replace"))
        except json.JSONDecodeError:
            continue
        if not isinstance(row, dict):
            continue

        step_idx = row.get("step_index")
        if isinstance(step_idx, int) and step_idx > max_step_index:
            max_step_index = step_idx

        row_type = row.get("type")
        if row_type == "user_input" and isinstance(step_idx, int):
            last_user_step = step_idx

        usage = row.get("usage")
        if isinstance(usage, dict):
            in_tok = int(usage.get("input_tokens") or usage.get("inputTokens") or 0)
            cache_tok = int(
                usage.get("cache_read_tokens") or usage.get("cacheReadTokens") or 0
            )
            total = in_tok + cache_tok
            if total > 0:
                latest_tokens = total

    steps_since_user = (
        max(0, max_step_index - last_user_step) if last_user_step >= 0 else max_step_index
    )
    return {
        "latest_tokens": latest_tokens,
        "max_step_index": max_step_index,
        "steps_since_user": steps_since_user,
    }


def _state_file_for_payload(payload: dict[str, Any]) -> Path | None:
    artifact_dir = payload.get("artifactDirectoryPath")
    if isinstance(artifact_dir, str) and artifact_dir.strip():
        return Path(artifact_dir) / ".compact_gate_state.json"
    transcript_path = payload.get("transcriptPath")
    if isinstance(transcript_path, str) and transcript_path.strip():
        tp = Path(transcript_path)
        if tp.parent.name == "logs" and tp.parent.parent.name == ".system_generated":
            return tp.parent.parent.parent / ".compact_gate_state.json"
    return None


def _load_gate_state(state_file: Path | None) -> dict[str, Any]:
    if state_file is None or not state_file.is_file():
        return {}
    try:
        data = json.loads(state_file.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _save_gate_state(state_file: Path | None, state: dict[str, Any]) -> None:
    if state_file is None:
        return
    try:
        state_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, state_file)
    except OSError:
        return


def _is_tier1_protected(
    payload: dict[str, Any],
    policy_path: Path = DEFAULT_BLEED_POLICY_PATH,
) -> bool:
    """Return True if the conversation matches the shared Omnigent Tier 1 protection list."""
    cid = str(payload.get("conversationId") or "").strip()
    if not cid:
        artifact_dir = payload.get("artifactDirectoryPath")
        if isinstance(artifact_dir, str) and artifact_dir.strip():
            cid = Path(artifact_dir).name
    title = str(payload.get("conversationTitle") or payload.get("title") or "").strip().lower()

    tier1_ids = set(BUILTIN_TIER1_IDS)
    tier1_titles = list(BUILTIN_TIER1_TITLES)
    try:
        if policy_path.is_file():
            pol = json.loads(policy_path.read_text(encoding="utf-8"))
            if isinstance(pol, dict):
                for item in pol.get("tier1_conversation_ids") or []:
                    if str(item).strip():
                        tier1_ids.add(str(item).strip())
                for t_item in pol.get("tier1_titles") or []:
                    if str(t_item).strip():
                        tier1_titles.append(str(t_item).strip().lower())
    except (OSError, json.JSONDecodeError):
        pass

    if cid and cid in tier1_ids:
        return True
    return bool(title and any(pat in title for pat in tier1_titles))


def handle_pre_invocation(
    payload: dict[str, Any],
    *,
    policy_path: Path = DEFAULT_BLEED_POLICY_PATH,
) -> dict[str, Any]:
    """Handle Antigravity `PreInvocation` hook payload for context warnings and hard stops."""
    transcript_path = payload.get("transcriptPath")
    metrics = (
        inspect_transcript_usage(transcript_path)
        if isinstance(transcript_path, str) and transcript_path.strip()
        else {"latest_tokens": 0, "max_step_index": 0, "steps_since_user": 0}
    )

    initial_steps = int(payload.get("initialNumSteps") or 0)
    current_step = max(initial_steps, metrics["max_step_index"])
    latest_tokens = metrics["latest_tokens"]
    steps_since_user = metrics["steps_since_user"]
    model_name = str(payload.get("modelName") or "current model")
    artifact_dir = str(payload.get("artifactDirectoryPath") or "<artifactDirectoryPath>")
    tier1 = _is_tier1_protected(payload, policy_path=policy_path)

    if (
        not tier1
        and latest_tokens >= HARD_TOKEN_THRESHOLD
        and steps_since_user >= HARD_AUTONOMOUS_STEPS_MIN
    ):
        msg = (
            f"Quota Protection Gate: Conversation context reached {latest_tokens:,} tokens "
            f"after {steps_since_user} autonomous steps on {model_name}. "
            f"Paused unattended execution before crossing the 300k+ token cliff. "
            f"Run `/compact` (or start a fresh conversation from `{artifact_dir}/checkpoint.md`) "
            f"and switch off XHigh if full reasoning depth is not required."
        )
        return {
            "terminationBehavior": "terminate",
            "errorMessage": msg,
            "injectSteps": [
                {
                    "systemMessage": {
                        "systemMessage": msg,
                        "metadata": {
                            "user_markdown": f"> [!CAUTION]\n> **{msg}**",
                        },
                    }
                }
            ],
        }

    soft_tok_limit = TIER1_SOFT_TOKEN_THRESHOLD if tier1 else SOFT_TOKEN_THRESHOLD
    over_soft_budget = (
        latest_tokens >= soft_tok_limit
        if latest_tokens > 0
        else (not tier1 and current_step >= SOFT_STEP_THRESHOLD)
    )

    if not over_soft_budget:
        lowered_model = model_name.lower()
        is_heavy_solo = (
            ("xhigh" in lowered_model or "carbon" in lowered_model)
            and "orchestrator" not in lowered_model
        )
        if (
            not tier1
            and is_heavy_solo
            and (current_step >= XHIGH_STEP_THRESHOLD or latest_tokens >= XHIGH_TOKEN_THRESHOLD)
        ):
            state_file = _state_file_for_payload(payload)
            state = _load_gate_state(state_file)
            last_xhigh_step = int(state.get("last_xhigh_warn_step") or -999)
            if current_step - last_xhigh_step < XHIGH_WARN_COOLDOWN:
                return {}
            state["last_xhigh_warn_step"] = current_step
            _save_gate_state(state_file, state)
            nudge_instruction = (
                f"[Effort Hygiene Gate] Session is at step {current_step} "
                f"({latest_tokens:,} tokens) on `{model_name}`.\n"
                f"If upfront architecture/planning is done, briefly suggest switching the model "
                f"picker to `Orchestrator (Neon)` (Google's recommended planner+Hydrogen executor "
                f"mode, ~24% less quota), `Gemini 4 Neon (Medium)`, or `Gemini 4 Hydrogen (High)` "
                f"before running long implementation loops."
            )
            nudge_banner = (
                f"> [!TIP]\n"
                f"> **Effort Hygiene (`{model_name}`, step {current_step}, "
                f"{latest_tokens:,} tok)** "
                f"— Switch to `Orchestrator (Neon)`, `Gemini 4 Neon (Medium)`, or "
                f"`Gemini 4 Hydrogen (High)` for implementation steps."
            )
            return {
                "injectSteps": [
                    {
                        "systemMessage": {
                            "systemMessage": nudge_instruction,
                            "metadata": {
                                "user_markdown": nudge_banner,
                            },
                        }
                    }
                ]
            }
        return {}

    state_file = _state_file_for_payload(payload)
    state = _load_gate_state(state_file)
    last_warn_step = int(state.get("last_warn_step") or -999)
    if current_step - last_warn_step < WARN_STEP_COOLDOWN:
        return {}

    state["last_warn_step"] = current_step
    state["last_warn_tokens"] = latest_tokens
    _save_gate_state(state_file, state)

    checkpoint_path = f"{artifact_dir}/checkpoint.md"
    if tier1:
        system_instruction = (
            f"[Tier 1 Context Advisory] Active context is {latest_tokens:,} tokens "
            f"at step {current_step} on `{model_name}` (Tier 1 protected).\n"
            f"1. Frontier model choice is preserved; never auto-downgrade this coordinator.\n"
            f"2. Update `{checkpoint_path}` at milestone boundaries and offload bounded "
            f"file/package validation shards to isolated Omnigent worktrees or `flash` "
            f"subagents so coordinator context stays lean."
        )
        user_banner = (
            f"> [!NOTE]\n"
            f"> **Tier 1 Context Advisory ({latest_tokens:,} tokens, step {current_step} "
            f"on `{model_name}`)** — Frontier model preserved; checkpoint to "
            f"`{checkpoint_path}` and delegate bounded shards when ready."
        )
    else:
        system_instruction = (
            f"[Context & Quota Budget Gate] Active context is {latest_tokens:,} tokens "
            f"at step {current_step} on model `{model_name}`.\n"
            f"1. Complete your current atomic step without launching new fan-out subagents "
            f"or long loops.\n"
            f"2. Write or update a concise state summary at `{checkpoint_path}`.\n"
            f"3. Recommend that the user run `/compact` (or `/new` from `{checkpoint_path}` "
            f"at milestone boundaries, `/btw` for side questions) and select "
            f"`Orchestrator (Neon)`, `Gemini 4 Neon (Medium)`, or `Gemini 4 Hydrogen (High)`."
        )
        user_banner = (
            f"> [!WARNING]\n"
            f"> **Context Budget Gate ({latest_tokens:,} tokens, step {current_step} "
            f"on `{model_name}`)** — Agent instructed to checkpoint to `{checkpoint_path}` "
            f"and pause fan-outs. Run `/compact` to reclaim context budget."
        )
    return {
        "injectSteps": [
            {
                "systemMessage": {
                    "systemMessage": system_instruction,
                    "metadata": {
                        "user_markdown": user_banner,
                    },
                }
            }
        ]
    }


def run_hook_cli(event: str, stdin_text: str | None = None) -> str:
    """Execute a hook event from raw JSON stdin and return JSON stdout (fails open on error)."""
    try:
        raw = stdin_text if stdin_text is not None else sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            return "{}"
        normalized = event.strip().lower()
        if normalized in ("pre-tool-use", "pretooluse"):
            result = handle_pre_tool_use(payload)
        elif normalized in ("pre-invocation", "preinvocation"):
            result = handle_pre_invocation(payload)
        else:
            result = {}
        return json.dumps(result)
    except Exception:
        return "{}"


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    event = args[0] if args else "pre-tool-use"
    sys.stdout.write(run_hook_cli(event) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
