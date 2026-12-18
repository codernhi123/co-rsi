# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Bounded experiment discovery and validated, rebuildable comparison pages."""

import hashlib
import json
from collections import defaultdict
from decimal import Decimal
from urllib.parse import quote

from corsi.substrate.storage._archive_storage import ensure_directory, read_regular
from corsi.views.comparison import (
    actual_target_models,
    benchmark_condition,
    check_actual_models,
    check_inputs,
    has_single_final_test,
    prepared_target,
    require,
    same_benchmark_runtime,
    transfer_inputs,
    tree,
)
from corsi.views.metrics import format_value
from corsi.views.publication import (
    BATCH_MARKER,
    _final,
    _number,
    _render,
    _snapshot,
    _state,
    _test_with_execution_failures,
    clean,
    execution_config,
    has_transfer,
    md,
    metadata,
    owner,
    publish,
    root_path,
    summarize,
    target_ref,
)
from corsi.views.reading import benchmark_counts, benchmark_name, condition, score

SKIP = {
    "input",
    "run",
    "reports",
    "logs",
    "dataset",
    "source",
    "raw",
    "node_modules",
    "__pycache__",
}


def discover(root):
    found, unmanaged = [], []

    def visit(folder, depth):
        if (folder / "reports/experiment.json").is_file():
            found.append(folder)
            return
        if depth >= 4:
            return
        for child in sorted(folder.iterdir()):
            if child.is_symlink() or child.name.startswith((".", "_")) or child.name in SKIP:
                continue
            if child.is_dir():
                prior = len(found)
                visit(child, depth + 1)
                if depth == 0 and len(found) == prior:
                    unmanaged.append(child)

    visit(root, 0)
    return found, unmanaged


def target_models(root, report):
    return actual_target_models(root, report)


def check_archived_root(root, report):
    from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore

    store = SnapshotStore(root / "run", FileRules(lambda _: True, "paired root reading"), create=False)
    files = store.load(report["root_id"]).files
    require(
        {p: (f.content, f.executable) for p, f in files.items()} == tree(root / "input/source"),
        "归档初始快照与固定输入不一致",
    )


