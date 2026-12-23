# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Read the historical single-instance SWE-bench pilot artifacts."""

import argparse
import json
from collections import Counter
from copy import deepcopy
from hashlib import sha256
from pathlib import Path

from corsi.adapters.benchmark.binding import experiment_name
from corsi.adapters.benchmark.swebench import EVALUATOR_VERSION
from corsi.adapters.benchmark.swebench.scoring import prediction, scoring_identity
from corsi.contracts.trace_evidence import workspace_stop_reasons


def read_json(path):
    return json.loads(path.read_bytes())


def tool_events(trace):
    """Project tool actions and retain the offset in the original trace."""
    names = {}
    for index, step in enumerate(trace):
        if step.get("type") not in ("upstream_record", "runtime_event"):
            continue
        record = step.get("record")
        if not isinstance(record, dict):
            continue
        kind = next(
            (record[field] for field in ("event_type", "type", "kind") if isinstance(record.get(field), str)),
            "",
        )
        if "tool" not in kind.lower():
            continue
        event = {"trace_index": index, "event": kind}
        if kind in ("chat.tool_call", "chat.tool_result"):
            payload = record.get("payload", {})
            if isinstance(payload, dict):
                call = payload.get("tool_call", {})
                if not isinstance(call, dict):
                    call = {}
                call_id = payload.get("tool_call_id", call.get("id"))
                if isinstance(call_id, str):
                    event["call_id"] = call_id
                success = payload.get("success")
                if isinstance(success, bool):
                    event["ok"] = success
        if kind in ("tool/call", "tool/result"):
            data = record.get("data", {})
            if isinstance(data, dict):
                message = data.get("message", {})
                if not isinstance(message, dict):
                    message = {}
                call_id = data.get("callId", message.get("toolCallId"))
                if isinstance(call_id, str):
                    event["call_id"] = call_id
                    name = data.get("name")
                    if isinstance(name, str):
                        names[call_id] = name
                    tool_name = names.get(call_id)
                    if tool_name is not None:
                        event["tool_name"] = tool_name
                error = message.get("isError")
                if isinstance(error, bool):
                    event["ok"] = not error
        pending = [record]
        while pending:
            value = pending.pop()
            if not isinstance(value, dict):
                continue
            for key, child in value.items():
                if key in ("name", "tool", "tool_name", "path", "file_path", "command", "status"):
                    if isinstance(child, str):
                        event.setdefault(key, child[:250])
                elif key in ("payload", "data", "input", "arguments", "tool_call", "function"):
                    if key == "arguments" and isinstance(child, str):
                        try:
                            child = json.loads(child)
                        except ValueError:
                            continue
                    pending.append(child)
        yield event


def _matching_pilot(evaluation, target, grade, task_id, backend):
    if (
        evaluation["planned"] != 1
        or evaluation["snapshot_id"] != target["snapshot_id"]
        or dict(evaluation["conditions"]["tasks"]) != {task_id: target["content_id"]}
    ):
        return False
    if target["task_id"] != task_id or target.get("error") or target["external_usage_complete"] is not True:
        return False
    if grade["report"]["submitted_ids"] != [task_id] or grade["resolved"] != evaluation["metrics"]["resolved"]:
        return False
    if backend == "dsh":
        return any(step.get("type") == "runtime_event" and step.get("agent_id") == "dsh" for step in target["trace"])
    if backend == "jiuwenswarm":
        return any(step.get("type") == "upstream_record" for step in target["trace"])
    return True


