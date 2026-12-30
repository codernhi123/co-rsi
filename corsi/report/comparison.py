# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Shared read-only checks for paired experiment inputs."""

import hashlib
import json
from pathlib import Path

import yaml

from corsi.contracts.methods import target_reference
from corsi.kernel.component_identity import frozen_target_binding
from corsi.report.reading_view import reading_directory, scoped_reading
from corsi.report.reporting import (
    committed_prepared,
    committed_runtime,
    open_committed_archive,
    prepared_declaration,
    run_directory,
)
from corsi.substrate.storage._archive_storage import read_regular


def require(condition, message):
    if not condition:
        raise ValueError(message)


def has_single_final_test(report):
    """Require a single recorded Test for an unambiguous final comparison."""
    evaluations = [e for e in report["evaluations"] if e["split"] == "test"]
    return len(evaluations) == 1


def tree(directory):
    root = Path(directory)
    result = {}
    for path in root.rglob("*"):
        require(not path.is_symlink(), "Resource symlinks are not supported")
        if path.is_file():
            result[path.relative_to(root).as_posix()] = (
                read_regular(root, path.relative_to(root).as_posix()),
                bool(path.stat().st_mode & 0o111),
            )
    require(result, "Missing resource tree")
    return result


def states(files):
    return {name: (state.content, state.executable) for name, state in files.items()}


def snapshot(directory, version):
    from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore

    return SnapshotStore(Path(directory), FileRules(lambda _: True, "offline pair audit"), create=False).load(version)


def prepared_target(root):
    target = yaml.safe_load(read_regular(root, "input/recipe.yaml"))["target"]
    adapter = target["adapter"]
    adapter["module"], adapter["name"] = target_reference(adapter)
    return target


def _committed_recipe(root, report):
    from corsi.kernel.state.run import validate

    directory = reading_directory(run_directory(root), sequence=report.get("sequence"))
    require((directory / "archive.jsonl").is_file(), "Missing committed Recipe archive")
    archive = open_committed_archive(directory, run_id=report.get("run_id"))
    identity = committed_runtime(archive, "recipe:identity")
    require(identity is not None, "Missing committed Recipe identity")
    validate(archive.directory, identity)
    return archive, identity


@scoped_reading
def committed_target(root, report):
    """Read the frozen execution binding without opening a backend environment."""
    _, identity = _committed_recipe(root, report)
    return frozen_target_binding(identity)


@scoped_reading
def benchmark_condition(root, report=None, *, evaluation=None):
    """Compare frozen tasks and conditions without reading private task inputs."""
    archive, identity = _committed_recipe(root, report or {})
    prepared = committed_prepared(archive)
    require(prepared is not None, "Missing committed Benchmark preparation")
    conditions = dict(prepared["conditions"])
    conditions.update(prepared_declaration(prepared, identity))
    if evaluation is not None:
        frozen = evaluation["conditions"]
        for recorded, declared in (
            ("grader", "grader_id"),
            ("runtime", "runtime_id"),
            ("primary_metric", "primary_metric"),
            ("metrics", "metrics"),
            ("grading_metering", "grading_metering"),
        ):
            require(
                frozen[recorded] == conditions.get(declared),
                f"Final evaluation {recorded} differs from committed Benchmark preparation",
            )
    private = prepared["private_artifacts"]
    grading = dict(conditions["grading"])
    ace_origins = grading.pop("ace_original_tasks", None)
    if ace_origins is not None:
        require(
            ace_origins in private and ace_origins["path"] == "preparation/private/ace-original-tasks.json",
            "Missing committed ACE original tasks reference",
        )
        private = [artifact for artifact in private if artifact != ace_origins]
    conditions["grading"] = grading
    return dict(
        members=[
            (
                task["split"],
                task["task_id"],
                task["content_id"],
                hashlib.sha256(
                    json.dumps(
                        task["public_input"],
                        sort_keys=True,
                        ensure_ascii=False,
                        allow_nan=False,
                    ).encode()
                ).hexdigest(),
            )
            for task in prepared["tasks"]
        ],
        private=sorted((ref["path"], ref["sha256"]) for ref in private),
        public=sorted((ref["path"], ref["sha256"]) for ref in prepared["public_artifacts"]),
        runtime=conditions.pop("runtime_id"),
        ace_origins=ace_origins["sha256"] if ace_origins is not None else None,
        conditions=conditions,
    )


