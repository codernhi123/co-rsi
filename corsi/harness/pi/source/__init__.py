# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Source-only Target for the official Pi agent event loop."""

from pathlib import Path

from corsi.harness.pi import execution_options as fixed_execution_options
from corsi.harness.pi import normalize_options as normalize_fixed
from corsi.harness.pi import release_identity
from corsi.harness.project_source import materialize_project, project_files, snapshot_source_root
from corsi.harness.source_artifact import (
    artifact_mounts,
    load_build_environment,
    source_options,
    unpack_artifact,
)

CORE_FILE = "packages/agent/src/agent-loop.ts"
SCRIPT = Path(__file__).with_name("build.sh")
ARTIFACT = Path("/opt/corsi-source/pi-runtime.tar.gz")


def load_environment(directory):
    return load_build_environment(
        directory,
        release=release_identity(),
        script=SCRIPT,
        label="Pi",
    )


def normalize_options(config, *, base_dir=None):
    config = dict(config)
    source = source_options(config, base_dir, backend="pi-source", load_environment=load_environment)
    return dict(normalize_fixed(config, base_dir=base_dir), **source)


def execution_options(config):
    return dict(
        fixed_execution_options(config),
        source_environment=config["source_environment"],
        source_build_identity=config["source_build_identity"],
    )


def materialize_benchmark(destination, *, source_environment):
    from corsi.harness.components import backend_rules, freeze_declaration
    from corsi.harness.pi import materialize_benchmark as materialize_peripherals
    from corsi.harness.registry import harness

    load_environment(source_environment)
    destination = materialize_peripherals(destination)
    materialize_project(destination, Path(source_environment) / "upstream", "pi")
    freeze_declaration(destination, backend_rules(harness("pi-source")))
    return destination


def validate_candidate(files, config):
    from corsi.harness.pi import validate_candidate as validate_peripherals

    project = project_files(files, "pi")
    source_prefix = snapshot_source_root(files, "pi") + "/"
    if project:
        peripherals = {name: state for name, state in files.items() if not name.startswith(source_prefix)}
    else:
        if CORE_FILE not in files:
            raise ValueError("Pi source snapshot must contain the declared kernel event loop")
        if not files[CORE_FILE].content.decode("utf-8").strip():
            raise ValueError("Pi kernel event loop must be nonempty")
        peripherals = {name: state for name, state in files.items() if name != CORE_FILE}
    if set(peripherals) - {"components.yaml"}:
        validate_peripherals(peripherals, config)


def task_mounts(descriptor):
    return artifact_mounts(
        descriptor,
        environment="CORSI_PI_SOURCE_ARTIFACTS",
        target=ARTIFACT,
        label="Pi",
    )


def checked_runtime(descriptor, private, install):
    runtime = unpack_artifact(descriptor, ARTIFACT, private / "source-runtime")
    # The upstream bundle carries the compiled Pi packages. Its few external
    # runtime imports use the official installation's locked dependencies.
    (runtime / "node_modules").symlink_to(install / "node_modules", target_is_directory=True)
    return runtime
