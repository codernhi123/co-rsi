# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""One report-only Agent compares all selected parent workspaces and feedback."""

import json
from dataclasses import replace

from corsi.contracts.models import DiagnosisReport, ScopeView
from corsi.contracts.validation import InvalidOperatorOutput
from corsi.orchestration.operator.diagnose.artifact import ArtifactAgentDiagnoser


class JointArtifactAgentDiagnoser(ArtifactAgentDiagnoser):
    joint_parents = True
    provided_plan_formats = ("joint-diagnosis-v1",)

    def platform_instructions(self):
        return super().platform_instructions() + (
            "JOINT DIAGNOSIS: this is ONE comparison across ALL selected parent slots. "
            "Read joint-context/manifest.json, each parent's source and task files under "
            "joint-context/parents/<slot>/, their public feedback and "
            "the committed evolution tree. "
            "Shared identical context/ task and knowledge files remain at WORKSPACE/context/ once; "
            "each parent inherits that shared context and supplies any differing files in "
            "its own directory. "
            "Compare existing mechanisms, bottlenecks, score trends, "
            "risks and previous exploration. "
            "Then assign one complementary concrete direction and verification plan "
            "to EACH assigned slot; "
            "do not choose new parents. "
            "Repeated parents require distinct mechanisms/configurations. "
            "Write only .diagnosis/REPORT.md as strict JSON (no Markdown fence): "
            '{"format":"joint-diagnosis-v1","comparison":"cross-parent analysis",'
            '"directions":[{"branch_slot":0,"parent_snapshot_id":"assigned ID",'
            '"direction":"concrete mechanism","rationale":"why this parent and why complementary",'
            '"verification_plan":"compile, correctness and relevant public checks"}]}. '
            "All text fields are required, and every slot must appear exactly once.\n\n"
            "If STAGE INPUTS contains diagnosis_repair, "
            "inspect its validation_error and previous_delivery. "
            "Correct and resubmit the entire joint JSON; there is only one repair round.\n\n"
        )

    def diagnose(self, parent, rollout, ctx):
        branches = ctx.inputs.get("joint_branches")
        views = ctx.inputs.get("joint_parent_views")
        if not branches or not isinstance(views, tuple) or not views:
            raise InvalidOperatorOutput("Joint diagnosis requires all parent Scope views and public feedback")
        if any(p == "joint-context" or p.startswith("joint-context/") for p in parent.files):
            raise InvalidOperatorOutput("Source conflicts with reserved joint diagnosis context")
        files = dict(parent.files)
        metadata = []
        for index, branch in enumerate(branches):
            view_index = branch.get("view_index", index)
            if type(view_index) is not int or not 0 <= view_index < len(views):
                raise InvalidOperatorOutput("Joint parent view index is invalid")
            view = views[view_index]
            if view.snapshot_id != branch["parent"]:
                raise InvalidOperatorOutput("Joint parent view does not match its assigned slot")
            prefix = f"joint-context/parents/{branch['branch_slot']}/"
            files.update({prefix + name: raw for name, raw in view.files.items()})
            metadata.append(dict(branch, source_prefix=prefix, shared_context_prefix="context/"))
        inputs = {k: v for k, v in ctx.inputs.items() if k != "joint_parent_views"}
        files["joint-context/manifest.json"] = json.dumps(
            dict(branches=metadata, evolution_tree=inputs.get("evolution_tree")), ensure_ascii=False
        ).encode()
        return super().diagnose(ScopeView(parent.snapshot_id, files), rollout, replace(ctx, inputs=inputs))

    @staticmethod
    def parse_report(text, parent, rollout, ctx):
        # Preserve the submitted text even when validation rejects it. Structural
        # validation is performed by the scheduler before stage commit, allowing
        # one explicitly keyed repair without losing the first call's usage.
        ctx.record("joint-diagnosis-delivery", dict(text=text))
        try:
            plan = json.loads(text)
            report = DiagnosisReport(parent.snapshot_id, plan["comparison"], plan=json.dumps(plan, ensure_ascii=False))
        except (ValueError, KeyError, TypeError):
            return DiagnosisReport(parent.snapshot_id, "Invalid joint JSON delivery", plan=text)
        ctx.record("joint-diagnosis", plan)
        return report
