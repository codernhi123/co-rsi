# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Compare frozen baseline, autonomous and dual-trace SWE-bench runs."""

import argparse
import json
from decimal import Decimal
from pathlib import Path

from corsi.substrate.storage._archive_storage import read_regular
from corsi.views.comparison import require
from corsi.views.publication import metadata
from corsi.views.reporting import committed_evaluation, run_directory
from corsi.views.swebench_reference import read_evaluation, read_reference
from library.domains.swebench.trace import is_grade_artifact, scored_execution


def _scored_runtime(run, items):
    """Summarize observed models and image identities for every graded item."""
    models, images = set(), set()
    missing = 0
    for item in items:
        execution, _ = scored_execution(item)
        trace = execution["output"].get("trace") or () if execution is not None else ()
        image_ids = {
            step["image_id"] for step in trace if step.get("type") == "task_container" and step.get("image_id")
        }
        model_names = set()
        for step in trace:
            if step.get("type") == "trusted_model_gateway":
                model_names.update(record["model"] for record in step.get("records", ()) if record.get("model"))
        if not image_ids or not model_names:
            missing += 1
        images.update(image_ids)
        models.update(model_names)

    root = Path(run)
    receipt = "runtime/local-broker.json" if run_directory(root) == root else "reports/local-broker.json"
    try:
        broker = json.loads(read_regular(root, receipt))
    except FileNotFoundError:
        broker = {}
    return dict(
        model_names=sorted(models),
        task_images=sorted(images),
        broker_image=broker.get("broker_image"),
        items_without_runtime_evidence=missing,
    )


def _swebench_evaluation(evaluation):
    return bool(evaluation) and (evaluation.get("conditions") or {}).get("grader", "").partition(":")[0] == "swebench"


def check_recipe_runtime(arms, output):
    """Check the scored Task identities of a SWE-bench Recipe comparison."""
    for label, (path, report, final) in zip(("baseline", "candidate"), arms, strict=True):
        evaluations = report["evaluations"] if report else ()
        selected = final or next((row for row in reversed(evaluations) if row.get("complete")), None)
        if _swebench_evaluation(selected):
            identity = selected["evaluation_id"]
            evaluation = committed_evaluation(path, report, identity)
            if evaluation:
                output[label]["task_runtime"] = dict(
                    evaluation_id=identity, split=evaluation["split"], **_scored_runtime(path, evaluation["items"])
                )
    left_runtime, right_runtime = (output[key].get("task_runtime", {}) for key in ("baseline", "candidate"))
    for field, label in (("task_images", "Task 镜像"), ("model_names", "Task 模型")):
        before, after = left_runtime.get(field, []), right_runtime.get(field, [])
        if not before or not after:
            output[field + "_match"] = "unknown"
            continue
        output[field + "_match"] = "matching" if before == after else "different"
        require(before == after, f"实际 {label}不同：{', '.join(before)} / {', '.join(after)}")
    finals = [final for _, _, final in arms]
    if all(finals) and any(_swebench_evaluation(final) for final in finals):
        require(
            all(
                len(runtime.get("task_images", [])) == len(runtime.get("model_names", [])) == 1
                and runtime.get("items_without_runtime_evidence") == 0
                for runtime in (left_runtime, right_runtime)
            ),
            "实际 Task 镜像或模型身份缺少逐题证据",
        )


def _runtime_match(arms):
    for key in ("model_names", "task_images", "broker_image"):
        present = [runtime[key] for runtime in arms if runtime[key]]
        if present and any(value != present[0] for value in present[1:]):
            return "different"
    if any(
        len(runtime["model_names"]) != 1
        or len(runtime["task_images"]) != 1
        or not runtime["broker_image"]
        or runtime["items_without_runtime_evidence"]
        for runtime in arms
    ):
        return "unverified"
    return "matching_recorded_identities"


def _method_usage(*summaries):
    """Sum independent archive ledgers while preserving their completeness."""
    counters = ("known_calls", "known_tokens", "incomplete_usage", "unknown_call_counts", "incomplete_cost")
    if any(not all(key in summary for key in counters) for summary in summaries):
        return None
    total = {key: sum(summary[key] for summary in summaries) for key in counters}
    bases = {(summary.get("currency"), summary.get("cost_basis")) for summary in summaries}
    total["cost"] = total["currency"] = total["cost_basis"] = None
    if len(bases) == 1 and all(
        not summary.get("cost_unavailable", True)
        and not summary["incomplete_cost"]
        and summary.get("known_cost") is not None
        for summary in summaries
    ):
        total["currency"], total["cost_basis"] = bases.pop()
        total["cost"] = str(sum(Decimal(summary["known_cost"]) for summary in summaries))
    return total


