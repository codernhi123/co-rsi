# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Shared test components for experiment pair conditions fixtures."""

import hashlib
import json
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import yaml

from corsi.contracts.benchmark import f1, metric
from corsi.contracts.models import FileState
from corsi.kernel.state.journal import Journal
from corsi.report import catalog as catalog
from corsi.report import comparison as comparison
from corsi.report.publication import LAYOUT
from corsi.substrate.storage.archive import Archive
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore, build_snapshot


def identity(run_id, *, target=None, **evaluation):
    return dict(
        run_id=run_id,
        implementations={},
        config=dict(
            schema_version=1,
            orchestrator={},
            evaluation=evaluation,
            loop=dict(budget=dict(currency="USD", cost_basis="estimate")),
            **({"target": target} if target is not None else {}),
        ),
    )


def score_conditions(*, elapsed=False):
    definitions = (
        dict(
            elapsed=metric(
                "Elapsed", "Execution time", failure_score=60, unit="s", direction="minimize", format="number"
            )
        )
        if elapsed
        else dict(correct=metric("Hard", "Exact answer match", failure_score=0), f1=f1())
    )
    return dict(
        grader="fixture/v1",
        runtime="data/v1",
        primary_metric=next(iter(definitions)),
        metrics=definitions,
        grading_metering=dict(mode="none", no_model=True),
    )


def commit_preparation(root, counts, *, change=None, elapsed=False):
    run = root / "run"
    store = SnapshotStore(run, FileRules(lambda _: True, "pair fixture"))
    source = comparison.tree(root / "input/source")
    snapshot = store.save(
        build_snapshot({path: FileState(data, executable=executable) for path, (data, executable) in source.items()})
    )
    archive = Archive(run, "unit", snapshots={"unit": store})
    journal = Journal(archive)
    journal.put(
        "recipe:identity",
        identity(
            "unit",
            target=yaml.safe_load((root / "input/recipe.yaml").read_text())["target"],
            benchmark={"module": "missing_grader", "name": "Grader"},
        ),
    )
    journal.put("recipe:root", dict(root_id=snapshot.snapshot_id))
    journal.put("recipe:prepared", {})
    conditions = score_conditions(elapsed=elapsed)
    conditions["grader_id"] = conditions.pop("grader")
    conditions["runtime_id"] = conditions.pop("runtime")
    private = [
        archive.write_json_artifact(
            "preparation/private/answers.json", ["another" if change == "private" else "answer"]
        )
    ]
    conditions.update(execution={}, grading={"answers": private[0]})
    tasks = [
        dict(
            task_id=f"{split}-{ordinal}",
            content_id=f"{split}-{ordinal}" if change != "members" else f"{split}-{ordinal}-changed",
            split=split,
            public_input={"prompt": "different public question" if change == "public_input" else "question"},
            repetition=0,
            seed=None,
        )
        for split, amount in counts.items()
        for ordinal in range(amount)
    ]
    if change == "ace":
        ace = archive.write_json_artifact("preparation/private/ace-original-tasks.json", tasks)
        private.append(ace)
        conditions["grading"]["ace_original_tasks"] = ace
        conditions["runtime_id"] = hashlib.sha256(
            json.dumps(
                dict(original=conditions["runtime_id"], ace_origins_sha256=ace["sha256"]),
                sort_keys=True,
                ensure_ascii=False,
            ).encode()
        ).hexdigest()
    elif change == "scoring":
        conditions["grader_id"] = "different"
    elif change == "runtime":
        conditions["runtime_id"] = "different-run"
    journal.put(
        "recipe:benchmark",
        dict(
            schema_version=2,
            tasks=tasks,
            public_artifacts=[],
            private_artifacts=private,
            conditions=conditions,
        ),
    )
    return snapshot.snapshot_id


def config(tokens=16384, *, name="example", attempts=0, sealed_only=False):
    return dict(
        name=name,
        agent=dict(
            backend="liteagent",
            resources="fixed",
            target=dict(
                model_env="MODEL_NAME",
                max_tokens=tokens,
                max_turns=10,
                timeout=300 if tokens == 16384 else 600,
            ),
            worker=dict(model_env="WORKER_MODEL_NAME"),
        ),
        benchmark=dict(
            use="nq" if sealed_only else "searchqa",
            config=dict(
                source="unit",
                counts=dict(train=0 if sealed_only else 1, val=0 if sealed_only else 1, test=1),
            ),
        ),
        evaluation=dict(repetitions=1),
        system_prompt="initial instruction",
        loop=dict(max_attempts=attempts, run_seed=42),
    )


