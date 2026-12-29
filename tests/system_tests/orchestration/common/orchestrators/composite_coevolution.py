"""Offline two-layer (Harness + Model) test fixtures for CompositeOrchestrator & ScopedRuntime."""

from __future__ import annotations

import json
from pathlib import Path

from corsi.contracts.benchmark import prepared_benchmark
from corsi.contracts.models import Decision, DiagnosisReport
from corsi.kernel.evaluation.evaluator import Task
from corsi.substrate.configuration import fields
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore


class HybridLayerTarget:
    """Evaluates candidate snapshots combining Harness (`prompts/system.md`) and Model (`model/checkpoint_ref.json`)."""

    metering = "none"
    execution_timeout = 10
    retry_safe = True

    @classmethod
    def normalize_config(cls, config, *, base_dir=None):
        return fields(config, {})

    @classmethod
    def from_runtime(cls, config, runtime):
        return cls(runtime["directory"])

    def __init__(self, directory: str):
        self.directory = Path(directory)

    def execute(self, snapshot_id: str, task: Task, *, timeout: float):
        store = SnapshotStore(self.directory, FileRules(lambda _: True, "all"), create=False)
        snap = store.load(snapshot_id)
        prompt = snap.files["prompts/system.md"].content.decode("utf-8")
        model_ref = json.loads(snap.files["model/checkpoint_ref.json"].content.decode("utf-8"))
        level = int(model_ref.get("level", 0))

        has_search = "structured_search" in prompt
        has_pruned = "pruned_concise" in prompt
        has_model = level >= 1

        kind = task.public_input["kind"]
        if kind == "harness_heavy":
            score = 0.7 if has_search else 0.0
            if has_search and has_model:
                score = 1.0
        else:
            score = 0.7 if has_model else 0.0
            if has_search and has_model:
                score = 1.0

        tokens = 200.0
        if has_search and not has_pruned:
            tokens = 240.0
        elif has_search and has_model and has_pruned:
            tokens = 100.0

        return dict(
            status="completed",
            elapsed=0.01,
            output=dict(
                score=score,
                tokens=tokens,
                ece=0.05 if has_model else 0.18,
                interface_valid=1.0,
            ),
        )


class TwoLayerBenchmark:
    """Deterministic Train/Val/Test benchmark measuring both accuracy (`score`) and `tokens`."""

    no_model = True
    metering = "none"
    grading_timeout = 5
    retry_safe = True
    grader_id = "two-layer-co-evo:v1"
    runtime_id = "two-layer-runtime:v1"
    metrics = {
        "score": dict(unit="fraction", direction="maximize", aggregation="mean", zero_is_failure=False),
        "tokens": dict(unit="token", direction="minimize", aggregation="mean", zero_is_failure=False),
        "ece": dict(unit="fraction", direction="minimize", aggregation="mean", zero_is_failure=False),
        "interface_valid": dict(unit="fraction", direction="maximize", aggregation="mean", zero_is_failure=False),
    }
    failure_scores = {"score": 0.0, "tokens": 999.0, "ece": 1.0, "interface_valid": 0.0}

    @classmethod
    def resolve_config(cls, config, *, base_dir=None):
        return fields(config, {})

    @classmethod
    def prepare(cls, config, context):
        tasks = []
        for split in ("train", "val", "test"):
            for idx, kind in enumerate(("harness_heavy", "model_heavy")):
                tasks.append(
                    dict(
                        task_id=f"{split}-{idx}",
                        content_id=f"cid-{split}-{idx}",
                        split=split,
                        public_input=dict(kind=kind, prompt=f"Solve {split} {kind}"),
                    )
                )
        return prepared_benchmark(
            tasks=tasks,
            public_artifacts=[],
            private_artifacts=[],
            grader_id=cls.grader_id,
            runtime_id=cls.runtime_id,
            metrics=cls.metrics,
            failure_scores=cls.failure_scores,
            execution={},
            grading={},
        )

    @classmethod
    def create(cls, prepared, context):
        return cls()

    def grade(self, task: Task, output: dict, *, timeout: float):
        output = output["payload"]
        return dict(
            scores=dict(
                score=float(output["score"]),
                tokens=float(output["tokens"]),
                ece=float(output["ece"]),
                interface_valid=float(output["interface_valid"]),
            ),
            artifacts=[],
        )

    def aggregate(self, scores: list[dict]):
        n = max(1, len(scores))
        return {
            key: sum(float(row[key]) for row in scores) / n for key in ("score", "tokens", "ece", "interface_valid")
        }


class HarnessStageDiagnoser:
    retry_safe = True

    @classmethod
    def normalize_config(cls, config, *, base_dir=None):
        return fields(config, dict(tag="harness"))

    def __init__(self, tag: str = "harness"):
        self.tag = tag

    def diagnose(self, view, feedback, ctx):
        # Verify stage view exposes both Harness and readonly Model files, never no_access files.
        assert "prompts/system.md" in view.files
        assert "model/checkpoint_ref.json" in view.files
        assert "datasets/secret.txt" not in view.files
        summary = json.dumps(
            dict(
                stage_tag=self.tag,
                phase=ctx.config.get("composite_phase"),
                stage=ctx.config.get("composite_stage"),
                jev_ece=float(feedback["metrics"].get("ece", 0.0)),
            )
        )
        return DiagnosisReport(parent_snapshot_id=view.snapshot_id, summary=summary)