def same_benchmark_runtime(left, right):
    left_origins, right_origins = left["ace_origins"], right["ace_origins"]
    if left_origins is None and right_origins is None:
        return left["runtime"] == right["runtime"]
    if left_origins is not None and right_origins is not None:
        return left_origins == right_origins and left["runtime"] == right["runtime"]
    base, wrapped = (left, right) if left_origins is None else (right, left)
    payload = dict(original=base["runtime"], ace_origins_sha256=wrapped["ace_origins"])
    digest = hashlib.sha256(
        json.dumps(
            payload,
            sort_keys=True,
            ensure_ascii=False,
            allow_nan=False,
        ).encode()
    ).hexdigest()
    return digest == wrapped["runtime"]


def check_benchmark_pair(left, right):
    for field, error in (
        ("members", "Paired task members or public inputs differ"),
        ("private", "Paired private scoring material differs"),
        ("public", "Paired public Benchmark artifacts differ"),
        ("conditions", "Paired Benchmark scoring or execution conditions differ"),
    ):
        require(left[field] == right[field], error)
    require(same_benchmark_runtime(left, right), "Paired Benchmark runtime identities differ")


@scoped_reading
def actual_target_models(directory, report):
    """Read actual model identities from trusted metering, never environment names."""
    if not report or not report.get("run_id") or not report.get("complete_read"):
        return set()
    from corsi.substrate.metering.llm_meter import UsageRecorder
    from corsi.substrate.storage.archive import Archive
    from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore

    root = Path(directory)
    run = root if (root / "archive.jsonl").is_file() else root / "run"
    run = reading_directory(run, sequence=report.get("sequence"))
    store = SnapshotStore(run, FileRules(lambda _: True, "model identity reading"), create=False)
    archive = Archive(run, report["run_id"], snapshots={report["run_id"]: store}, read_only=True)
    facts = UsageRecorder(archive).facts()
    models = set()
    for fact in facts:
        if fact["context"]["purpose"] != "target_usage":
            continue
        provider, model = fact.get("provider"), fact.get("model")
        if provider and model:
            models.add((provider, model))
    return models


def check_actual_models(experiments, *, reader=None):
    reader = actual_target_models if reader is None else reader
    identities = [reader(directory, report) for directory, report in experiments]
    require(
        identities and all(len(models) == 1 for models in identities),
        "Actual Task model identity is missing or nonunique; comparison is unverified",
    )
    require(
        all(models == identities[0] for models in identities[1:]),
        "Actual Task provider/model differs between baseline, candidate or transfer source",
    )
    provider, model = next(iter(identities[0]))
    return dict(actual_model_verified=True, target_model=dict(provider=provider, model=model))


