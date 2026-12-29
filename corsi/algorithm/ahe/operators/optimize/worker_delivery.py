# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Shared prompt and candidate delivery for managed AHE Worker editors."""

import json

from corsi.algorithm.ahe.operators.optimize.ahe_agentic_mutator import (
    ManifestError,
    parse_manifest,
    record_decline,
)
from corsi.algorithm.ahe.operators.optimize.prompt_templates import (
    AHE_MANIFEST_INSTRUCTIONS,
    NATIVE_AHE_TASK,
    WORKSPACE_MANIFEST_INSTRUCTIONS,
)
from corsi.algorithm.ahe.operators.optimize.workspace_policy import DEFAULT_DIAGNOSIS_CHARS, workspace_limits
from corsi.contracts.models import to_plain_data
from corsi.contracts.validation import InvalidOperatorOutput
from corsi.orchestration.operator.optimize.agentic_mutator import PLATFORM_DELIVERY_RULES
from corsi.orchestration.operator.shared.evidence import bounded_evidence
from corsi.substrate.configuration import fields, integer


def normalize_editor_config(config):
    config = dict(config)
    workspace_rounds = config.pop("workspace_rounds", None)
    workspace_diagnosis_chars = config.pop("workspace_diagnosis_chars", None)
    limits = config.pop("workspace_limits", None)
    value = fields(config, {}, ("objective", "optimization_object"))
    if value["optimization_object"] != dict(kind="harness"):
        raise ValueError("AHE editor requires a harness object")
    if not isinstance(value["objective"], str) or not value["objective"].strip():
        raise ValueError("AHE editor requires an objective")
    if workspace_rounds is not None:
        integer(workspace_rounds, "workspace_rounds", 1)
        value["workspace_rounds"] = workspace_rounds
        if workspace_diagnosis_chars is None:
            workspace_diagnosis_chars = DEFAULT_DIAGNOSIS_CHARS
        value["workspace_diagnosis_chars"] = integer(workspace_diagnosis_chars, "workspace_diagnosis_chars", 1)
        value["workspace_limits"] = workspace_limits(limits)
    elif workspace_diagnosis_chars is not None or limits is not None:
        raise ValueError("Workspace limits require workspace_rounds")
    return value


def editor_scope(ctx):
    if ctx.llm is None or ctx.record is None:
        raise ValueError("AHE editor requires metered model and artifact capabilities")
    return json.loads(ctx.config["scope"])


def worker_diagnosis_text(config, diagnosis):
    diagnosis_data = to_plain_data(diagnosis)
    if "workspace_rounds" not in config:
        return json.dumps(diagnosis_data, ensure_ascii=False)
    limit = config.get("workspace_diagnosis_chars", DEFAULT_DIAGNOSIS_CHARS)
    try:
        summary = json.loads(diagnosis.summary)
    except ValueError:
        summary = diagnosis.summary
    diagnosis_data["summary"] = summary
    return bounded_evidence(diagnosis_data, limit)


def worker_edit_prompt(config, diagnosis, scope, *, manifest_guidance="", diagnosis_text=None):
    rounds = config.get("workspace_rounds")
    instructions = WORKSPACE_MANIFEST_INSTRUCTIONS if rounds is not None else AHE_MANIFEST_INSTRUCTIONS.strip()
    if diagnosis_text is None:
        diagnosis_text = worker_diagnosis_text(config, diagnosis)
    return NATIVE_AHE_TASK.format(
        platform_rules=PLATFORM_DELIVERY_RULES,
        objective=config["objective"],
        editable_paths=json.dumps(list(scope["editable_globs"]), ensure_ascii=False),
        readonly_paths=json.dumps(scope.get("readonly_globs", []), ensure_ascii=False),
        diagnosis=diagnosis_text,
        manifest_instructions=instructions + manifest_guidance,
    )


def publish_edit(candidate, ctx, output, changes, *, manifest_parser=parse_manifest, workspace_rounds=None):
    if output is None:
        # The managed workspace loop already recorded a rejected manifest.
        return
    changed = sorted(changes)
    if any(candidate.access(path) != "editable" for path in changed):
        raise InvalidOperatorOutput("AHE editor changed a non-editable file")
    if not changed:
        record_decline(
            ctx, problem="the harness was left unchanged",
            attempt_reason=_no_edit_reason(output, workspace_rounds, manifest_parser),
        )
        return
    try:
        manifest = manifest_parser(output)
    except ManifestError as exc:
        record_decline(ctx, problem=str(exc))
        return
    for path in changed:
        if changes[path] is not None:
            candidate.write_bytes(path, changes[path])
        else:
            candidate.delete(path)
    ctx.record("ahe-manifest", manifest)


def _no_edit_reason(output, workspace_rounds, manifest_parser):
    # Workspace editing returns an empty reply only after exhausting its turn limit.
    if workspace_rounds is not None and not output:
        return f"The workspace editor reached its {workspace_rounds}-turn limit without an accepted final manifest."
    try:
        manifest = manifest_parser(output)
    except ManifestError as exc:
        return f"The editor delivered no changes and an invalid manifest ({exc})."
    if manifest["changes"]:
        return "The manifest declared edits and the delivered diff was empty."
    rationale = " ".join(manifest["targeted_fix"].split())[:240]
    rationale = rationale.encode("utf-8", errors="replace").decode("utf-8")
    return f"The editor declared no changes. {rationale}"
