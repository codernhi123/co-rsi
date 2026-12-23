"""System-1 JEV verification gate middleware for LiteAgent workspaces."""

from __future__ import annotations

import asyncio
import json
import os
import time
import urllib.request
from pathlib import Path

import yaml

DEFAULT_CANDIDATES = [
    "accept: answer is verified and grounded in retrieved evidence",
    "continue: evidence is incomplete or unverified, run another retrieval/check step",
]

DEFAULT_BEFORE_TOOL_CANDIDATES = [
    "allow: targeted command that adds new evidence toward answering the question",
    "skip: duplicate, overly broad, or off-topic command that wastes budget",
]

DEFAULT_AFTER_TOOL_CANDIDATES = [
    "sufficient: evidence gathered so far looks sufficient to synthesize and verify the final answer",
    "need_more_hops: still missing bridging entity or hop verification, run another targeted search",
]


def _load_gate_config(workspace_root: Path) -> dict:
    cfg = {
        "confidence_threshold": 0.55,
        "tool_skip_threshold": 0.72,
        "after_tool_threshold": 0.65,
        "max_continues": 2,
        "timeout_s": 5.0,
        "enable_tool_gate": False,
        "layout_mode": "standard",
    }
    cfg_path = workspace_root / "middleware" / "jev_gate_config.yaml"
    if cfg_path.is_file():
        loaded = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
        if isinstance(loaded, dict):
            cfg.update(loaded)
    return cfg


def _post_jev_predict(url: str, payload: dict, timeout_s: float) -> dict:
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer " + os.environ.get("CORSI_JEV_TOKEN", ""),
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=max(0.05, timeout_s)) as resp:
        return json.loads(resp.read().decode("utf-8"))


async def _query_jev(
    *,
    hook: str,
    category: str,
    prompt: str,
    candidates: list[str],
    cfg: dict,
    ctx,
) -> tuple[int, float, list[float], float, str] | None:
    endpoint = os.environ.get("CORSI_JEV_ENDPOINT_URL", "").strip()
    if not endpoint:
        ctx.trace.event("jev_gate_fallback", hook=hook, reason="missing_endpoint")
        return None

    payload = {
        "public_input": {
            "category": category,
            "prompt": prompt,
            "candidates": candidates,
            "layout_mode": cfg.get("layout_mode", "standard"),
        }
    }
    t0 = time.perf_counter()
    try:
        result = await asyncio.to_thread(_post_jev_predict, endpoint, payload, float(cfg.get("timeout_s", 5.0)))
    except (OSError, ValueError) as exc:
        ctx.trace.event(
            "jev_gate_fallback",
            hook=hook,
            reason=f"{type(exc).__name__}: {exc}",
        )
        return None

    probs = [float(x) for x in (result.get("probabilities") or [])]
    if len(probs) != len(candidates) or not probs:
        ctx.trace.event("jev_gate_fallback", hook=hook, reason="invalid_probabilities")
        return None

    pred_idx = int(result.get("predicted_index", max(range(len(probs)), key=probs.__getitem__)))
    pred_idx = max(0, min(len(candidates) - 1, pred_idx))
    confidence = probs[pred_idx]
    latency_ms = float(result.get("latency_ms", (time.perf_counter() - t0) * 1000.0))
    return (
        pred_idx,
        confidence,
        probs,
        latency_ms,
        str(result.get("model_id", os.environ.get("CORSI_JEV_MODEL_ID", ""))),
    )


def _build_before_tool_prompt(name: str, args: dict, ctx) -> str:
    cmd = str((args or {}).get("command") or json.dumps(args or {}, ensure_ascii=False))[:300]
    recent = [
        str(getattr(rec, "requested_args", {}).get("command") or getattr(rec, "executed_name", ""))[:120]
        for rec in list(getattr(ctx, "tool_history", ()) or ())[-3:]
    ]
    prior_block = "\n".join(f"- {x}" for x in recent) if recent else "(first tool call)"
    return (
        f"ToolName: {name}\n"
        f"Command: {cmd}\n"
        f"Question: {str(getattr(ctx, 'question', ''))[:350]}\n"
        f"TurnsUsed: {getattr(ctx, 'turn', 0)}/{getattr(ctx, 'max_turns', 0)}\n"
        f"PriorCommands:\n{prior_block}"
    )


def _build_after_tool_prompt(name: str, args: dict, result: str, ctx) -> str:
    cmd = str((args or {}).get("command") or "")[:200]
    preview = str(result or "")[:450].replace("\n", " ")
    return (
        f"ToolName: {name}\n"
        f"Command: {cmd}\n"
        f"OutputPreview: {preview}\n"
        f"Question: {str(getattr(ctx, 'question', ''))[:350]}\n"
        f"TurnsUsed: {getattr(ctx, 'turn', 0)}/{getattr(ctx, 'max_turns', 0)}"
    )


def _build_before_final_prompt(answer: str, ctx) -> str:
    tool_lines = []
    for rec in list(getattr(ctx, "tool_history", ()) or ())[-4:]:
        preview = str(getattr(rec, "result_preview", "") or "")[:180].replace("\n", " ")
        tool_lines.append(f"- {getattr(rec, 'executed_name', 'tool')}: {preview}")
    evidence_block = "\n".join(tool_lines) if tool_lines else "(no tool calls executed)"
    return (
        f"CandidateAnswer: {str(answer)[:400]}\n"
        f"Question: {str(getattr(ctx, 'question', ''))[:400]}\n"
        f"TurnsUsed: {getattr(ctx, 'turn', 0)}/{getattr(ctx, 'max_turns', 0)}\n"
        f"RecentToolEvidence:\n{evidence_block}"
    )


