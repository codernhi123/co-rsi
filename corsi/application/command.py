# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Select the Agent Experiment preparation flow or the direct Workspace flow."""

import yaml

from corsi.kernel.recipe import RecipeError


class RunInputError(ValueError):
    """The CLI arguments and the requested run layout do not match."""


def parse_transfer_resources(raw_resources):
    items = [raw_resources] if isinstance(raw_resources, str) else list(raw_resources)
    categories = []
    for item in items:
        for part in str(item).split(","):
            cleaned = part.strip()
            if cleaned:
                categories.append(cleaned)
    return categories


def _transfer_request(args):
    from_run = getattr(args, "from_run", None)
    raw_resources = getattr(args, "resources", None)
    if raw_resources is not None and from_run is None:
        raise RunInputError("--resources requires --from-run")
    if from_run is None:
        return None
    if getattr(args, "config", None) is None:
        raise RunInputError("--from-run requires --config")
    if getattr(args, "resume", False):
        raise RunInputError("--from-run and --resume cannot be combined")
    if getattr(args, "snapshot", None) is not None:
        raise RunInputError("--from-run cannot be combined with --snapshot")
    resources = None
    if raw_resources is not None:
        resources = parse_transfer_resources(raw_resources)
        if not resources:
            raise RunInputError("--resources requires at least one category")
    return {"from": str(from_run), "resources": resources}


def _execute_experiment(directory, args, *, config, cancelled, transfer=None, progress_factory=None):
    from corsi.application.experiment_run import execute as experiment

    try:
        return experiment(
            directory,
            config=config,
            resume=args.resume,
            dataset_cache=args.dataset_cache,
            offline=args.offline,
            prepare_only=args.command == "prepare",
            audit_final=getattr(args, "audit_final", False),
            evaluate_only=True if args.command == "evaluate" else None,
            cancelled=cancelled,
            transfer=transfer,
            progress_factory=progress_factory,
            pythonpath_override=getattr(args, "pythonpath", None),
        )
    except ValueError as exc:
        raise RunInputError(str(exc)) from exc


def execute(args, cancelled, *, progress_factory=None):
    directory = args.output
    config = args.config
    recipe_arg = getattr(args, "recipe", None)
    input_path = config if config is not None else recipe_arg
    managed = (directory / "reports/experiment.json").is_file()
    transfer = _transfer_request(args)
    if args.command == "evaluate" and args.snapshot is not None:
        if managed:
            from corsi.report.publication import owner

            with owner(directory, ".experiment.lock"):
                return _recipe(
                    args,
                    directory / "run",
                    cancelled,
                    experiment_root=directory,
                    progress_factory=progress_factory,
                )
        return _recipe(args, directory, cancelled, progress_factory=progress_factory)
    if args.resume and managed and recipe_arg is not None:
        raise RunInputError("Managed experiments resume from their frozen configuration without --recipe")
    if args.resume and managed:
        return _execute_experiment(
            directory, args, config=config, cancelled=cancelled, progress_factory=progress_factory
        )
    if input_path is not None:
        from corsi.application.recipe.loader import ConfigLoadError, detect_config_kind_from_path

        base = getattr(args, "recipe_base_dir", None)
        if base is not None:
            try:
                raw = input_path.read_bytes()
                kind = detect_config_kind_from_path(input_path, content=raw)
            except (OSError, yaml.YAMLError, ValueError) as error:
                raise RunInputError("Cannot read the copied Workspace recipe") from error
            if kind != "workspace":
                raise RunInputError("--recipe-base-dir requires a Workspace recipe")
            return _recipe(
                args,
                directory,
                cancelled,
                recipe_path=base / input_path.name,
                content=raw,
                progress_factory=progress_factory,
            )
        try:
            kind = detect_config_kind_from_path(input_path)
        except (ConfigLoadError, OSError, yaml.YAMLError, ValueError) as exc:
            if config is None and recipe_arg is not None:
                return _recipe(args, directory, cancelled, recipe_path=recipe_arg, progress_factory=progress_factory)
            if isinstance(exc, ConfigLoadError):
                raise RunInputError(str(exc)) from exc
            if isinstance(exc, yaml.YAMLError):
                reason = getattr(exc, "problem", None) or "Invalid configuration YAML"
                raise RunInputError(reason) from exc
            return _execute_experiment(
                directory,
                args,
                config=input_path,
                cancelled=cancelled,
                transfer=transfer,
                progress_factory=progress_factory,
            )
        if kind == "agent":
            return _execute_experiment(
                directory,
                args,
                config=input_path,
                cancelled=cancelled,
                transfer=transfer,
                progress_factory=progress_factory,
            )
        if transfer is not None:
            raise RunInputError("--from-run requires an Agent configuration")
        if args.command == "evaluate":
            raise RunInputError("Baseline evaluation requires an Agent configuration or --snapshot")
        return _recipe(args, directory, cancelled, recipe_path=input_path, progress_factory=progress_factory)
    if args.command == "evaluate":
        raise RunInputError("Baseline evaluation requires a managed experiment or --config")
    return _recipe(args, directory, cancelled, progress_factory=progress_factory)


