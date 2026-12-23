# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Bind verified candidate Swarm source to the fixed Task dependency environment."""

from pathlib import Path
from time import perf_counter

from corsi.harness.jiuwenswarm.runner import CORE_PIN, JiuwenSwarmAdapter, verify_source
from corsi.harness.jiuwenswarm.source import ARTIFACT, CORE_FILE, SOURCE_ROOT
from corsi.harness.jiuwenswarm.source.build import tree_identity
from corsi.harness.source_artifact import unpack_artifact


class SourceTaskAdapter(JiuwenSwarmAdapter):
    def __init__(self, *args, core_source_dir, artifact_tree, **options):
        super().__init__(*args, **options)
        self.fixed_core = Path(core_source_dir)
        self.artifact_tree = artifact_tree

    def core_source(self, source):
        return self.fixed_core

    def verify_artifact_tree(self):
        if tree_identity(self.source_dir) != self.artifact_tree:
            raise ValueError("JiuwenSwarm source runtime changed during execution")

    async def verify_runtime_sources(self, source, deadline):
        self.verify_artifact_tree()
        await verify_source(
            self.fixed_core, CORE_PIN, ["pyproject.toml", "openjiuwen"], timeout=max(0.001, deadline - perf_counter())
        )


def source_runtime(descriptor, private, metadata):
    runtime = unpack_artifact(descriptor, ARTIFACT, private / "source-runtime")
    source = runtime / SOURCE_ROOT
    files = tree_identity(source)
    if Path(CORE_FILE).relative_to(SOURCE_ROOT).as_posix() not in files:
        raise ValueError("JiuwenSwarm source artifact has no Process CLI entry")
    return SourceTaskAdapter, dict(
        source_dir=source, core_source_dir=Path(metadata["source_dir"]).parent / "agent-core", artifact_tree=files
    )
