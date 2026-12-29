# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Plan and atomically publish a self-contained Recipe run."""

import copy
import hashlib
import os
import stat
import time
import uuid
from contextlib import ExitStack, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import NamedTuple

from filelock import lock_descriptor

from corsi.contracts.recipe import orchestrator_key, orchestrator_ref
from corsi.kernel.assembly import _rules, _validate_prepared
from corsi.kernel.checkpoint.algorithm import encode_state
from corsi.kernel.checkpoint.binding import checkpoint_for
from corsi.kernel.checkpoint.catalog import committed, open_source, select
from corsi.kernel.checkpoint.compatibility import accepts, normalize
from corsi.kernel.checkpoint.contracts import ImportContext
from corsi.kernel.checkpoint.restore import report_conditions
from corsi.kernel.evaluation.evaluation_records import EvaluationRecorder
from corsi.kernel.evaluation.evaluator import Evaluator
from corsi.kernel.evaluation.managed import construct, recipe_bindings
from corsi.kernel.recipe import normalize_recipe
from corsi.kernel.state.journal import Journal
from corsi.kernel.state.run import publish
from corsi.orchestration.assembly import operator_slots
from corsi.substrate.configuration import ConfigurationError, _merge
from corsi.substrate.process.pythonpath import (
    WorkspaceImportScope,
    effective_pythonpath_override,
    normalize_pythonpath,
)
from corsi.substrate.storage._archive_storage import (
    artifact_digest,
    encode_json,
    read_regular,
    sync_directory,
)
from corsi.substrate.storage.archive import Archive
from corsi.substrate.storage.snapshot_store import SnapshotStore, build_snapshot


def _sizes(directory):
    sizes = {}
    for path in directory.rglob("*"):
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISREG(info.st_mode):
            parts = path.relative_to(directory).parts
            group = parts[0] if len(parts) > 1 else "metadata"
            sizes[group] = sizes.get(group, 0) + info.st_size
    return sizes


def _isolate_operator_state(config, output):
    optimize = config["orchestrator"].get("operators", {}).get("optimize", {})
    options = optimize.get("config", {})
    recreated = []
    session = options.get("session")
    if isinstance(session, dict) and {"directory", "scope_id", "input_fingerprint"} <= session.keys():
        session["directory"] = str(output / "worker-sessions")
        session["scope_id"] = hashlib.sha256(os.fsencode(output)).hexdigest()
        session.pop("bundle_digest", None)
        options.pop("agent", None)
        recreated.append("worker_session")
    # The new run binds the installed implementation, including its derived pin.
    options.pop("implementation_digest", None)
    return recreated


def _read_verified(directory, ref):
    data = read_regular(directory, ref["path"])
    if hashlib.sha256(data).hexdigest() != ref["sha256"]:
        raise ValueError(f"Source artifact changed: {ref['path']}")
    return data


def _probe_conditions(source, root, config, prepared, reports, *, same_target):
    tasks = _validate_prepared(prepared, source.directory, config)
    # Component constructors receive a private runtime, just as they do during assembly.
    # Their cache initialization must not modify the source run or the requested output.
    with TemporaryDirectory(prefix="corsi-checkpoint-probe-") as temporary:
        directory = Path(temporary)
        store = SnapshotStore(directory, _rules(config["target"]))
        store.save(root)
        refs = prepared["public_artifacts"] + prepared["private_artifacts"]
        for ref in refs:
            path = directory / ref["path"]
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(_read_verified(source.directory, ref))
        target, grader = recipe_bindings(config, prepared, directory, source.run_id, root.snapshot_id)
        try:
            benchmark = construct(grader)
        except ValueError:
            return None, set()
        if not same_target or not reports:
            return prepared, set()
        evaluator = Evaluator(
            tasks,
            construct(target),
            benchmark,
            None,
            prepared=prepared,
            primary_metric=config["evaluation"].get("primary_metric"),
        )
        compatible = {
            report["evaluation_id"] for report in reports if report_conditions(evaluator, report, config["evaluation"])
        }
        return prepared, compatible


class BranchPlan(NamedTuple):
    source: Archive
    recipe: object
    config: dict
    state: dict | None
    prepared: dict | None
    pricing: dict | None
    snapshots: dict
    root_id: str
    reports: list
    summary: dict


def _branch_scope_paths(previous_config, override, *, base_dir, effective_override):
    if effective_override is not None:
        paths = list(effective_override)
    else:
        paths = [
            entry
            for entry in (previous_config.get("pythonpath") or ())
            if isinstance(entry, str) and entry and Path(entry).is_dir()
        ]
    if isinstance(override, dict) and override.get("pythonpath") is not None:
        try:
            extra = normalize_pythonpath(override.get("pythonpath"), base_dir=base_dir or Path.cwd())
        except (ConfigurationError, TypeError, ValueError):
            extra = []
        for entry in extra:
            if entry not in paths:
                paths.append(entry)
    return paths


