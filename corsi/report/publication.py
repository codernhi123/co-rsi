# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Rebuildable reading views over the public report; never optimize run facts."""

import csv
import html
import io
import json
import stat
from contextlib import contextmanager
from pathlib import Path

from filelock import lock_descriptor

from corsi.contracts.methods import recipe_method
from corsi.report.reading_view import read_report, scoped_reading
from corsi.report.reporting import committed_evaluation, run_directory
from corsi.substrate.storage._archive_storage import checked_path, durable_publish, read_regular
from corsi.substrate.telemetry.log_redaction import redact_text, secrets_from

LAYOUT = "corsi.experiment.v1"
BATCH_MARKER = "<!-- corsi:batch-index:v1 -->"


def root_path(directory):
    path = Path(directory).absolute()

    def linked(p):
        try:
            info = p.lstat()
        except FileNotFoundError:
            return False
        return stat.S_ISLNK(info.st_mode) or bool(
            getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        )

    if any(linked(p) for p in (path, *path.parents)):
        raise ValueError("Experiment paths cannot traverse symlinks")
    return path


def clean(value):
    if isinstance(value, dict):
        return {key: clean(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [clean(item) for item in value]
    return redact_text(value, secrets_from()) if isinstance(value, str) else value


def benchmark_ref(config):
    """Return benchmark configuration mapping for canonical or historical archived records."""
    return (config.get("evaluation") or {}).get("benchmark") or config.get("benchmark") or {}


def transfer_source(meta):
    """Return transfer source path from managed experiment metadata."""
    return ((meta or {}).get("transfer") or {}).get("from")


def has_transfer(meta):
    """Return True if managed experiment metadata records a frozen transfer."""
    return bool((meta or {}).get("transfer"))


def target_ref(config):
    """Return target metadata dict for canonical or historical archived records."""
    if "target" in config:
        return config["target"] or {}
    return {k: v for k, v in (config.get("agent") or {}).items() if k != "worker"}


def publish(root, relative, value):
    path = checked_path(root, relative, create_parents=True)
    if path.exists() and path.stat().st_nlink != 1:
        raise ValueError("Generated reports cannot replace aliased files")
    data = value if isinstance(value, bytes) else value.encode("utf-8")
    durable_publish(path, data, replace=True)


@contextmanager
def owner(root, relative):
    path = checked_path(root, relative, create_parents=True)
    if path.exists() and path.stat().st_nlink != 1:
        raise ValueError("Experiment lock cannot be an aliased file")
    with path.open("a+b") as stream:
        try:
            if not lock_descriptor(stream.fileno(), blocking=False):
                raise BlockingIOError("Lock is held")
        except BlockingIOError:
            raise ValueError("Experiment output is busy") from None
        yield


def metadata(root, *, canonical=True):
    value = json.loads(read_regular(root, "reports/experiment.json"))
    if value.get("layout") != LAYOUT or value.get("schema_version") != 1:
        raise ValueError("Not a managed experiment directory")
    return value


def execution_config(meta):
    from corsi.contracts.methods import effective_experiment_config

    return effective_experiment_config(meta["experiment"]["config"], meta.get("operation"))


def md(value):
    return html.escape(str(value), quote=False).replace("|", "\\|").replace("\r", " ").replace("\n", " ")


def csv_text(columns, rows):
    stream = io.StringIO(newline="")
    writer = csv.writer(stream, lineterminator="\n")
    writer.writerow(columns)
    for row in rows:
        # Keep numeric cells numeric, but never execute untrusted text in Excel.
        writer.writerow(
            [
                ("'" + v if isinstance(v, str) and v.lstrip().startswith(("=", "+", "-", "@")) else v)
                for v in (row.get(c, "") for c in columns)
            ]
        )
    return stream.getvalue()


def _number(value):
    if value is None:
        return "—"
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, float):
        return f"{value:.4f}".rstrip("0").rstrip(".")
    return md(value)


def _attempts(report):
    rows = []
    for item in report.get("attempts", []):
        event = (item.get("terminal") or {}).get("event", {})
        rows.append(
            dict(
                attempt_id=item["attempt_id"],
                status=event.get("status", "pending"),
                reason=event.get("reason", ""),
                parent=(event.get("parent") or {}).get("snapshot_id", ""),
                candidate=(event.get("candidate") or {}).get("snapshot_id", ""),
            )
        )
    return rows


def _state(report, error, config=None):
    if error:
        return "运行记录无法完整读取；暂无可信最终成绩"
    if not report:
        return "尚未初始化运行；暂无成绩"
    if not report["complete_read"]:
        return "归档尾部不完整；仅展示已提交前缀"
    if report["reason"] == "attempt_limit":
        return "候选尝试已结束"
    if report["reason"] == "delivery_limit":
        return "目标交付数已完成，评测已收尾"
    if report["reason"] == "evaluation_only":
        return "冻结版本独立评测已结束"
    from corsi.contracts.methods import completed

    if completed(report, config):
        return "算法搜索已结束"
    if report["reason"]:
        return "运行提前停止：" + md(report["reason"])
    return {
        "started": "运行尚未结束",
        "prepared": "已初始化，等待运行",
        "preparing": "初始化尚未完成",
    }.get(report["status"], md(report["status"]))


def _snapshot(root):
    # No adapter initialization or model environment access is needed to read facts.
    run = root_path(run_directory(root))
    if not (run / "archive.jsonl").exists():
        return None, None
    try:
        return clean(read_report(run)), None
    except (OSError, ValueError, RuntimeError) as exc:
        return None, clean(f"{type(exc).__name__}: {exc}")


def _selected_tests(report):
    evaluations = report.get("evaluations", [])
    selected = report.get("selected_version")
    for evaluation in reversed(evaluations):
        if selected and evaluation["split"] == "test" and evaluation["snapshot_id"] == selected:
            yield evaluation


def _final(report, config=None):
    from corsi.contracts.methods import audit_eligible

    if not report or not report.get("complete_read") or not audit_eligible(report, config):
        return None
    for evaluation in _selected_tests(report):
        if evaluation.get("complete") is not True:
            continue
        complete_coverage = evaluation.get("coverage") == 1
        conditions = evaluation.get("conditions", {})
        allows_failure_scores = (
            conditions.get("require_all_attempted")
            or conditions.get("score_on_model_call_budget")
            or conditions.get("score_on_execution_timeout") is True
        )
        if not complete_coverage and not allows_failure_scores:
            continue
        return evaluation
    return None


def _test_with_execution_failures(report, config):
    from corsi.contracts.methods import audit_eligible

    if not report or not report.get("complete_read"):
        return None
    if report.get("mode") == "frozen_evaluation" and report.get("reason") == "evaluation_incomplete":
        evaluation_id = "frozen-test"
    elif audit_eligible(report, config):
        evaluation_id = "test-audit"
    else:
        return None
    return next(
        (
            evaluation
            for evaluation in _selected_tests(report)
            if evaluation["evaluation_id"] == evaluation_id and evaluation.get("task_execution_failures_only")
        ),
        None,
    )


def _pool(root, benchmark):
    if (benchmark.get("use") or benchmark.get("name")) in ("swebench", "SWEBench"):
        # The private instance list has no QA pool metadata. Display prepared
        # task counts from the archive without opening the grading inputs.
        return []
    path = root / "input/dataset/manifest.json"
    if not path.exists():
        return []
    try:
        manifest = json.loads(read_regular(root, "input/dataset/manifest.json"))
    except (OSError, ValueError):
        return ["| 题池说明 | 输入清单无法读取；已归档评测事实仍以 run/ 为准 |"]
    if not isinstance(manifest, dict):
        return ["| 题池说明 | 输入清单格式无法识别 |"]
    rows = []
    native = manifest.get("native_roles", {})
    source = manifest.get("source", {})
    counts = source.get("counts", {}) if isinstance(source, dict) else {}
    roles = ("train", "val", "test")
    valid_mappings = isinstance(native, dict) and isinstance(counts, dict)
    valid_roles = valid_mappings and all(
        not isinstance(native.get(role), bool) and isinstance(native.get(role), (str, int)) for role in roles
    )
    if valid_roles and all(type(counts.get(native[role])) is int for role in roles):
        rows.append(
            "| 原始固定池 Train / Validation / Test | "
            + " / ".join(str(counts[native[r]]) for r in ("train", "val", "test"))
            + " |"
        )
    eligible = manifest.get("eligible_counts")
    if isinstance(eligible, dict) and all(type(eligible.get(r)) is int for r in ("train", "val", "test")):
        rows.append(
            "| 过滤后可用池 Train / Validation / Test | "
            + " / ".join(str(eligible[r]) for r in ("train", "val", "test"))
            + " |"
        )
    return rows


@scoped_reading
def summarize(directory):
    root = root_path(directory)
    if run_directory(root) == root:
        return _render(root, None, *_snapshot(root))
    return _render(root, metadata(root), *_snapshot(root))


def _render(root, meta, report, error):
    facts = report or {}
    recipe_layout = meta is None
    run = run_directory(root)
    if recipe_layout:
        recipe = facts.get("recipe", {})
        config = dict(
            name=recipe.get("name") or root.name,
            loop=dict(max_attempts=recipe.get("max_attempts", 0)),
            method=recipe_method(recipe.get("orchestrator")) or recipe.get("orchestrator"),
            benchmark=dict(name=(recipe.get("grader") or "Benchmark").split(":", 1)[0]),
        )
        if recipe.get("orchestrator_normal_endings"):
            config["orchestrator_normal_endings"] = list(recipe["orchestrator_normal_endings"])
    else:
        config = clean(execution_config(meta))
    attempts = _attempts(facts)
    evaluations = facts.get("evaluations", [])
    metrics = sorted({k for e in evaluations for k in (e.get("metrics") or {})})
    final = _final(report, config)
    scored_test = final or _test_with_execution_failures(report, config)
    from corsi.contracts.methods import skips_initial_test_audit

    skip_initial_audit = (
        final is None
        and skips_initial_test_audit(report, config)
        and not any(
            evaluation["split"] == "test" and evaluation.get("snapshot_id") == facts["selected_version"]
            for evaluation in evaluations
        )
    )
    final_status = {"final_skip_reason": "initial_version_selected"} if skip_initial_audit else {}
    evolution, detail_error = None, None
    transfer = meta.get("transfer") if meta else None
    has_evolved_scope = bool(
        config.get("scope") or config.get("evolution") or (transfer or {}).get("resources") or recipe_layout
    )
    if report and has_evolved_scope:
        from corsi.report.evolution_details import details

        try:
            evolution = clean(details(run, report))
        except (OSError, ValueError, RuntimeError, KeyError) as exc:
            detail_error = clean(f"{type(exc).__name__}: {exc}")
    recent = None
    if (root / "logs/last-command.json").exists():
        recent = clean(json.loads(read_regular(root, "logs/last-command.json")))
    failure = None
    if error:
        failure = "原始运行记录无法完整读取，暂不提供可信成绩。"
    recent_failed = recent and recent.get("outcome") == "failed"
    if recent_failed or (final and final.get("failure_scored")):
        from corsi.report.progress import failure_reason

        failed = [e for e in evaluations if e.get("failures")]
        failure = failure or failure_reason(
            root,
            evaluation_ids={e["evaluation_id"] for e in failed} if failed else None,
            task_ids={f["task_id"] for e in failed for f in e["failures"]} if failed else None,
        )
        if not failure:
            causes = {f.get("cause") for e in evaluations for f in e.get("failures", [])}
            labels = {
                "configuration": "执行环境或服务配置错误",
                "content_filter": "模型输出被过滤",
                "output_limit": "达到输出上限",
                "execution": "答题执行失败",
            }
            recognized = []
            for cause in sorted(causes - {None}):
                label = labels.get(cause)
                if label is not None:
                    recognized.append(label)
            failure = "；".join(recognized) or "执行未完成，请查看阶段日志"
    evaluation_rows, failure_rows, task_rows = [], [], []
    columns = ["evaluation_id", "split", "complete", "valid", "planned", *metrics]
    for e in evaluations:
        failure_rows.extend(
            dict(evaluation_id=e["evaluation_id"], split=e["split"], **f) for f in e.get("failures", [])
        )
        row = {k: e.get(k, "") for k in columns[:5]}
        if e.get("complete") or e is scored_test:
            row.update(e.get("metrics") or {})
        coverage_fields = (
            "coverage",
            "failure_scored",
            "errors",
            "cancelled",
            "not_started",
            "denominator",
        )
        row.update({key: e.get(key, "") for key in coverage_fields})
        row["snapshot_id"] = e["snapshot_id"]
        evaluation_rows.append(row)
    if recipe_layout and scored_test:
        audit = committed_evaluation(root, report, scored_test["evaluation_id"])
        if audit is not None:
            from corsi.report.records import binary_score

            scored_test = dict(scored_test, binary_score=binary_score(audit))
            for item in audit.get("items", []):
                task_rows.append(
                    dict(
                        item.get("scores") or {},
                        task_id=item["task_id"],
                        repetition=item["repetition"],
                        status=item["status"],
                    )
                )
    from corsi.report.metrics import declaration
    from corsi.report.reading import benchmark_name, changes, condition, overview, transfer_changes

    has_transfer_cfg = has_transfer(meta)
    has_changes = bool(has_transfer_cfg or config["loop"]["max_attempts"] or attempts)
    benchmark_cfg = benchmark_ref(config)
    usage_context = None
    if report:
        from corsi.report.usage import interpretation

        usage_context = interpretation(run, report)
    changes_path = "reports/changes.md" if recipe_layout else "changes.md"
    entry = overview(
        config,
        facts,
        scored_test,
        _state(report, error, config),
        attempts,
        evolution,
        recent,
        failure=failure,
        pool=() if recipe_layout else _pool(root, benchmark_cfg),
        has_changes=has_changes,
        changes_path=changes_path,
        usage_context=usage_context,
        composition=meta["experiment"].get("composition") if meta else None,
        transfer=transfer,
        skip_initial_audit=skip_initial_audit,
        recipe_layout=recipe_layout,
        scored_tasks=bool(task_rows),
    )
    if detail_error:
        entry += "\n分项用量或资源差异暂不可读取：" + md(detail_error) + "\n"
    with owner(root, "reports/.write.lock"):
        entry_name = "README.md"
        if (root / entry_name).exists():
            previous = read_regular(root, entry_name).decode("utf-8")
            if not previous.startswith("<!-- corsi:experiment-summary:v1 -->") and "> 自动生成" not in previous[:400]:
                entry_name = "EXPERIMENT.md"
                if (root / entry_name).exists() and not read_regular(root, entry_name).decode("utf-8").startswith(
                    "<!-- corsi:experiment-summary:v1 -->"
                ):
                    raise ValueError("Experiment summary cannot overwrite a manually maintained reading page")
        change_text = (
            transfer_changes(root, transfer=transfer)
            if has_transfer_cfg
            else changes(root, report, attempts, entry_name=f"../{entry_name}" if recipe_layout else entry_name)
            if has_changes
            else None
        )
        publish(
            root,
            "reports/report.json",
            json.dumps(
                dict(report, **final_status) if final_status else report,
                ensure_ascii=False,
                indent=2,
                allow_nan=False,
            )
            + "\n",
        )
        if evolution is not None:
            publish(
                root,
                "reports/evolution.json",
                json.dumps(evolution, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
            )
        elif detail_error:
            publish(
                root,
                "reports/evolution.json",
                json.dumps(dict(available=False, error=detail_error), ensure_ascii=False) + "\n",
            )
        exports = (
            (
                "evaluations.csv",
                [
                    *columns,
                    "snapshot_id",
                    "coverage",
                    "failure_scored",
                    "errors",
                    "cancelled",
                    "not_started",
                    "denominator",
                ],
                evaluation_rows,
            ),
            (
                "task-failures.csv",
                [
                    "evaluation_id",
                    "split",
                    "task_id",
                    "repetition",
                    "status",
                    "stage",
                    "retries",
                    "cause",
                ],
                failure_rows,
            ),
            ("attempts.csv", ["attempt_id", "status", "reason", "parent", "candidate"], attempts),
            ("test-items.csv", ["task_id", "repetition", "status", *metrics], task_rows),
        )
        for filename, fields, rows in exports:
            # Retain old export paths, but refresh stale contents to current facts.
            if rows or (root / "reports" / filename).exists():
                publish(root, f"reports/{filename}", csv_text(fields, rows))
        publish(
            root,
            "reports/summary.md",
            f"# 实验结果入口\n\n[查看完整实验报告](../{entry_name})\n\n"
            "本文件保留旧链接兼容；结果正文统一在实验首页。\n",
        )
        publish(root, entry_name, entry)
        if change_text is not None:
            publish(root, changes_path, change_text)
    return dict(
        directory=str(root),
        readme=str(root / entry_name),
        summary=str(root / "reports/summary.md"),
        status="unreadable" if error else facts.get("status", "not_initialized"),
        reason=facts.get("reason"),
        title=f"{condition(config)} · {benchmark_name(config)}",
        final_complete=final is not None,
        **final_status,
        metrics=scored_test["metrics"] if scored_test else None,
        metric_conditions=declaration(scored_test.get("conditions")) if scored_test else {},
        usage=facts.get("usage", {}),
        usage_context=usage_context,
        report_error=error,
    )


def batch_index(directory):
    from corsi.report.catalog import catalog_index

    return catalog_index(directory)