def compare(baseline, candidate, reports):
    if any((path / "archive.jsonl").is_file() for path in (baseline, candidate)):
        from corsi.views.recipe_comparison import compare_recipe_runs

        graders = {
            (evaluation.get("conditions") or {}).get("grader", "").partition(":")[0]
            for path in (baseline, candidate)
            for evaluation in (reports.get(path) or {}).get("evaluations", ())
        }
        if "swebench" in graders:
            from corsi.views.swebench_comparison import check_recipe_runtime

            return compare_recipe_runs(baseline, candidate, reports, check_runtime=check_recipe_runtime)
        return compare_recipe_runs(baseline, candidate, reports)
    try:
        paths = (baseline, candidate)
        metas = {path: metadata(path) for path in paths}
        configs = [execution_config(metas[path]) for path in paths]
        a, b = readers = tuple(reports[path] for path in paths)
        require(a is not None and b is not None, "实验尚未产生可读取运行记录")
        finals = [_final(report, config) for report, config in zip(readers, configs, strict=True)]
        require(all(finals), "最终选中版本的评测尚未完整结束")
        configs, left, right = check_inputs(
            baseline, candidate, reports=reports, finals=dict(zip(paths, finals, strict=True))
        )
        source = None
        if has_transfer(metas[candidate]):
            _, initial, source = transfer_inputs(candidate, configs[1], transfer=metas[candidate].get("transfer"))
            require(left == initial, "Baseline differs from source initial resources")
        else:
            require(left == right, "初始资源内容或可执行权限不一致")
        require(
            a.get("mode") == b.get("mode") or (a.get("mode") == "frozen_evaluation" and b.get("mode") == "evolution"),
            "执行流程不同；只允许零演进独立基线与完整演进配对",
        )
        require(
            all(has_single_final_test(report) for report in readers),
            "存在多份最终评测记录，未自动选择成绩",
        )
        check_archived_root(baseline, a)
        check_archived_root(candidate, b)
        model_experiments = [(baseline, a), (candidate, b)]
        if source is not None:
            from corsi.views.reporting import read_report

            source_report = read_report(source)
            model_experiments.append((source, source_report))
            for path, report in ((baseline, a), (candidate, b)):
                require(
                    report.get("mode") == "frozen_evaluation" and not report["attempts"],
                    "Frozen target must use independent evaluation without attempts",
                )
                require(
                    not any(e["split"] != "test" for e in report["evaluations"]),
                    "Frozen target must not evaluate Train or Gate",
                )
                require(
                    report["selected_version"] == report["root_id"],
                    "Frozen target selected another version",
                )
                require(
                    not any((path / "run").rglob("artifacts/resource-call-*.json")),
                    "Frozen target must not call a resource Worker",
                )
        model_proof = check_actual_models(model_experiments, reader=target_models)
        conditions = [
            {key: value for key, value in final["conditions"].items() if key != "runtime"} for final in finals
        ]
        require(conditions[0] == conditions[1], "Final evaluation conditions differ")
        key = conditions[0]["primary_metric"]
        definition = conditions[0]["metrics"][key]
        label = definition["label"]
        baseline_value, candidate_value = [final["metrics"][key] for final in finals]
        delta = Decimal(str(candidate_value)) - Decimal(str(baseline_value))
        return dict(
            passed=True,
            mode="frozen_transfer" if source is not None else "evolution_pair",
            primary_metric=key,
            primary_label=label,
            direction=definition["direction"],
            unit=definition["unit"],
            delta=float(delta),
            **({"delta_percentage_points": float(delta * 100)} if definition.get("format") == "percent" else {}),
            **model_proof,
            message=(
                f"条件核验通过；主指标 {label} 差值 {format_value(delta, definition, delta=True)}"
                "（单次观察，不代表稳定收益）"
            ),
        )
    except (OSError, ValueError, RuntimeError, KeyError, TypeError) as exc:
        return dict(passed=False, message="未确认可比：" + clean(str(exc)))


def _link(root, path):
    return quote(path.relative_to(root).as_posix(), safe="/")


def _entry(path):
    if (path / "EXPERIMENT.md").is_file():
        original = read_regular(path, "README.md").decode("utf-8") if (path / "README.md").is_file() else ""
        if not original.startswith("<!-- corsi:experiment-summary:v1 -->") and "> 自动生成" not in original[:400]:
            return path / "EXPERIMENT.md"
    return path / "README.md"


def pair_condition(path, config, report, *, frozen=None, include_runtime=True, transfer=None):
    """Group by frozen Task conditions and resources, never by a YAML filename."""
    target = target_ref(config)
    inputs = dict(
        target=target,
        evaluation=config["evaluation"],
        prepared_target=prepared_target(path),
        system_prompt=target.get("system_prompt", config.get("system_prompt")),
        seed=config["loop"].get("run_seed"),
    )
    if transfer is None and (path / "reports/experiment.json").is_file():
        transfer = metadata(path).get("transfer")
    initial = transfer_inputs(path, config, transfer=transfer)[1] if transfer else tree(path / "input/source")
    resources = [
        (name, hashlib.sha256(data).hexdigest(), executable) for name, (data, executable) in sorted(initial.items())
    ]
    if frozen is None:
        frozen = benchmark_condition(path, report)
    if not include_runtime:
        frozen = {key: value for key, value in frozen.items() if key not in ("runtime", "ace_origins")}
    models = sorted(target_models(path, report))
    return hashlib.sha256(
        json.dumps(
            dict(inputs=inputs, resources=resources, benchmark=frozen, models=models),
            ensure_ascii=False,
            sort_keys=True,
            allow_nan=False,
        ).encode()
    ).hexdigest()


