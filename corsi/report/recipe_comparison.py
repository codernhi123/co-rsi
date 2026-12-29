# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Compare a direct Recipe archive and another recorded run."""

import json
from pathlib import Path

from corsi.contracts.methods import recipe_method
from corsi.contracts.trace_evidence import scored_execution
from corsi.report.comparison import (
    benchmark_condition,
    check_actual_models,
    check_benchmark_pair,
    committed_target,
    has_single_final_test,
    require,
)
from corsi.report.publication import _final, clean
from corsi.report.reading_view import scoped_reading
from corsi.report.reporting import committed_evaluation, run_directory
from corsi.substrate.storage._archive_storage import read_regular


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


def _arm(report):
    if report is None:
        return None, {}
    recipe = report.get("recipe", {})
    config = {"method": recipe_method(recipe.get("orchestrator"))}
    if recipe.get("orchestrator_normal_endings"):
        config["orchestrator_normal_endings"] = list(recipe["orchestrator_normal_endings"])
    final = _final(report, config)
    context = dict(run_id=report["run_id"], selected_version=report.get("selected_version"))
    if "branch" in report:
        context["branch"] = report["branch"]
    if final:
        context.update(evaluation_id=final["evaluation_id"], metrics=final["metrics"], coverage=final["coverage"])
    return final, context


@scoped_reading
def compare_recipe_runs(baseline, candidate, reports, *, check_runtime=None):
    """Check the recorded runs' final Test conditions before comparing scores."""
    output = dict(passed=False, mode="recorded_runs")
    try:
        left, right = reports[baseline], reports[candidate]
        left_final, output["baseline"] = _arm(left)
        right_final, output["candidate"] = _arm(right)
        if check_runtime is not None:
            check_runtime(((baseline, left, left_final), (candidate, right, right_final)), output)
        require(left_final and right_final, "最终选中版本尚无两份完整 Test 成绩")
        require(has_single_final_test(left) and has_single_final_test(right), "存在多份最终评测记录，未自动选择成绩")
        root_id = left.get("root_id")
        require(root_id and root_id == right.get("root_id"), "初始资源版本不同或缺少归档身份")
        require(committed_target(baseline, left) == committed_target(candidate, right), "冻结的 Target 执行配置不同")
        conditions = [
            benchmark_condition(root, report, evaluation=final)
            for root, report, final in ((baseline, left, left_final), (candidate, right, right_final))
        ]
        check_benchmark_pair(*conditions)
        a, b = [{k: v for k, v in e["conditions"].items() if k != "runtime"} for e in (left_final, right_final)]
        require(a == b, "最终评测条件不同")
        output.update(check_actual_models([(baseline, left), (candidate, right)]))
        metric = a["primary_metric"]
        output.update(
            passed=True,
            primary_metric=metric,
            delta=right_final["metrics"][metric] - left_final["metrics"][metric],
            message="条件核验通过，差值来自单次评测。",
        )
    except (OSError, ValueError, RuntimeError, KeyError, TypeError) as exc:
        output["message"] = "未确认可比：" + str(exc)
    return clean(output)