def _recipe(args, directory, cancelled, *, experiment_root=None, recipe_path=None, content=None, progress_factory=None):
    from corsi.kernel.recipe import load_recipe
    from corsi.kernel.state.run import create_run, resume_run

    del experiment_root
    recipe_path = getattr(args, "recipe", None) if recipe_path is None else recipe_path
    pythonpath_override = getattr(args, "pythonpath", None)
    recipe = None
    if recipe_path is not None:
        try:
            recipe = load_recipe(
                recipe_path,
                content=content,
                components=False,
                cancelled=cancelled,
                pythonpath_override=pythonpath_override,
            )
        except OSError as exc:
            raise RecipeError([dict(path="recipe", reason=str(exc))]) from exc
    recipe_kwargs = {"pythonpath_override": pythonpath_override} if pythonpath_override is not None else {}
    context = (
        create_run(recipe, run_dir=directory, cancelled=cancelled, **recipe_kwargs)
        if recipe is not None and not args.resume
        else resume_run(directory, recipe=recipe, cancelled=cancelled, **recipe_kwargs)
    )
    import sys
    from contextlib import ExitStack

    from corsi.report.progress import Progress as DefaultProgress
    from corsi.substrate.telemetry.command_logging import capture_runtime_output

    progress_cls = DefaultProgress if progress_factory is None else progress_factory

    if recipe is not None and not args.resume and recipe.warnings:
        from corsi.substrate.configuration import format_warning
        from corsi.substrate.telemetry.runtime_logging import progress_logger

        warning_log = progress_logger(__name__, sys.stderr)
        for item in recipe.warnings:
            warning_log.warning("%s", format_warning(item))

    with ExitStack() as stack:
        from corsi.substrate.process.offline import offline_policy

        stack.enter_context(offline_policy(args.offline))
        # Assembly requires a pristine directory. Its own runtime log owns
        # initialization detail after validation creates the directory.
        with progress_cls(directory, "init", sys.stderr, run_dir=directory):
            run = stack.enter_context(context)
        if args.command == "prepare":
            return dict(
                status="prepared",
                run_id=run.run_id,
                root_id=run.root_id,
                run_dir=str(run.directory),
            ), 0
        stack.enter_context(progress_cls(directory, "run", sys.stderr, run_dir=directory))
        stack.enter_context(capture_runtime_output())
        if args.command == "evaluate":
            result = run.evaluate(args.snapshot, args.split, evaluation_id=args.evaluation_id)
            return result, 0 if result.get("complete") else 1

        result = run.run()
        from corsi.adapters.target.lifecycle import post_audit_artifacts, requires_final_audit
        from corsi.application.native_methods import completed as evolution_completed

        orch_cfg = getattr(run, "orchestrator_config", None)
        if not isinstance(orch_cfg, dict):
            orch_cfg = {"use": run.orchestrator_use}
        completed = evolution_completed(result, recipe={"orchestrator": orch_cfg})
        final_required = requires_final_audit(directory, result)
        if not args.audit_final and not final_required:
            return result, 0 if completed else 1
        if not completed or not result.get("selected_version"):
            return dict(result, final_audit=dict(status="not_started", reason="evolution_incomplete")), 1
        audit = run.audit(result["selected_version"])
        artifacts = post_audit_artifacts(directory, result["selected_version"], result) if audit.get("complete") else {}
        from corsi.report.reporting import read_report

        # Audit usage is committed separately from the immutable evolution result.
        report = read_report(run.directory)
        payload = dict(result, final_audit=audit, usage=report["usage"], usage_context=report["usage_context"])
        payload.update(artifacts)
        return payload, 0 if audit.get("complete") else 1
