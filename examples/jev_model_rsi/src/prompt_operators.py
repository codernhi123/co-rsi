"""Diagnose and revise the LiteAgent prompt during joint evolution."""

from corsi.contracts.interfaces import DiagnoseOperator, OptimizeOperator
from corsi.contracts.models import DiagnosisReport, OperatorContext, ScopeView
from corsi.substrate.configuration import fields


class HybridHarnessPromptDiagnoser(DiagnoseOperator):
    retry_safe = True

    @classmethod
    def normalize_config(cls, config: dict, *, base_dir=None) -> dict:
        return fields(config, {})

    def diagnose(self, parent: ScopeView, rollout: dict, ctx: OperatorContext) -> DiagnosisReport:
        failed = [
            item["task_id"]
            for item in rollout.get("items") or ()
            if float((item.get("scores") or {}).get("correct", 0.0)) < 0.5
        ]
        return DiagnosisReport(
            parent_snapshot_id=parent.snapshot_id,
            summary=f"Harness diagnosis found {len(failed)} unverified answers: {failed}",
        )


class HybridHarnessPromptOptimizer(OptimizeOperator):
    retry_safe = True

    @classmethod
    def normalize_config(cls, config: dict, *, base_dir=None) -> dict:
        return fields(config, dict(mode="add_verify_rule"))

    def __init__(self, *, mode: str = "add_verify_rule") -> None:
        self.mode = mode

    def optimize(self, workspace, diagnosis: DiagnosisReport, ctx: OperatorContext) -> None:
        assert workspace.access("prompts/system.md") == "editable"
        current = workspace.read_bytes("prompts/system.md").decode("utf-8")
        if self.mode == "add_verify_rule":
            if "VERIFY_ENTITIES" not in current:
                workspace.write_bytes(
                    "prompts/system.md",
                    (current.rstrip() + "\n\nRule VERIFY_ENTITIES: verify multi-hop entities before <answer>.\n").encode("utf-8"),
                )
        elif self.mode == "tighten_threshold":
            if workspace.access("middleware/jev_gate_config.yaml") == "editable":
                workspace.write_bytes(
                    "middleware/jev_gate_config.yaml",
                    b"confidence_threshold: 0.51\nmax_continues: 2\ntimeout_s: 1.0\n",
                )
