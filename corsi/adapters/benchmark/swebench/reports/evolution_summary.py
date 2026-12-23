# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Verify and summarize matched SWE-bench evolution runs from their archives."""

import argparse
import json
import subprocess
import sys
from hashlib import sha256
from pathlib import Path

from corsi.adapters.benchmark.swebench import EVALUATOR_VERSION
from corsi.substrate.storage._archive_storage import read_regular
from corsi.substrate.storage.snapshot_manifest import decode_manifest


def read_json(path):
    return json.loads(path.read_bytes())


def verified_artifact(run, reference):
    content = read_regular(run / "run", reference["path"])
    if sha256(content).hexdigest() != reference["sha256"]:
        raise ValueError("Artifact changed: " + reference["path"])
    return json.loads(content)


def snapshot_scope(run, parent_id, candidate_id):
    """Verify the candidate evaluated by Gate changed only the experiment prompt."""
    archive = run / "run"
    parent = read_regular(archive, f"snapshots/{parent_id}.json")
    candidate = read_regular(archive, f"snapshots/{candidate_id}.json")
    old = decode_manifest(parent, expected_id=parent_id)
    new = decode_manifest(candidate, expected_id=candidate_id)
    if new.parent_id != parent_id or old.root_id != new.root_id:
        raise ValueError("Gate candidate is not derived from the evaluated parent")
    left, right = old.files, new.files
    changed = [path for path in sorted(left.keys() | right.keys()) if left.get(path) != right.get(path)]
    if changed != ["prompts/system.md"]:
        raise ValueError("Candidate changed files outside the SWE-bench prompt comparison")
    return dict(
        paths=changed,
        parent_manifest_sha256=sha256(parent).hexdigest(),
        candidate_manifest_sha256=sha256(candidate).hexdigest(),
    )


def audit_evolution(run, *, reference=None):
    report = read_json(run / "reports" / "report.json")
    if report["status"] != "stopped" or report["complete_read"] is not True:
        raise ValueError("Evolution report is incomplete")
    (attempt,) = report["attempts"]
    terminal = (attempt.get("terminal") or {}).get("event", {})
    if terminal.get("kind") != "attempt_finished":
        raise ValueError("Evolution attempt has no terminal decision")
    events = [row["event"] for row in attempt["records"]]
    (gate,) = (row for row in events if row.get("stage") == "gate")
    (gate_artifact,) = gate["artifacts"]
    decision = verified_artifact(run, gate_artifact)["value"]
    accepted = decision["fields"]["accepted"]
    if decision["$type"] != "Decision" or not isinstance(accepted, bool):
        raise ValueError("Gate artifact and terminal decision disagree")
    gate_status, terminal_status = ("accepted", "promoted") if accepted else ("rejected", "rejected_gate")
    if gate["status"] != gate_status or terminal["status"] != terminal_status:
        raise ValueError("Gate artifact and terminal decision disagree")
    selected = {e["evaluation_id"]: e for e in report["evaluations"]}
    prefix = attempt["attempt_id"]
    expected = {
        "baseline": "val",
        f"{prefix}:train": "train",
        f"{prefix}:parent-val": "val",
        f"{prefix}:candidate-val": "val",
        "test-audit": "test",
    }
    evaluations = {}
    for name, split in expected.items():
        evaluation = selected.get(name)
        if evaluation is None or evaluation["split"] != split or not evaluation["complete"]:
            raise ValueError("Missing complete official evaluation: " + name)
        if evaluation["conditions"]["grader"] != f"swebench:{EVALUATOR_VERSION}":
            raise ValueError("Evaluation did not use the official SWE-bench grader: " + name)
        evaluations[name] = {
            "evaluation_id": name,
            "split": split,
            "snapshot_id": evaluation["snapshot_id"],
            "resolved": evaluation["metrics"]["resolved"],
            "conditions": evaluation["conditions"],
        }
    parent_validation = evaluations.get(f"{prefix}:parent-val")
    candidate_validation = evaluations.get(f"{prefix}:candidate-val")
    if candidate_validation["conditions"] != parent_validation["conditions"]:
        raise ValueError("Gate did not use the same validation conditions")
    scope = snapshot_scope(run, parent_validation["snapshot_id"], candidate_validation["snapshot_id"])
    paired = None
    if reference is not None:
        records = report["call_artifacts"][f"{prefix}:diagnose"]
        (paired,) = (entry for entry in records if Path(entry["path"]).name == "paired-reference.json")
        consumed = verified_artifact(run, paired)
        for key in ("run_id", "evaluation_id", "snapshot_id"):
            if consumed[key] != reference[key]:
                raise ValueError("Diagnosis consumed a different frozen reference")
        expected_items = [
            {key: item[key] for key in ("task_id", "content_id", "repetition", "resolved")}
            for item in reference["items"]
        ]
        if consumed["items"] != expected_items:
            raise ValueError("Diagnosis consumed different reference items")
    return dict(
        run_id=report["run_id"],
        root_id=report["root_id"],
        selected_version=report["selected_version"],
        attempt_id=prefix,
        outcome=terminal["status"],
        reason=terminal.get("reason"),
        gate_artifact=gate_artifact,
        reference_artifact=paired,
        candidate_scope=scope,
        evaluations=evaluations,
        usage=report["usage"],
    )


def compare(autonomous, paired):
    if autonomous["root_id"] != paired["root_id"]:
        raise ValueError("Evolution controls do not share the initial snapshot")
    left = autonomous["evaluations"]
    right = paired["evaluations"]
    if left.keys() != right.keys() or any(left[key]["conditions"] != right[key]["conditions"] for key in left):
        raise ValueError("Evolution controls have different evaluation conditions")
    return dict(autonomous=autonomous, paired=paired)


def verify_resume(run, *, reference=None):
    """Confirm a completed evolution run reuses the same official results and bill."""
    before = audit_evolution(run, reference=reference)
    archive = run / "run" / "archive.jsonl"
    committed = archive.read_bytes()
    subprocess.run(
        [sys.executable, "-m", "corsi", "run", "--resume", "--audit-final", "--output", str(run), "--format", "json"],
        check=True,
        timeout=180,
    )
    after = audit_evolution(run, reference=reference)
    recovered = archive.read_bytes()
    if after != before or not recovered.startswith(committed):
        raise ValueError("Resume changed committed scoring, decision or usage: " + str(run))
    return dict(
        run_id=before["run_id"],
        known_calls=before["usage"]["known_calls"],
        known_tokens=before["usage"]["known_tokens"],
        committed_sha256=sha256(committed).hexdigest(),
        resumed_sha256=sha256(recovered).hexdigest(),
        archive_unchanged=recovered == committed,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--autonomous-run", type=Path, required=True)
    parser.add_argument("--paired-run", type=Path, required=True)
    parser.add_argument("--reference", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--verify-resume", action="store_true")
    args = parser.parse_args()
    reference = read_json(args.reference)
    result = compare(
        audit_evolution(args.autonomous_run),
        audit_evolution(args.paired_run, reference=reference),
    )
    if args.verify_resume:
        result["recovery"] = dict(
            autonomous=verify_resume(args.autonomous_run),
            paired=verify_resume(args.paired_run, reference=reference),
        )
    args.output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