def _page(root, records, unmanaged, development):
    lines = [
        BATCH_MARKER,
        "# 实验记录",
        "",
        "从本页选择实验，再看单实验首页和实际修改。成绩按各次评测归档的指标与单位显示。",
        "",
        "正常完成表示已经评分。单题执行失败按 Benchmark 规则计分时，成绩使用全部计划题目的分母。",
        "",
        "| 实验 | 条件／题量（训练／验证／最终） | 状态 | 最终成绩与失败 | 请求／Token |",
        "| --- | --- | --- | --- | --- |",
    ]
    groups = defaultdict(list)
    reports = {}
    condition_errors = {}
    frozen_benchmarks = {}
    metas = {}
    for path, config, report, error in records:
        meta = metadata(path) if (path / "reports/experiment.json").is_file() else {}
        metas[path] = meta
        counts = benchmark_counts(report)
        final = _final(report, config) or _test_with_execution_failures(report, config)
        usage = (report or {}).get("usage", {})
        result = score(final)
        if final:
            if final.get("complete") is False:
                result += "（执行失败题按失败计分）"
            result += (
                f"；正常完成 {final.get('valid', '—')}/{final.get('planned', '—')}"
                f"；失败 {final.get('failure_scored', 0)}"
            )
        state = _state(report, error, config)
        if (path / "logs/last-command.json").is_file():
            recent = clean(json.loads(read_regular(path, "logs/last-command.json")))
            state += f"；最近 {md(recent['stage'])}：{md(recent['outcome'])}"
        lines += [
            f"| [{md(config['name'])}]({_link(root, _entry(path))}) "
            f"| {condition(config, transfer=meta.get('transfer'))} · {md(benchmark_name(config))} "
            f"{counts['train']}/{counts['val']}/{counts['test']} | {state} | {result} | "
            f"{_number(usage.get('known_calls'))}／{_number(usage.get('known_tokens'))} |"
        ]
        cohort = path.parent.parent if path.parent.name == "experiments" else path.parent
        try:
            frozen = benchmark_condition(path, report)
            conditions = pair_condition(
                path, config, report, frozen=frozen, include_runtime=False, transfer=meta.get("transfer")
            )
            frozen_benchmarks[path] = frozen
        except (OSError, ValueError, RuntimeError, KeyError, TypeError) as exc:
            conditions = "unreadable:" + str(path)
            condition_errors[path] = clean(str(exc))
        groups[(cohort, conditions)].append((path, config))
        reports[path] = report
    if not records:
        lines += ["", "没有发现可识别的正式实验；历史目录保留在下方，不根据文件名猜测成绩。"]
    lines += ["", "## 基线与演进对比", ""]
    proofs = []
    for values in groups.values():
        baseline = [p for p, c in values if c["loop"]["max_attempts"] == 0 and not has_transfer(metas.get(p))]
        for path, config in values:
            if config["loop"]["max_attempts"] == 0 and not has_transfer(metas.get(path)):
                continue
            label = config["name"]
            matching = []
            if path in frozen_benchmarks:
                current = frozen_benchmarks.get(path)
                for other in baseline:
                    if other in frozen_benchmarks:
                        if same_benchmark_runtime(frozen_benchmarks.get(other), current):
                            matching.append(other)
            if len(matching) != 1:
                reason = condition_errors.get(path, "相同执行条件下的基线不唯一／缺失，未自动挑选配对")
                lines += [f"- [{md(label)}]({_link(root, _entry(path))})：未确认可比：{md(reason)}。"]
                continue
            (partner,) = matching
            result = compare(partner, path, reports)
            proofs.append(
                dict(
                    baseline=str(partner.relative_to(root)),
                    candidate=str(path.relative_to(root)),
                    **result,
                )
            )
            lines += [f"- [{md(label)}]({_link(root, _entry(path))})：{md(result['message'])}。"]
    if not proofs:
        lines += ["尚无唯一且可核验的基线／演进组合；冻结迁移需要另外核对源运行。"]
    lines += [
        "",
        "最终失败题保留在原分母中。请求及Token是累计用量，演进阶段和最终评测的分项见各实验首页；缺价格或未知用量不代表免费。",
    ]
    if unmanaged:
        lines += [
            "",
            "## 历史或未登记目录",
            "",
            "这些目录不包含当前格式的实验元数据，未自动解读成绩或改写原文。",
            "",
        ]
        for path in unmanaged:
            page = path / "README.md"
            lines += [f"- [{md(path.name)}]({_link(root, page if page.is_file() else path)})"]
    if development:
        lines += [
            "",
            "## 开发材料（不属于benchmark成绩）",
            "",
            "下面是现存测试或辅助文件，保留原位，不影响实验恢复。新的pytest报告统一写入 `.cache/validation/`。",
            "",
        ]
        for path in development:
            label = "JUnit自动测试报告" if path.suffix == ".xml" else "历史辅助材料"
            lines += [f"- [{md(path.name)}]({_link(root, path)})：{label}。"]
    lines += [
        "",
        "## 文件用途",
        "",
        "- 每个实验的 README.md：分数、完整性、题量与分阶段用量。",
        "- changes.md：真实资源差异和候选结果；拒绝的候选不算最终修改。",
        "- reports/：详细表格、原始JSON及配置归属；input/run/：复现和恢复所需，勿移动。",
        "- logs/：出错时查看；测试XML不是模型答题成绩。",
        "",
        "刷新：`corsi report --index --output 本目录`。只生成阅读页，不运行模型、评分或改写 input/run。",
        "",
    ]
    return "\n".join(lines), proofs


