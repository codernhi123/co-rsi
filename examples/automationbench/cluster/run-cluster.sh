#!/usr/bin/env bash
set -euo pipefail

prepare_only=0
if [ "${1:-}" = "--prepare-only" ]; then
    prepare_only=1
    shift
fi

if [ "$#" -ne 1 ]; then
    echo "Usage: $0 [--prepare-only] <stage_dir>" >&2
    exit 2
fi

script_dir=$(cd "$(dirname "$0")" && pwd)
repo_root=$(cd "$script_dir/../../.." && pwd)
stage=$(mkdir -p "$1" && cd "$1" && pwd)

: "${AUTOMATIONBENCH_PYTHON:?Set AUTOMATIONBENCH_PYTHON to the pinned AutomationBench .venv/bin/python}"
: "${CORSI_MODEL_ENV_FILE:?Set CORSI_MODEL_ENV_FILE to the .env file containing MODEL_NAME, WORKER_MODEL_NAME, OPENAI_BASE_URL, OPENAI_API_KEY}"

command -v bwrap >/dev/null || { echo "bwrap (Bubblewrap) is required for isolated full-harness runs" >&2; exit 1; }
command -v flock >/dev/null || { echo "flock is required" >&2; exit 1; }
[ -f "$AUTOMATIONBENCH_PYTHON" ] || { echo "AUTOMATIONBENCH_PYTHON not found: $AUTOMATIONBENCH_PYTHON" >&2; exit 1; }
[ -f "$CORSI_MODEL_ENV_FILE" ] || { echo "CORSI_MODEL_ENV_FILE not found: $CORSI_MODEL_ENV_FILE" >&2; exit 1; }

cd "$repo_root"
export CORSI_MODEL_ENV_FILE
export UV_NO_CACHE="${UV_NO_CACHE:-1}"
export PYTHONPATH="$repo_root/src:$repo_root"
unset OPENAI_API_KEY OPENAI_BASE_URL MODEL_NAME WORKER_MODEL_NAME

cp -f "$script_dir/splits.json" "$stage/splits.json"
cp -f "$script_dir/compare-frozen.py" "$stage/compare-frozen.py"
cp -f "$script_dir/check-health.py" "$stage/check-health.py"

uv run --no-sync --offline python -u -B "$script_dir/render-configs.py" "$stage"

if [ ! -f "$stage/evolution/input/recipe.yaml" ]; then
    uv run --no-sync --offline python -u -B -m corsi prepare \
        --config "$stage/experiment-final.yaml" \
        --output "$stage/evolution" \
        --offline
fi

if [ "$prepare_only" -eq 1 ]; then
    echo "Prepared cluster stage at $stage (no paid calls made)."
    exit 0
fi

uv run --no-sync --offline python -u -B - "$stage" <<'PY'
import json
import os
import subprocess
import sys
from pathlib import Path
from dotenv import dotenv_values

stage = Path(sys.argv[1]).resolve()
env_cfg = dotenv_values(os.environ["CORSI_MODEL_ENV_FILE"], interpolate=False)
for key in ("MODEL_NAME", "WORKER_MODEL_NAME", "OPENAI_BASE_URL", "OPENAI_API_KEY"):
    if not env_cfg.get(key):
        raise SystemExit(f"Missing {key} in CORSI_MODEL_ENV_FILE")
commit = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
identity = {
    "git_head": commit,
    "MODEL_NAME": env_cfg["MODEL_NAME"],
    "WORKER_MODEL_NAME": env_cfg["WORKER_MODEL_NAME"],
    "OPENAI_BASE_URL": env_cfg["OPENAI_BASE_URL"],
    "solver_reasoning_effort": os.environ.get("SOLVER_REASONING_EFFORT", "low"),
    "improver_reasoning_effort": os.environ.get("IMPROVER_REASONING_EFFORT", "high"),
}
target = stage / "launch-identity.json"
if target.is_file():
    existing = json.loads(target.read_text(encoding="utf-8"))
    for key in ("MODEL_NAME", "WORKER_MODEL_NAME", "OPENAI_BASE_URL"):
        if existing.get(key) != identity[key]:
            raise SystemExit(f"{key} changed since initial launch in {target}")
else:
    target.write_text(json.dumps(identity, indent=2) + "\n", encoding="utf-8")
PY

exec 9>"$stage/job.lock"
flock -n 9 || { echo "Another job holds $stage/job.lock" >&2; exit 1; }
record() { printf '%s\n' "$1" > "$stage/status.tmp"; mv "$stage/status.tmp" "$stage/status"; }
timestamp() {
    python3 -u -c '
import sys
from datetime import datetime, timezone
for line in sys.stdin:
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    sys.stdout.write(f"[{ts}] {line}")
    sys.stdout.flush()
'
}
printf '%s\n' "$$" > "$stage/job.pid"
trap 'record interrupted; exit 130' INT TERM

record evolution
if uv run --no-sync --offline python -u -B -m corsi run --output "$stage/evolution" --resume --offline 2>&1 | timestamp | tee -a "$stage/paid-run.log"; then
    record test
else
    record evolution-failed
    uv run --no-sync --offline python -u -B "$stage/check-health.py" "$stage" | tee -a "$stage/paid-run.log" || true
    exit 1
fi

if uv run --no-sync --offline python -u -B "$stage/compare-frozen.py" "$stage" 2>&1 | timestamp | tee -a "$stage/paid-run.log"; then
    record complete
else
    record test-incomplete
    exit 1
fi

uv run --no-sync --offline python -u -B "$stage/check-health.py" "$stage" | tee -a "$stage/paid-run.log"