def transfer_inputs(
    candidate,
    config,
    *,
    source_run=None,
    transfer=None,
    normalize_config=None,
    source_resolver=None,
    resource_reader=None,
    source_rebaser=None,
):
    """Revalidate a frozen transfer's source and bytes; stored audits are not authority."""

    from corsi.report.publication import metadata
    from corsi.report.transfer import rebase_source_export, resolve_source_run, selected_resources

    resolve_source = resolve_source_run if source_resolver is None else source_resolver
    read_resources = selected_resources if resource_reader is None else resource_reader
    rebase_export = rebase_source_export if source_rebaser is None else source_rebaser

    candidate_root = Path(candidate)
    if transfer is None:
        if (candidate_root / "reports/experiment.json").is_file():
            transfer = metadata(candidate_root).get("transfer")
        elif (candidate_root / "input/transfer-provenance.json").is_file():
            provenance_file = json.loads(read_regular(candidate_root, "input/transfer-provenance.json"))
            transfer = {"from": provenance_file["source_run"], "resources": provenance_file["resources"]}
    transfer = transfer or {}
    transfer_from = transfer.get("from")
    transfer_resources = transfer.get("resources")
    require(
        transfer_from and config["loop"]["max_attempts"] == 0,
        "Frozen target must have transfer source and zero attempts",
    )
    declared = resolve_source(transfer_from)
    source = declared if source_run is None else resolve_source(source_run)
    require(source == declared, "Explicit source run differs from the frozen transfer configuration")
    provenance, exported, initial = read_resources(source, transfer_resources)
    adapter = prepared_target(candidate)["adapter"]
    if normalize_config is None:
        from corsi.kernel.recipe import normalize_target_adapter_config

        candidate_adapter_config = normalize_target_adapter_config(
            adapter["config"], candidate_root / "input", reference=target_reference(adapter)
        )
    else:
        candidate_adapter_config = normalize_config(adapter["config"], candidate_root / "input")
    require(
        target_reference(adapter) == target_reference(provenance["target_adapter"])
        and candidate_adapter_config == provenance["target_adapter"]["config"],
        "Target adapter/model/budget differs from source",
    )

    def grafted(base, overlay, removed_paths):
        merged = dict(base)
        for item in removed_paths:
            merged.pop(item, None)
        merged.update(overlay)
        return merged

    actual = tree(candidate_root / "input/source")
    removed = provenance.get("removed", ())
    expected_files = grafted(initial, exported, removed)
    if actual != states(expected_files):
        exported, initial, removed = rebase_export(
            exported,
            initial,
            removed,
            adapter["config"].get("backend"),
        )
        expected_files = grafted(initial, exported, removed)
    require(
        actual == states(expected_files),
        "Transferred resources differ from source selected snapshot",
    )
    recorded = json.loads(read_regular(candidate, "input/transfer-provenance.json"))
    for key in ("source_run_id", "root_id", "selected_version", "resources", "files", "removed"):
        require(recorded[key] == provenance[key], "Transfer provenance differs: " + key)
    return provenance, states(initial), source


def check_inputs(baseline, candidate, *, reports=None, finals=None):
    from corsi.report.publication import execution_config, has_transfer, metadata, root_path, target_ref

    baseline, candidate = root_path(baseline), root_path(candidate)
    metas = [metadata(p) for p in (baseline, candidate)]
    configs = [execution_config(m) for m in metas]
    left, right = configs
    require(
        left["loop"]["max_attempts"] == 0 and not has_transfer(metas[0]),
        "Baseline must use initial resources and zero attempts",
    )
    # A zero-search baseline is reusable across optimization methods. Worker,
    # search operators and training budgets do not execute in that condition.
    targets = [target_ref(c) for c in configs]
    require(targets[0] == targets[1], "Paired configuration differs: target")
    require(left.get("evaluation") == right.get("evaluation"), "Paired configuration differs: evaluation")
    if "system_prompt" in left or "system_prompt" in right:
        require(left.get("system_prompt") == right.get("system_prompt"), "Paired configuration differs: system_prompt")
    require(left["loop"].get("run_seed") == right["loop"].get("run_seed"), "Paired run seeds differ")
    prepared = [
        benchmark_condition(root, (reports or {}).get(root), evaluation=(finals or {}).get(root))
        for root in (baseline, candidate)
    ]
    check_benchmark_pair(*prepared)
    require(prepared_target(baseline) == prepared_target(candidate), "Prepared Task adapters differ")
    return configs, tree(baseline / "input/source"), tree(candidate / "input/source")