def _plan(directory, selection, overrides, output, base_dir, *, pythonpath_override=None):
    effective_override = effective_pythonpath_override(pythonpath_override)
    source, store, identity = open_source(directory)
    previous = identity["config"]
    if overrides is not None and not isinstance(overrides, dict):
        raise ValueError("Recipe overrides must be a mapping")
    override = copy.deepcopy(overrides or {})
    scope_paths = _branch_scope_paths(
        previous,
        override,
        base_dir=base_dir,
        effective_override=effective_override,
    )
    with ExitStack() as scope_stack:
        if scope_paths:
            scope_stack.enter_context(WorkspaceImportScope(scope_paths))
        origin, state = select(source, orchestrator_key(previous["orchestrator"]), **selection)
        if state is not None:
            state = normalize(source.directory, state)
        flow = override.get("orchestrator", {})
        prev_ref = orchestrator_ref(previous["orchestrator"])
        if ("use" in flow or "module" in flow) and orchestrator_key(flow) != prev_ref.key:
            slots, _ = operator_slots(flow)
            operators = previous["orchestrator"]["operators"]
            previous = dict(
                previous,
                orchestrator={
                    "operators": {role: binding for role, binding in operators.items() if role in slots},
                },
            )
        evaluation = override.get("evaluation", {})
        benchmark = evaluation.get("benchmark", {})
        old_benchmark = identity["config"]["evaluation"]["benchmark"]
        if any(key in benchmark and benchmark[key] != old_benchmark.get(key) for key in ("use", "name", "module")):
            previous = copy.deepcopy(previous)
            previous["evaluation"].pop("benchmark")
        config = _merge(previous, override)
        if state and not accepts(orchestrator_key(config["orchestrator"]), state["method"], state["schema_version"]):
            raise ValueError(
                f"orchestrator cannot consume {state['method']} checkpoint schema "
                f"{state['schema_version']}. "
                "Select a candidate to start a different search."
            )
        if {"source", "context"} & override.get("target", {}).keys():
            raise ValueError("Target inputs are supplied by the selected snapshot")
        config["target"]["source"] = str(output / "snapshots")
        config["target"].pop("context", None)
        recreated = _isolate_operator_state(config, output)
        normalized = normalize_recipe(
            config,
            base_dir=base_dir or Path.cwd(),
            frozen=True,
            pythonpath_override=effective_override,
        )
        config = normalized.config
        reuse_tasks = config["evaluation"]["benchmark"] == old_benchmark
        prepared = committed(source, "recipe:benchmark") if reuse_tasks else None
        loaded = None
        if state:
            reader = checkpoint_for(config["orchestrator"])
            payload = encode_state(state["state"]) if state.get("legacy") else state["state"]
            loaded = reader.load(payload, state["state_version"])
        budget_override = override.get("loop", {}).get("budget", {})
        pricing = committed(source, "recipe:pricing") if "price_file" not in budget_override else None
        root_id = identity["expected_root"] if state else origin["snapshot_id"]
        snapshot_refs = state["snapshots"] if state else []
        snapshots = {root_id: store.load(root_id)}
        for ref in snapshot_refs:
            path = ref["path"]
            sid = Path(path).stem
            if path != f"snapshots/{sid}.json" or artifact_digest(source.directory, path) != ref["sha256"]:
                raise ValueError(f"Checkpoint snapshot integrity failure: {path}")
            snapshots[sid] = store.load(sid)
        if state is None:
            snapshots = {root_id: build_snapshot(snapshots.get(root_id).files)}
        evaluation_ids = list(state["evaluations"]) if state else []
        if state:
            witness = checkpoint_for(state["method"]).witness_id(state["completed_round"])
            if witness:
                row = source.evaluation(witness)
                if row and row["event"]["metadata"].get("complete") and witness not in evaluation_ids:
                    evaluation_ids.append(witness)
        recorded_reports = []
        for evaluation_id in evaluation_ids:
            event = source.evaluation(evaluation_id)["event"]
            fact = EvaluationRecorder(source).load(evaluation_id)[-1]
            recorded_reports.append((event, fact))
        compatible = set()
        if prepared:
            prepared, compatible = _probe_conditions(
                source,
                snapshots.get(root_id),
                config,
                prepared,
                [fact["report"] for _, fact in recorded_reports],
                same_target=config["target"]["adapter"] == identity["config"]["target"]["adapter"],
            )
        reports, refs = [], {}
        if prepared:
            for ref in prepared["public_artifacts"] + prepared["private_artifacts"]:
                refs[ref["path"]] = ref
        if pricing:
            refs[pricing["path"]] = pricing
            config["loop"]["budget"]["price_file"] = str(output / pricing["path"])
        old_scores = []
        for event, fact in recorded_reports:
            report = fact["report"]
            evaluation_id = report["evaluation_id"]
            origin_report = event["metadata"].get("imported_from") or dict(
                run_id=source.run_id,
                evaluation_id=evaluation_id,
            )
            if evaluation_id not in compatible:
                old_scores.append(
                    dict(
                        source=origin_report,
                        snapshot_id=report["snapshot_id"],
                        conditions=report["conditions"],
                        conditions_id=report["conditions_id"],
                        metrics=report["metrics"],
                    )
                )
                continue
            for item in report["items"]:
                for call in item["calls"]:
                    receipt = call.get("result") or call.get("failure_facts", {})
                    for ref in receipt.get("artifacts", []):
                        refs[ref["path"]] = ref
            reports.append((event, fact))
        scoring_context_changed = (
            old_scores
            or not prepared
            or config["target"]["adapter"] != identity["config"]["target"]["adapter"]
            or not recorded_reports
            and config["evaluation"] != identity["config"]["evaluation"]
        )
        scored = {fact["report"]["snapshot_id"] for _, fact in reports if fact["report"]["split"] == "val"}
        planned = ()
        if state:
            context = ImportContext(
                source_config=identity["config"],
                target_config=config,
                scoring_context_changed=bool(scoring_context_changed),
                valid_validation_scores=frozenset(scored),
            )
            plan = checkpoint_for(config["orchestrator"]).plan_import(loaded, context)
            planned = tuple(plan.reevaluate)
            imported_ids = set(snapshots)
            for snapshot_id in planned:
                if snapshot_id not in imported_ids:
                    raise ValueError(f"Import plan references a snapshot that was not imported: {snapshot_id}")
        paths = {
            *refs,
            *(f"snapshots/{sid}.json" for sid in snapshots),
            *store.referenced_object_paths(snapshots.keys()),
        }
        payload_bytes = sum(len(read_regular(source.directory, path)) for path in paths)
        report_bytes = sum(len(encode_json(fact)) for _, fact in reports)

        summary = dict(
            branched_from=origin,
            start_round=state["next_round"] if state else 1,
            overrides=override,
            inherit=dict(tasks=prepared is not None, evaluations=[event["evaluation_id"] for event, _ in reports]),
            rebuild=[*recreated, *([] if prepared else ["benchmark"])],
            reevaluate=list(planned),
            previous_scores=old_scores,
            source_bytes=_sizes(source.directory),
            snapshots=sorted(snapshots),
            artifacts=sorted(refs.values(), key=lambda ref: ref["path"]),
            estimated_copy_bytes=payload_bytes + report_bytes,
        )
        return BranchPlan(source, normalized, config, state, prepared, pricing, snapshots, root_id, reports, summary)


