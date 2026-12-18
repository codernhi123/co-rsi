# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Pure Harbor reward selection, parsing, and redacted train-split feedback helpers."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence

from corsi.substrate.sandbox.backends.protocol import ExecResult
from corsi.substrate.telemetry.log_redaction import redact_text, secrets_from


class HarborRewardError(ValueError):
    """Raised when a Harbor verifier reward payload is missing, non-finite, or ambiguous."""

    def __init__(self, kind: str, detail: str = "") -> None:
        self.kind = kind
        message = f"Harbor verification failed ({kind})"
        if detail:
            message = f"{message}: {detail}"
        super().__init__(message)


def _is_finite_numeric(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def select_reward(rewards: Mapping[str, object] | None, reward_key: str | None = None) -> float:
    """Validate a Harbor verifier reward map and extract the target scalar reward."""
    if not isinstance(rewards, Mapping) or not rewards:
        raise HarborRewardError("missing_reward", "empty verifier rewards")
    resolved_key = reward_key
    if resolved_key is None:
        if len(rewards) != 1:
            raise HarborRewardError("reward_key_required", f"keys={sorted(rewards)}")
        resolved_key = next(iter(rewards))
    if resolved_key not in rewards:
        raise HarborRewardError("unknown_reward_key", f"key={resolved_key!r}")
    for key, val in sorted(rewards.items()):
        if not _is_finite_numeric(val):
            raise HarborRewardError("invalid_reward", f"metric {key!r} is not a finite number: {val!r}")
    return float(rewards[resolved_key])  # type: ignore[arg-type]


def parse_harbor_reward_bytes(
    raw: bytes | None,
    *,
    reward_key: str | None = None,
    filename: str = "reward.txt",
) -> tuple[float, dict[str, float]]:
    """Parse Harbor reward.txt or reward.json bytes into (selected_score, normalized_metrics)."""
    if raw is None or not raw.strip():
        raise HarborRewardError("missing_reward", f"missing or empty {filename}")
    text_val = raw.decode("utf-8", errors="replace").strip()
    is_json = filename.endswith(".json") or text_val.startswith("{")
    if is_json:
        try:
            parsed = json.loads(text_val)
        except json.JSONDecodeError as exc:
            raise HarborRewardError("invalid_reward", f"malformed JSON in {filename}: {exc}") from exc
        if not isinstance(parsed, Mapping):
            raise HarborRewardError("invalid_reward", f"{filename} JSON root must be an object")
        score = select_reward(parsed, reward_key=reward_key)
        normalized = {str(k): float(v) for k, v in sorted(parsed.items())}  # type: ignore[arg-type]
        return score, normalized

    if reward_key not in (None, "reward"):
        raise HarborRewardError("unknown_reward_key", f"plain reward file only defines 'reward', got {reward_key!r}")
    try:
        scalar = float(text_val)
    except ValueError as exc:
        raise HarborRewardError("invalid_reward", f"non-numeric {filename}: {text_val!r}") from exc
    if not math.isfinite(scalar):
        raise HarborRewardError("invalid_reward", f"non-finite {filename}: {text_val!r}")
    return scalar, {"reward": scalar}


def _clean_text(value: str, limit: int, secrets: tuple[str, ...]) -> str:
    return redact_text(value or "", secrets)[:limit]


def summarize_harbor_feedback(
    agent_result: ExecResult,
    *,
    verifier_result: ExecResult | None = None,
    secrets: Sequence[str] = (),
    max_chars: int = 4000,
) -> dict[str, object]:
    """Summarize redacted execution diagnostics (callers must gate to train split only)."""
    merged_secrets = tuple(dict.fromkeys((*secrets_from(), *(s for s in secrets if s))))
    summary: dict[str, object] = {
        "agent_exit_code": agent_result.exit_code,
        "agent_timed_out": agent_result.timed_out,
        "agent_duration_ms": agent_result.duration_ms,
        "agent_stdout": _clean_text(agent_result.stdout, max_chars, merged_secrets),
        "agent_stderr": _clean_text(agent_result.stderr, max_chars, merged_secrets),
    }
    if verifier_result is not None:
        summary["verifier_exit_code"] = verifier_result.exit_code
        summary["verifier_timed_out"] = verifier_result.timed_out
        summary["verifier_stdout"] = _clean_text(verifier_result.stdout, max_chars, merged_secrets)
        summary["verifier_stderr"] = _clean_text(verifier_result.stderr, max_chars, merged_secrets)
    return summary
