"""M1 acceptance tests for ScopedRuntime & multi-stage CompositeOrchestrator (`sequence` & `dag`)."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path

import pytest
import yaml

from corsi.contracts.benchmark import prepared_benchmark
from corsi.kernel.assembly import create_run, resume_run
from corsi.kernel.evaluation.evaluator import Task
from corsi.kernel.recipe import RecipeError, load_recipe, normalize_recipe
from corsi.substrate.configuration import fields
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore

pytestmark = pytest.mark.replay_e2e

HELPER_MOD = "tests.system_tests.orchestration.common.orchestrators.composite_coevolution"


def _seed_workspace(root: Path) -> Path:
    ws = root / "workspace_seed"
    (ws / "prompts").mkdir(parents=True, exist_ok=True)
    (ws / "middleware").mkdir(parents=True, exist_ok=True)
    (ws / "model").mkdir(parents=True, exist_ok=True)
    (ws / "runtime").mkdir(parents=True, exist_ok=True)
    (ws / "datasets").mkdir(parents=True, exist_ok=True)

    (ws / "prompts" / "system.md").write_text("Seed generic prompt.\n", encoding="utf-8")
    (ws / "prompts" / "extract.md").write_text("Seed extract prompt.\n", encoding="utf-8")
    (ws / "middleware" / "gate.yaml").write_text("threshold: 0.90\n", encoding="utf-8")
    (ws / "model" / "checkpoint_ref.json").write_text('{"level": 0}\n', encoding="utf-8")
    (ws / "runtime" / "locked.py").write_text("LOCKED = True\n", encoding="utf-8")
    (ws / "datasets" / "secret.txt").write_text("private answer\n", encoding="utf-8")
    return ws


def _base_recipe_dict(root: Path, composite_cfg: dict, *, max_attempts: int = 6) -> dict:
    _seed_workspace(root)
    return dict(
        name="composite-scoped-m1-test",
        target=dict(
            source="./workspace_seed",
            include=[
                "prompts/**",
                "middleware/**",
                "model/checkpoint_ref.json",
                "runtime/**",
                "datasets/**",
            ],
            adapter=dict(module=HELPER_MOD, name="HybridLayerTarget", config={}),
        ),
        scope=dict(
            editable=[
                "prompts/**",
                "middleware/**",
                "model/checkpoint_ref.json",
            ],
            readonly=["runtime/**"],
            no_access=["datasets/**"],
        ),
        orchestrator=dict(
            use="composite",
            config=composite_cfg,
            operators=dict(
                select=dict(use="greedy_best"),
                rollout=dict(use="full_or_random_sampler"),
                diagnose=dict(module=HELPER_MOD, name="HarnessStageDiagnoser", config={}),
                optimize=dict(module=HELPER_MOD, name="HarnessStageOptimizer", config={}),
                filter=dict(module=HELPER_MOD, name="PassFilter", config={}),
                gate=dict(module=HELPER_MOD, name="ScoreOrEfficiencyGate", config={}),
            ),
        ),
        evaluation=dict(
            primary_metric="score",
            repetitions=1,
            execution_timeout=10,
            grading_timeout=10,
            benchmark=dict(module=HELPER_MOD, name="TwoLayerBenchmark", config={}),
        ),
        loop=dict(
            max_attempts=max_attempts,
            run_seed=42,
            stage_timeout=30,
            max_retries=0,
        ),
    )


def test_recipe_rejects_stage_scope_exceeding_root_scope_and_invalid_dag_rules(tmp_path: Path):
    # 1. Stage tries to make readonly `runtime/**` editable -> rejected at load_recipe (Invariant I-1)
    bad_scope_cfg = dict(
        mode="sequence",
        outer_rounds=1,
        stages=[
            dict(
                id="stage_illegal",
                scope=dict(editable=["prompts/**", "runtime/locked.py"]),
            )
        ],
    )
    recipe_path = tmp_path / "bad_scope.yaml"
    recipe_path.write_text(
        yaml.safe_dump(_base_recipe_dict(tmp_path, bad_scope_cfg), sort_keys=False),
        encoding="utf-8",
    )
    with pytest.raises(RecipeError, match="exceeds global root editable Scope"):
        load_recipe(recipe_path, validation_timeout=10)

    # 2. Invalid metric identifier in DAG `when` expression -> rejected at load_recipe
    bad_dag_cfg = dict(
        mode="dag",
        outer_rounds=1,
        stages=[
            dict(id="stage_h", scope=dict(editable=["prompts/**"])),
            dict(id="stage_m", scope=dict(editable=["model/checkpoint_ref.json"])),
        ],
        transitions=[
            {"from": "stage_h", "to": "stage_m", "when": "nonexistent_metric >= 2"},
        ],
    )
    dag_path = tmp_path / "bad_dag.yaml"
    dag_path.write_text(
        yaml.safe_dump(_base_recipe_dict(tmp_path, bad_dag_cfg), sort_keys=False),
        encoding="utf-8",
    )
    with pytest.raises(RecipeError, match="Unknown transition metric"):
        load_recipe(dag_path, validation_timeout=10)


@pytest.mark.usefixtures("local_component_checks")
def test_stage_scope_blocks_cross_layer_writes_at_runtime(tmp_path: Path):
    """Check that Stage-H can edit its scoped prompt and raises ScopeViolation on model writes."""
    cfg = dict(
        mode="sequence",
        outer_rounds=1,
        stages=[
            dict(
                id="stage_harness",
                phase="harness",
                loop=dict(max_attempts=1),
                # Narrow `prompts/**` down to single file `prompts/system.md`!
                scope=dict(editable=["prompts/system.md"]),
                operators=dict(
                    optimize=dict(
                        module=HELPER_MOD,
                        name="HarnessStageOptimizer",
                        config=dict(behavior="illegal_model_write"),
                    )
                ),
            ),
            dict(
                id="stage_model",
                phase="model",
                loop=dict(max_attempts=1),
                scope=dict(editable=["model/checkpoint_ref.json"]),
                operators=dict(
                    diagnose=dict(module=HELPER_MOD, name="ModelStageDiagnoser", config={}),
                    optimize=dict(module=HELPER_MOD, name="ModelStageOptimizer", config={}),
                ),
            ),
        ],
    )
    recipe_path = tmp_path / "cross_write.yaml"
    recipe_path.write_text(
        yaml.safe_dump(_base_recipe_dict(tmp_path, cfg, max_attempts=4), sort_keys=False),
        encoding="utf-8",
    )
    resolved = load_recipe(recipe_path, validation_timeout=15)
    run_dir = tmp_path / "run_cross_write"

    with create_run(resolved, run_dir=run_dir) as prepared:
        result = prepared.run()
        # Stage-H failed with ScopeViolation (no illegal snapshot created!), then Stage-M still ran and promoted!
        attempts_by_id = {row["attempt_id"]: row["terminal"]["event"] for row in result["attempts"]}
        h_event = attempts_by_id["attempt-0-c0-stage_harness"]
        assert h_event["status"] == "failed"
        assert "Candidate contains unauthorized changes: model/checkpoint_ref.json" in h_event["reason"]
        assert "candidate" not in h_event

        m_event = attempts_by_id["attempt-1-c0-stage_model"]
        assert m_event["status"] == "promoted"
        assert len(result["versions"]) == 2


def test_composite_sequence_distinct_stage_operators_snapshot_handoff_and_frozen_idempotency(
    tmp_path: Path,
):
    cfg = dict(
        mode="sequence",
        outer_rounds=1,
        stages=[
            dict(
                id="stage_harness",
                phase="harness",
                loop=dict(max_attempts=1),
                scope=dict(editable=["prompts/**"]),
                operators=dict(
                    diagnose=dict(module=HELPER_MOD, name="HarnessStageDiagnoser", config=dict(tag="h1")),
                    optimize=dict(
                        module=HELPER_MOD,
                        name="HarnessStageOptimizer",
                        config=dict(behavior="add_search"),
                    ),
                ),
            ),
            dict(
                id="stage_model",
                phase="model",
                loop=dict(max_attempts=1),
                scope=dict(editable=["model/checkpoint_ref.json"]),
                operators=dict(
                    diagnose=dict(module=HELPER_MOD, name="ModelStageDiagnoser", config={}),
                    optimize=dict(
                        module=HELPER_MOD,
                        name="ModelStageOptimizer",
                        config=dict(require_harness_handoff=True),
                    ),
                ),
            ),
            dict(
                id="stage_align",
                phase="harness",
                loop=dict(max_attempts=1),
                scope=dict(editable=["prompts/**"]),
                operators=dict(
                    optimize=dict(
                        module=HELPER_MOD,
                        name="HarnessStageOptimizer",
                        config=dict(behavior="align_prune"),
                    ),
                ),
            ),
        ],
    )
    recipe_path = tmp_path / "sequence_co_evo.yaml"
    recipe_path.write_text(
        yaml.safe_dump(_base_recipe_dict(tmp_path, cfg, max_attempts=5), sort_keys=False),
        encoding="utf-8",
    )
    resolved = load_recipe(recipe_path, validation_timeout=15)

    # Verify frozen=True round-trip idempotency for resume compatibility:
    refrozen = normalize_recipe(
        resolved.config,
        base_dir=resolved.base_dir,
        frozen=True,
    )
    assert refrozen.config == resolved.config
    assert refrozen.implementations == resolved.implementations

    run_dir = tmp_path / "run_sequence"
    with create_run(resolved, run_dir=run_dir) as prepared:
        result = prepared.run()
        assert result["status"] == "stopped"
        # Root + H1 + M1 + H_Align = 4 snapshots!
        assert len(result["versions"]) == 4
        final_id = result["selected_version"]
        test_report = prepared.audit(final_id)
        assert test_report["complete"] is True
        assert test_report["metrics"]["score"] == pytest.approx(1.0)
        assert test_report["metrics"]["tokens"] == pytest.approx(100.0)

    store = SnapshotStore(run_dir, FileRules(lambda _: True, "all"), create=False)
    final_snap = store.load(final_id)
    assert b"pruned_concise" in final_snap.files["prompts/system.md"].content
    model_json = json.loads(final_snap.files["model/checkpoint_ref.json"].content.decode("utf-8"))
    assert model_json == {"level": 1, "aligned_with_search": True}


def test_composite_dag_early_cuts_on_stall_and_resumes_idempotently(tmp_path: Path):
    call_log = tmp_path / "operator_calls.log"
    cfg = dict(
        mode="dag",
        outer_rounds=2,
        stages=[
            dict(
                id="stage_harness_stall",
                phase="harness",
                # Max 4 attempts, but early_stop_stall=2 cuts after 2 non-promoting attempts!
                loop=dict(max_attempts=4, early_stop_stall=2),
                scope=dict(editable=["prompts/**"]),
                operators=dict(
                    optimize=dict(
                        module=HELPER_MOD,
                        name="HarnessStageOptimizer",
                        config=dict(behavior="stall", log_file=str(call_log)),
                    )
                ),
            ),
            dict(
                id="stage_model",
                phase="model",
                loop=dict(max_attempts=1),
                scope=dict(editable=["model/checkpoint_ref.json"]),
                operators=dict(
                    diagnose=dict(module=HELPER_MOD, name="ModelStageDiagnoser", config={}),
                    optimize=dict(
                        module=HELPER_MOD,
                        name="ModelStageOptimizer",
                        config=dict(require_harness_handoff=False, log_file=str(call_log)),
                    ),
                ),
            ),
            dict(
                id="stage_harness_align",
                phase="harness",
                loop=dict(max_attempts=1),
                scope=dict(editable=["prompts/**"]),
                operators=dict(
                    optimize=dict(
                        module=HELPER_MOD,
                        name="HarnessStageOptimizer",
                        config=dict(behavior="align_prune", log_file=str(call_log)),
                    )
                ),
            ),
        ],
        transitions=[
            {
                "from": "stage_harness_stall",
                "to": "stage_model",
                "when": "stall_rounds >= 2 or jev_ece > 0.15",
            },
            {
                "from": "stage_model",
                "to": "stage_harness_align",
                "when": "model_promoted",
            },
            {
                "from": "stage_harness_align",
                "to": "__end__",
                "when": "stage_promoted_count >= 1",
            },
        ],
    )

    recipe_path = tmp_path / "dag.yaml"
    recipe_path.write_text(
        yaml.safe_dump(_base_recipe_dict(tmp_path, cfg, max_attempts=10), sort_keys=False),
        encoding="utf-8",
    )
    resolved = load_recipe(recipe_path, validation_timeout=15)
    run_dir = tmp_path / "run_dag"

    def interrupt(label):
        if label == "promotion:committed" and "model_opt:" in call_log.read_text(encoding="utf-8"):
            raise RuntimeError("interrupted after model promotion")

    with create_run(resolved, run_dir=run_dir) as prepared:
        prepared._kernel.checkpoint = interrupt
        with pytest.raises(RuntimeError, match="interrupted after model promotion"):
            prepared.run()
    initial_calls = call_log.read_text(encoding="utf-8").splitlines()
    assert len(initial_calls) == 3
    assert all("harness_opt:stall" in line for line in initial_calls[:2])
    assert "model_opt:" in initial_calls[2]

    with resume_run(run_dir, recipe=resolved) as resumed:
        result = resumed.run()
        assert len(result["versions"]) == 3
        calls = call_log.read_text(encoding="utf-8").splitlines()
        assert calls[:3] == initial_calls
        assert len(calls) == 4
        assert "harness_opt:align_prune" in calls[3]
        audit_rep = resumed.audit(result["selected_version"])
        assert audit_rep["metrics"]["score"] == pytest.approx(1.0)
        assert audit_rep["metrics"]["tokens"] == pytest.approx(100.0)

    with resume_run(run_dir, recipe=resolved) as resumed:
        assert resumed.run()["selected_version"] == result["selected_version"]
    assert call_log.read_text(encoding="utf-8").splitlines() == calls


def test_composite_agent_router_end_to_end_and_resume(tmp_path: Path) -> None:
    """Verify P2-B mode='agent_router' routes dynamically via AdaptiveStageRouter and resumes cleanly."""
    call_log = tmp_path / "router_calls.log"
    cfg = dict(
        mode="agent_router",
        outer_rounds=2,
        router=dict(cooldown_steps=1, hysteresis_margin=0.08, min_model_visits=1),
        stages=[
            dict(
                id="stage_harness_stall",
                phase="harness",
                loop=dict(max_attempts=1),
                scope=dict(editable=["prompts/**"]),
                operators=dict(
                    optimize=dict(
                        module=HELPER_MOD,
                        name="HarnessStageOptimizer",
                        config=dict(behavior="stall", log_file=str(call_log)),
                    )
                ),
            ),
            dict(
                id="stage_model",
                phase="model",
                loop=dict(max_attempts=1),
                scope=dict(editable=["model/checkpoint_ref.json"]),
                operators=dict(
                    diagnose=dict(module=HELPER_MOD, name="ModelStageDiagnoser", config={}),
                    optimize=dict(
                        module=HELPER_MOD,
                        name="ModelStageOptimizer",
                        config=dict(require_harness_handoff=False, log_file=str(call_log)),
                    ),
                ),
            ),
            dict(
                id="stage_harness_align",
                phase="harness",
                loop=dict(max_attempts=1),
                scope=dict(editable=["prompts/**"]),
                operators=dict(
                    optimize=dict(
                        module=HELPER_MOD,
                        name="HarnessStageOptimizer",
                        config=dict(behavior="align_prune", log_file=str(call_log)),
                    )
                ),
            ),
        ],
    )

    recipe_path = tmp_path / "agent_router.yaml"
    recipe_path.write_text(
        yaml.safe_dump(_base_recipe_dict(tmp_path, cfg, max_attempts=3), sort_keys=False),
        encoding="utf-8",
    )
    resolved = load_recipe(recipe_path, validation_timeout=15)
    run_dir = tmp_path / "run_router"

    with create_run(resolved, run_dir=run_dir) as prepared:
        res = prepared.run()
        assert len(res["versions"]) == 3  # root -> M1 -> H_align
        lines = call_log.read_text(encoding="utf-8").splitlines()
        assert len(lines) == 3
        assert "harness_opt:stall" in lines[0]
        assert "model_opt:" in lines[1]
        assert "harness_opt:align_prune" in lines[2]
        audit_rep = prepared.audit(res["selected_version"])
        assert audit_rep["metrics"]["score"] == pytest.approx(1.0)
        assert audit_rep["metrics"]["tokens"] == pytest.approx(100.0)

    with resume_run(run_dir, recipe=resolved) as resumed:
        res_re = resumed.run()
        assert res_re["selected_version"] == res["selected_version"]
        assert len(call_log.read_text(encoding="utf-8").splitlines()) == 3


def test_composite_same_stage_streak_does_not_collide_baseline(tmp_path: Path) -> None:
    """Consecutive self-loop steps on the same stage_id/cycle must not collide on baseline evaluation IDs."""
    call_log = tmp_path / "streak_calls.log"
    cfg = dict(
        mode="agent_router",
        outer_rounds=2,
        router=dict(cooldown_steps=1, hysteresis_margin=0.08, min_model_visits=0),
        stages=[
            dict(
                id="stage_harness",
                phase="harness",
                loop=dict(max_attempts=1),
                scope=dict(editable=["prompts/**"]),
                operators=dict(
                    optimize=dict(
                        module=HELPER_MOD,
                        name="HarnessStageOptimizer",
                        config=dict(behavior="align_prune", log_file=str(call_log)),
                    )
                ),
            ),
            dict(
                id="stage_model",
                phase="model",
                loop=dict(max_attempts=1),
                scope=dict(editable=["model/checkpoint_ref.json"]),
                operators=dict(
                    diagnose=dict(module=HELPER_MOD, name="ModelStageDiagnoser", config={}),
                    optimize=dict(
                        module=HELPER_MOD,
                        name="ModelStageOptimizer",
                        config=dict(require_harness_handoff=False, log_file=str(call_log)),
                    ),
                ),
            ),
        ],
    )

    recipe_path = tmp_path / "streak_router.yaml"
    recipe_path.write_text(
        yaml.safe_dump(_base_recipe_dict(tmp_path, cfg, max_attempts=4), sort_keys=False),
        encoding="utf-8",
    )
    resolved = load_recipe(recipe_path, validation_timeout=15)
    run_dir = tmp_path / "run_streak"

    with create_run(resolved, run_dir=run_dir) as prepared:
        res = prepared.run()
        assert res["status"] == "stopped"
        assert res["reason"] == "attempt_limit"
        lines = call_log.read_text(encoding="utf-8").splitlines()
        assert len(lines) == 4

    with resume_run(run_dir, recipe=resolved) as resumed:
        res_re = resumed.run()
        assert res_re["selected_version"] == res["selected_version"]
        assert len(call_log.read_text(encoding="utf-8").splitlines()) == 4


class ArtifactHarnessTarget:
    """Offline target whose score depends on `src/artifact.py` (with slight jitter on harness-only edits)."""

    metering = "none"
    execution_timeout = 10
    retry_safe = True

    @classmethod
    def normalize_config(cls, config, *, base_dir=None):
        del base_dir
        return fields(config, {})

    @classmethod
    def from_runtime(cls, config, runtime):
        del config
        return cls(runtime["directory"])

    def __init__(self, directory: str):
        self.directory = Path(directory)

    def execute(self, snapshot_id: str, task: Task, *, timeout: float):
        del task, timeout
        store = SnapshotStore(self.directory, FileRules(lambda _: True, "all"), create=False)
        snap = store.load(snapshot_id)
        code = snap.files["src/artifact.py"].content.decode("utf-8")
        guide = snap.files["agent_harness/guide.md"].content.decode("utf-8")
        if "vectorized_batch" in code:
            score = 1.0
        elif "fast_loop" in code:
            score = 0.70
        else:
            score = 0.50
        if "vectorized_batch" in guide and "vectorized_batch" not in code:
            score -= 0.005
        return dict(
            status="completed",
            elapsed=0.01,
            output=dict(score=score, correctness=1.0),
        )


class ArtifactHarnessBenchmark:
    """Deterministic benchmark exposing `score` and hard-constraint `correctness`."""

    no_model = True
    metering = "none"
    grading_timeout = 5
    retry_safe = True
    grader_id = "artifact-harness-co-evo:v1"
    runtime_id = "artifact-harness-runtime:v1"
    metrics = {
        "score": dict(unit="fraction", direction="maximize", aggregation="mean", zero_is_failure=False),
        "correctness": dict(unit="fraction", direction="maximize", aggregation="mean", zero_is_failure=False),
    }
    failure_scores = {"score": 0.0, "correctness": 0.0}

    @classmethod
    def resolve_config(cls, config, *, base_dir=None):
        del base_dir
        return fields(config, {})

    @classmethod
    def prepare(cls, config, context):
        del config, context
        tasks = [
            dict(
                task_id=f"{split}-0",
                content_id=f"ah-{split}-0",
                split=split,
                public_input=dict(kind="bench"),
            )
            for split in ("train", "val", "test")
        ]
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
        del prepared, context
        return cls()

    def grade(self, task: Task, output: dict, *, timeout: float):
        del task, timeout
        payload = output["payload"]
        return dict(
            scores=dict(
                score=float(payload["score"]),
                correctness=float(payload["correctness"]),
            ),
            artifacts=[],
        )

    @staticmethod
    def aggregate(scores: list[dict]):
        count = max(1, len(scores))
        return {key: sum(float(row[key]) for row in scores) / count for key in ("score", "correctness")}


class ArtifactStageOptimizer:
    """Reads snapshot-owned read-only `agent_harness/*.md` and optimizes `src/artifact.py`."""

    retry_safe = True

    @classmethod
    def normalize_config(cls, config, *, base_dir=None):
        del base_dir
        return fields(config, dict(log_file=None))

    def __init__(self, log_file: str | None = None):
        self.log_file = log_file

    def edit(self, workspace, request, ctx):
        from corsi.contracts.models import EditReceipt

        self.optimize(workspace, request, ctx, coevolution_handoff=getattr(request, "coevolution_handoff", None))
        return EditReceipt(summary="artifact")

    def optimize(self, workspace, diagnosis, ctx, *, coevolution_handoff=None):
        from corsi.orchestration.operator._artifact_task import files_of, harness_guidance

        del diagnosis, ctx
        guidance = harness_guidance(files_of(workspace), ["agent_harness/*.md"], access=workspace.access)
        handoff = coevolution_handoff
        if self.log_file:
            payload = dict(
                stage="artifact",
                handoff=dict(handoff) if isinstance(handoff, Mapping) else None,
                has_vec="vectorized_batch" in guidance,
            )
            with Path(self.log_file).open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(payload) + "\n")
        if "vectorized_batch" in guidance:
            workspace.write_bytes("src/artifact.py", b"def run():\n    return 'vectorized_batch'\n")
        else:
            workspace.write_bytes("src/artifact.py", b"def run():\n    return 'fast_loop'\n")
        return None


class HarnessGuidanceOptimizer:
    """Evolves `agent_harness/guide.md` based on `coevolution_handoff` from Artifact stage."""

    retry_safe = True

    @classmethod
    def normalize_config(cls, config, *, base_dir=None):
        del base_dir
        return fields(config, dict(log_file=None))

    def __init__(self, log_file: str | None = None):
        self.log_file = log_file

    def edit(self, workspace, request, ctx):
        from corsi.contracts.models import EditReceipt

        self.optimize(workspace, request, ctx, coevolution_handoff=getattr(request, "coevolution_handoff", None))
        return EditReceipt(summary="harness")

    def optimize(self, workspace, diagnosis, ctx, *, coevolution_handoff=None):
        del diagnosis, ctx
        handoff = coevolution_handoff
        if self.log_file:
            with Path(self.log_file).open("a", encoding="utf-8") as fh:
                fh.write(
                    json.dumps(dict(stage="harness", handoff=dict(handoff) if isinstance(handoff, Mapping) else None))
                    + "\n"
                )
        assert isinstance(handoff, Mapping) and handoff.get("a_to_h_guidance_active") is True
        assert handoff.get("artifact_promoted_total", 0) >= 1
        assert workspace.access("agent_harness/guide.md") == "editable"
        assert workspace.access("src/artifact.py") == "readonly"
        workspace.write_bytes(
            "agent_harness/guide.md",
            b"## Checklist\nUse vectorized_batch on hot path while keeping correctness intact.\n",
        )
        return None


def test_composite_artifact_harness_coevolution_handoff_policy_and_noise_gate(tmp_path: Path) -> None:
    """End-to-end Artifact <-> Harness loop with snapshot guidance, HarnessPolicyGuard, and NoiseTolerantGate."""
    ws = tmp_path / "ah_seed"
    (ws / "src").mkdir(parents=True)
    (ws / "agent_harness").mkdir(parents=True)
    (ws / "src" / "artifact.py").write_text("def run():\n    return 'baseline'\n", encoding="utf-8")
    (ws / "agent_harness" / "guide.md").write_text("## Checklist\nStart with basic loop fixes.\n", encoding="utf-8")

    call_log = tmp_path / "ah_calls.jsonl"
    recipe_dict = dict(
        name="artifact-harness-coevolution-e2e",
        target=dict(
            source="./ah_seed",
            include=["src/**", "agent_harness/**"],
            adapter=dict(module=__name__, name="ArtifactHarnessTarget", config={}),
        ),
        scope=dict(
            editable=["src/**", "agent_harness/**"],
            readonly=[],
            no_access=[],
        ),
        orchestrator=dict(
            use="composite",
            config=dict(
                mode="sequence",
                outer_rounds=2,
                stages=[
                    dict(
                        id="stage_artifact",
                        loop=dict(max_attempts=1),
                        scope=dict(editable=["src/**"], readonly=["agent_harness/**"]),
                        operators=dict(
                            optimize=dict(
                                module=__name__,
                                name="ArtifactStageOptimizer",
                                config=dict(log_file=str(call_log)),
                            ),
                            filter=dict(module=HELPER_MOD, name="PassFilter", config={}),
                            gate=dict(use="simple_hillclimb_gate", config=dict(strict=True)),
                        ),
                    ),
                    dict(
                        id="stage_harness",
                        handoff_policy="latest_promoted",
                        loop=dict(max_attempts=1),
                        scope=dict(editable=["agent_harness/**"], readonly=["src/**"]),
                        operators=dict(
                            optimize=dict(
                                module=__name__,
                                name="HarnessGuidanceOptimizer",
                                config=dict(log_file=str(call_log)),
                            ),
                            filter=dict(
                                use="harness_policy_guard",
                                config=dict(
                                    paths=["agent_harness/*.md"],
                                    max_file_bytes=4096,
                                    forbidden_patterns=[r"skip\s+tests"],
                                    required_patterns=[r"##\s+Checklist"],
                                ),
                            ),
                            gate=dict(
                                use="noise_tolerant_gate",
                                config=dict(
                                    relative_tolerance=0.02,
                                    non_regression_metrics=dict(correctness="maximize"),
                                ),
                            ),
                        ),
                    ),
                ],
            ),
            operators=dict(
                select=dict(use="latest_accepted"),
                rollout=dict(use="full_or_random_sampler"),
                diagnose=dict(use="raw_passthrough"),
                optimize=dict(module=__name__, name="ArtifactStageOptimizer", config={}),
                filter=dict(module=HELPER_MOD, name="PassFilter", config={}),
                gate=dict(use="simple_hillclimb_gate"),
            ),
        ),
        evaluation=dict(
            primary_metric="score",
            repetitions=1,
            execution_timeout=10,
            grading_timeout=10,
            benchmark=dict(module=__name__, name="ArtifactHarnessBenchmark", config={}),
        ),
        loop=dict(
            max_attempts=3,
            run_seed=7,
            stage_timeout=30,
            max_retries=0,
        ),
    )

    recipe_path = tmp_path / "artifact_harness.yaml"
    recipe_path.write_text(yaml.safe_dump(recipe_dict, sort_keys=False), encoding="utf-8")
    resolved = load_recipe(recipe_path, validation_timeout=15)
    refrozen = normalize_recipe(resolved.config, base_dir=resolved.base_dir, frozen=True)
    assert refrozen.config == resolved.config
    assert refrozen.implementations == resolved.implementations

    run_dir = tmp_path / "run_ah"
    with create_run(resolved, run_dir=run_dir) as prepared:
        result = prepared.run()
        assert result["status"] == "stopped"
        assert result["reason"] == "attempt_limit"
        assert len(result["versions"]) == 4  # root + artifact(0.70) + harness(0.695 admitted) + artifact(1.00)

        store = SnapshotStore(run_dir, FileRules(lambda _: True, "all"), create=False)
        final_snap = store.load(result["selected_version"])
        assert b"vectorized_batch" in final_snap.files["src/artifact.py"].content
        assert b"vectorized_batch" in final_snap.files["agent_harness/guide.md"].content

        events = [json.loads(line) for line in call_log.read_text(encoding="utf-8").splitlines()]
        assert len(events) == 3
        assert events[0]["stage"] == "artifact" and events[0]["has_vec"] is False
        assert events[1]["stage"] == "harness" and events[1]["handoff"]["a_to_h_guidance_active"] is True
        assert events[2]["stage"] == "artifact" and events[2]["has_vec"] is True
        assert events[2]["handoff"]["h_to_a_guidance_active"] is True

    with resume_run(run_dir, recipe=resolved) as resumed:
        resumed_result = resumed.run()
        assert resumed_result["selected_version"] == result["selected_version"]
        assert len(call_log.read_text(encoding="utf-8").splitlines()) == 3
