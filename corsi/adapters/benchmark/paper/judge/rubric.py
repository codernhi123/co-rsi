# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""L1 single-version dual-rubric scoring (design D-09, D-11). Stdlib only.

Ported from openJiuwen agent-core paper_scoring (Apache-2.0),
commit 56b7227799a7dcb591694c472073c38ea2b44f8a,
openjiuwen/rsi/artifact_rsi/paper_opt/auto_research/modules/paper_scoring/:
  prompts/rubric.md, prompts/experiment_rigor.md  -> prompts/paper_scoring_*.md (verbatim)
  schemas.py   1-10 integer scores, weights, rubric_samples=5, temperature=0.1, 3 validation retries
  aggregation.py  per-dimension mean / range / MAD around the mean; flag if range>=3 or mad>=1.0
  llm.py       schema appended to the system prompt; invalid output -> repair hint and retry

Differences from upstream (calling layer only):
  - text-only (no figure images yet); the paper is passed as plain text, not ingest_latex sections
  - the JSON schema text is hand-written (no pydantic)
  - reuses this package's clients, cache and usage metering; transport errors / timeouts are also
    retried within the same attempt budget instead of failing immediately
  - a failed sample makes the report status "invalid" (upstream raises)
"""

import hashlib
import json
import os
import random
import re
import time
from dataclasses import dataclass
from statistics import mean, median

from .cache import JudgeCache, rubric_key, sha
from .client import (
    JudgeCallPolicy,
    JudgeOutputError,
    JudgeTimeout,
    attempt_usage,
    run_with_policy,
    unknown_attempt,
    validate_usage,
)
from .pairwise import CALL_STATUSES, SPLITS, conditions_id

UPSTREAM_COMMIT = "56b7227799a7dcb591694c472073c38ea2b44f8a"
SCHEMA_VERSION = "rubric.v1"
PROMPT_VERSION = "paper_scoring@56b7227"

GENERAL_DIMENSIONS = ("soundness", "clarity", "contribution", "overall")
EXPERIMENT_DIMENSIONS = (
    "question_alignment",
    "design_and_controls",
    "measurement_and_statistics",
    "reporting_and_reproducibility",
    "claim_evidence_alignment",
    "overall_experimental_rigor",
)
FAMILIES = {"general": GENERAL_DIMENSIONS, "experiment": EXPERIMENT_DIMENSIONS}

DEFAULT_SETTINGS = {
    "rubric_samples": 5,
    "temperature": 0.1,
    "max_validation_retries": 3,
    "dispersion_range": 3,
    "dispersion_mad": 1.0,
    "general_weights": {"soundness": 0.30, "clarity": 0.20, "contribution": 0.25, "overall": 0.25},
    "experiment_weights": {
        "question_alignment": 0.20,
        "design_and_controls": 0.20,
        "measurement_and_statistics": 0.20,
        "reporting_and_reproducibility": 0.15,
        "claim_evidence_alignment": 0.15,
        "overall_experimental_rigor": 0.10,
    },
    "composite_weights": {"general": 0.50, "experiment": 0.50},
}

_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "prompts")


def _load(name):
    with open(os.path.join(_DIR, name), encoding="utf-8") as f:
        return f.read().strip()


BASE_PROMPTS = {
    "general": _load("paper_scoring_rubric.md"),
    "experiment": _load("paper_scoring_experiment_rigor.md"),
}


def _schema(dims) -> dict:
    dim = {
        "type": "object",
        "properties": {
            "score": {"type": "integer", "minimum": 1, "maximum": 10},
            "justification": {"type": "string", "minLength": 1},
            "strengths": {"type": "array", "items": {"type": "string"}},
            "weaknesses": {"type": "array", "items": {"type": "string"}},
            "cited_sections": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["score", "justification"],
    }
    return {"type": "object", "properties": {d: dim for d in dims}, "required": list(dims)}


def system_prompt(family: str) -> str:
    schema = json.dumps(_schema(FAMILIES[family]), ensure_ascii=False)
    return f"{BASE_PROMPTS[family]}\n\nReturn ONLY JSON conforming to this schema:\n{schema}"


def build_messages(family: str, doc: str, repair: str = "") -> list:
    user = f"Paper under review\n\n{doc}{repair}"
    return [{"role": "system", "content": system_prompt(family)}, {"role": "user", "content": user}]


def prompt_hash() -> str:
    blob = system_prompt("general") + "\x1f" + system_prompt("experiment")
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def repair_hint(err) -> str:
    return f"\n\nThe previous response was invalid: {err}. Return JSON that matches the schema exactly."


# ---------------------------------------------------------------- parsing

_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.DOTALL)


def extract_json_payload(text: str):
    """Same as upstream llm.extract_json_payload: optional fence, then first JSON value."""
    stripped = (text or "").strip()
    fenced = _FENCE_RE.search(stripped)
    if fenced:
        stripped = fenced.group(1).strip()
    decoder = json.JSONDecoder()
    try:
        return decoder.raw_decode(stripped)[0]
    except json.JSONDecodeError as exc:
        start = stripped.find("{")
        if start < 0:
            raise JudgeOutputError("no JSON object in reply") from exc
        try:
            return decoder.raw_decode(stripped[start:])[0]
        except json.JSONDecodeError as e:
            raise JudgeOutputError(f"not JSON: {e.msg}") from e


def _int_score(v):
    if type(v) is int:
        return v
    if isinstance(v, float) and v.is_integer():
        return int(v)
    return None


def parse_review(text: str, family: str) -> dict:
    obj = extract_json_payload(text)
    if not isinstance(obj, dict):
        raise JudgeOutputError("not a JSON object")
    out = {}
    for d in FAMILIES[family]:
        item = obj.get(d)
        if not isinstance(item, dict):
            raise JudgeOutputError(f"missing dimension {d}")
        s = _int_score(item.get("score"))
        if s is None or not 1 <= s <= 10:
            raise JudgeOutputError(f"{d}.score must be an integer 1-10")
        just = item.get("justification")
        if not isinstance(just, str) or not just.strip():
            raise JudgeOutputError(f"{d}.justification must be non-empty")
        lists = {
            k: [x for x in item.get(k, []) if isinstance(x, str)] if isinstance(item.get(k, []), list) else []
            for k in ("strengths", "weaknesses", "cited_sections")
        }
        out[d] = {"score": s, "justification": just.strip(), **lists}
    return out


# ---------------------------------------------------------------- aggregation (upstream
# aggregation.py)


def _mad(values, center):
    return float(median([abs(v - center) for v in values])) if values else 0.0


def aggregate_dimension(reviews, name, range_flag=3, mad_flag=1.0) -> dict:
    scored = [r[name] for r in reviews]
    samples = [int(s["score"]) for s in scored]
    center = float(mean(samples))
    matching = min(scored, key=lambda s: abs(float(s["score"]) - center))
    score_range = max(samples) - min(samples)
    mad = _mad([float(v) for v in samples], center)
    return {
        "mean": center,
        "samples": samples,
        "score_range": score_range,
        "mad": mad,
        "representative_justification": matching["justification"],
        "cited_sections": list(matching["cited_sections"]),
        "flagged_dispersion": score_range >= range_flag or mad >= mad_flag,
    }


def aggregate_family(reviews, family, weights, range_flag=3, mad_flag=1.0) -> dict:
    if not reviews:
        raise ValueError(f"{family} rubric reviews must be non-empty")
    dims = {d: aggregate_dimension(reviews, d, range_flag, mad_flag) for d in FAMILIES[family]}
    return {
        "dimensions": dims,
        "score": sum(weights[d] * dims.get(d, {})["mean"] for d in FAMILIES[family]),
    }


# ---------------------------------------------------------------- one sample / one report


@dataclass(frozen=True)
class RubricCalls:
    doc: str
    task_id: str
    conditions: dict
    cache: JudgeCache
    policy: JudgeCallPolicy = JudgeCallPolicy(max_attempts=4)


def run_sample(client, calls: RubricCalls, *, family: str, index: int) -> dict:
    """Score one sample and cache successful results by sample index."""
    role = f"judge.absolute.{family}"
    key = rubric_key(calls.doc, calls.task_id, role, index, calls.conditions)
    hit = calls.cache.get(key)
    if hit is not None:
        return hit
    res = run_with_policy(
        client,
        lambda repair: build_messages(family, calls.doc, repair),
        lambda text: parse_review(text, family),
        calls.policy,
        repair_hint=repair_hint,
    )
    call = {
        "role": role,
        "sample": index,
        "status": res["status"],
        "review": res["verdict"],
        "attempts": res["attempts"],
        "latency_s": res["latency_s"],
        "model": client.model,
        "usage": res["usage"],
        "error": res["error"],
        "attempt_errors": res["attempt_errors"],
        "cache_hit": False,
    }
    if call["status"] == "ok":
        calls.cache.put(key, call)
    return call


def rubric_conditions(client, settings=None, extra=None) -> dict:
    s = settings or DEFAULT_SETTINGS
    cond = {
        "judge_model": client.model,
        "decoding": client.decoding() if hasattr(client, "decoding") else {},
        "prompt_version": PROMPT_VERSION,
        "prompt_hash": prompt_hash(),
        "upstream_commit": UPSTREAM_COMMIT,
        "settings": s,
    }
    cond.update(extra or {})
    return cond


def score(
    client,
    *,
    run_id: str,
    split: str,
    task_id: str,
    snapshot_id: str,
    doc: str,
    conditions: dict,
    cache: JudgeCache,
    settings=None,
    families=("general", "experiment"),
    **call_kw,
) -> dict:
    """Validate a rubric L1 report for one blinded document.

    ``families`` may be ("general",) for the light train-split variant.
    """
    s = settings or DEFAULT_SETTINGS
    t0 = time.monotonic()
    policy = JudgeCallPolicy(max_attempts=1 + s["max_validation_retries"], **call_kw)
    sample_inputs = RubricCalls(doc, task_id, conditions, cache, policy)
    calls = [
        run_sample(client, sample_inputs, family=family, index=i)
        for family in families
        for i in range(s["rubric_samples"])
    ]
    cid = conditions_id(conditions)
    report = {
        "schema_version": SCHEMA_VERSION,
        "report_id": "rr_" + sha(f"{run_id}|{task_id}|{snapshot_id}|{cid}|{','.join(families)}")[:16],
        "run_id": run_id,
        "split": split,
        "task_id": task_id,
        "snapshot_id": snapshot_id,
        "conditions_id": cid,
        "settings": s,
        "families": list(families),
        "calls": calls,
    }
    report.update(derive(calls, s, families))
    report["wall_time_s"] = round(time.monotonic() - t0, 3)
    validate_rubric_report(report)
    return report


_DERIVED = ("status", "general", "experiment", "composite_score", "dispersion_flags")


def derive(calls: list, s: dict, families=("general", "experiment")) -> dict:
    """Derive the report fields that the validator can recompute from calls.

    Composite score is defined only when both families are scored.
    """
    if any(c["status"] != "ok" for c in calls):
        return {
            "status": "invalid",
            "general": None,
            "experiment": None,
            "composite_score": None,
            "dispersion_flags": [],
        }
    agg = {}
    for f in FAMILIES:
        if f in families:
            rv = [c["review"] for c in calls if c["role"] == f"judge.absolute.{f}"]
            agg[f] = aggregate_family(rv, f, s[f"{f}_weights"], s["dispersion_range"], s["dispersion_mad"])
        else:
            agg[f] = None
    flags = []
    for family, aggregate in agg.items():
        if not aggregate:
            continue
        dimensions = aggregate["dimensions"]
        for dimension in FAMILIES[family]:
            if dimensions.get(dimension, {}).get("flagged_dispersion"):
                flags.append(f"{family}_dispersion:{dimension}")
    general, experiment = agg.get("general"), agg.get("experiment")
    w = s["composite_weights"]
    composite = (
        w["general"] * general["score"] + w["experiment"] * experiment["score"] if general and experiment else None
    )
    return {
        "status": "scored",
        "general": general,
        "experiment": experiment,
        "composite_score": composite,
        "dispersion_flags": flags,
    }


def _check_weights(s):
    for name, keys in (
        ("general_weights", GENERAL_DIMENSIONS),
        ("experiment_weights", EXPERIMENT_DIMENSIONS),
        ("composite_weights", ("general", "experiment")),
    ):
        w = s[name]
        if set(w) != set(keys) or any(v < 0 for v in w.values()) or abs(sum(w.values()) - 1.0) > 1e-6:
            raise ValueError(f"{name} must cover {keys}, be non-negative and sum to 1.0")


def validate_rubric_report(r: dict) -> None:
    if r["split"] not in SPLITS:
        raise ValueError("Invalid split")
    s = r["settings"]
    _check_weights(s)
    families = tuple(r["families"])
    if not families or any(f not in FAMILIES for f in families) or len(set(families)) != len(families):
        raise ValueError("Invalid families")
    for fam in families:
        idx = [c["sample"] for c in r["calls"] if c["role"] == f"judge.absolute.{fam}"]
        if idx != list(range(s["rubric_samples"])):
            raise ValueError(f"{fam}: expected samples 0..{s['rubric_samples'] - 1}")
    if len(r["calls"]) != len(families) * s["rubric_samples"]:
        raise ValueError("Unexpected calls")
    for c in r["calls"]:
        if c["status"] not in CALL_STATUSES or type(c["attempts"]) is not int or c["attempts"] < 1:
            raise ValueError("Invalid call status/attempts")
        if (c["status"] == "ok") != (c["review"] is not None):
            raise ValueError("Only ok calls carry a review")
        validate_usage(c["usage"])
    if {k: r[k] for k in _DERIVED} != derive(r["calls"], s, families):
        raise ValueError("Derived scores do not match the recorded samples")


# ---------------------------------------------------------------- fake client


class FakeRubricJudge:
    """Deterministic rubric reviewer for contract tests / dry runs (no network).
    Policies:
      length    - score = 3 + floor(log2(len/1000)), clipped to 1..10 (simulates length bias), no
      spread
      constant  - every dimension 6
      noisy     - seeded per-call spread of +/-2 around 6 (triggers dispersion flags)
      invalid   - non-JSON
      timeout   - always times out
      repair    - invalid until the repair hint is present
    ``usage``: "known" reports token counts derived from the prompt; "unknown" reports none.
    """

    provider = "fake"

    def __init__(self, policy: str = "length", seed: int = 0, usage: str = "known"):
        self.policy, self.rng, self.usage_mode = policy, random.Random(seed), usage
        self.model = f"fake-rubric:{policy}"
        self.calls = 0

    @staticmethod
    def decoding():
        return {"temperature": DEFAULT_SETTINGS["temperature"]}

    def _usage(self, messages):
        if self.usage_mode == "unknown":
            return unknown_attempt()
        return attempt_usage(sum(len(m["content"]) for m in messages) // 4, 200, 0)

    def complete(self, messages, timeout: float):
        self.calls += 1
        if self.policy == "timeout":
            raise JudgeTimeout("fake timeout")
        if self.policy == "invalid":
            return "Overall this paper is a 7.", self._usage(messages)
        user = messages[-1]["content"]
        if self.policy == "repair" and "previous response was invalid" not in user:
            return '{"soundness": {"score": "seven"}}', self._usage(messages)
        family = "experiment" if '"question_alignment"' in messages[0]["content"] else "general"
        n = len(user)
        if self.policy in ("length", "repair"):
            base = max(1, min(10, 3 + max(0, (n // 1000).bit_length() - 1)))
        elif self.policy == "constant":
            base = 6
        elif self.policy == "noisy":
            base = None
        else:
            raise ValueError(self.policy)
        out = {}
        for d in FAMILIES[family]:
            sc = base if base is not None else max(1, min(10, 6 + self.rng.choice((-2, -1, 0, 1, 2))))
            out[d] = {
                "score": sc,
                "justification": f"fake {self.policy}",
                "strengths": [],
                "weaknesses": [],
                "cited_sections": [],
            }
        return "```json\n" + json.dumps(out) + "\n```", self._usage(messages)
