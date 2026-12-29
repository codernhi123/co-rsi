# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Shared RRSI rules, evidence validation and metered text exchange.

Method: https://arxiv.org/abs/2609.24972v3, Algorithms 1/2.
Reference: https://github.com/google-research/rrsi (Apache-2.0).
Rules use CO-RSI's own snapshot, evaluation and journal services.
"""

import asyncio
import fnmatch
import json
import math

from corsi.contracts.validation import InvalidOperatorOutput
from corsi.orchestration.operator.optimize.direct_llm_patch import _pairs


def object_json(text):
    try:
        result = json.loads(
            text,
            object_pairs_hook=_pairs,
            parse_constant=lambda value: (_ for _ in ()).throw(ValueError(value)),
        )
    except (ValueError, TypeError) as exc:
        raise InvalidOperatorOutput("RRSI requires complete strict JSON") from exc
    if not isinstance(result, dict):
        raise InvalidOperatorOutput("RRSI requires a JSON object")
    return result


def exchange(ctx, system, payload, artifact, limit):
    if ctx.llm is None or ctx.record is None:
        raise InvalidOperatorOutput("RRSI requires managed model and artifact capabilities")
    encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False)
    if len(encoded) > limit:
        raise InvalidOperatorOutput("RRSI evidence exceeds the complete-review limit")
    messages = [dict(role="system", content=system), dict(role="user", content=encoded)]
    ctx.record(artifact + "-input", dict(messages=messages))
    if callable(getattr(ctx.llm, "invoke", None)):
        response = asyncio.run(ctx.llm.invoke(messages=messages))
    else:
        response = ctx.llm.ask(f"{system}\n\n{encoded}")
    if isinstance(response, dict):
        # AgentClient reports aggregate observed usage; do not mistake a
        # partially completed native task for an ordinary complete text response.
        ctx.record(artifact + "-response", response)
        if response.get("error") or response.get("agent_usage", {}).get("complete") is not True:
            raise InvalidOperatorOutput("RRSI native Worker execution or usage incomplete")
        content = response.get("output")
    else:
        content = response if isinstance(response, str) else getattr(response, "content", None)
        ctx.record(
            artifact + "-response",
            dict(content=content, finish_reason=getattr(response, "finish_reason", None)),
        )
        if getattr(response, "finish_reason", None) == "length":
            raise InvalidOperatorOutput("RRSI response truncated")
    if not isinstance(content, str) or len(content) > limit:
        raise InvalidOperatorOutput("Missing or oversized RRSI response")
    return object_json(content)


REJECTION_REASON_LIMIT = 600


def edit_budget(t, rounds, low, high):
    """Official t/T convention; t=0..T-1 does not promise a final budget of 1."""
    if type(t) is not int or type(rounds) is not int:
        raise ValueError("Invalid round index")
    if rounds < 1 or not 0 <= t < rounds:
        raise ValueError("Invalid round index")
    return math.ceil(round(low + (high - low) * (1 + math.cos(math.pi * t / rounds)) / 2, 9))


def finite(value, name):
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError(f"Missing or nonfinite {name}")
    return float(value)


def measurement(report, config, metric, direction):
    """Never turn failed-trial cost scores or unknown billing into cheap runs."""
    formal = report.get("split") == "val" and report.get("complete") is True and report.get("coverage") == 1.0
    items = report.get("items")
    if not formal or not items or any(item["status"] != "graded" for item in items):
        raise ValueError("RRSI requires complete, fully graded formal Validation measurements")
    definitions = report["conditions"]["metrics"]
    cost_name = config["cost_metric"]
    cost_def = definitions.get(cost_name, {})
    if cost_def.get("direction") != "minimize" or not cost_def.get("unit"):
        raise ValueError("RRSI cost requires a declared minimize metric with a unit")
    raw = finite(report["metrics"].get(metric), metric)
    low, high = config["score_min"], config["score_max"]
    if not low <= raw <= high or direction not in ("maximize", "minimize"):
        raise ValueError("Primary score outside the declared range or invalid direction")
    score = (raw - low) / (high - low)
    if direction == "minimize":
        score = 1 - score
    cost = finite(report["metrics"].get(cost_name), cost_name)
    if cost < 0:
        raise ValueError("Target cost must be nonnegative")
    return dict(score=score, cost=cost, raw_score=raw, cost_unit=cost_def["unit"])


def judge(candidate, incumbent, best_score, delta, novelty, config):
    if incumbent["cost"] <= 0 or candidate["cost_unit"] != incumbent["cost_unit"]:
        raise ValueError("Relative cost needs a positive parent cost and matching units")
    ds = candidate["score"] - incumbent["score"]
    dc = (candidate["cost"] - incumbent["cost"]) / incumbent["cost"]
    floor_ok = candidate["score"] >= best_score - delta
    branch = "gain" if ds > delta else "within_band"
    allowance = config["beta0"] + config["beta1"] * ds
    shaped = config["w_s"] * ds - config["w_c"] * dc + config["w_n"] * novelty
    cost_ok = dc <= allowance if branch == "gain" else shaped > 0
    # Every promoted candidate becomes a future denominator. Preserve measured
    # zero as zero, but never admit it into a policy requiring positive parents.
    candidate_cost_positive = candidate["cost"] > 0
    accepted = floor_ok and cost_ok and candidate_cost_positive
    return dict(
        accepted=accepted,
        delta_score=ds,
        delta_cost=dc,
        novelty=novelty,
        floor=best_score - delta,
        floor_ok=floor_ok,
        branch=branch,
        cost_ok=cost_ok,
        cost_allowance=allowance,
        shaped=shaped,
        candidate_cost_positive=candidate_cost_positive,
        reason="nonpositive_candidate_cost"
        if not candidate_cost_positive
        else "accepted"
        if accepted
        else "score_floor"
        if not floor_ok
        else "cost_rule",
    )


def directives(t, rounds, trajectory, edits, delta, config):
    measured = [e for e in edits if e.get("delta_score") is not None]
    tried = {e["component"] for e in measured}
    untried = sorted(set(config["components"]) - tried)
    window = config["stall_window"]
    stalled = t >= window and trajectory[t] - trajectory[t - window] <= delta
    recent = {
        c: [e["delta_score"] for e in measured if e["component"] == c and t - e["round"] <= config["prune_window"]]
        for c in tried
    }
    prune = sorted(c for c, scores in recent.items() if not scores or max(scores) <= 0)
    won = sorted({e["component"] for e in edits if e.get("won")})
    return dict(
        round=t,
        rounds=rounds,
        edit_budget=edit_budget(t, rounds, config["min_edits"], config["max_edits"]),
        stalled=stalled,
        untried=untried,
        prune=prune,
        winning_components=won,
        components=config["components"],
        structural_components=config["structural_components"],
        recent_edits=edits[-40:],
    )


def validate_edits(edits, feedback):
    if not isinstance(edits, list) or len(edits) > feedback["edit_budget"]:
        raise ValueError("Independent edit budget exceeded or invalid edit list")
    from corsi.orchestration.operator.optimize.direct_llm_patch import parse_operations

    for edit in edits:
        if not isinstance(edit, dict) or set(edit) != {"component", "hypothesis", "operation"}:
            raise ValueError("Each edit requires component, hypothesis and operation")
        component, hypothesis, operation = edit["component"], edit["hypothesis"], edit["operation"]
        if not isinstance(component, str) or component not in feedback["components"]:
            raise ValueError("Unknown edit component")
        if not isinstance(hypothesis, str) or not hypothesis.strip() or len(hypothesis) > 2000:
            raise ValueError("A bounded edit hypothesis is required")
        parse_operations(json.dumps(dict(operations=[operation])))
        if not any(fnmatch.fnmatchcase(operation["path"], p) for p in feedback["components"][component]):
            raise ValueError("Edit path does not match the declared component")
    if feedback.get("reserved_exploration") and not any(e["component"] in feedback["untried"] for e in edits):
        raise ValueError("Reserved exploration slot must exercise an untried component")
    return edits
