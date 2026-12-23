# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Compare component Train evidence with a scored external Harness reference."""

from copy import deepcopy

from corsi.orchestration.operator.diagnose.component_rca import ComponentDiagnose, _context, _train
from corsi.orchestration.operator.diagnose.structured_rca_diagnoser import StructuredRCADiagnoser
from corsi.orchestration.operator.shared.evidence import bounded_evidence


class PairedComponentDiagnose(ComponentDiagnose):
    """Compare Train observations against a frozen, scored reference Harness run."""

    implementation_dependencies = (ComponentDiagnose, bounded_evidence)

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        value = dict(config)
        reference = value.pop("reference", None)
        if not isinstance(reference, dict) or set(reference) != {"run_id", "snapshot_id", "evaluation_id", "items"}:
            raise ValueError("Expected a frozen paired Harness reference")
        for key in ("run_id", "snapshot_id", "evaluation_id"):
            if not isinstance(reference[key], str) or not reference[key].strip():
                raise ValueError("Missing paired Harness reference identity: " + key)
        items = reference["items"]
        if not isinstance(items, list) or not items:
            raise ValueError("Expected scored paired Harness reference items")
        seen = set()
        for item in items:
            invalid_item = "Invalid scored paired Harness reference item"
            fields = {"task_id", "content_id", "repetition", "resolved", "events"}
            if not isinstance(item, dict) or set(item) != fields:
                raise ValueError(invalid_item)
            valid_ids = all(isinstance(item[key], str) and item[key] for key in ("task_id", "content_id"))
            repetition, resolved, events = item["repetition"], item["resolved"], item["events"]
            if not valid_ids or type(repetition) is not int or repetition < 0:
                raise ValueError(invalid_item)
            if type(resolved) not in (float, int) or resolved not in (0, 1):
                raise ValueError(invalid_item)
            if not isinstance(events, list) or not events or not all(isinstance(event, dict) for event in events):
                raise ValueError(invalid_item)
            identity = (item["task_id"], repetition)
            if identity in seen:
                raise ValueError("Duplicate paired Harness reference item")
            seen.add(identity)
        return dict(super().normalize_config(value, base_dir=base_dir), reference=deepcopy(reference))

    def __init__(self, **config):
        super().__init__(**config)
        self.reference = deepcopy(config["reference"])

    def diagnose(self, parent, rollout, ctx):
        if rollout["split"] != "train" or rollout["snapshot_id"] != parent.snapshot_id:
            raise ValueError("Paired diagnosis requires selected-parent Train evidence")
        mapping = self.mapping(parent.files)
        ctx.record("component-map", dict(parent=parent.snapshot_id, components=mapping))
        return StructuredRCADiagnoser(mapping).diagnose(
            parent, self.training_evidence(rollout, ctx), _context(ctx, mapping)
        )

    def training_evidence(self, rollout, ctx):
        limit = self.policy["max_evidence_chars"]
        evidence = _train(rollout, max(1, limit // 2))
        task_content = dict(rollout["conditions"]["tasks"])
        references = {(item["task_id"], item["repetition"]): item for item in self.reference["items"]}
        selected = []
        for item in rollout["items"]:
            identity = (item["task_id"], item["repetition"])
            reference = references.get(identity)
            if reference is None or reference["content_id"] != task_content.get(item["task_id"]):
                raise ValueError("Missing or mismatched reference for Train item " + item["task_id"])
            selected.append(reference)
        source = {key: self.reference[key] for key in ("run_id", "snapshot_id", "evaluation_id")}
        ctx.record(
            "paired-reference",
            dict(
                source,
                items=[
                    {key: item[key] for key in ("task_id", "content_id", "repetition", "resolved")} for item in selected
                ],
            ),
        )
        evidence["paired_reference"] = dict(
            source,
            instruction=(
                "Compare observed tool actions with the selected parent's Train observations. "
                "Use the recorded resolved outcome to qualify conclusions. "
                "Derive transferable guidance for the system instruction without task-specific fixes."
            ),
            items=[
                dict(
                    item,
                    events=bounded_evidence(
                        item["events"],
                        max(1, limit // (2 * len(selected))),
                        marker="[Reference events truncated]",
                    ),
                )
                for item in selected
            ],
        )
        return evidence
