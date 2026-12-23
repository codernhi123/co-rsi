# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Fixed CANNBench operator: source seed -> cannforge delivery -> platform Gate."""

import argparse
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

import yaml

from corsi.adapters.benchmark.cannbench.benchmark import locate_tasks
from corsi.adapters.shared.project_bundle import unpack

from .gate import DEFAULT_MIN_RELATIVE_GAIN

_EXAMPLE_ROOT = Path(__file__).resolve().parents[1]
_OUTPUT_DIRS = {"build", "dist", "__pycache__", ".git", ".rsi", "prof_data", "reports", ".venv"}
_OUTPUT_SUFFIXES = {".so", ".o", ".a", ".whl", ".run", ".pyc", ".log"}


def cannbot_stage_objective(stage, objective, *, stages_root=Path('/opt/cannbot/stages')):
    """Load the official role, rather than relying on a later voluntary file read.

    Original resources remain read-only; the frozen Recipe stores the exact
    instruction text used by this run. Offline assembly without CANNBot assets
    retains the explicit resource-reading instruction for compatibility.
    """
    name = {'diagnose': 'ops-perf-analysis', 'optimize': 'ops-perf-implementation'}[stage]
    skill = stages_root / name / 'SKILL.md'
    first = 'First read context/CANNBOT.md and apply its platform mappings. '
    if not stages_root.exists():
        return first + f'Load {skill} in full. ' + objective
    if not skill.is_file():
        raise ValueError(f'CANNBot stage resource is missing: {skill}')
    mapping = (_EXAMPLE_ROOT / 'task' / 'CANNBOT.md').read_text(encoding='utf-8')
    return (f'OFFICIAL CANNBOT STAGE (full text; references resolve from {skill.parent}):\n'
            + skill.read_text(encoding='utf-8') + '\nPLATFORM MAPPINGS:\n' + mapping
            + '\nSTAGE TASK:\n' + objective)



def prepare_seed(
    project, destination, *, dataset_root, operator, knowledge_dir=None, optimization_flow="default"
):
    """Copy reproducible source, excluding stale binaries, and freeze public specs."""
    from corsi.adapters.benchmark.cannbench.benchmark import scan_operators
    known = {r["task_id"] for r in scan_operators(dataset_root)}
    if operator not in known:
        raise ValueError("Unknown operator")
    project, destination = Path(project).resolve(), Path(destination).resolve()
    if destination.exists():
        raise FileExistsError("Seed destination already exists")
    with tempfile.TemporaryDirectory() as temp:
        source = (
            project if project.is_dir() else unpack(project.read_bytes(), Path(temp) / "source")
        )
        for required in ("build.sh", "setup.py", "cann_bench/__init__.py"):
            if not (source / required).is_file():
                raise ValueError(f"Initial source project is missing {required}")
        if source == destination or source in destination.parents:
            raise ValueError("Seed destination must be outside the source project")
        files = []
        for path in source.rglob("*"):
            relative = path.relative_to(source)
            if any(part in _OUTPUT_DIRS or part.endswith(".egg-info") for part in relative.parts):
                continue
            if path.is_symlink():
                raise ValueError("Seed source cannot contain symlinks")
            if path.is_file() and path.suffix not in _OUTPUT_SUFFIXES and path.name != ".env":
                files.append(path)
        destination.mkdir(parents=True)
        for path in files:
            target = destination / "project" / path.relative_to(source)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target)
    context = destination / "context"
    context.mkdir()
    specs = locate_tasks(dataset_root) / operator
    for name in ("desc.md", "proto.yaml", "cases.yaml", "cases.csv"):
        if (specs / name).is_file():
            shutil.copy2(specs / name, context / name)
    (destination / "delivery.json").write_text(
        json.dumps(dict(status="initial-source", operator=operator)), encoding="utf-8"
    )
    task_root = _EXAMPLE_ROOT / "task"
    for name in ("KNOWLEDGE.md", "CANNBOT.md", "task.json", "DIAGNOSIS.md", "IMPLEMENT.md"):
        shutil.copy2(task_root / name, context / name)
    manifest = Path("/opt/cannbot/manifest.json")
    if manifest.is_file():
        shutil.copy2(manifest, context / "cannbot-manifest.json")
    if optimization_flow == "tree_exploration":
        for name in ("DIAGNOSIS.md", "IMPLEMENT.md"):
            shutil.copy2(task_root / "parallel" / name, context / name)
    elif optimization_flow not in ("default", "pipeline"):
        raise ValueError("Unknown optimization flow")
    if knowledge_dir is not None:
        from examples.cannbench.knowledge.build_bundle import normalize_bundle
        bundle = normalize_bundle(dict(resource_root=str(knowledge_dir), resource_digest=""), None)
        shutil.copytree(bundle["resource_root"], context / "knowledge", symlinks=False)
    return destination