def _reference_items(reference):
    return {
        (item["task_id"], item["content_id"], item["repetition"]): tuple(
            item["evidence"][field] for field in ("patch_sha256", "resolved", "trace", "grade")
        )
        for item in reference["items"]
    }


def _dsh_reference(run, operators, declaration):
    bound = operators.get("diagnose", {}).get("config", {}).get("reference")
    if not bound:
        raise ValueError("Paired Recipe has no committed DSH reference")
    identity = {key: bound[key] for key in ("run_id", "evaluation_id", "snapshot_id")}
    expected_tasks = {item["task_id"] for item in bound["items"]}
    child = Path(run) / "dsh-reference"
    historical = "archive_env" in declaration
    if historical and not child.exists():
        return dict(**identity, source="historical_binding", scores=None, usage=None, runtime=None)
    if not child.is_dir():
        raise ValueError("Paired run has no DSH reference archive")
    _, view, report = read_evaluation(child, "frozen-test")
    actual = dict(
        run_id=view["run_id"],
        evaluation_id=report["evaluation_id"],
        snapshot_id=report["snapshot_id"],
    )
    if actual != identity:
        raise ValueError("DSH archive identity differs from the reference bound to the paired Recipe")
    verified = read_reference(child, expected_tasks, allow_subset=historical)
    if _reference_items(verified) != _reference_items(bound):
        raise ValueError("DSH archive evidence differs from the reference bound to the paired Recipe")
    return dict(
        **identity,
        source="verified_archive",
        scores=report["metrics"],
        usage=view["usage"],
        runtime=_scored_runtime(child, report["items"]),
    )


def _verified_validation_recovery(run, run_id, source, destination):
    """Check a completed AHE Validation replacement against its original report."""
    _, _, original = read_evaluation(run, source)
    _, _, recovered = read_evaluation(run, destination)
    snapshot = original["snapshot_id"]
    conditions = original["conditions"]
    identity = dict(
        run_id=run_id,
        snapshot_id=snapshot,
        split="val",
        attempt_id=None,
        conditions=conditions,
        conditions_id=original["conditions_id"],
    )
    if (
        source not in ("ahe:validation:root", f"ahe:validation:{snapshot}")
        or original["evaluation_id"] != source
        or recovered["evaluation_id"] != destination
    ):
        return False
    if original.get("recovered_from") is not None or recovered.get("recovered_from") != source:
        return False
    if (
        original["complete"] is not False
        or recovered["complete"] is not True
        or any(report.get(key) != value for report in (original, recovered) for key, value in identity.items())
    ):
        return False
    expected = [
        (task, repetition) for task, _ in conditions["tasks"] for repetition in range(conditions["repetitions"])
    ]
    if not expected or len(set(expected)) != len(expected):
        return False
    for report in (original, recovered):
        if [(item["task_id"], item["repetition"]) for item in report["items"]] != expected:
            return False
    for previous, item in zip(original["items"], recovered["items"], strict=True):
        if previous["status"] == "graded" and previous != item:
            return False
        execution, grade = scored_execution(item)
        if (
            execution is None
            or grade is None
            or not any(is_grade_artifact(ref["path"]) for ref in grade.get("artifacts", ()))
        ):
            return False
    return True


def _validation_history(run, view):
    evaluations = {e["evaluation_id"]: e for e in view["evaluations"] if e["split"] == "val"}
    history = {
        key: dict(id=key, snapshot_id=record["snapshot_id"], metrics=record["metrics"], complete=record["complete"])
        for key, record in evaluations.items()
    }
    for key, record in evaluations.items():
        source, separator, ordinal = key.rpartition(":recovery:")
        previous = evaluations.get(source)
        if not separator or not ordinal.isascii() or not ordinal.isdigit():
            continue
        if ordinal.startswith("0") or not source.startswith("ahe:validation:") or previous is None:
            continue
        if previous["complete"] is not False or record["complete"] is not True:
            continue
        if previous.get("invocation") != "kernel" or record.get("invocation") != "kernel":
            continue
        if _verified_validation_recovery(run, view["run_id"], source, key):
            history[source]["superseded_by"] = key
            history[key]["recovered_from"] = source
    return list(history.values())