def catalog_index(directory):
    root = root_path(directory)
    ensure_directory(root)
    if (root / "reports/experiment.json").is_file():
        result = summarize(root)
        return dict(
            result,
            experiments=1,
            comparisons=[],
            unreadable=[result["report_error"]] if result["report_error"] else [],
            model_calls=0,
        )
    paths, unmanaged = discover(root)
    records, errors = [], []
    for path in paths:
        try:
            meta = metadata(path)
            config = clean(execution_config(meta))
            report, error = _snapshot(path)
            _render(path, meta, report, error)
            records.append((path, config, report, error))
            if error:
                errors.append(dict(directory=str(path.relative_to(root)), error=error))
        except (OSError, ValueError, RuntimeError, KeyError) as exc:
            errors.append(dict(directory=str(path.relative_to(root)), error=clean(str(exc))))
    generated_pages = {"README.md", "EXPERIMENTS.md", "changes.md"}
    development = []
    for path in sorted(root.iterdir()):
        if not path.is_file() or path.is_symlink():
            continue
        if not path.name.startswith(".") and path.name not in generated_pages:
            development.append(path)
    batches = defaultdict(list)
    for record in records:
        path = record[0]
        cohort = path.parent.parent if path.parent.name == "experiments" else path.parent
        if cohort != root:
            batches[cohort].append(record)
    links = []
    for cohort, members in sorted(batches.items()):
        page, _ = _page(cohort, members, [], [])
        destination = _write(cohort, page)
        links += [f"- [{md(cohort.relative_to(root).as_posix())}]({_link(root, destination)})：{len(members)} 个实验。"]
    text, proofs = _page(root, records, unmanaged, development)
    if links:
        text = text.replace("| 实验 |", "## 按批次查看\n\n" + "\n".join(links) + "\n\n## 全部实验\n\n| 实验 |", 1)
    if errors:
        text += (
            "\n## 无法读取的实验\n\n" + "\n".join(f"- {md(e['directory'])}：{md(e['error'])}" for e in errors) + "\n"
        )
    destination = _write(root, text)
    return dict(
        directory=str(root),
        readme=str(destination),
        experiments=len(records),
        comparisons=proofs,
        unreadable=errors,
        model_calls=0,
    )


def _write(root, text):
    with owner(root, ".index.lock"):
        existing = root / "README.md"
        manual = existing.exists() and not read_regular(root, "README.md").decode("utf-8").startswith(BATCH_MARKER)
        filename = "EXPERIMENTS.md" if manual else "README.md"
        if (root / filename).exists() and not read_regular(root, filename).decode("utf-8").startswith(BATCH_MARKER):
            raise ValueError("Experiment index cannot overwrite a manually maintained reading page")
        publish(root, filename, text)
    return root / filename
