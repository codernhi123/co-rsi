"""Bridge converting ModelGateway `rl_trajectories` into prefix-faithful verl rollout records."""

from __future__ import annotations

from typing import Any


def build_verl_rollout_records(
    gateway_trajectories: list[dict[str, Any]],
    *,
    rewards_by_session: dict[str, float],
    task_ids_by_session: dict[str, str],
    prompts_by_session: dict[str, str] | None = None,
    tokenizer: Any = None,
) -> list[dict[str, Any]]:
    """Assemble ModelGateway `rl_trajectories` into rollout-grouped records for `VerlAgentRLTrainerAdapter`.

    Enforces Agent Lightning v1.0 best-effort prefix merging:
    - Consecutive turns within the same `session_id` whose `prompt_token_ids` extend the
      previous full token sequence (`prefix_continuity_valid=True`) stay linked under the same
      `rollout_id=session_id`.
    - Never re-tokenizes text to stitch trajectories; any segment missing lossless token IDs
      or failing `prefix_continuity_valid` is rejected or isolated before training.
    """
    by_session: dict[str, list[dict[str, Any]]] = {}
    for row in gateway_trajectories:
        sid = str(row.get("session_id") or "")
        if not sid or sid not in task_ids_by_session:
            continue
        by_session.setdefault(sid, []).append(row)

    records: list[dict[str, Any]] = []
    for sid, turns in by_session.items():
        turns_sorted = sorted(turns, key=lambda r: int(r.get("turn_index", 0)))
        task_id = str(task_ids_by_session[sid])
        reward = float(rewards_by_session.get(sid, 0.0))
        prompt_text = (prompts_by_session or {}).get(sid, "")

        for turn in turns_sorted:
            if turn.get("prefix_continuity_valid") is False:
                raise ValueError(f"Session {sid!r} turn {turn.get('turn_index')} failed ModelGateway tok_prefix check")
            p_ids = turn.get("prompt_token_ids")
            c_ids = turn.get("completion_token_ids")
            if not isinstance(p_ids, list) or not isinstance(c_ids, list) or not c_ids:
                raise ValueError(f"Session {sid!r} turn {turn.get('turn_index')} lacks lossless token IDs")
            decontam_text = prompt_text
            if not decontam_text and tokenizer is not None:
                try:
                    decontam_text = str(tokenizer.decode(p_ids, skip_special_tokens=True))
                except Exception:
                    decontam_text = ""
            records.append(
                dict(
                    sample_id=f"{sid}__t{int(turn.get('turn_index', 0))}",
                    task_id=task_id,
                    rollout_id=sid,
                    session_id=sid,
                    prompt=decontam_text,
                    prompt_token_ids=[int(t) for t in p_ids],
                    completion_token_ids=[int(t) for t in c_ids],
                    completion_logprobs=turn.get("completion_logprobs"),
                    prefix_continuity_valid=bool(turn.get("prefix_continuity_valid", True)),
                    reward=reward,
                )
            )
    return records
