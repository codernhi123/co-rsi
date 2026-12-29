# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""DSH-specific build entry for the pinned source release."""

from pathlib import Path

from corsi.harness.dsh import release_identity
from corsi.harness.dsh.source import CORE_FILE, load_environment
from corsi.harness.node_source import NodeSourceRecipe
from corsi.harness.node_source import candidate_artifact as build_candidate
from corsi.harness.node_source import setup_environment as prepare_source

RECIPE = NodeSourceRecipe(
    "dsh",
    "DSH",
    Path(__file__).with_name("build.sh"),
    CORE_FILE,
    release_identity,
    load_environment,
    required_tools=(("node", 24), ("pnpm", 11)),
)


def setup_environment(directory, **options):
    return prepare_source(RECIPE, directory, **options)


async def candidate_artifact(directory, identity, content, timeout):
    return await build_candidate(RECIPE, directory, identity, content, timeout)
