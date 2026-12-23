# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Check SWE-bench edit hypotheses against the Train evidence supplied to Optimize."""

from corsi.algorithm.ahe.operators.optimize.ahe_agentic_mutator import ManifestError
from corsi.algorithm.ahe.swebench.operators.diagnose.trace_evidence import TRACE_SIDES
from corsi.algorithm.ahe.swebench.trace import FULL_FILE_READ_REQUIRED
from corsi.harness.jiuwenswarm.task_policy import WORKSPACE_TOOLS

_REFERENCE_FIELDS = ("task_id", "repetition", "side", "trace_index", "phase")
_METRICS = {
    "first_successful_write": "increase",
    "nonempty_patch": "increase",
    "write_rejections": "decrease",
    "full_read_write_rejections": "decrease",
    "turn_limit": "decrease",
}


def _object(value):
    return value if isinstance(value, dict) else {}


def _rows(value):
    # The general evidence budget can replace individual fields with null.
    return (row for row in value if isinstance(row, dict)) if isinstance(value, list) else ()


def _observations(diagnosis):
    summary = _object(_object(diagnosis).get("summary"))
    rollouts = _object(summary.get("rollouts"))
    events = {}
    for task, rollout in rollouts.items():
        for pair in _rows(_object(rollout).get("trace_pairs")):
            repetition = pair.get("repetition")
            if type(repetition) is not int or not all(isinstance(pair.get(side), dict) for side in TRACE_SIDES[:2]):
                continue
            for side in TRACE_SIDES:
                evidence = _object(pair.get(side))
                for event in _rows(evidence.get("events")):
                    index, phase = event.get("trace_index"), event.get("phase")
                    if type(index) is int and phase in ("call", "result"):
                        events[task, repetition, side, index, phase] = (event, evidence)
    return events


def _reference_key(reference):
    if _object(reference).keys() != {*_REFERENCE_FIELDS, "observed"}:
        raise ManifestError("Each trace reference requires a paired Train event and an observed action or tool")
    named = all(isinstance(reference[key], str) for key in ("task_id", "side", "phase"))
    indexed = all(type(reference[key]) is int for key in ("repetition", "trace_index"))
    if not named or not indexed or not _object(reference["observed"]).keys() & {"action", "tool"}:
        raise ManifestError("Each trace reference requires a paired Train event and an observed action or tool")
    return tuple(reference[key] for key in _REFERENCE_FIELDS)


def _baseline(metric, event, evidence):
    behavior = _object(evidence.get("behavior"))
    if event.get("tool") not in WORKSPACE_TOOLS:
        return None
    if metric == "nonempty_patch":
        empty = evidence.get("patch_empty")
        return not empty if isinstance(empty, bool) else None
    if metric == "first_successful_write":
        if type(behavior.get("write_rejections")) is int and "first_successful_write" in behavior:
            return behavior["first_successful_write"] is not None
        return None
    if metric in ("full_read_write_rejections", "write_rejections"):
        if event.get("tool") not in ("write_file", "edit_file") or event.get("ok") is not False:
            return None
        if metric == "full_read_write_rejections" and event.get("failure_reason") != FULL_FILE_READ_REQUIRED:
            return None
        count = behavior.get(metric)
        return count if type(count) is int else None
    value = behavior.get("turn_limit")
    return value if isinstance(value, bool) else None


def _trace_behavior(raw, events):
    references = raw.get("trace_references")
    if not isinstance(references, list) or not references:
        raise ManifestError("Each change requires at least one retained paired Train trace reference")
    target = _object(raw.get("target_behavior"))
    metric, tools, mechanism = target.get("metric"), target.get("tools"), target.get("mechanism")
    known_metric = isinstance(metric, str) and metric in _METRICS
    valid_mechanism = isinstance(mechanism, str) and mechanism.strip()
    if target.keys() != {"metric", "tools", "mechanism"} or not known_metric or not valid_mechanism:
        raise ManifestError("Each change requires a supported Target behavior metric, frozen tools and mechanism")
    frozen_tools = isinstance(tools, list) and tools and all(tool in WORKSPACE_TOOLS for tool in tools)
    writers = {"write_file"} if metric == "full_read_write_rejections" else {"write_file", "edit_file"}
    requires_missing_write = metric != "turn_limit" and not (frozen_tools and writers.intersection(tools))
    if not frozen_tools or len(set(tools)) != len(tools) or requires_missing_write:
        raise ManifestError("Each change requires a supported Target behavior metric, frozen tools and mechanism")

    cited, baselines = set(), {}
    for reference in references:
        key = _reference_key(reference)
        if key in cited or key not in events:
            raise ManifestError(f"Trace reference must identify a distinct retained Train event at {key}")
        cited.add(key)
        event, evidence = events[key]
        if any(
            name not in event or type(event[name]) is not type(value) or event[name] != value
            for name, value in reference["observed"].items()
        ):
            raise ManifestError(f"Trace observation does not match the evidence supplied to Optimize at {key}")
        if key[2] == "jiuwenswarm":
            baseline = _baseline(metric, event, evidence)
            if baseline is not None and bool(baseline) == (_METRICS[metric] == "decrease"):
                baselines[key[:2]] = baseline
    if not baselines:
        raise ManifestError("Target behavior requires a current JiuwenSwarm Train observation showing room to improve")
    return dict(
        trace_references=references,
        target_behavior=dict(
            metric=metric,
            direction=_METRICS[metric],
            tools=tools,
            mechanism=mechanism.strip(),
            baselines=[
                dict(task_id=task, repetition=repetition, value=value)
                for (task, repetition), value in sorted(baselines.items())
            ],
        ),
    )


def ground_changes(manifest, raw, diagnosis, changed_paths):
    """Attach validated evidence to the exact files that would be published."""
    declared = [change["path"] for change in manifest["changes"]]
    if sorted(declared) != sorted(changed_paths):
        raise ManifestError("Trace evidence must cover each path in the actual candidate diff exactly once")
    if not declared:
        return
    events = _observations(diagnosis)
    for change, raw_change in zip(manifest["changes"], raw["changes"], strict=True):
        change.update(_trace_behavior(raw_change, events))
