# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Compare a direct Recipe archive and another recorded run."""

from corsi.run.native_methods import recipe_method
from corsi.views.comparison import (
    benchmark_condition,
    check_actual_models,
    check_benchmark_pair,
    committed_target,
    has_single_final_test,
    require,
)
from corsi.views.publication import _final, clean
from corsi.views.reading_view import scoped_reading


def _arm(report):
    if report is None:
        return None, {}
    final = _final(report, {"method": recipe_method(report.get("recipe", {}).get("orchestrator"))})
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
