# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Turn selected-parent Train evidence into a component diagnosis."""

import json
from copy import deepcopy
from types import SimpleNamespace

from corsi.contracts.interfaces import DiagnoseOperator
from corsi.orchestration.operator.diagnose.prompt_templates import NATIVE_COMPONENT_REFERENCES_FORMAT
from corsi.orchestration.operator.diagnose.structured_rca_diagnoser import StructuredRCADiagnoser
from corsi.orchestration.operator.shared.component_strategy import _Config
from corsi.orchestration.operator.shared.evidence import bounded_evidence
from corsi.orchestration.worker_capability import WorkerText


class _ComponentText(WorkerText):
    def __init__(self, ctx, diagnosis_components=None, patch_envelope=False):
        super().__init__(ctx)
        self.diagnosis_components = diagnosis_components
        self.patch_envelope = patch_envelope

    async def invoke(self, *, messages, system_prompt_suffix="", effective_input_artifact=None):
        if self.diagnosis_components is not None:
            messages = deepcopy(messages)
            messages[0]["content"] += NATIVE_COMPONENT_REFERENCES_FORMAT.format(
                component_names=json.dumps(sorted(self.diagnosis_components)),
            )
        response = await super().invoke(
            messages=messages,
            system_prompt_suffix=system_prompt_suffix,
            effective_input_artifact=effective_input_artifact,
        )
        content = response.content
        if self.patch_envelope:
            stripped = content.strip()
            if stripped.startswith(("```json\n", "```\n")) and stripped.endswith("\n```"):
                from corsi.orchestration.operator.optimize.skill_patch import document

                content = json.dumps(document(stripped), ensure_ascii=False)
                self.ctx.record("patch-envelope", dict(kind="complete_json_fence"))
        return SimpleNamespace(content=content)


def _context(ctx, diagnosis_components=None, patch_envelope=False):
    if ctx.llm is None or ctx.record is None:
        raise ValueError("Component evolution requires bound model and artifact capabilities")
    # A can consume sanitized attempt history. This scene deliberately supplies
    # only current Train evidence, without Gate-derived attempt feedback.
    return SimpleNamespace(
        llm=_ComponentText(ctx, diagnosis_components, patch_envelope),
        record=ctx.record,
        config=ctx.config,
        state=getattr(ctx, "state", None),
    )


def _train(rollout, limit):
    items = []
    for item in rollout["items"]:
        outputs = []
        for call in item.get("calls", []):
            result = call.get("result") or call.get("failure_facts", {})
            output = result.get("output", {}) if isinstance(result, dict) else {}
            if call.get("stage") == "execute" and isinstance(output, dict):
                evidence = {key: output.get(key) for key in ("task_prompt", "answer", "error")}
                if output.get("trace"):
                    evidence["trace"] = output["trace"]
                outputs.append(evidence)
        # Reserve text space for every task before inspecting a potentially huge
        # trace. Metadata and scores remain exact, as in the original projection.
        task_budget = limit // max(1, len(rollout["items"]))
        for output in outputs:
            remaining = task_budget // max(1, len(outputs))
            keys = list(output)
            for index, key in enumerate(keys):
                value = output[key]
                if value is None:
                    continue
                share = remaining // max(1, len(keys) - index)
                if key == "trace":
                    text = bounded_evidence(value, max(1, share), marker="[Train evidence truncated]")
                    output[key] = text
                elif isinstance(value, str):
                    text = value[:share]
                    output[key] = text if text == value else text + "\n[Train evidence truncated]"
                else:
                    text = json.dumps(value, ensure_ascii=False)
                remaining -= min(remaining, len(text))
        items.append(
            dict(
                task_id=item["task_id"],
                status=item["status"],
                scores=deepcopy(item["scores"]),
                outputs=outputs,
            )
        )
    return dict(split="train", snapshot_id=rollout["snapshot_id"], items=items)


class ComponentDiagnose(_Config, DiagnoseOperator):
    implementation_dependencies = (bounded_evidence,)

    def diagnose(self, parent, rollout, ctx):
        if rollout["split"] != "train" or rollout["snapshot_id"] != parent.snapshot_id:
            raise ValueError("Component diagnosis requires selected-parent Train evidence")
        mapping = self.mapping(parent.files)
        ctx.record("component-map", dict(parent=parent.snapshot_id, components=mapping))
        return StructuredRCADiagnoser(mapping).diagnose(
            parent, _train(rollout, self.policy["max_evidence_chars"]), _context(ctx, mapping)
        )
