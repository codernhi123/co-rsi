# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Publish a source artifact and dispatch the selected snapshot's runtime inputs."""

import shutil
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, time

from corsi.adapters.shared.broker_task import run_task
from corsi.harness.components import read_yaml, resource_files
from corsi.harness.project_source import read_project, snapshot_source_root
from corsi.kernel.evaluation.evaluator import ExecutionUncertain
from corsi.substrate.metering.external_usage import UsageStats


def stage_peripheral_snapshot(snapshot, destination, source_paths, legacy_seed):
    root = Path(snapshot)
    peripherals = set(resource_files(root)) - set(source_paths) - {"components.yaml"}
    if not peripherals:
        declaration = root / "components.yaml"
        if declaration.is_file() and "prompt" in read_yaml(declaration.read_bytes()):
            raise ValueError("Source snapshot is missing its declared peripheral resources")
        # Archived source-only snapshots used their release's bundled peripherals.
        return legacy_seed(destination)
    for name in sorted(peripherals):
        target = destination / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(root / name, target)
    return destination


class SourceArtifactTarget:
    def __init__(self, llm_config, *, source_environment, source_build_identity, **options):
        super().__init__(llm_config, **options)
        self.source_environment = source_environment
        self.source_build_identity = source_build_identity

    async def build_candidate(self, root, timeout):
        source_root = snapshot_source_root(
            (path.name for path in root.iterdir()),
            self.name.removesuffix("-source"),
        )
        project = read_project(root, source_root)
        if project:
            artifact = await self.build_project(project, timeout)
            return artifact, tuple(f"{source_root}/{name}" for name in project)
        return await self.build_legacy_candidate(root, timeout)

    async def build_project(self, files, timeout):
        return await self.candidate_artifact(
            Path(self.source_environment),
            self.source_build_identity,
            files,
            timeout,
        )

    async def build_legacy_candidate(self, root, timeout):
        artifact = await self.candidate_artifact(
            Path(self.source_environment),
            self.source_build_identity,
            (root / self.core_file).read_bytes(),
            timeout,
        )
        return artifact, (self.core_file,)

    def prepare_peripherals(self, root, destination, source_paths):
        return stage_peripheral_snapshot(
            root,
            destination,
            source_paths,
            self.materialize_peripherals,
        )

    async def arun_task(self, materialized_dir, task_prompt, working_dir, ctx=None):
        root = Path(materialized_dir)
        started = monotonic()
        timeout = min(self.timeout, (ctx or {}).get("deadline", float("inf")) - time())
        try:
            artifact, source_paths = await self.build_candidate(root, timeout)
            remaining = timeout - (monotonic() - started)
            if remaining <= 0:
                raise TimeoutError(f"{self.name} build exhausted the task deadline")
        except ExecutionUncertain:
            raise
        except (OSError, ValueError, RuntimeError) as error:
            return "", [], UsageStats(usage_unknown=True), str(error)
        with TemporaryDirectory(prefix=f"corsi-{self.name}-peripherals-") as temporary:
            peripherals = self.prepare_peripherals(
                root,
                Path(temporary) / "peripherals",
                source_paths,
            )
            return await run_task(
                self,
                peripherals,
                task_prompt,
                ctx,
                source_artifact=artifact,
                remaining_timeout=remaining,
            )


# Frozen DSH/Pi Recipes and external adapters retain the original import.
NodeSourceTarget = SourceArtifactTarget
