# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Thin preparation/run composition with generated reading views.

All evolution, accounting, ownership of run/, and recovery remain in the
public Recipe/RunSession APIs. This module has no evolution loop.
"""

import hashlib
import json
import os
import sys
import uuid
from contextlib import ExitStack, contextmanager, redirect_stderr, redirect_stdout
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import yaml

from corsi.application.experiment import effective_experiment_config, load_experiment, prepare_validated_experiment
from corsi.report.publication import LAYOUT, clean, metadata, owner, publish, root_path, summarize
from corsi.substrate.storage._archive_storage import checked_path, ensure_directory, read_regular
from corsi.substrate.telemetry.command_logging import _Log


def _time():
    return datetime.now(UTC).isoformat()


def _harness_identity(resolved):
    if resolved["config"]["target"]["backend"] == "liteagent":
        from corsi.harness.liteagent import IMPLEMENTATION

        return {"harness_implementation": IMPLEMENTATION}
    return {}


def _operation_digest(resolved, operation, dataset_plan, transfer=None):
    payload = [resolved["sha256"], operation, dataset_plan]
    if transfer is not None:
        payload.append(transfer)
    key = json.dumps(payload, sort_keys=True)
    return hashlib.sha256(key.encode()).hexdigest()


@contextmanager
def stage(root, name, *, progress_factory=None):
    status = dict(stage=name, outcome="started", at=_time())
    publish(root, "logs/last-command.json", json.dumps(status))
    path = checked_path(root, f"logs/{name}.log", create_parents=True)
    if path.exists() and path.stat().st_nlink != 1:
        raise ValueError("Experiment log cannot be an aliased file")
    with path.open("a", encoding="utf-8") as stream:
        stream.write(f"\n--- {status['at']} {name} ---\n")
        log = _Log(stream)
        failure = None
        try:
            from corsi.report.progress import Progress as DefaultProgress

            progress_cls = DefaultProgress if progress_factory is None else progress_factory
            sink = SimpleNamespace(write=log.progress, flush=log.flush)
            with progress_cls(root, name, sys.stderr, sink), redirect_stdout(log), redirect_stderr(log):
                yield
        except BaseException as exc:
            failure = exc
            status.update(outcome="failed", error=clean(f"{type(exc).__name__}: {exc}")[:2000])
            try:
                log.write(status["error"] + "\n")
            except Exception as logging_error:
                exc.add_note("Stage log could not be written: " + clean(str(logging_error)))
            raise
        else:
            status["outcome"] = "completed"
        finally:
            try:
                log.finish()
                publish(root, "logs/last-command.json", json.dumps(status, ensure_ascii=False))
            except Exception as logging_error:
                if failure is None:
                    raise
                failure.add_note("Stage diagnostics could not be completed: " + clean(str(logging_error)))


def _emit_warnings(items, root=None):
    from corsi.substrate.configuration import dedupe_warnings, format_warning
    from corsi.substrate.telemetry.runtime_logging import progress_logger

    warnings = dedupe_warnings(items)
    if warnings:
        warning_log = progress_logger(__name__, sys.stderr)
        for item in warnings:
            warning_log.warning("%s", format_warning(item))
    if root is not None and warnings:
        publish(root, "reports/warnings.json", json.dumps(warnings, ensure_ascii=False, indent=2))
    return warnings


def _initialize(
    directory,
    config,
    *,
    dataset_cache=None,
    offline=False,
    cancelled=lambda: False,
    evaluate_only=False,
    transfer=None,
    plan=None,
):
    # Validate before creating output, so an invalid YAML leaves no partial tree.
    from corsi.application.experiment import validate_experiment

    plan = (
        plan
        if plan is not None
        else validate_experiment(
            config,
            Path(directory) / "input",
            run_dir=directory,
            dataset_cache=dataset_cache,
            offline=offline,
            cancelled=cancelled,
            operation=_action(False, evaluate_only),
            transfer=transfer,
        )
    )
    resolved = plan["resolved"]
    operation = "evaluate" if evaluate_only else "run"
    dataset_plan = plan["profile"]["dataset_plan"]
    transfer_record = (
        {
            "from": plan["transfer"]["source_run"],
            "resources": list(plan["transfer"]["resources"]),
        }
        if plan.get("transfer") is not None
        else None
    )
    root = root_path(directory)
    if root.exists() and any(root.iterdir()):
        raise ValueError("New experiment output must be empty; use --resume for a managed experiment")
    ensure_directory(root)
    with owner(root, ".experiment.lock"):
        # Another creator may have acquired/released ownership before us.
        if (root / "reports/experiment.json").exists():
            raise ValueError("Experiment output was already initialized")
        publish(
            root,
            "reports/experiment.yaml",
            yaml.safe_dump(resolved["config"], allow_unicode=True, sort_keys=False),
        )
        persisted_resolved = {k: v for k, v in resolved.items() if k != "warnings"}
        record = dict(
            schema_version=1,
            layout=LAYOUT,
            created_at=_time(),
            experiment=persisted_resolved,
            operation=operation,
            operation_sha256=_operation_digest(resolved, operation, dataset_plan, transfer=transfer_record),
            dataset_plan=dataset_plan,
            **_harness_identity(resolved),
        )
        if transfer_record is not None:
            record["transfer"] = transfer_record
        publish(
            root,
            "reports/experiment.json",
            json.dumps(
                record,
                ensure_ascii=False,
                indent=2,
            ),
        )
    return root


def _configuration(root):
    meta = metadata(root, canonical=False)
    raw = read_regular(root, "reports/experiment.yaml")
    if len(raw) > 1024 * 1024:
        raise ValueError("Frozen experiment YAML exceeds size limit")
    # Frozen metadata and its YAML projection are checked without opening authors' inputs.
    from corsi.substrate.yaml_config import load_configuration

    flat = load_configuration(raw)
    from corsi.application.recipe.composition import verify_frozen

    verify_frozen(meta["experiment"], flat)
    if "operation_sha256" in meta and (
        meta.get("operation") not in ("run", "evaluate")
        or meta["operation_sha256"]
        != _operation_digest(
            meta["experiment"], meta["operation"], meta.get("dataset_plan"), transfer=meta.get("transfer")
        )
    ):
        raise ValueError("Frozen experiment operation changed; use a new output directory")
    return root / "reports/experiment.yaml"


def _action(prepare_only, evaluate_only):
    return "prepare" if prepare_only else "evaluate" if evaluate_only else "run"


def _validate_action(resolved, action):
    from corsi.application.recipe.composition import validate_action

    validate_action(resolved, action)


def _check_prepared_recipe(root):
    recorded = json.loads(read_regular(root, "reports/input.json"))
    if hashlib.sha256(read_regular(root, "input/recipe.yaml")).hexdigest() != recorded["recipe_sha256"]:
        raise ValueError("Prepared Recipe changed; use a new experiment directory")
    for path, digest in recorded.get("dataset_files", {}).items():
        if hashlib.sha256(read_regular(root, f"input/{path}")).hexdigest() != digest:
            raise ValueError(f"Prepared Benchmark dataset file changed: {path}")
    if "dataset_manifest_sha256" in recorded and (
        hashlib.sha256(read_regular(root, "input/dataset/manifest.json")).hexdigest()
        != recorded["dataset_manifest_sha256"]
    ):
        raise ValueError("Prepared dataset manifest changed; use the original input")


def _prepare(root, *, dataset_cache, offline, cancelled, plan, progress_factory=None):
    _configuration(root)
    destination = root_path(root / "input")
    if destination.exists():
        if not (destination / "recipe.yaml").is_file():
            raise ValueError("Managed input is incomplete; retained input must not be overwritten")
        _check_prepared_recipe(root)
        return destination / "recipe.yaml"
    ensure_directory(root / "_debug")
    temporary = root / "_debug" / ("prepare-" + uuid.uuid4().hex)
    with stage(root, "prepare", progress_factory=progress_factory):
        if cancelled():
            raise InterruptedError("Experiment preparation cancelled")
        prepare_validated_experiment(plan, temporary, dataset_cache=dataset_cache, offline=offline, cancelled=cancelled)
        dataset_files = {
            item["path"]: hashlib.sha256(read_regular(temporary, item["path"])).hexdigest()
            for item in (plan["profile"]["dataset_plan"] or {}).get("generated_resources", ())
            if item["kind"] == "file"
        }
        publish(
            root,
            "reports/input.json",
            json.dumps(
                dict(
                    recipe_sha256=hashlib.sha256(read_regular(temporary, "recipe.yaml")).hexdigest(),
                    dataset_files=dataset_files,
                )
            ),
        )
        os.replace(temporary, destination)
    # Keep _debug only when there is retained preparation evidence.
    if not any((root / "_debug").iterdir()):
        (root / "_debug").rmdir()
    return destination / "recipe.yaml"


def _validate_run_dataset(config, *, prepare_only, evaluate_only, pythonpath_override=None):
    if prepare_only or evaluate_only or config["evaluation"]["benchmark"]["config"].get("counts", {}).get("val"):
        return
    from corsi.orchestration.assembly import required_training_splits
    from corsi.substrate.process.pythonpath import WorkspaceImportScope, effective_pythonpath_override

    flow = config.get("orchestrator") or {}
    with WorkspaceImportScope(effective_pythonpath_override(pythonpath_override) or config.get("pythonpath") or ()):
        if "val" in required_training_splits(flow):
            raise ValueError("Sealed-only datasets require corsi evaluate")


def execute(
    directory,
    *,
    config=None,
    resume=False,
    prepare_only=False,
    dataset_cache=None,
    offline=False,
    audit_final=False,
    evaluate_only=False,
    cancelled=lambda: False,
    recover_train=None,
    recover_ahe_validation=None,
    transfer=None,
    progress_factory=None,
    pythonpath_override=None,
):
    recovery = {}
    if recover_train is not None:
        recovery["recover_train"] = recover_train
    if recover_ahe_validation is not None:
        recovery["recover_ahe_validation"] = recover_ahe_validation
    if len(recovery) > 1:
        raise ValueError("Request one evaluation recovery at a time")
    recovery_label = "Train" if recover_train is not None else "Validation"
    if recovery:
        if not resume or prepare_only or evaluate_only:
            raise ValueError(f"{recovery_label} recovery requires resuming an existing evolution")
    if resume and config is not None:
        raise ValueError("--resume uses the frozen configuration; do not pass --config")
    if not resume and config is None:
        raise ValueError("A new experiment requires --config")
    if transfer is not None:
        if resume:
            raise ValueError("--resume uses the frozen transfer metadata; do not pass --from-run")
        if not prepare_only and not evaluate_only:
            raise ValueError("--from-run requires corsi evaluate or corsi prepare")
    plan = None
    if resume:
        root = root_path(directory)
    else:
        from corsi.application.experiment import validate_experiment

        plan = validate_experiment(
            config,
            Path(directory) / "input",
            run_dir=directory,
            dataset_cache=dataset_cache,
            offline=offline,
            cancelled=cancelled,
            operation=_action(prepare_only, evaluate_only),
            transfer=transfer,
            pythonpath_override=pythonpath_override,
        )
        _validate_action(plan["resolved"], _action(prepare_only, evaluate_only))
        _validate_run_dataset(
            plan["resolved"]["config"],
            prepare_only=prepare_only,
            evaluate_only=evaluate_only,
            pythonpath_override=pythonpath_override,
        )
        root = _initialize(
            directory,
            config,
            dataset_cache=dataset_cache,
            offline=offline,
            cancelled=cancelled,
            evaluate_only=evaluate_only,
            transfer=transfer,
            plan=plan,
        )
    checked = plan["checked_recipe"] if plan is not None else None
    _configuration(root)
    meta = metadata(root)
    experiment = meta["experiment"]
    source_config = experiment["config"]
    source_evolves = source_config["loop"]["max_attempts"] > 0
    if evaluate_only is None:
        from corsi.application.recipe.loader import run_mode

        evaluate_only = (
            meta.get("operation") == "evaluate" or bool(meta.get("transfer")) or run_mode(source_config) == "baseline"
        )
        if not evaluate_only and (root / "run/archive.jsonl").is_file():
            from corsi.report.reporting import read_report

            evaluate_only = read_report(root / "run").get("mode") == "frozen_evaluation"
    _validate_action(metadata(root, canonical=False)["experiment"], _action(prepare_only, evaluate_only))
    if source_evolves:
        recorded_evaluation = meta.get("operation") == "evaluate"
        if prepare_only:
            evaluate_only = recorded_evaluation
        elif bool(evaluate_only) != recorded_evaluation:
            command = "evaluate" if recorded_evaluation else "run"
            raise ValueError(f"Frozen experiment operation requires corsi {command} --resume")
    _validate_run_dataset(
        source_config,
        prepare_only=prepare_only,
        evaluate_only=evaluate_only,
        pythonpath_override=pythonpath_override,
    )
    if recovery:
        if evaluate_only or not source_evolves or not (root / "run/archive.jsonl").is_file():
            raise ValueError(f"{recovery_label} recovery requires a prepared evolution archive")
    if resume:
        # Validate before refreshing logs or reports in an existing experiment.
        from corsi.application.doctor import PreflightError, environment_checks, failed, input_resource_checks
        from corsi.kernel.recipe import load_recipe

        if not (root / "run/archive.jsonl").is_file():
            receipt = metadata(root, canonical=False)
            expected = _harness_identity(receipt["experiment"])
            if any(receipt.get(key) != value for key, value in expected.items()):
                raise ValueError("Frozen LiteAgent implementation changed. Resume with the original release.")
        prepared_input = root / "input/recipe.yaml"
        if prepared_input.is_file():
            _check_prepared_recipe(root)
            from corsi.substrate.process.pythonpath import effective_pythonpath_override

            effective_override = effective_pythonpath_override(pythonpath_override)
            checked = load_recipe(
                prepared_input,
                cancelled=cancelled,
                frozen=bool(effective_override),
                pythonpath_override=effective_override,
            )
            env_config = checked.config
            captured_prices = root / "run/preparation/prices.yaml"
            if captured_prices.is_file():
                env_config["loop"]["budget"]["price_file"] = str(captured_prices)
            checks = environment_checks(env_config, run_dir=root, resume=True, input_resources=checked.input_resources)
            if not (root / "run/archive.jsonl").is_file():
                checks = [item for item in checks if item["id"] != "input.resources"]
                checks.extend(input_resource_checks(env_config, checked.input_resources))
            if failed(checks):
                raise PreflightError(checks)
        else:
            from corsi.application.experiment import validate_experiment

            frozen_yaml = _configuration(root)
            recorded = metadata(root, canonical=False)["experiment"]
            plan = validate_experiment(
                frozen_yaml,
                root / "input",
                dataset_cache=dataset_cache,
                offline=offline,
                cancelled=cancelled,
                frozen=recorded,
                operation=_action(prepare_only and not evaluate_only, evaluate_only),
                transfer=meta.get("transfer"),
                pythonpath_override=pythonpath_override,
            )
            if plan["profile"]["dataset_plan"] != meta.get("dataset_plan"):
                raise ValueError("Benchmark data plan changed since the experiment was initialized")
            checked = plan["checked_recipe"]

    with owner(root, ".experiment.lock"), ExitStack() as runtime:
        try:
            from corsi.substrate.process.offline import offline_policy

            runtime.enter_context(offline_policy(offline))
            if evaluate_only and not prepare_only and not (root / "run/archive.jsonl").is_file():
                receipt = json.loads(read_regular(root, "reports/experiment.json"))
                if receipt.get("operation") != "evaluate":
                    receipt["operation"] = "evaluate"
                    if "operation_sha256" in receipt:
                        receipt["operation_sha256"] = _operation_digest(
                            receipt["experiment"],
                            "evaluate",
                            receipt.get("dataset_plan"),
                            transfer=receipt.get("transfer"),
                        )
                    publish(
                        root,
                        "reports/experiment.json",
                        json.dumps(receipt, ensure_ascii=False, indent=2),
                    )
            summarize(root)
            from corsi.adapters.benchmark.lifecycle import needs_benchmark_reference, prepare_benchmark_reference

            if needs_benchmark_reference(source_config, prepare_only=prepare_only, evaluate_only=evaluate_only):
                if not (root / "input/recipe.yaml").is_file():
                    with stage(root, "reference", progress_factory=progress_factory):
                        checked = prepare_benchmark_reference(
                            root,
                            source_config,
                            plan,
                            dataset_cache=dataset_cache,
                            offline=offline,
                            cancelled=cancelled,
                            load_experiment=load_experiment,
                        )
            _prepare(
                root,
                dataset_cache=dataset_cache,
                offline=offline,
                cancelled=cancelled,
                plan=plan,
                progress_factory=progress_factory,
            )
            if not resume and plan is not None:
                _emit_warnings(
                    [*plan.get("warnings", ()), *(checked.warnings if checked is not None else ())],
                    root=root,
                )
            prepared_view = summarize(root)
            if prepare_only:
                return dict(prepared_view, model_calls=0), 1 if prepared_view["report_error"] else 0
            run_dir = root_path(root / "run")
            has_archive = (run_dir / "archive.jsonl").exists()
            environment = None
            if not evaluate_only:
                from corsi.application.native_methods import preflight

                current = checked.config
                if current["orchestrator"].get("use") == "ahe" and current["loop"]["max_attempts"]:
                    with stage(root, "preflight", progress_factory=progress_factory):
                        preflight(current)
            from corsi.kernel.state.run import open_preflighted_run

            override_kwargs = (
                {"pythonpath_override": pythonpath_override} if pythonpath_override is not None else {}
            )
            if has_archive:
                context = open_preflighted_run(
                    run_dir,
                    checked_recipe=checked,
                    resume=True,
                    cancelled=cancelled,
                    execution_environment=environment,
                    **override_kwargs,
                )
            else:
                with stage(root, "init", progress_factory=progress_factory):
                    if cancelled():
                        raise InterruptedError("Experiment initialization cancelled")
                    with open_preflighted_run(
                        run_dir,
                        checked_recipe=checked,
                        resume=False,
                        cancelled=cancelled,
                        **override_kwargs,
                    ):
                        pass
                summarize(root)
                context = open_preflighted_run(
                    run_dir,
                    checked_recipe=checked,
                    resume=True,
                    cancelled=cancelled,
                    **override_kwargs,
                )
            raw_sandbox = source_config.get("sandbox")
            if raw_sandbox is not None and not (evaluate_only and prepared_view["final_complete"]):
                from corsi.application.sandbox_environment import managed_sandbox_session, resolve_sandbox_environment

                sandbox_cfg = resolve_sandbox_environment(raw_sandbox, source_root=root)
                runtime.enter_context(
                    managed_sandbox_session(sandbox_cfg, ledger_path=root / "sandbox_ledger.sqlite3")
                )
            target_audit_required = False
            with stage(root, "run", progress_factory=progress_factory):
                summarize(root)
                with context as run:
                    result = run.evaluate_frozen() if evaluate_only else run.run(**recovery)
                    from corsi.adapters.target.lifecycle import post_audit_artifacts, requires_final_audit
                    from corsi.application.native_methods import audit_eligible, completed, skips_initial_test_audit

                    config = effective_experiment_config(source_config, _action(False, evaluate_only))
                    complete = completed(result, config)
                    target_audit_required = not evaluate_only and requires_final_audit(run_dir, result)
                    final_required = target_audit_required or (
                        audit_final and not skips_initial_test_audit(result, config, root_id=run.root_id)
                    )
                    if final_required and not evaluate_only and audit_eligible(result, config):
                        complete = run.audit(result["selected_version"]).get("complete") is True
                        if complete:
                            post_audit_artifacts(run_dir, result["selected_version"], result)
                # Completion becomes visible only after the final reading views
                # have been published; batch consumers must not see stale costs.
                summary = summarize(root)
            successful = (
                complete
                and not summary["report_error"]
                and (not (final_required or evaluate_only) or summary["final_complete"])
            )
            return summary, 0 if successful else 1
        except BaseException as original:
            # Diagnostics never replace the original runtime failure/uncertain stop.
            try:
                summarize(root)
            except Exception as secondary:
                original.add_note("Reading views could not be refreshed: " + clean(str(secondary)))
            raise