def build_recipe(
    dataset_root,
    seed_dir,
    *,
    operator,
    rsi_root=None,
    evaluation,
    max_attempts=1,
    agent_timeout=2400,
    model="",
    image="rsi-cannbench:clean",
    min_relative_gain=0.015,
    total_timeout=10800,
    agent_execution="local",
    agent_command=None,
    agent_backend="workswarm",
    agent_uid=None,
    skills_root="",
    resource_root="",
    experience=None,
    diagnosis_model=None,
    diagnosis_timeout=None,
    diagnosis_history_chars=24000,
    diagnosis_recent_rounds=3,
    profiling=None,
    operator_overrides=None,
    optimization_flow="default",
    exploration_workers=4,
    evaluation_workers=4,
    max_pending_candidates=2,
    generation_workers=1,
    max_deliveries=None,
    execution=None,
    advancement="independent",
    replenish_after="delivery",
):
    """Bind generic artifact operators to task-owned instructions and verification functions."""
    from corsi.kernel.recipe import normalize_recipe

    def impl(module, name, **config):
        return dict(module=module, name=name, config=config)

    if agent_execution != "local":
        raise ValueError(
            "CANNBench uses the supervised agentic runtime; use execution=local in the "
            "runtime container"
        )
    scheduled = (execution is not None or optimization_flow == "pipeline" or generation_workers != 1
                 or max_deliveries is not None or max_pending_candidates is None)
    if scheduled and optimization_flow not in ("default", "pipeline"):
        raise ValueError("Independent execution requires the default workflow")
    if max_deliveries is not None and max_attempts < max_deliveries:
        raise ValueError("max_attempts must be at least max_deliveries; allow extra attempts for failures")
    knowledge = Path(seed_dir) / "context" / "knowledge"
    required = ("ROUTING.md", "skills/ascendc-perf-optimize/SKILL.md")
    if any(not (knowledge / name).is_file() for name in required):
        raise ValueError(
            "Formal CANNBench requires the prepared knowledge snapshot; use prepare_seed(..., "
            "knowledge_dir=...)"
        )
    diagnosis_timeout = agent_timeout if diagnosis_timeout is None else diagnosis_timeout
    operators = yaml.safe_load(
        (_EXAMPLE_ROOT / "config" / "operators.yaml").read_text(encoding="utf-8")
    )
    if optimization_flow not in ("default", "tree_exploration", "pipeline"):
        raise ValueError("Unknown optimization flow")
    parallel = optimization_flow == "tree_exploration"
    if parallel:
        operators["select"] = dict(
            use="agent_tree_selector",
            config=dict(
                count=exploration_workers,
                objective=(
                    "Choose promising and diverse eligible parents from the supplied public "
                    "evolution tree. "
                    "Explain score trend, depth, breadth and under-explored potential."
                ),
            ),
        )
        operators["diagnose"]["config"]["benchmark_tools"] = []
        operators["diagnose"]["config"]["session_service"] = dict(module="corsi.adapters.benchmark.cannbench.analysis_probe", name="CANNAnalysisProbeSession", config={})
        operators["diagnose"]["config"]["benchmark_measurement"] = True
        operators["diagnose"]["use"] = "artifact_joint_agent_diagnoser"
        operators["diagnose"]["config"]["objective"] = (
            "Read context/DIAGNOSIS.md; compare ALL selected parents and public feedback jointly, "
            "then deliver one structured direction and verification plan for every branch slot."
        )
        operators["optimize"]["config"]["benchmark_tools"] = []
        operators["optimize"]["config"]["session_service"] = dict(module="corsi.adapters.benchmark.cannbench.operator_probe", name="CANNPublicValidationSession", config=dict(require_delivery_validation=True))
        operators["filter"]["config"]["parameters"] = {}
        operators["gate"]["config"] = dict(
            function=dict(module="examples.cannbench.src.gate", name="admit_exploration")
        )
    agent_stages = [("diagnose", diagnosis_timeout,
                                          model if diagnosis_model is None else diagnosis_model),
                   ("optimize", agent_timeout, model)]
    if parallel:
        agent_stages.insert(
            0, ("select", diagnosis_timeout, model if diagnosis_model is None else diagnosis_model)
        )
    for stage, timeout, selected_model in agent_stages:
        options = operators[stage].setdefault("config", {})
        options.update(
            agent=dict(
                backend=agent_backend,
                command=agent_command or "",
                model=selected_model,
                args=["--timeout", str(timeout)] if agent_backend == "workswarm" else [],
            ),
            timeout=timeout,
        )
        if agent_uid is not None:
            options["workspace_uid"] = agent_uid
    if parallel:
        agent_selection = operators["select"]
        operators["select"] = dict(
            use="batch_function_selector",
            config=dict(
                count=exploration_workers,
                function=dict(
                    module="corsi.orchestration.operator.select.quality_exploration",
                    name="select_parents",
                ),
                parameters=dict(
                    quality_weight=0.4,
                    gain_weight=0.2,
                    exploration_weight=0.25,
                    stagnation_weight=0.15,
                ),
            ),
        )
    if not parallel:
        operators["gate"]["config"]["parameters"].update(min_relative_gain=min_relative_gain)
    options = json.loads(
        (_EXAMPLE_ROOT / "config" / "operator_options.json").read_text(encoding="utf-8")
    )
    if operator_overrides is not None and not isinstance(operator_overrides, dict):
        raise ValueError("Stage operators must be a mapping")
    for stage, choice in (operator_overrides or {}).items():
        if (
            not parallel
            and stage == "select"
            and choice in ("agent_tree_selector", "batch_function_selector")
        ):
            raise ValueError("Batch selection requires optimization_flow=tree_exploration")
        if (
            parallel
            and stage == "select"
            and choice not in ("agent_tree_selector", "batch_function_selector")
        ):
            raise ValueError(
                "Parallel exploration requires a batch selector; use default flow for legacy Select"
            )
        if parallel and stage == "diagnose" and choice not in (
            "artifact_agent_diagnoser", "artifact_joint_agent_diagnoser"
        ):
            raise ValueError("Parallel exploration requires joint multi-parent diagnosis")
        if not parallel and stage == "diagnose" and choice == "artifact_joint_agent_diagnoser":
            raise ValueError("Joint diagnosis requires optimization_flow=tree_exploration")
        if stage not in options or not isinstance(choice, str) or choice not in options[stage]:
            raise ValueError(f"Unsupported CANNBench operator: {stage}/{choice}")
        if parallel and stage == 'select':
            if choice == 'agent_tree_selector':
                operators['select'] = agent_selection
            continue
        binding = options[stage][choice]
        if binding is None:
            continue
        binding = dict(binding)
        if stage in ("diagnose", "optimize") and choice in (
            "artifact_agent",
            "artifact_agent_diagnoser",
        ):
            binding["config"] = dict(operators[stage]["config"], **binding.get("config", {}))
        operators[stage] = binding
    for stage, service in (("diagnose", "CANNAnalysisProbeSession"), ("optimize", "CANNPublicValidationSession")):
        options = operators[stage].get("config", {})
        if options.get("agent") is None:
            continue
        options["benchmark_tools"] = []
        options["benchmark_measurement"] = True
        options["delivery_policy"] = "strict" if parallel and stage == "diagnose" else "platform"
        options["session_service"] = dict(
            module="corsi.adapters.benchmark.cannbench.analysis_probe" if stage == "diagnose" else "corsi.adapters.benchmark.cannbench.operator_probe",
            name=service, config=dict(require_delivery_validation=False, probe_timeout=600,
                                      probe_total_timeout=diagnosis_timeout if stage == "diagnose" else agent_timeout))
        options["objective"] = cannbot_stage_objective(stage, options["objective"])
    operators["filter"]["config"]["parameters"] = {}
    evaluation = dict(evaluation)
    if parallel:
        evaluation.setdefault("device_selection", dict(policy="least_busy", devices="auto"))
    profile = dict(profiling or {})
    profile.setdefault("automatic", False)
    benchmark = dict(dataset_root=str(Path(dataset_root).resolve()), operator=operator,
                     mode="official", eval=evaluation, profiling=profile)
    config = dict(
        name="cannbench-source-product",
        worker=None,
        target=dict(
            source=str(Path(seed_dir).resolve()),
            include=["project/**", "context/**", "delivery.json"],
            adapter=impl(
                "corsi.adapters.target.cannbench.product", "CannBenchProduct", operator=operator
            ),
        ),
        scope=dict(
            editable=["project/**", "delivery.json"],
            readonly=["context/**"],
            no_access=[
                "project/**/dist/**",
                "project/**/build/**",
                "project/**/*.whl",
                "project/**/*.so",
                "project/**/*.o",
                "project/**/*.run",
                "project/**/.env",
            ],
        ),
        orchestrator=dict(
            use="default" if optimization_flow == "pipeline" else optimization_flow,
            config=dict(
                parents_per_round=exploration_workers,
                optimization_workers=exploration_workers,
                evaluation_workers=evaluation_workers,
            ) if parallel else {},
            operators=operators,
        ),
        loop=dict(
            max_attempts=max_attempts,
            stage_timeout=max(
                agent_timeout + 120, diagnosis_timeout + 120, evaluation["timeout"] + 120
            ),
            total_timeout=total_timeout,
            max_retries=0,
        ),
        evaluation=dict(
            benchmark=dict(use="cannbench", variant="fixed-operator", config=benchmark),
            primary_metric="score",
            execution_timeout=evaluation["timeout"],
            grading_timeout=60,
            total_timeout=evaluation["timeout"] + 120,
            recovery=dict(max_retries=0),
        ),
        experience=dict(operator=dict(use="facts_only")) if experience is None else experience,
    )
    if parallel:
        workers = max(exploration_workers, evaluation_workers)
        config["loop"]["scheduling"] = dict(
            quotas=dict(search=dict(frontier=workers), compute=dict(slots=workers))
        )
    elif scheduled:
        config["execution"] = execution if execution is not None else dict(
            parallelism=generation_workers, advancement=advancement, replenish_after=replenish_after,
            limits=dict(evaluation_workers=evaluation_workers, pending_candidates=max_pending_candidates),
            max_deliveries=max_deliveries,
        )
        capacity = config["execution"].get("parallelism", 1)
        capacity += config["execution"].get("limits", {}).get("evaluation_workers", 1)
        capacity += int(capacity > 2)
        config["loop"]["scheduling"] = dict(
            quotas=dict(search=dict(frontier=capacity), model=dict(worker_limit=capacity),
                        compute=dict(slots=capacity))
        )
    return normalize_recipe(config, base_dir=Path(seed_dir), validation_timeout=120)


