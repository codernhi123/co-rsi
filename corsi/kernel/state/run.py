# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Read and publish the format marker at the run entry point."""

import copy
import json
from contextlib import ExitStack, contextmanager
from pathlib import Path

from filelock import lock_descriptor

from corsi import __version__ as _CORSI_VERSION
from corsi.contracts.recipe import ResolvedRecipe
from corsi.substrate.diagnostics import PreflightError, failed
from corsi.substrate.process.pythonpath import effective_pythonpath_override
from corsi.substrate.storage._archive_storage import durable_publish, encode_json, read_regular

FORMAT_FILE = "run-format.json"
RECORD_FORMAT = "recipe-v1-benchmark-v2"


def _expect(path, actual, expected):
    if type(actual) is not type(expected) or actual != expected:
        raise ValueError(f"{path}: expected {expected!r}, got {actual!r}")


def validate(directory, identity):
    """Validate the current format and committed Recipe identity."""
    marker = directory / FORMAT_FILE
    if marker.exists() or marker.is_symlink():
        try:
            data = json.loads(read_regular(directory, FORMAT_FILE))
        except (OSError, ValueError) as exc:
            raise ValueError(f"{FORMAT_FILE}: expected a readable JSON object, got {exc}") from exc
        if not isinstance(data, dict):
            raise ValueError(f"{FORMAT_FILE}: expected an object, got {type(data).__name__}")
        _expect(f"{FORMAT_FILE}.schema_version", data.get("schema_version"), 1)
        _expect(f"{FORMAT_FILE}.record_format", data.get("record_format"), RECORD_FORMAT)
        release = data.get("framework_version")
        if not isinstance(release, str) or not release:
            raise ValueError(f"{FORMAT_FILE}.framework_version: expected a version string, got {release!r}")
    if identity is None:
        return
    config = identity.get("config") if isinstance(identity, dict) else None
    if not isinstance(config, dict):
        raise ValueError(f"recipe:identity.config: expected a Recipe mapping, got {config!r}")
    if not isinstance(config.get("orchestrator"), dict):
        actual = type(config.get("orchestrator")).__name__
        raise ValueError(f"recipe:identity.config.orchestrator: expected a mapping, got {actual}")
    if "operators" in config:
        raise ValueError("recipe:identity.config.operators: expected absent, got top-level bindings")
    bindings = identity.get("implementations")
    if not isinstance(bindings, dict) or any(not isinstance(item, dict) for item in bindings.values()):
        raise ValueError(f"recipe:identity.implementations: expected a mapping of bindings, got {bindings!r}")
    run_id = identity.get("run_id")
    if not isinstance(run_id, str) or not run_id:
        raise ValueError(f"recipe:identity.run_id: expected a nonempty string, got {run_id!r}")


def publish(directory):
    durable_publish(
        directory / FORMAT_FILE,
        encode_json(dict(schema_version=1, record_format=RECORD_FORMAT, framework_version=_CORSI_VERSION)),
    )


