# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Render SWE-bench evidence for experiment reports."""

from corsi.report.publication import _number, md


def _trace_checks(rows):
    trace_changes = [(row["attempt_id"], change) for row in rows for change in row["changes"]]
    if not trace_changes:
        return []

    statuses = {
        "expectation_observed": "符合预期",
        "expectation_not_observed": "未见预期变化",
        "unobserved": "证据不足",
    }
    metrics = {
        "first_successful_write": "成功写入",
        "nonempty_patch": "非空补丁",
        "write_rejections": "拒写次数",
        "full_read_write_rejections": "未读完文件导致的拒写次数",
        "turn_limit": "达到轮次上限",
    }
    lines = [
        "### Train 轨迹证据与修改",
        "",
        "同题同重复编号的行为对照用于核对候选预测。",
        "",
        "| 尝试与文件 | 预期行为 | 轨迹引用 | 父本 → 候选 |",
        "| --- | --- | --- | --- |",
    ]
    for attempt, change in trace_changes:
        citations = [
            f"{md(ref['task_id'])}/{ref['repetition']} {md(ref['side'])} #{ref['trace_index']} {md(ref['phase'])}"
            for ref in change["trace_references"]
        ]
        checks = []
        for check in change["checks"]:
            status = check["status"]
            if status not in statuses:
                raise KeyError(status)
            label = statuses.get(status)
            checks.append(
                f"{md(check['task_id'])}/{check['repetition']} "
                f"{_number(check['before'])} → {_number(check['after'])}（{label}）"
            )
        direction = "增加" if change["direction"] == "increase" else "减少"
        tools = "、".join(md(tool) for tool in change["tools"])
        expected = md(metrics.get(change["metric"], change["metric"]))
        lines.append(
            f"| {md(attempt)} {md(change['path'])} | {direction}{expected}（{tools}），{md(change['mechanism'])} "
            f"| {'<br>'.join(citations)} | {'<br>'.join(checks)} |"
        )
    return [*lines, ""]


def _dsh_sources(rows):
    sources = [(row["attempt_id"], row["dsh_source_evidence"]) for row in rows if row.get("dsh_source_evidence")]
    if not sources:
        return []

    lines = [
        "### DSH 源码引用",
        "",
        "DSH 参考的独立贡献需要同条件对照实验。",
        "",
        "| 尝试 | 源码版本 | 参考文件 | 引用原因 |",
        "| --- | --- | --- | --- |",
    ]
    for attempt, source in sources:
        for citation in source["files"]:
            lines.append(
                f"| {md(attempt)} | `{md(source['commit'])}` | {md(citation['path'])} | {md(citation['reason'])} |"
            )
    return [*lines, ""]


def _observation(value, field):
    item = value.get(field)
    if field == "first_successful_write" and item:
        item = item["call_position"]
    return _number(item)


def _train_observations(rows):
    lines = []
    fields = ("first_successful_write", "write_rejections", "nonempty_patch", "turn_limit", "official_score")
    for row in rows:
        lines += [
            "<details>",
            f"<summary>{md(row['attempt_id'])} 逐题行为与官方成绩</summary>",
            "",
            f"`{md(row['parent_evaluation_id'])}` → `{md(row['candidate_evaluation_id'])}`",
            "",
            "| 题目 | 重复编号 | 首次成功写入序号 | 拒写次数 | 非空补丁 | 达轮次上限 | 官方成绩 |",
            "| --- | --- | --- | --- | --- | --- | --- |",
        ]
        for item in row["tasks"]:
            observations = [
                f"{_observation(item['parent'], field)} → {_observation(item['candidate'], field)}" for field in fields
            ]
            lines.append(f"| {md(item['task_id'])} | {item['repetition']} | " + " | ".join(observations) + " |")
        lines += ["", "</details>", ""]
    return lines


def _prompt_observations(probes):
    if not probes:
        return []

    lines = ["### 首条系统消息与行为观测", ""]
    for probe in probes:
        attempt = md(probe["attempt_id"])
        snapshot = md(probe["snapshot_id"][:12])
        for item in probe["tasks"]:
            probe_score = _observation(item["probe"], "official_score")
            train = _observation(item["train"], "official_score")
            lines.append(
                f"- {attempt} `{snapshot}` {md(item['task_id'])}/{item['repetition']} "
                f"Train 探针官评 {probe_score}，正式 Train 官评 {train}。"
                f"探针已知请求 {probe['known_model_calls']} 次，Token {probe['known_tokens']:,}。"
            )
    return [*lines, ""]


def trace_sections(evidence):
    rows = evidence.get("trace_attribution", ())
    return [
        *_train_observations(evidence.get("train_observations", ())),
        *_trace_checks(rows),
        *_dsh_sources(rows),
        *_prompt_observations(evidence.get("prompt_observations", ())),
    ]