def export_product(run_dir, snapshot_id, destination):
    from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore

    destination = Path(destination)
    if destination.exists():
        raise FileExistsError("Export destination must not exist")
    store = SnapshotStore(Path(run_dir), FileRules(lambda _: True, "product"), create=False)
    with store.materialize(store.load(snapshot_id)) as workspace:
        shutil.copytree(Path(workspace) / "project", destination)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("run", "resume"))
    parser.add_argument("--run-dir", type=Path, required=True)
    parser.add_argument("--project", type=Path)
    parser.add_argument("--dataset-root", type=Path)
    parser.add_argument("--operator", default="level1/exp")
    parser.add_argument("--rsi-root", type=Path)
    parser.add_argument("--grading-config", type=Path)
    parser.add_argument("--max-attempts", type=int, default=1)
    parser.add_argument(
        "--optimization-flow", choices=("default", "tree_exploration", "pipeline"), default="default"
    )
    parser.add_argument("--exploration-workers", type=int, default=4)
    parser.add_argument("--evaluation-workers", type=int, default=4)
    parser.add_argument("--max-pending-candidates", type=int, default=2)
    parser.add_argument("--parallelism", "--generation-workers", dest="generation_workers", type=int, default=1)
    parser.add_argument("--advancement", choices=("barrier", "independent"), default="independent")
    parser.add_argument("--replenish-after", choices=("delivery", "terminal"), default="delivery")
    parser.add_argument("--execution-config", type=Path, help="Platform execution policy YAML, including workspace sharing")
    parser.add_argument("--max-deliveries", type=int)
    parser.add_argument("--unbounded-pending-candidates", action="store_true",
                        help="Keep generation workers active while evaluations queue")
    parser.add_argument("--agent-timeout", type=float, default=2400)
    parser.add_argument("--model", default="")
    parser.add_argument("--image", default="rsi-cannbench:clean")
    parser.add_argument("--agent-execution", choices=("local",), default="local")
    parser.add_argument("--agent-command")
    parser.add_argument(
        "--agent-backend", choices=("workswarm", "codex", "pi"), default="workswarm"
    )
    parser.add_argument("--agent-uid", type=int)
    parser.add_argument("--skills-root", default="")
    parser.add_argument(
        "--resource-root", default="", help="Prepared 950DT / Ascend C resource bundle"
    )
    parser.add_argument(
        "--diagnosis-model",
        default=None,
        help="Default: same model as implementation, in an independent session",
    )
    parser.add_argument("--diagnosis-timeout", type=float, default=1800)
    parser.add_argument("--diagnosis-history-chars", type=int, default=24000)
    parser.add_argument("--diagnosis-recent-rounds", type=int, default=3)
    parser.add_argument("--min-relative-gain", type=float, default=DEFAULT_MIN_RELATIVE_GAIN)
    parser.add_argument("--total-timeout", type=float, default=10800)
    parser.add_argument("--export-dir", type=Path)
    parser.add_argument("--experience-config", type=Path)
    parser.add_argument(
        "--operators-config",
        type=Path,
        help="Stage choices for a new run; resume uses its archived Recipe",
    )
    parser.add_argument(
        "--profiling-config", type=Path, help="Optional bounded diagnostic profiling policy YAML"
    )
    args = parser.parse_args(argv)
    if os.name != "posix":
        parser.error(
            "The full product loop requires POSIX process supervision; see PRODUCT_TUNING.md"
        )
    from corsi.kernel.assembly import create_run, resume_run

    if args.command == "resume":
        session = resume_run(args.run_dir)
    else:
        if not all((args.project, args.dataset_root, args.grading_config, args.resource_root)):
            parser.error(
                "run requires --project, --dataset-root, --grading-config, --resource-root"
            )
        if args.run_dir.exists():
            parser.error("Use resume for an existing run directory")
        seed = prepare_seed(
            args.project,
            args.run_dir.with_name(args.run_dir.name + "-seed"),
            dataset_root=args.dataset_root,
            operator=args.operator,
            knowledge_dir=args.resource_root,
            optimization_flow=args.optimization_flow,
        )
        grading = yaml.safe_load(args.grading_config.read_text(encoding="utf-8"))
        recipe = build_recipe(
            args.dataset_root,
            seed,
            operator=args.operator,
            rsi_root=args.rsi_root,
            evaluation=grading["eval"],
            max_attempts=args.max_attempts,
            agent_timeout=args.agent_timeout,
            model=args.model,
            image=args.image,
            min_relative_gain=args.min_relative_gain,
            total_timeout=args.total_timeout,
            agent_execution=args.agent_execution,
            agent_command=args.agent_command,
            agent_backend=args.agent_backend,
            agent_uid=args.agent_uid,
            skills_root=args.skills_root,
            # Validate and consume the frozen local copy rather than
            # repeatedly scanning a host bind mount.
            resource_root=str(seed / "context" / "knowledge"),
            diagnosis_model=args.diagnosis_model,
            diagnosis_timeout=args.diagnosis_timeout,
            diagnosis_history_chars=args.diagnosis_history_chars,
            diagnosis_recent_rounds=args.diagnosis_recent_rounds,
            optimization_flow=args.optimization_flow,
            exploration_workers=args.exploration_workers,
            evaluation_workers=args.evaluation_workers,
            max_pending_candidates=None if args.unbounded_pending_candidates else args.max_pending_candidates,
            generation_workers=args.generation_workers,
            max_deliveries=args.max_deliveries,
            advancement=args.advancement,
            replenish_after=args.replenish_after,
            execution=yaml.safe_load(args.execution_config.read_text()) if args.execution_config else None,
            profiling=yaml.safe_load(args.profiling_config.read_text())
            if args.profiling_config
            else None,
            experience=yaml.safe_load(args.experience_config.read_text())
            if args.experience_config
            else None,
            operator_overrides=(
                json.loads(args.operators_config.read_text(encoding="utf-8"))
                if args.operators_config
                else None
            ),
        )
        session = create_run(recipe, run_dir=args.run_dir)
    with session as prepared:
        result = prepared.run()
        sys.stdout.write(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
        if args.export_dir and result.get("selected_version"):
            export_product(args.run_dir, result["selected_version"], args.export_dir)
        (args.run_dir / "product-result.json").write_text(
            json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    return 0 if result.get("reason") in ("attempt_limit", "delivery_limit") else 1
if __name__ == "__main__":
    raise SystemExit(main())