def scored_pilot(run, instance, *, backend):
    """Require a complete single-instance evaluation tied to its patch and source."""
    report = read_json(run / "reports" / "report.json")
    complete = [evaluation for evaluation in report["evaluations"] if evaluation["complete"]]
    if len(complete) != 1:
        raise ValueError("Reference run must have exactly one complete evaluation")
    evaluation = complete[0]
    (target_file,) = (run / "run" / "agent-outputs").glob("*.json")
    (grade_file,) = (run / "run" / "swebench-grades").glob("*.json")
    target = read_json(target_file)
    grade = read_json(grade_file)
    task_id = instance["instance_id"]
    if not _matching_pilot(evaluation, target, grade, task_id, backend):
        raise ValueError("Pilot evaluation, Harness output and grade must agree")
    dataset = json.dumps([instance], sort_keys=True, allow_nan=False).encode("utf-8")
    dataset_digest = sha256(dataset).hexdigest()
    grading_identity = scoring_identity(
        prediction(task_id, target["model_patch"]),
        dataset_digest=dataset_digest,
        evaluator_id=f"swebench:{EVALUATOR_VERSION}",
    )
    if grade["scoring_identity"] != grading_identity:
        raise ValueError("Reference grade was produced for a different input or patch")
    events = list(tool_events(target["trace"]))
    if backend == "dsh" and not events:
        raise ValueError("Reference run lacks observable tool events")
    return dict(
        run_id=report["run_id"],
        evaluation_id=evaluation["evaluation_id"],
        snapshot_id=target["snapshot_id"],
        items=[
            dict(
                task_id=task_id,
                content_id=target["content_id"],
                repetition=target["repetition"],
                resolved=grade["resolved"],
                events=events,
            )
        ],
        provenance=dict(
            base_commit=instance["base_commit"],
            instance_sha256=dataset_digest,
            scoring_identity=grading_identity,
            scorer_run_id=grade["run_id"],
            patch_sha256=sha256(target["model_patch"].encode("utf-8")).hexdigest(),
            trace_artifact=str(target_file.relative_to(run).as_posix()),
            trace_artifact_sha256=sha256(target_file.read_bytes()).hexdigest(),
            grade_artifact=str(grade_file.relative_to(run).as_posix()),
            grade_artifact_sha256=sha256(grade_file.read_bytes()).hexdigest(),
            usage=target.get("usage", {}),
            models=sorted(
                {
                    step["model"]
                    for step in target["trace"]
                    if step.get("type") == "model_usage" and isinstance(step.get("model"), str)
                }
            ),
            request_max_tokens=target.get("request_max_tokens"),
            max_calls=next(
                (step.get("max_calls") for step in target["trace"] if step.get("type") == "trusted_model_gateway"),
                None,
            ),
            solver_stop=next(workspace_stop_reasons(target["trace"]), "completed"),
        ),
    )


def compare_pilots(jiuwen, dsh):
    (left,) = jiuwen["items"]
    (right,) = dsh["items"]
    keys = ("task_id", "content_id", "repetition")
    identity = {key: left[key] for key in keys}
    if identity != {key: right[key] for key in keys}:
        raise ValueError("SWE-bench pilots describe different task invocations")
    for key in ("base_commit", "instance_sha256"):
        if jiuwen["provenance"][key] != dsh["provenance"][key]:
            raise ValueError("SWE-bench pilots describe different source instances")

    def summarize(item):
        calls = Counter(
            event.get("tool_name", event.get("name", "unknown"))
            for event in item["events"]
            if event["event"] in ("tool/call", "chat.tool_call")
        )
        results = Counter(
            "unknown" if "ok" not in event else "ok" if event["ok"] else "error"
            for event in item["events"]
            if event["event"] in ("tool/result", "chat.tool_result")
        )
        return dict(resolved=item["resolved"], tool_calls=dict(calls), tool_results=dict(results))

    return dict(
        identity=identity,
        jiuwenswarm=jiuwen,
        dsh=dsh,
        summary=dict(jiuwenswarm=summarize(left), dsh=summarize(right)),
    )


def paired_config(component, reference):
    """Retain the autonomous comparison settings and replace only diagnosis."""
    from corsi.contracts.methods import infer_strategy

    config = deepcopy(component)
    if (
        experiment_name(config["evaluation"]["benchmark"]) != "swebench"
        or config["target"]["backend"] != "jiuwenswarm"
        or infer_strategy(config.get("orchestrator")) != "component_rca"
    ):
        raise ValueError("Expected the matched JiuwenSwarm SWE-bench component experiment")
    diagnose = config["orchestrator"]["operators"]["diagnose"]
    if (diagnose.get("module"), diagnose.get("name")) != (
        "corsi.orchestration.operator.diagnose.component_rca",
        "ComponentDiagnose",
    ):
        raise ValueError("Expected the autonomous ComponentDiagnose binding")
    config["name"] += "-paired"
    diagnose.update(
        module="corsi.algorithm.ahe.swebench.operators.diagnose.paired_component_rca",
        name="PairedComponentDiagnose",
    )
    diagnose["config"]["reference"] = {
        key: reference[key] for key in ("run_id", "snapshot_id", "evaluation_id", "items")
    }
    return config


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", type=Path, required=True)
    parser.add_argument("--instance", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--jiuwenswarm-run", type=Path, required=True)
    parser.add_argument("--comparison", type=Path, required=True)
    parser.add_argument("--component-config", type=Path)
    parser.add_argument("--paired-config", type=Path)
    args = parser.parse_args()
    if bool(args.component_config) != bool(args.paired_config):
        parser.error("--component-config and --paired-config must be supplied together")
    instance = read_json(args.instance)
    reference = scored_pilot(args.run, instance, backend="dsh")
    jiuwen = scored_pilot(args.jiuwenswarm_run, instance, backend="jiuwenswarm")
    comparison = compare_pilots(jiuwen, reference)
    for path, data in ((args.output, reference), (args.comparison, comparison)):
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if args.component_config:
        import yaml

        config = paired_config(yaml.safe_load(args.component_config.read_bytes()), reference)
        args.paired_config.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")


if __name__ == "__main__":
    main()