def preview(directory, *, selection, overrides=None, output=None, base_dir=None, pythonpath_override=None):
    destination = Path(output).resolve() if output else Path(directory).resolve()
    return _plan(
        directory,
        selection,
        overrides,
        destination,
        base_dir,
        pythonpath_override=pythonpath_override,
    ).summary


def create(
    directory,
    output,
    *,
    selection,
    overrides=None,
    base_dir=None,
    cancelled=lambda: False,
    pythonpath_override=None,
):
    output = Path(output).absolute()
    if output.is_symlink():
        raise ValueError("Branch destination must not be a symlink")
    output = output.resolve()
    source_directory = Path(directory).resolve()
    if output == source_directory or source_directory in output.parents:
        raise ValueError("Branch destination must be independent of the source")
    if not output.parent.is_dir():
        raise ValueError("Branch destination parent must exist")
    with _destination_lock(output):
        if output.exists() or output.is_symlink():
            raise FileExistsError(f"Branch destination already exists: {output}")
        effective_override = effective_pythonpath_override(pythonpath_override)
        plan = _plan(
            directory,
            selection,
            overrides,
            output,
            base_dir,
            pythonpath_override=effective_override,
        )
        scope_paths = _branch_scope_paths(
            plan.config,
            overrides,
            base_dir=base_dir,
            effective_override=effective_override,
        )
        with TemporaryDirectory(prefix=".checkpoint-", dir=output.parent) as temporary:
            stage = Path(temporary) / "run"
            result = _import(stage, plan, cancelled, scope_paths=tuple(scope_paths))
            if cancelled():
                raise InterruptedError("Checkpoint import cancelled")
            if output.exists() or output.is_symlink():
                raise FileExistsError(f"Branch destination already exists: {output}")
            stage.rename(output)
            sync_directory(output.parent)
        return result


