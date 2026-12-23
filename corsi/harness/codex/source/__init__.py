# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Source Target overlays versioned session modules on an immutable upstream tree."""

from pathlib import Path, PurePosixPath

from corsi.harness.codex import execution_options as fixed_execution_options
from corsi.harness.codex import materialize_benchmark as materialize_peripherals
from corsi.harness.codex import normalize_options as normalize_fixed
from corsi.harness.codex.source.build import load_environment
from corsi.harness.project_source import materialize_project, project_files, snapshot_source_root

SESSION_DIR = "codex-rs/core/src/session"
CORE_FILE = (PurePosixPath(SESSION_DIR) / "world_state.rs").as_posix()


def normalize_options(config, *, base_dir=None):
    config = dict(config)
    directory = config.pop("source_environment", None)
    expected = config.pop("source_build_identity", None)
    if not isinstance(directory, str) or not directory:
        raise ValueError("codex-source requires an explicit source_environment from corsi agent setup")
    directory = Path(directory)
    if not directory.is_absolute():
        directory = Path(base_dir or Path.cwd()) / directory
    directory = directory.resolve()
    current = load_environment(directory)
    if expected is not None and expected != current:
        raise ValueError("Frozen Codex source build identity differs from the prepared environment")
    return dict(
        normalize_fixed(config, base_dir=base_dir),
        source_environment=str(directory),
        source_build_identity=current,
    )


def execution_options(config):
    return dict(
        fixed_execution_options(config),
        source_environment=config["source_environment"],
        source_build_identity=config["source_build_identity"],
    )


def materialize_benchmark(destination, *, source_environment):
    from corsi.harness.components import backend_rules, freeze_declaration
    from corsi.harness.registry import harness

    directory = Path(source_environment)
    load_environment(directory)
    destination = materialize_peripherals(destination)
    materialize_project(destination, Path(source_environment) / "upstream", "codex")
    freeze_declaration(destination, backend_rules(harness("codex-source")))
    return destination


def is_session_source(path):
    return path.startswith(SESSION_DIR + "/") and path.endswith(".rs")


def validate_scoped_resources(files, changed, *, parent=None, editable=None):
    from corsi.harness.codex import validate_scoped_resources as validate_peripherals

    source_prefix = snapshot_source_root(files, "codex") + "/"
    project_files(files, "codex")
    peripherals = {}
    for name, content in files.items():
        if not is_session_source(name) and not name.startswith(source_prefix):
            peripherals[name] = content
    validate_peripherals(peripherals, changed)


def validate_candidate(files, config):
    from corsi.harness.codex.runner import validate_candidate as validate_peripherals

    project = project_files(files, "codex")
    source_prefix = snapshot_source_root(files, "codex") + "/"
    if project:
        peripherals = {name: state for name, state in files.items() if not name.startswith(source_prefix)}
    else:
        sources = {name: state for name, state in files.items() if is_session_source(name)}
        if CORE_FILE not in sources:
            raise ValueError("Codex source candidate must contain " + CORE_FILE)
        if any(not state.content.decode("utf-8").strip() for state in sources.values()):
            raise ValueError("Codex source candidate modules must be nonempty")
        peripherals = {name: state for name, state in files.items() if name not in sources}
    if set(peripherals) - {"components.yaml"}:
        validate_peripherals(peripherals, config)