def _arm(run, evaluation_id):
    _, view, result = read_evaluation(run, evaluation_id)
    scores = {}
    for item in result["items"]:
        score = item.get("scores", {}).get("resolved")
        key = (item["task_id"], item["repetition"])
        if item["status"] != "graded" or score not in (0, 1) or key in scores:
            raise ValueError(f"Incomplete official Test item: {key}")
        scores[key] = score
    if result["split"] != "test" or not result["complete"] or not scores:
        raise ValueError("Expected a complete held-out official Test evaluation")
    tokens = sum(item["scores"]["tokens"] for item in result["items"])
    summary = dict(
        run_id=view["run_id"],
        snapshot_id=result["snapshot_id"],
        usage=view["usage"],
        resolved_rate=sum(scores.values()) / len(scores),
        test_tokens=tokens,
        validation=_validation_history(run, view),
        test_runtime=_scored_runtime(run, result["items"]),
    )
    return view["root_id"], result["conditions"], scores, summary, view.get("operators", {})


def compare(baseline, autonomous, paired, *, autonomous_evaluation="test-audit"):
    """Compare completed official Test reports, including an explicit recovery audit."""
    baseline_arm = _arm(baseline, "frozen-test")
    autonomous_arm = _arm(autonomous, autonomous_evaluation)
    paired_arm = _arm(paired, "test-audit")
    if any(
        arm[:2] != baseline_arm[:2] or arm[2].keys() != baseline_arm[2].keys() for arm in (autonomous_arm, paired_arm)
    ):
        raise ValueError("SWE-bench arms require the same initial snapshot and Test conditions")
    if autonomous_evaluation != "test-audit":
        autonomous_arm[3]["evaluation_id"] = autonomous_evaluation
    rows = [
        dict(
            task_id=key[0],
            repetition=key[1],
            baseline=score,
            autonomous=autonomous_arm[2][key],
            paired=paired_arm[2][key],
        )
        for key, score in baseline_arm[2].items()
    ]
    config = metadata(Path(paired))["experiment"]["config"]
    method = config["orchestrator"]
    max_ratio = None if method.get("use") == "ahe" else (method["operators"]["gate"]["config"]["maximum_token_ratio"])
    reference = _dsh_reference(paired, paired_arm[4], config.get("trace_reference", {}))
    dsh_usage = reference["usage"]
    gains = sum(row["paired"] > row["autonomous"] for row in rows)
    regressions = sum(row["paired"] < row["autonomous"] for row in rows)
    unchanged = paired_arm[3]["snapshot_id"] == autonomous_arm[3]["snapshot_id"]
    token_condition = None
    if max_ratio is not None:
        token_condition = dict(
            maximum_ratio=max_ratio,
            passed=paired_arm[3]["test_tokens"] <= max_ratio * autonomous_arm[3]["test_tokens"],
        )
    runtime_status = _runtime_match([arm[3]["test_runtime"] for arm in (baseline_arm, autonomous_arm, paired_arm)])
    incomplete_validation = {
        name: [
            record["id"] for record in arm[3]["validation"] if not record["complete"] and "superseded_by" not in record
        ]
        for name, arm in (("autonomous", autonomous_arm), ("paired", paired_arm))
    }
    return dict(
        incomplete_validation=incomplete_validation,
        comparison_scope="method_package",
        test_runtime_match=runtime_status,
        baseline=baseline_arm[3],
        autonomous=autonomous_arm[3],
        paired=paired_arm[3],
        items=rows,
        dsh_reference=reference,
        method_usage=dict(
            baseline=_method_usage(baseline_arm[3]["usage"]),
            autonomous=_method_usage(autonomous_arm[3]["usage"]),
            paired_including_dsh_reference=_method_usage(paired_arm[3]["usage"], dsh_usage)
            if dsh_usage is not None
            else None,
        ),
        paired_gains=gains,
        paired_regressions=regressions,
        same_selected_snapshot=unchanged,
        held_out_token_condition=token_condition,
        observed_gain=(
            gains > regressions
            and not unchanged
            and (token_condition is None or token_condition["passed"])
            and runtime_status == "matching_recorded_identities"
            and not any(incomplete_validation.values())
        ),
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("baseline", "autonomous", "paired", "output"):
        parser.add_argument("--" + name, required=True, type=Path)
    args = parser.parse_args()
    result = compare(args.baseline, args.autonomous, args.paired)
    with args.output.open("x", encoding="utf-8") as stream:
        json.dump(result, stream, ensure_ascii=False, indent=2)
        stream.write("\n")


if __name__ == "__main__":
    main()
