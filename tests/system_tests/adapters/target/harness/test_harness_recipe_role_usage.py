# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Real POSIX Kernel + native liteagent processes, local HTTP only."""

import pytest

from corsi.kernel.assembly import create_run
from corsi.kernel.evaluation.evaluation_records import EvaluationRecorder
from corsi.kernel.recipe import load_recipe
from corsi.substrate.metering.llm_meter import UsageRecorder
from corsi.substrate.storage.archive import Archive
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore
from tests.support.liteagent_http import provider
from tests.unit_tests.harness.smoke_recipe import prepare

pytestmark = pytest.mark.replay_e2e


@pytest.mark.usefixtures("local_component_checks")
@pytest.mark.parametrize("fault", ["unknown", "missing"])
def test_target_unknown_usage_never_promotes(tmp_path, monkeypatch, fault):
    def transform(response):
        if fault == "missing":
            response.pop("usage")
        else:
            response["usage"]["total_tokens"] += 1

    with provider(transform=transform) as (llm, requests):
        for key, value in (
            ("OPENAI_API_KEY", llm["api_key"]),
            ("OPENAI_BASE_URL", llm["base_url"]),
            ("MODEL_NAME", llm["model_name"]),
        ):
            monkeypatch.setenv(key, value)
        with create_run(load_recipe(prepare(tmp_path / "prepared")), run_dir=tmp_path / "run") as run:
            run_id = run.run_id
            with pytest.raises(RuntimeError, match="Shared evaluation facility failed"):
                run.run()
    store = SnapshotStore(tmp_path / "run", FileRules(lambda _: True, "test"))
    archive = Archive(tmp_path / "run", run_id, snapshots={run_id: store})
    assert not archive.query(kind="attempt_started")
    assert any(not fact["usage"]["complete"] for fact in UsageRecorder(archive).facts())
    assert not EvaluationRecorder(archive).load("baseline")[-1]["report"]["complete"]
