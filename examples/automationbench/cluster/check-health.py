import json
import sys
from pathlib import Path

import yaml


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit("Usage: check-health.py <stage_dir>")
    stage = Path(sys.argv[1]).resolve()
    cfg_path = stage / "experiment-final.yaml"
    cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) if cfg_path.is_file() else {}
    worker_cap = int(((cfg.get("worker") or {}).get("max_tokens")) or 131072)
    turn_cap = int((((cfg.get("target") or {}).get("runtime") or {}).get("max_turns")) or 100)
    token_limit = int((((cfg.get("loop") or {}).get("budget") or {}).get("token_limit")) or 0)

    run_dir = stage / "evolution" / "run"
    if not run_dir.is_dir():
        raise SystemExit(f"Missing run directory: {run_dir}")

    status = (stage / "status").read_text(encoding="utf-8").strip() if (stage / "status").is_file() else "unknown"
    known_tokens = 0
    near_worker_cap = []
    usage_dir = run_dir / "usage"
    if usage_dir.is_dir():
        for path in usage_dir.glob("*.json"):
            data = json.loads(path.read_text(encoding="utf-8"))
            usage = data.get("usage") or {}
            known_tokens += int(usage.get("known_tokens") or 0)
            ctx = data.get("context") or {}
            if ctx.get("purpose") == "worker_usage":
                out_tokens = int(usage.get("output_tokens") or 0)
                reas_tokens = int(usage.get("reasoning_tokens") or 0)
                if out_tokens >= int(worker_cap * 0.9):
                    near_worker_cap.append(
                        (ctx.get("attempt_id"), ctx.get("stage"), out_tokens, reas_tokens, usage.get("complete"))
                    )

    turn_hits = []
    ao_errors = []
    ao_dir = run_dir / "agent-outputs"
    if ao_dir.is_dir():
        for path in ao_dir.glob("*.json"):
            data = json.loads(path.read_text(encoding="utf-8"))
            if data.get("error") or data.get("failure_kind"):
                ao_errors.append((data.get("task_id"), data.get("failure_kind"), data.get("error")))
            model_turns = sum(1 for row in (data.get("trace") or []) if row.get("type") == "model_usage")
            if model_turns >= turn_cap:
                turn_hits.append((data.get("task_id"), model_turns))

    non_info = 0
    runtime_log = run_dir / "logs" / "runtime.log"
    if runtime_log.is_file():
        for line in runtime_log.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            entry = json.loads(line)
            if entry.get("level") != "INFO" or entry.get("error") is not None:
                non_info += 1

    stage_failures: list[tuple[str | None, str | None, str | None, str | None]] = []
    stage_failure_counts: dict[str, int] = {}
    archive_path = run_dir / "archive.jsonl"
    if archive_path.is_file():
        for line in archive_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            event = (json.loads(line).get("event") or {})
            if event.get("kind") == "stage_result" and (
                event.get("status") == "failed" or event.get("failure_kind") is not None
            ):
                stage_name = str(event.get("stage") or "unknown")
                stage_failure_counts[stage_name] = stage_failure_counts.get(stage_name, 0) + 1
                stage_failures.append(
                    (
                        event.get("attempt_id"),
                        stage_name,
                        event.get("failure_kind"),
                        event.get("reason"),
                    )
                )

    print(f"status: {status}")
    pct = f" ({known_tokens / token_limit * 100:.1f}% of {token_limit:,})" if token_limit else ""
    print(f"known_tokens: {known_tokens:,}{pct}")
    print(f"runtime_non_info_or_error: {non_info}")
    print(f"archive_stage_failures: {len(stage_failures)}")
    for stage_name, count in sorted(stage_failure_counts.items()):
        print(f"  stage {stage_name}: {count}")
    for item in stage_failures[:10]:
        print("  STAGE_FAILURE:", item)
    print(f"agent_output_errors_or_failures: {len(ao_errors)}")
    for item in ao_errors[:10]:
        print("  ERROR:", item)
    print(f"worker_calls_ge_90pct_of_{worker_cap}: {len(near_worker_cap)}")
    for item in near_worker_cap[:10]:
        print("  WARN:", item)
    print(f"episodes_ge_max_turns_{turn_cap}: {len(turn_hits)}")
    for item in turn_hits[:10]:
        print("  WARN:", item)


if __name__ == "__main__":
    main()
