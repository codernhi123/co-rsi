# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Assemble synthetic Harness exercises used by integration tests."""

import shutil
from pathlib import Path

import yaml

from corsi.application.harness import _recipe, _runtime
from corsi.harness.components import backend_rules
from corsi.harness.registry import resolve

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures/harness"


def prepare(
    destination,
    *,
    backend="liteagent",
    source_dir=None,
    python_executable=None,
    environment=None,
    external_benchmark=False,
    cancelled=lambda: False,
):
    """Internal synthetic fixture; public experiments are prepared from YAML."""
    selected, native = _runtime(backend, source_dir, python_executable, environment, cancelled)
    if backend not in ("liteagent", "jiuwenswarm"):
        raise ValueError("Selected harness has no synthetic smoke fixture; use a benchmark YAML")
    root = Path(destination).resolve()
    root.mkdir(parents=True, exist_ok=False)
    source = resolve(selected.smoke_resources or selected.resources)(root / "source")
    if selected.smoke_resources:
        declaration = backend_rules(selected, {"prompt": ["prompts/system.md"], "skill": ["skills/*/SKILL.md"]})
        (source / "components.yaml").write_text(yaml.safe_dump(declaration), encoding="utf-8")
    scene = FIXTURES
    seed = scene / "seed_liteagent"
    for file in seed.rglob("*") if backend == "liteagent" else ():
        if file.is_file():
            target = source / file.relative_to(seed)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(file.read_bytes())
    (root / "tasks").mkdir()
    for split in ("train", "val"):
        shutil.copyfile(scene / "tasks" / (split + ".jsonl"), root / "tasks" / (split + ".jsonl"))
    legacy = yaml.safe_load((scene / ("co-rsi." + backend + ".yaml")).read_text(encoding="utf-8"))
    target = {key: legacy["runtime"][key] for key in ("max_tokens", "max_turns", "timeout")}
    profile = dict(
        runtime=target,
        worker=legacy["worker_runtime"],
        loop=dict(
            max_attempts=1,
            stage_timeout=legacy["worker_runtime"]["timeout"] + (90 if selected.external else 30),
            max_retries=0,
            total_timeout=1800,
        ),
        evaluation=dict(
            execution_timeout=target["timeout"] + (90 if selected.external else 30),
            grading_timeout=10,
            recovery=dict(max_retries=0),
        ),
        operators=dict(
            select=dict(use="greedy_best"),
            rollout=dict(use="full_or_random_sampler"),
            diagnose=dict(module="corsi.orchestration.operator.diagnose.native_agent", name="NativeDiagnose"),
            optimize=dict(module="corsi.orchestration.operator.optimize.native_agent", name="NativeOptimize"),
            filter=dict(use="resource_guard", config=dict(required_entries={"prompts/system.md": True})),
            gate=dict(
                module="corsi.orchestration.operator.gate.agent_gate",
                name="AgentGate",
                config=legacy["gate"],
            ),
        ),
    )
    profile["orchestrator"] = dict(use="default", config={}, operators=profile.pop("operators"))
    from tests.support.benchmarks import reference_answer

    module = reference_answer.__name__
    if external_benchmark:
        module = "smoke_benchmark"
        shutil.copyfile(reference_answer.__file__, root / f"{module}.py")
    recipe = _recipe(
        backend,
        selected,
        native,
        profile,
        dict(
            primary_metric="correct",
            benchmark=dict(
                module=module,
                name="ReferenceAnswerBenchmark",
                config=dict(train="tasks/train.jsonl", val="tasks/val.jsonl"),
            ),
        ),
    )
    path = root / "recipe.yaml"
    path.write_text(yaml.safe_dump(recipe, sort_keys=False), encoding="utf-8")
    return path