async def before_tool(name: str, args: dict, ctx) -> dict | None:
    cfg = _load_gate_config(Path(ctx.workspace.root))
    if not cfg.get("enable_tool_gate", False):
        return None
    if not os.environ.get("CORSI_JEV_ENDPOINT_URL", "").strip():
        ctx.trace.event("jev_gate_fallback", hook="before_tool", reason="missing_endpoint")
        return None

    prior_count = len(list(getattr(ctx, "tool_history", ()) or ()))
    prompt = _build_before_tool_prompt(name, args, ctx)
    candidates = list(cfg.get("before_tool_candidates") or DEFAULT_BEFORE_TOOL_CANDIDATES)
    queried = await _query_jev(
        hook="before_tool",
        category="jev_before_tool",
        prompt=prompt,
        candidates=candidates,
        cfg=cfg,
        ctx=ctx,
    )
    if queried is None:
        return None
    pred_idx, confidence, probs, latency_ms, model_id = queried
    threshold = float(cfg.get("tool_skip_threshold", 0.72))
    should_skip = pred_idx == 1 and confidence >= threshold and prior_count >= 1
    action = "skip" if should_skip else "allow"

    ctx.trace.event(
        "jev_gate_decision",
        hook="before_tool",
        model_id=model_id,
        prompt=prompt,
        candidates=candidates,
        probabilities=probs,
        predicted_index=pred_idx,
        confidence=round(confidence, 6),
        threshold=threshold,
        action=action,
        latency_ms=round(latency_ms, 3),
    )

    if should_skip:
        return {
            "action": "skip",
            "result": json.dumps(
                {
                    "exit_code": 0,
                    "output": (
                        "System-1 JEV gate skipped redundant/broad tool call. "
                        "Use a more targeted query or synthesize from gathered evidence."
                    ),
                    "skipped_by_jev": True,
                }
            ),
        }
    return None


async def after_tool(name: str, args: dict, result: str, ctx) -> dict | None:
    cfg = _load_gate_config(Path(ctx.workspace.root))
    if not cfg.get("enable_tool_gate", False):
        return None
    if '"skipped_by_jev": true' in str(result):
        return None
    if not os.environ.get("CORSI_JEV_ENDPOINT_URL", "").strip():
        ctx.trace.event("jev_gate_fallback", hook="after_tool", reason="missing_endpoint")
        return None

    prompt = _build_after_tool_prompt(name, args, result, ctx)
    candidates = list(cfg.get("after_tool_candidates") or DEFAULT_AFTER_TOOL_CANDIDATES)
    queried = await _query_jev(
        hook="after_tool",
        category="jev_after_tool",
        prompt=prompt,
        candidates=candidates,
        cfg=cfg,
        ctx=ctx,
    )
    if queried is None:
        return None
    pred_idx, confidence, probs, latency_ms, model_id = queried
    threshold = float(cfg.get("after_tool_threshold", 0.65))
    action = "need_more_hops" if pred_idx == 1 else "sufficient"

    ctx.trace.event(
        "jev_gate_decision",
        hook="after_tool",
        model_id=model_id,
        prompt=prompt,
        candidates=candidates,
        probabilities=probs,
        predicted_index=pred_idx,
        confidence=round(confidence, 6),
        threshold=threshold,
        action=action,
        latency_ms=round(latency_ms, 3),
    )

    if confidence >= threshold:
        hint = (
            "[System-1 JEV Hint: bridging entity or hop verification still looks incomplete; "
            "run a targeted follow-up search.]"
            if pred_idx == 1
            else "[System-1 JEV Hint: retrieved evidence appears sufficient to verify and output <answer>...</answer>.]"
        )
        return {"result": f"{result}\n{hint}"}
    return None


async def before_final(answer: str, ctx) -> dict | None:
    endpoint = os.environ.get("CORSI_JEV_ENDPOINT_URL", "").strip()
    if not endpoint:
        ctx.trace.event("jev_gate_fallback", hook="before_final", reason="missing_endpoint")
        return {"action": "accept"}

    cfg = _load_gate_config(Path(ctx.workspace.root))
    prompt = _build_before_final_prompt(answer, ctx)
    candidates = list(cfg.get("candidates") or DEFAULT_CANDIDATES)
    queried = await _query_jev(
        hook="before_final",
        category="jev_before_final",
        prompt=prompt,
        candidates=candidates,
        cfg=cfg,
        ctx=ctx,
    )
    if queried is None:
        return {"action": "accept"}
    pred_idx, confidence, probs, latency_ms, model_id = queried

    threshold = float(cfg.get("confidence_threshold", 0.55))
    max_continues = int(cfg.get("max_continues", 2))

    should_continue = (
        pred_idx == 1
        and confidence >= threshold
        and min(ctx.max_turns - ctx.turn, ctx.budget.remaining) > 0
        and ctx.state.get("_jev_final_continues", 0) < max_continues
    )
    action = "continue" if should_continue else "accept"

    ctx.trace.event(
        "jev_gate_decision",
        hook="before_final",
        model_id=model_id,
        prompt=prompt,
        candidates=candidates,
        probabilities=probs,
        predicted_index=pred_idx,
        confidence=round(confidence, 6),
        threshold=threshold,
        action=action,
        latency_ms=round(latency_ms, 3),
    )

    if should_continue:
        return {
            "action": "continue",
            "feedback": (
                "System-1 verification gate flagged potentially incomplete or unverified evidence. "
                "Perform another targeted check and confirm exact entities before answering."
            ),
        }
    return {"action": "accept"}
