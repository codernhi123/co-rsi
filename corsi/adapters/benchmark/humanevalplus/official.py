"""Bounded Docker execution of the official EvalPlus testing primitives."""

import hashlib
import json
import math
import tempfile
import uuid
from pathlib import Path

from corsi.substrate.process.command import run, run_supervised
from corsi.substrate.process.supervision import ExecutionUncertain

RUNNER = Path(__file__).with_name("runner.py")


class ScoringError(RuntimeError):
    pass


def runner_digest():
    return hashlib.sha256(RUNNER.read_bytes()).hexdigest()


def image_identity(image):
    result = run(["docker", "image", "inspect", image, "--format", "{{.Id}}"], timeout=10)
    value = result["stdout"].strip()
    if result["code"] or result["timed_out"] or not value.startswith("sha256:"):
        raise ScoringError("Pinned EvalPlus image is not available locally")
    return value


def interpret(report, row):
    if (
        report.get("schema") != "humanevalplus.native.v1"
        or report.get("task_id") != row["task_id"]
        or report.get("evaluator") != "evalplus:0.3.1"
    ):
        raise ScoringError("Unexpected evaluator report identity")
    scores = {}
    for suite in ("base", "plus"):
        item = report.get("suites", {}).get(suite, {})
        total, passed, status = item.get("total"), item.get("passed"), item.get("status")
        if (
            not (isinstance(total, int) and not isinstance(total, bool))
            or total != len(row[suite + "_input"])
            or total <= 0
        ):
            raise ScoringError("Missing or incomplete test suite")
        if (
            not (isinstance(passed, int) and not isinstance(passed, bool))
            or not 0 <= passed <= total
            or status not in {"pass", "fail", "timeout"}
        ):
            raise ScoringError("Invalid test status")
        if (status == "pass") != (passed == total):
            raise ScoringError("Conflicting test outcome")
        scores[suite + "_pass"] = float(status == "pass")
    scores["correct"] = min(scores.values())
    return scores


def evaluate_solution(row, solution, *, image, timeout):
    if not isinstance(solution, str) or len(solution.encode()) > 1024 * 1024:
        raise ScoringError("Expected complete Python source, at most 1 MiB")
    if (
        not (isinstance(timeout, (int, float)) and not isinstance(timeout, bool))
        or not math.isfinite(timeout)
        or timeout <= 12
    ):
        raise ScoringError("Execution budget must exceed the 12-second cleanup reserve")
    name = "corsi-he-" + uuid.uuid4().hex
    with tempfile.TemporaryDirectory(prefix="corsi-he-") as directory:
        root = Path(directory)
        root.chmod(0o755)
        (root / "request.json").write_text(json.dumps(dict(row=row, solution=solution)))
        (root / "request.json").chmod(0o600)
        (root / "runner.py").write_bytes(RUNNER.read_bytes())
        command = [
            "docker",
            "run",
            "--name",
            name,
            "--pull",
            "never",
            "--network",
            "none",
            "--read-only",
            "--cap-drop",
            "ALL",
            "--cap-add",
            "SETUID",
            "--cap-add",
            "SETGID",
            "--security-opt",
            "no-new-privileges",
            "--user",
            "0:0",
            "--pids-limit",
            "64",
            "--memory",
            "1g",
            "--cpus",
            "1",
            "--tmpfs",
            "/tmp:rw,nosuid,size=256m",
            "--mount",
            f"type=bind,src={root},dst=/input,readonly",
            image,
            "timeout",
            "--kill-after=2",
            str(max(1, timeout - 14)),
            "python",
            "/input/runner.py",
        ]
        try:
            try:
                output = run_supervised(command, timeout=timeout - 12)
            except ExecutionUncertain:
                raise
            except (RuntimeError, OSError) as exc:
                raise ScoringError("EvalPlus environment or whole-task budget failed; no correctness score") from exc
            try:
                report = json.loads(output)
                scores = interpret(report, row)
            except (ValueError, TypeError, AttributeError) as exc:
                raise ScoringError("Evaluator did not return a valid report") from exc
            return dict(report=report, scores=scores, solution_sha256=hashlib.sha256(solution.encode()).hexdigest())
        finally:
            try:
                run(["docker", "rm", "-f", name], timeout=5)
                remaining = run(["docker", "ps", "-aq", "--filter", f"name=^/{name}$"], timeout=5)
            except OSError as exc:
                raise ExecutionUncertain("EvalPlus container cleanup unavailable: " + name) from exc
            if remaining["timed_out"] or remaining["code"] or remaining["stdout"].strip():
                raise ExecutionUncertain("EvalPlus container cleanup unconfirmed: " + name)
