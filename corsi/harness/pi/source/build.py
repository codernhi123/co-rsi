# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Pi-specific build entry for the pinned official source release."""

from corsi.harness.node_source import NodeSourceRecipe
from corsi.harness.node_source import candidate_artifact as build_candidate
from corsi.harness.node_source import setup_environment as prepare_source
from corsi.harness.pi import release_identity
from corsi.harness.pi.source import CORE_FILE, SCRIPT, load_environment

RECIPE = NodeSourceRecipe(
    "pi",
    "Pi",
    SCRIPT,
    CORE_FILE,
    release_identity,
    load_environment,
    required_tools=(("node", 24), ("npm", 11)),
)


def setup_environment(directory, **options):
    return prepare_source(RECIPE, directory, **options)


async def candidate_artifact(directory, identity, content, timeout):
    return await build_candidate(RECIPE, directory, identity, content, timeout)
