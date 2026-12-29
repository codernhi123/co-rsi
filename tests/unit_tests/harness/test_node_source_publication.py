# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Publication identity survives loss of both Broker-facing files."""

import asyncio
import json
from pathlib import Path

import pytest

from corsi.harness.node_source import NodeSourceRecipe, candidate_artifact, sha256_file


@pytest.mark.parametrize("legacy", [False, True])
def test_candidate_publication_loss(tmp_path, legacy):
    core = Path("kernel.ts")
    (tmp_path / "upstream").mkdir()
    (tmp_path / "upstream" / core).write_bytes(b"baseline")
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    archive = tmp_path / "baseline.tar.gz"
    archive.write_bytes(b"first release")
    identity = {"baseline_sha256": sha256_file(archive)}
    recipe = NodeSourceRecipe("test", "Test", Path(), str(core), lambda: {}, lambda _: identity, required_tools=())

    def publish():
        return asyncio.run(candidate_artifact(recipe, tmp_path, identity, b"baseline", 30))

    first = publish()
    key = first["key"]
    independent = tmp_path / "artifact-identities" / (key + ".json")
    assert json.loads(independent.read_bytes()) == first
    if legacy:
        independent.unlink()
    else:
        (artifacts / (key + ".metrics.json")).unlink()
    receipt, product = (artifacts / (key + suffix) for suffix in (".json", ".tar.gz"))
    receipt.unlink()
    product.unlink()
    with pytest.raises(ValueError, match="Previously published Test source artifact is missing"):
        publish()
    assert not receipt.exists() and not product.exists()
