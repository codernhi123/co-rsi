# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Agent selection of a diverse frontier using substrate-owned tree evidence."""

import json

from corsi.contracts.interfaces import SelectOperator
from corsi.contracts.models import DiagnosisReport, ParentSelection, to_plain_data
from corsi.contracts.validation import InvalidOperatorOutput, validate_selection
from corsi.orchestration.operator._agent_workspace import _AgentWorkspaceOperator
from corsi.orchestration.operator._artifact_task import TaskAgentIsolation
from corsi.orchestration.operator.diagnose.agentic_diagnoser import _DiagnosisWorkspace


class AgentTreeSelector(TaskAgentIsolation, _AgentWorkspaceOperator, SelectOperator):
    execution_mode = "subprocess"
    session_scope = None

    multiple_parents = True

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        from corsi.substrate.configuration import integer

        config = dict(config)
        count = config.pop("count", 4)
        integer(count, "count", 1)
        return dict(super().normalize_config(config, base_dir=base_dir), count=count)

    def __init__(self, count=4, **config):
        super().__init__(**config)
        self.count = count

    def platform_instructions(self):
        return (
            "Select promising parents from the supplied eligible versions using the evolution "
            "tree. "
            "Balance formal score and score trend, depth, branch breadth, visits and failed "
            "children. "
            "Explain potential and diversity; do not simply choose the highest score repeatedly. "
            "Down-rank stagnating parents and lineages: repeated completed exploration rounds "
            "or many "
            "independent children without meaningful formal-score improvement should reduce "
            "priority, "
            "even when the parent still has the highest absolute score. Use the configured metric "
            "direction and comparable complete evaluations; distinguish noise from improvement. "
            "Judge stagnation by unsuccessful exploration history, not elapsed wall time or "
            "tree depth "
            "alone. A retained/correct child is not automatically a performance improvement. "
            "Explain the observed round/child outcomes, explored directions, remaining uncertainty "
            "and the reason for the priority reduction; do not invent a stagnation duration, score "
            "threshold or trend when the tree does not provide it. Missing scores, infrastructure "
            "failures and a bootstrap root with no children are not evidence of a performance "
            "plateau. "
            "Prefer less-explored or recently improving alternative parents for discretionary "
            "slots. "
            "Stagnation is a soft penalty, not permanent exclusion: a genuinely new mechanism, new "
            "evidence or insufficient eligible parents can justify revisiting it, with an "
            "explicit reason. "
            "Use distinct parents when enough exist; otherwise cover the eligible pool before "
            "repeats. "
            "When pool coverage requires a stagnating parent, keep the required coverage "
            "but reduce "
            "its extra repeated slots in favor of more promising parents; if it is the sole "
            "parent, "
            "reuse it with independent directions rather than pretending alternatives exist. "
            "Do not implement, build, test, access verification hosts or change any input. "
            "Write only .diagnosis/REPORT.md as strict JSON: "
            '{"parents":[{"snapshot_id":"eligible ID","reason":"evidence-based potential"}]}. '
            f"Return exactly {self.count} ordered entries, then exit.\n\n"
        )

    def run(self, request, ctx):
        versions = getattr(request, "versions", None)
        if versions is None:
            versions = tuple(ctx.state.records(tiers=("retained",))) if ctx.state is not None else ()
        history = getattr(request, "history", ())
        tree = getattr(request, "evolution_tree", None)
        return self.select(versions, history, ctx, evolution_tree=tree)

    def select(self, versions, history, ctx, *, evolution_tree=None):
        if not versions or evolution_tree is None:
            raise InvalidOperatorOutput("Tree selection requires eligible versions and the public evolution tree")
        evidence = dict(
            versions=[to_plain_data(v) for v in versions],
            direction=ctx.config.get("direction"),
            evolution_tree=evolution_tree,
        )
        parent = type(
            "SelectionInput",
            (),
            {"files": {"context/evolution-tree.json": json.dumps(evidence, ensure_ascii=False).encode()}},
        )()
        workspace = _DiagnosisWorkspace(parent)
        diagnosis = DiagnosisReport(
            versions[0].snapshot_id, "Select a diverse frontier; do not diagnose implementations."
        )
        self.run_workspace(workspace, diagnosis, ctx, evolution_tree=evolution_tree)
        try:
            raw = json.loads(workspace.files[workspace.report_path].decode("utf-8"))
            if set(raw) != {"parents"} or any(set(r) != {"snapshot_id", "reason"} for r in raw["parents"]):
                raise ValueError("Unexpected selection fields")
            result = ParentSelection(
                tuple(r["snapshot_id"] for r in raw["parents"]), tuple(r["reason"] for r in raw["parents"])
            )
        except (ValueError, TypeError, KeyError) as exc:
            raise InvalidOperatorOutput("Selection Agent must deliver the declared JSON schema") from exc
        validate_selection(result, versions, count=self.count)
        ctx.record(
            "parent-selection",
            dict(tree_revision=evolution_tree["revision"], selection=to_plain_data(result)),
        )
        return result