def prepared(root, value, *, resources=None, change=None, elapsed=False, commit=True, transfer=None):
    (root / "reports").mkdir(parents=True)
    (root / "input/source").mkdir(parents=True)
    for path, content in (resources or {"prompts/system.md": b"initial"}).items():
        file = root / "input/source" / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(content)
    recipe = dict(
        target=dict(
            source="source",
            adapter=dict(
                module="corsi.adapters.target.harness.legacy",
                name="SnapshotHarness",
                config=dict(value["agent"]["target"], backend="liteagent"),
            ),
        )
    )
    (root / "input/recipe.yaml").write_text(yaml.safe_dump(recipe), encoding="utf-8")
    metadata = dict(schema_version=1, layout=LAYOUT, experiment=dict(config=value))
    if transfer is not None:
        metadata["transfer"] = transfer
    (root / "reports/experiment.json").write_text(json.dumps(metadata), encoding="utf-8")
    if commit:
        commit_preparation(root, value["benchmark"]["config"]["counts"], change=change, elapsed=elapsed)
    return root


def finished(value=0.5, *, frozen=False, model="same", root="root", elapsed=False, runtime=None):
    conditions = score_conditions(elapsed=elapsed)
    if runtime is not None:
        conditions["runtime"] = runtime
    return dict(
        run_id="unit",
        complete_read=True,
        status="stopped",
        model=model,
        mode="frozen_evaluation" if frozen else "evolution",
        reason="evaluation_only" if frozen else "attempt_limit",
        root_id=root,
        selected_version=root if frozen else "selected",
        attempts=[],
        usage={},
        evaluations=[
            dict(
                split="test",
                complete=True,
                coverage=1,
                snapshot_id=root if frozen else "selected",
                metrics={conditions["primary_metric"]: value},
                conditions=conditions,
                valid=1,
                planned=1,
                failure_scored=0,
                denominator=1,
            )
        ],
    )


def identities(monkeypatch):
    monkeypatch.setattr(
        catalog,
        "target_models",
        lambda path, report: {("provider", report["model"])} if report else set(),
    )
    monkeypatch.setattr(catalog, "check_archived_root", lambda *_: None)


def transfer_fixture(tmp_path, monkeypatch):
    identities(monkeypatch)
    left = config(32768, sealed_only=True)
    right = deepcopy(left)
    source = tmp_path / "source/run"
    resources = ["prompt", "skill", "config"]
    initial_bytes = {
        "prompts/system.md": b"initial",
        "skills/example/SKILL.md": b"initial skill",
        "agent.yaml": b"initial config",
    }
    selected_bytes = {
        "prompts/system.md": b"evolved",
        "skills/example/SKILL.md": b"updated skill",
        "agent.yaml": b"updated config",
    }
    baseline = prepared(tmp_path / "baseline", left, resources=initial_bytes)
    candidate = prepared(
        tmp_path / "transfer",
        right,
        resources=selected_bytes,
        transfer={"from": str(source), "resources": resources},
    )
    from corsi.harness.harness_options import normalize_native

    adapter = yaml.safe_load((candidate / "input/recipe.yaml").read_text())["target"]["adapter"]
    adapter["config"] = normalize_native(adapter["config"], candidate / "input")
    initial = {path: FileState(content) for path, content in initial_bytes.items()}
    selected = {path: FileState(content) for path, content in selected_bytes.items()}
    proof = dict(
        source_run_id="source",
        root_id="initial",
        selected_version="chosen",
        resources=resources,
        files={
            path: dict(sha256=hashlib.sha256(content).hexdigest(), executable=False)
            for path, content in selected_bytes.items()
        },
        removed=[],
        target_adapter=adapter,
    )
    (candidate / "input/transfer-provenance.json").write_text(json.dumps(proof))
    from corsi.application import resource_transfer
    from corsi.report import transfer as report_transfer

    monkeypatch.setattr(resource_transfer, "resolve_source_run", lambda path: Path(path).resolve())
    monkeypatch.setattr(resource_transfer, "selected_resources", lambda *_: (proof, selected, initial))
    monkeypatch.setattr(report_transfer, "resolve_source_run", lambda path: Path(path).resolve())
    monkeypatch.setattr(report_transfer, "selected_resources", lambda *_: (proof, selected, initial))
    monkeypatch.setattr(comparison, "snapshot", lambda *_: SimpleNamespace(files=selected))
    source_report = finished(0.5)
    from corsi.report import reporting

    read_report = reporting.read_report
    monkeypatch.setattr(
        reporting,
        "read_report",
        lambda path: source_report if str(path) == str(source) else read_report(path),
    )
    return baseline, candidate, left, right, source_report, proof