class HarnessStageOptimizer:
    retry_safe = True

    @classmethod
    def normalize_config(cls, config, *, base_dir=None):
        return fields(config, dict(behavior="add_search", log_file=None))

    def __init__(self, behavior: str = "add_search", log_file: str | None = None):
        self.behavior = behavior
        self.log_file = log_file

    def optimize(self, workspace, diagnosis, ctx):
        if self.log_file:
            with Path(self.log_file).open("a", encoding="utf-8") as fh:
                fh.write(f"harness_opt:{self.behavior}:{ctx.call_id}\n")

        assert workspace.access("prompts/system.md") == "editable"
        assert workspace.access("model/checkpoint_ref.json") == "readonly"
        model_data = json.loads(workspace.read_bytes("model/checkpoint_ref.json").decode("utf-8"))

        if self.behavior == "illegal_model_write":
            workspace.write_bytes("model/checkpoint_ref.json", b'{"level": 99}\n')
            return None

        current_prompt = workspace.read_bytes("prompts/system.md").decode("utf-8")
        if self.behavior == "stall":
            workspace.write_bytes(
                "prompts/system.md",
                (current_prompt + f"\n# cosmetic-{ctx.call_id}\n").encode("utf-8"),
            )
            return None

        if self.behavior == "align_prune":
            assert model_data.get("level", 0) >= 1
            workspace.write_bytes(
                "prompts/system.md",
                b"You use structured_search and pruned_concise rules.\n",
            )
            return None

        workspace.write_bytes(
            "prompts/system.md",
            b"You use structured_search with verbose defensive checks.\n",
        )
        return None


class ModelStageDiagnoser:
    retry_safe = True

    @classmethod
    def normalize_config(cls, config, *, base_dir=None):
        return fields(config, {})

    def __init__(self):
        pass

    def diagnose(self, view, feedback, ctx):
        assert ctx.config.get("composite_phase") == "model"
        assert "prompts/system.md" in view.files
        assert "model/checkpoint_ref.json" in view.files
        return DiagnosisReport(
            parent_snapshot_id=view.snapshot_id,
            summary=json.dumps({"stage_tag": "model", "jev_ece": float(feedback["metrics"].get("ece", 0.0))}),
        )


class ModelStageOptimizer:
    retry_safe = True

    @classmethod
    def normalize_config(cls, config, *, base_dir=None):
        return fields(config, dict(require_harness_handoff=False, log_file=None))

    def __init__(self, require_harness_handoff: bool = False, log_file: str | None = None):
        self.require_harness_handoff = require_harness_handoff
        self.log_file = log_file

    def optimize(self, workspace, diagnosis, ctx):
        if self.log_file:
            with Path(self.log_file).open("a", encoding="utf-8") as fh:
                fh.write(f"model_opt:{ctx.call_id}\n")

        assert workspace.access("model/checkpoint_ref.json") == "editable"
        assert workspace.access("prompts/system.md") == "readonly"
        prompt_text = workspace.read_bytes("prompts/system.md").decode("utf-8")
        if self.require_harness_handoff:
            assert "structured_search" in prompt_text, "Expected Snapshot Handoff from Stage-H"

        workspace.write_bytes(
            "model/checkpoint_ref.json",
            json.dumps(
                {"level": 1, "aligned_with_search": "structured_search" in prompt_text},
                indent=2,
            ).encode("utf-8")
            + b"\n",
        )
        return None


class PassFilter:
    retry_safe = True

    @classmethod
    def normalize_config(cls, config, *, base_dir=None):
        return fields(config, {})

    def __init__(self):
        pass

    def check(self, parent, candidate, diff, feedback, ctx):
        return Decision(accepted=True, reason="Filter ok")


class ScoreOrEfficiencyGate:
    retry_safe = True

    @classmethod
    def normalize_config(cls, config, *, base_dir=None):
        return fields(config, {})

    def __init__(self):
        pass

    def decide(self, child, parent, ctx):
        c_score = float(child["metrics"]["score"])
        p_score = float(parent["metrics"]["score"])
        c_tok = float(child["metrics"]["tokens"])
        p_tok = float(parent["metrics"]["tokens"])
        if c_score > p_score + 1e-9:
            return Decision(accepted=True, reason=f"Score improved {p_score:.2f} -> {c_score:.2f}")
        if abs(c_score - p_score) <= 1e-9 and c_tok < p_tok - 1e-9:
            return Decision(accepted=True, reason=f"Tokens reduced {p_tok:.0f} -> {c_tok:.0f}")
        return Decision(accepted=False, reason=f"No gain ({p_score:.2f} -> {c_score:.2f})")
