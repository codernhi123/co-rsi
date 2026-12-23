# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Public Experiment CLI over user-owned QA records and a local model substitute."""

import json

import pytest
import yaml

from tests.support.liteagent_http import provider
from tests.unit_tests.run.experiment_cli import cli
from tests.unit_tests.run.user_qa_fixtures import configure_provider, make_config

pytestmark = pytest.mark.replay_e2e


@pytest.mark.usefixtures("local_component_checks")
def test_musique_test_uses_user_order_and_private_aliases(tmp_path, monkeypatch):
    contexts = {
        "z-last": "Context for z-last. A\u2028B",
        "a-first": "Context for a-first.",
    }
    rows = [
        dict(
            id=task_id,
            question=f"Which number is requested by {task_id}?",
            answer="PRIVATE_ANSWER",
            answer_aliases=["42"],
            answerable=True,
            paragraphs=[dict(title="Places", paragraph_text=contexts[task_id])],
            question_decomposition=[dict(question="PRIVATE_DECOMPOSITION")],
        )
        for task_id in ("z-last", "a-first")
    ]
    config = make_config(
        tmp_path,
        "musique",
        "musique_answer_em_f1",
        dict(test=rows),
        ensure_ascii=False,
    )
    output = tmp_path / "output"
    # The HTTP fixture always answers 42. The first alias is deliberately different.
    with provider() as (model, calls):
        configure_provider(monkeypatch, model, tmp_path)
        cli("prepare", "--config", config, "--output", output, "--offline")
        assert not calls
        (tmp_path / "test.jsonl").unlink()
        result = cli("evaluate", "--resume", "--output", output, "--offline")
        assert result["final_complete"]
        prompts = [
            "\n".join(message["content"] for message in call["messages"] if message["role"] == "user") for call in calls
        ]
        assert len(prompts) == 2
        assert contexts["z-last"] in prompts[0]
        assert contexts["a-first"] in prompts[1]
        assert all("PRIVATE_" not in prompt for prompt in prompts)
        cli("evaluate", "--resume", "--output", output, "--offline")
        assert len(calls) == 2

    dataset = output / "input/dataset"
    assert "A\u2028B".encode("utf-8") in (dataset / "test.jsonl").read_bytes()
    manifest = json.loads((dataset / "manifest.json").read_text())
    assert manifest["members"] == {"test": ["z-last", "a-first"]}
    assert manifest["scoring"] == "musique_answer_em_f1"
    assert not (dataset / "train.jsonl").exists()
    report = json.loads((output / "reports/report.json").read_text())
    [evaluation] = report["evaluations"]
    assert evaluation["metrics"]["exact_match"] == 1
    assert evaluation["metrics"]["f1"] == 1
    assert "PRIVATE_ANSWER" not in (output / "README.md").read_text()
    [private] = list((output / "run").rglob("harness-answers.json"))
    assert "PRIVATE_ANSWER" in private.read_text()


@pytest.mark.usefixtures("local_component_checks")
def test_searchqa_train_executes_with_skillopt_scoring(tmp_path, monkeypatch):
    prompt_prefix = "Answer the question using the supplied context. Return only the short answer.\n\nContext:\n"
    rows = {
        split: [
            dict(
                id=f"{split}-id",
                input=prompt_prefix + f"{split} context.\n\nQuestion:\nWhat is {split}?",
                answers=["PRIVATE_" + split, "42"],
            )
        ]
        for split in ("train", "val", "test")
    }
    config = make_config(tmp_path, "searchqa", "skillopt_hard_f1", rows)
    output = tmp_path / "output"
    with provider() as (model, calls):
        configure_provider(monkeypatch, model, tmp_path)
        cli("prepare", "--config", config, "--output", output, "--offline")
        result = cli("evaluate", "--resume", "--output", output, "--offline")
        assert result["final_complete"]
        report = json.loads((output / "reports/report.json").read_text())
        cli(
            "evaluate",
            "--output",
            output / "run",
            "--snapshot",
            report["selected_version"],
            "--split",
            "train",
            "--evaluation-id",
            "train-check",
        )
    assert len(calls) == 2
    assert "test context." in str(calls[0]["messages"])
    assert "train context." in str(calls[1]["messages"])
    assert all("PRIVATE_" not in str(call["messages"]) for call in calls)
    report = cli("report", "--output", output / "run")
    train = next(item for item in report["evaluations"] if item["split"] == "train")
    assert train["metrics"]["hard"] == 1
    assert train["metrics"]["f1"] == 1
    assert "PRIVATE_" not in json.dumps(train)


