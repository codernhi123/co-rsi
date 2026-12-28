# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Real public QA assembly with a local HTTP model and frozen Prompt transfer.

Local split fixtures give the source and transfer target independent task sets.
"""

import hashlib
import json

import pytest
import yaml

from corsi.application.experiment import prepare_experiment
from corsi.kernel.assembly import create_run, resume_run
from corsi.kernel.recipe import load_recipe
from corsi.report.reporting import read_report
from tests.support.liteagent_http import provider
from tests.support.paths import PROJECT
from tests.unit_tests.run.experiment_profiles import write_experiment_profile

pytestmark = pytest.mark.replay_e2e


def _local_profile(path, benchmark):
    write_experiment_profile(path, benchmark)
    document = yaml.safe_load(path.read_text())
    local = PROJECT / "tests/fixtures/experiment-composition/datasets/local"
    document.setdefault("evaluation", {})["benchmark"] = yaml.safe_load(
        (local / f"{benchmark}.yaml").read_text()
    )["benchmark"]
    splits = document["evaluation"]["benchmark"]["config"]["splits"]
    for split, source in splits.items():
        row = json.loads((local / source).read_text().splitlines()[0])
        row["question"] = f"{benchmark} {row['question']}"
        fixture = path.parent / f"{benchmark}-{split}.jsonl"
        fixture.write_text(json.dumps(row) + "\n")
        splits[split] = str(fixture)
    return document


@pytest.mark.usefixtures("local_component_checks")
def test_private_qa_worker_and_frozen_transfer(tmp_path, monkeypatch):
    source_config = tmp_path / "source.yaml"
    source_config.write_text(yaml.safe_dump(_local_profile(source_config, "hotpotqa")))
    requests = []
    marker = "Use the supplied context and return a concise answer."

    def transform(response):
        messages = requests[-1]["messages"]
        tools = requests[-1].get("tools", [])
        can_edit = any(t["function"]["name"] == "write_file" for t in tools)
        choice = response["choices"][0]
        if can_edit and not any(m["role"] == "tool" for m in messages):
            choice.update(
                finish_reason="tool_calls",
                message=dict(
                    role="assistant",
                    content=None,
                    tool_calls=[
                        dict(
                            id="edit",
                            type="function",
                            function=dict(
                                name="write_file",
                                arguments=json.dumps(
                                    dict(
                                        path="prompts/system.md",
                                        content=marker,
                                    )
                                ),
                            ),
                        )
                    ],
                ),
            )
        elif "Analyze Train feedback" in str(messages):
            choice["message"]["content"] = "Use the supplied context."
        else:
            choice["message"]["content"] = "42" if marker in str(messages) else "wrong"

    with provider(transform=transform) as (llm, recorded):
        requests = recorded
        for key, value in (
            ("OPENAI_API_KEY", llm["api_key"]),
            ("OPENAI_BASE_URL", llm["base_url"]),
            ("MODEL_NAME", llm["model_name"]),
        ):
            monkeypatch.setenv(key, value)
        source = prepare_experiment(source_config, tmp_path / "source-input", offline=True)
        with create_run(load_recipe(source), run_dir=tmp_path / "source-run") as run:
            result = run.run()
            audit = run.audit(result["selected_version"])
            assert result["reason"] == "attempt_limit" and audit["complete"]
            assert result["selected_version"] != run.root_id
            assert audit["metrics"]["exact_match"] == 1
        workers = []
        for request in requests:
            diagnosis = "Analyze Train feedback" in str(request["messages"])
            if diagnosis or any(tool["function"]["name"] == "write_file" for tool in request.get("tools", [])):
                workers.append(request)
        assert workers
        for split in ("val", "test"):  # test-lint: allow-loop (checks val/test did not leak into one run's logs)
            rows = [json.loads(line) for line in (source.parent / f"dataset/{split}.jsonl").read_text().splitlines()]
            assert all(row["task_id"] not in str(workers) and row["prompt"] not in str(workers) for row in rows)
        config = tmp_path / "transfer.yaml"
        document = _local_profile(config, "musique")
        document["loop"]["max_attempts"] = 0
        document["orchestrator"] = dict(use="evaluation", config={}, operators={})
        config.write_text(yaml.safe_dump(document))
        target = prepare_experiment(
            config,
            tmp_path / "target-input",
            offline=True,
            transfer={"from": str(tmp_path / "source-run"), "resources": ["prompt"]},
        )
        provenance = json.loads((target.parent / "transfer-provenance.json").read_text())
        assert provenance["selected_version"] == result["selected_version"]
        assert (
            provenance["files"]["prompts/system.md"]["sha256"]
            == hashlib.sha256((target.parent / "source/prompts/system.md").read_bytes()).hexdigest()
        )
        before = len(requests)
        with create_run(load_recipe(target), run_dir=tmp_path / "target-run") as run:
            target_result = run.run()
            target_audit = run.audit(target_result["selected_version"])
            assert target_result["attempts"] == [] and target_audit["complete"]
            assert target_audit["metrics"]["exact_match"] == 1
        validation, sealed_test = requests[before:]
        assert "musique Question val-0?" in str(validation["messages"])
        assert "musique Question test-0?" in str(sealed_test["messages"])
        assert all(
            not request.get("tools") and marker in str(request["messages"]) for request in (validation, sealed_test)
        )
        usage = read_report(tmp_path / "target-run")["usage"]
        assert usage["known_calls"] == len(requests) - before
        before = len(requests)
        with resume_run(tmp_path / "target-run") as run:
            assert run.run() == target_result
            assert run.audit(target_result["selected_version"]) == target_audit
        assert len(requests) == before