@contextmanager
def _destination_lock(output):
    # Keep one persistent inode so concurrent publishers always contend on the same lock.
    path = output.parent / ".checkpoint.lock"
    if output == path:
        raise ValueError("Branch destination uses the reserved checkpoint lock name")
    with path.open("a+b") as stream:
        lock_descriptor(stream.fileno())
        yield


def _import(stage, plan, cancelled, *, scope_paths=None):
    source, recipe, config, state, prepared, pricing, snapshots, root_id, reports, summary = plan
    if scope_paths is None:
        effective_paths = _branch_scope_paths(
            config,
            None,
            base_dir=None,
            effective_override=effective_pythonpath_override(),
        )
    else:
        effective_paths = list(scope_paths)
    with ExitStack() as scope_stack:
        if effective_paths:
            scope_stack.enter_context(WorkspaceImportScope(effective_paths))
        store = SnapshotStore(stage, _rules(config["target"]))
        run_id = f"corsi-{uuid.uuid4().hex}"
        archive = Archive(stage, run_id, snapshots={run_id: store})
        journal = Journal(archive)
        for ref in summary["artifacts"]:
            if cancelled():
                raise InterruptedError("Checkpoint import cancelled")
            archive.write_artifact(ref["path"], _read_verified(source.directory, ref))
        for snapshot in snapshots.values():
            store.save(snapshot)
        sync_directory(store.directory)
        if store.cas.objects_dir.is_dir():
            sync_directory(store.cas.objects_dir)
        root = snapshots[root_id]
        now = time.time()
        timeout = config["loop"]["total_timeout"]
        identity = dict(
            config=config,
            implementations=recipe.implementations,
            run_id=run_id,
            started_at=now,
            deadline=now + timeout if timeout else None,
            expected_root=root.snapshot_id,
        )
        _, fixed = operator_slots(config["orchestrator"])
        if fixed:
            identity["fixed_operator_stages"] = sorted(fixed)
        journal.put("recipe:identity", identity)
        journal.put("recipe:root", dict(root_id=root.snapshot_id))
        journal.put("branch:import", {key: value for key, value in summary.items() if key != "source_bytes"})
        if pricing:
            journal.put("recipe:pricing", pricing)
        if prepared:
            _validate_prepared(prepared, stage, config)
            journal.put("recipe:benchmark", prepared)
        journal.event(
            "root-snapshot",
            "snapshot_recorded",
            snapshot=dict(run_id=run_id, snapshot_id=root.snapshot_id),
        )
        if state:
            stored = dict(
                schema_version=state["schema_version"],
                method=state["method"],
                completed_round=state["completed_round"],
                next_round=state["next_round"],
                state_version=state["state_version"],
                state=encode_state(state["state"]),
                metric_calls=state["metric_calls"],
                planning_run_id=state["planning_run_id"],
                changes=state["changes"],
                snapshots=state["snapshots"],
                requested_snapshots=state["requested_snapshots"],
                evaluations=state["evaluations"],
                candidate_nodes=state.get("candidate_nodes", []),
            )
            journal.put("branch:state", stored)
            reader = checkpoint_for(config["orchestrator"])
            payload = reader.load(stored["state"], stored["state_version"])
            shown = reader.display(payload)
            population = shown.get("population")
            if population is None:
                population = list(snapshots)
            nodes = state.get("candidate_nodes", [])
            artifacts = []
            if nodes:
                artifacts.append(archive.write_json_artifact("checkpoints/imported-candidates.json", nodes))
            journal.event(
                "branch:retained",
                "checkpoint_imported",
                artifacts=artifacts,
                metadata=dict(
                    branched_from=summary["branched_from"],
                    population=population,
                    current_version=shown.get("current_version"),
                    method=state["method"],
                ),
            )
            for snapshot in snapshots.values():
                if snapshot.snapshot_id != root.snapshot_id:
                    journal.event(
                        f"branch:snapshot:{snapshot.snapshot_id}",
                        "snapshot_recorded",
                        snapshot=dict(run_id=run_id, snapshot_id=snapshot.snapshot_id),
                    )
        for event, fact in reports:
            recorder = EvaluationRecorder(
                archive,
                imported_from=event["metadata"].get("imported_from")
                or {
                    "run_id": source.run_id,
                    "evaluation_id": event["evaluation_id"],
                },
            )
            report = fact["report"]
            report.update(run_id=run_id, attempt_id=None)
            from corsi.contracts.evaluation import validate_report

            validate_report(report)
            recorder(fact)
        publish(stage)
        journal.events.close()
        sizes = _sizes(stage)
        return dict(
            summary, run_id=run_id, status="created", initial_bytes=sum(sizes.values()), initial_bytes_by_category=sizes
        )