@pytest.mark.usefixtures("local_component_checks")
def test_opro_uses_local_train_and_test_without_validation(tmp_path, monkeypatch):
    from contextlib import nullcontext
    from dataclasses import replace

    from corsi.application.native_methods import method_recipe
    from corsi.harness.registry import HARNESSES

    monkeypatch.setitem(
        HARNESSES,
        "liteagent",
        replace(
            HARNESSES["liteagent"],
            target="tests.unit_tests.harness.liteagent.local_execution:LocalMethodTarget",
        ),
    )
    monkeypatch.setattr("corsi.application.broker_environment.connection", lambda *_, **__: nullcontext())
    rows = {
        split: [
            dict(
                qid=f"{split}-id",
                question=f"What is the {split} answer?",
                context=f"Public {split} context.",
                answers=["42"],
            )
        ]
        for split in ("train", "test")
    }
    from tests.unit_tests.run.experiment_profiles import write_experiment_profile

    base_path = tmp_path / "_base.yaml"
    base_worker = yaml.safe_load(write_experiment_profile(base_path, "searchqa").read_text())["worker"]
    base_path.unlink()
    base_worker.update(execution="process", max_turns=1)
    base_worker.pop("container_image", None)
    path = make_config(tmp_path, "nq", "text_em_f1", rows)
    config = yaml.safe_load(path.read_text())
    config["target"]["resources"] = "benchmark-evolution"
    config["target"]["runtime"].update(
        container_image="corsi-corsi:latest",
        enable_file_tools=True,
        model_only_network=True,
    )
    config["worker"] = base_worker
    config["scope"] = dict(
        modules={"prompt": ["prompts/system.md"]},
        editable=["prompt"],
        readonly=[],
    )
    config["orchestrator"] = method_recipe("opro")["orchestrator"]
    config["orchestrator"]["config"]["candidate_count"] = 1
    config["loop"]["max_attempts"] = 1
    path.write_text(yaml.safe_dump(config))

    requests = []

    def reply(response):
        messages = str(requests[-1]["messages"])
        if "baseline_texts" in messages:
            assert "Public test context" not in messages
            answer = json.dumps({"prompts/system.md": "OPRO-WINNER: follow the requested format."})
        else:
            answer = "42" if "OPRO-WINNER" in messages else "wrong"
        response["choices"][0]["message"]["content"] = answer

    with provider(transform=reply) as (model, recorded):
        requests = recorded
        configure_provider(monkeypatch, model, tmp_path)
        baseline = tmp_path / "baseline"
        initial = cli("evaluate", "--config", path, "--output", baseline, "--offline")
        assert initial["final_complete"] and initial["metrics"]["exact_match"] == 0
        output = tmp_path / "output"
        cli("run", "--config", path, "--output", output, "--offline", "--audit-final")
        call_count = len(requests)
        cli("run", "--resume", "--output", output, "--offline", "--audit-final")
        assert len(requests) == call_count
    report = json.loads((output / "reports/report.json").read_text())
    assert [row["split"] for row in report["evaluations"]] == ["train", "train", "test"]
    assert report["selected_evaluation"]["evaluation_id"] == "attempt-0-candidate-0:candidate-train"
    assert report["evaluations"][-1]["snapshot_id"] == report["selected_version"]