@contextmanager
def _open_run(
    directory,
    recipe,
    *,
    resume,
    cancelled=lambda: False,
    validated=None,
    execution_environment=None,
    pythonpath_override=None,
):
    directory = Path(directory).resolve()
    from corsi.kernel.assembly import RunBusy, RunConflict, _assemble, recipe_identity_path
    from corsi.kernel.recipe import normalize_recipe

    if recipe is not None and not isinstance(recipe, ResolvedRecipe):
        raise TypeError("Expected a ResolvedRecipe")
    if resume and not directory.is_dir():
        raise RunConflict("Run directory does not exist")
    if not resume and directory.exists() and any(directory.iterdir()):
        raise RunConflict("New run directory must be empty")
    # Revalidate current inputs and runtime before creating any business files.
    from corsi.kernel.dispatch.preflight import environment_checks

    def read_identity():
        identity_file = directory / recipe_identity_path()
        identity = None
        try:
            if identity_file.exists() or identity_file.is_symlink():
                identity = json.loads(read_regular(directory, recipe_identity_path()))
                if not isinstance(identity, dict):
                    raise ValueError(f"recipe:identity: expected an object, got {identity!r}")
            validate(directory, identity)
        except (OSError, ValueError) as exc:
            raise RunConflict(f"Cannot open run identity: {exc}") from exc
        return identity

    candidate = recipe
    if resume:
        identity = read_identity()
        if identity is not None and candidate is None:
            candidate = ResolvedRecipe(identity["config"], {})
    if candidate is None:
        raise RunConflict("Run configuration is unavailable")
    candidate_config = copy.deepcopy(candidate.config)
    effective_override = effective_pythonpath_override(pythonpath_override)
    checked = (
        validated
        if validated is not None
        else normalize_recipe(
            candidate_config,
            base_dir=candidate.base_dir or directory,
            cancelled=cancelled,
            frozen=True,
            pythonpath_override=effective_override,
        )
    )
    if recipe is not None and recipe.implementations and recipe.implementations != checked.implementations:
        raise RunConflict("Selected implementation changed since loading")
    if recipe is not None and not recipe.implementations:
        recipe = checked
    environment_config = checked.config
    if resume and (directory / "preparation/prices.yaml").is_file():
        environment_config["loop"]["budget"]["price_file"] = str(directory / "preparation/prices.yaml")
    checks = (
        environment_checks(
            environment_config,
            run_dir=directory,
            resume=resume,
            input_resources=checked.input_resources,
        )
        if validated is None
        else []
    )
    if failed(checks):
        raise PreflightError(checks)
    if cancelled():
        raise InterruptedError("Run preparation cancelled before resource creation")
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "run.lock").open("a+b") as lock:
        try:
            if not lock_descriptor(lock.fileno(), blocking=False):
                raise BlockingIOError("Lock is held")
        except BlockingIOError:
            raise RunBusy("Run is owned by another scheduler") from None
        with ExitStack() as log_stack:
            if resume:
                if read_identity() != identity:
                    raise RunConflict("Recipe identity changed during run preflight")
            else:
                if any(item.name != "run.lock" for item in directory.iterdir()):
                    raise RunConflict("New run directory must be empty")
                publish(directory)
            prepared = _assemble(
                directory,
                recipe,
                resume=resume,
                cancelled=cancelled,
                log_stack=log_stack,
                validated=checked,
                execution_environment=execution_environment,
                pythonpath_override=effective_override,
            )
            try:
                if not resume and execution_environment is not None:
                    log_stack.enter_context(execution_environment(checked.execution_config))
                yield prepared
            finally:
                prepared.close()


def create_run(
    recipe: ResolvedRecipe,
    *,
    run_dir: str | Path,
    cancelled=lambda: False,
    execution_environment=None,
    pythonpath_override=None,
):
    return _open_run(
        run_dir,
        recipe,
        resume=False,
        cancelled=cancelled,
        execution_environment=execution_environment,
        pythonpath_override=pythonpath_override,
    )


def resume_run(
    run_dir: str | Path,
    *,
    recipe: ResolvedRecipe | None = None,
    cancelled=lambda: False,
    execution_environment=None,
    pythonpath_override=None,
):
    return _open_run(
        run_dir,
        recipe,
        resume=True,
        cancelled=cancelled,
        execution_environment=execution_environment,
        pythonpath_override=pythonpath_override,
    )


def open_preflighted_run(
    run_dir: str | Path,
    *,
    checked_recipe: ResolvedRecipe,
    resume: bool,
    cancelled=lambda: False,
    execution_environment=None,
    pythonpath_override=None,
):
    """Open a run after the caller has preflighted its exact Recipe and inputs.

    The caller must validate dependencies for the same run directory and
    operation immediately before opening. A new run captures the checked
    configuration. A resumed run loads its identity from the run directory.
    The kernel still checks the run identity, acquires ownership and reconciles
    durable state before returning the active run.
    """
    if not isinstance(checked_recipe, ResolvedRecipe):
        raise TypeError("Expected a preflighted ResolvedRecipe")
    recipe = None if resume else checked_recipe
    return _open_run(
        run_dir,
        recipe,
        resume=resume,
        cancelled=cancelled,
        validated=checked_recipe,
        execution_environment=execution_environment,
        pythonpath_override=pythonpath_override,
    )
