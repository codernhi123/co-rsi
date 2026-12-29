# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Exercise the actual Recipe, public stdin boundary, archive and report with synthetic data."""

import hashlib
import json
import shutil
import subprocess

import pytest
import yaml

from corsi.adapters.benchmark.mind2web.data import REVISION, SHARDS
from corsi.adapters.target.command import LocalCommandTarget
from corsi.cli import main as cli_main
from corsi.kernel.assembly import resume_run
from corsi.kernel.evaluation.evaluation_records import EvaluationRecorder
from corsi.report.reporting import committed_prepared, open_committed_archive
from examples.mind2web.run import evaluate_recipe
from examples.mind2web.summarize import summarize
from tests.support.paths import PROJECT

pytestmark = pytest.mark.replay_e2e


class StrictTarget(LocalCommandTarget):
    """Require all steps to be graded so an execution error makes the CLI exit 1."""

    requires_usage = True


def sample(key):
    actions = [
        dict(
            action_uid=f"{key}-{i}",
            operation={"op": "CLICK", "value": "PRIVATE_LABEL"},
            cleaned_html='<html><button backend_node_id="33">Buy</button><button backend_node_id="55">Exit</button></html>',
            pos_candidates=[{"backend_node_id": "33" if i == 0 else "55", "attributes": "PRIVATE_METADATA"}],
            neg_candidates=[{"backend_node_id": "55" if i == 0 else "33"}],
        )
        for i in range(2)
    ]
    return dict(website="example", domain="store", annotation_id=key, confirmed_task=f"Buy {key}",
                action_reprs=["Buy", "PRIVATE_FUTURE"], actions=actions)


@pytest.fixture
def config(tmp_path):
    source = PROJECT / "examples/mind2web"
    recipe = yaml.safe_load((source / "recipe.yaml").read_text(encoding="utf-8"))
    shutil.copytree(source / "seed", tmp_path / "seed")
    config = tmp_path / "recipe.yaml"
    recipe["evaluation"]["benchmark"]["config"]["train"] = "train.jsonl"
    config.write_text(yaml.safe_dump(recipe), encoding="utf-8")
    dataset = tmp_path / "train.jsonl"
    header = dict(dataset="osunlp/Mind2Web", revision=REVISION, split="train", shards={"10": SHARDS[10]})
    body = "".join(json.dumps(r) + "\n" for r in [sample("A"), sample("B")])
    header["sha256"] = hashlib.sha256(body.encode()).hexdigest()
    dataset.write_text(json.dumps(header) + "\n" + body, encoding="utf-8")
    return config


def test_cli_scoring_restore_and_archive(tmp_path, config, capsys, monkeypatch):
    output = tmp_path / "run"

    def invoke(*args):
        assert cli_main([*args, "--output", str(output), "--format", "json"]) == 0
        return json.loads(capsys.readouterr().out)

    root = invoke("prepare", "--config", str(config))["root_id"]
    prepared = committed_prepared(open_committed_archive(output))
    assert len(prepared["tasks"]) == 4 and not prepared["public_artifacts"]
    assert "PRIVATE" not in json.dumps(prepared)
    (tmp_path / "train.jsonl").unlink()
    args = ("evaluate", "--snapshot", root, "--split", "val", "--evaluation-id", "internal-val")
    original = EvaluationRecorder.__call__

    def interrupt(self, fact):
        original(self, fact)
        if fact["kind"] == "call" and fact["call"]["stage"] == "execute":
            raise SystemExit(79)

    with monkeypatch.context() as patch:
        patch.setattr(EvaluationRecorder, "__call__", interrupt)
        with resume_run(output) as run, pytest.raises(SystemExit, match="79"):
            run.evaluate(root, "val", evaluation_id="internal-val")
    first = set((output / "target-outputs").glob("*.json"))
    assert len(first) == 1
    with pytest.raises(ValueError, match="Expected a committed"):
        summarize(output, "internal-val")

    def failed_cli(command, *arguments):
        if command == "prepare":
            return json.dumps({"root_id": root})
        raise subprocess.CalledProcessError(1, [command, *arguments])

    with monkeypatch.context() as patch:
        patch.setattr("examples.mind2web.run.corsi", failed_cli)
        with pytest.raises(ValueError, match="Expected a committed"):
            evaluate_recipe(config, output)
    capsys.readouterr()
    report = invoke(*args)
    assert report["complete"] and report["valid"] == report["planned"] == 2
    assert report["metrics"] == {"element_acc": 0.5, "op_f1": 1, "step_sr": 0.5}
    assert "PRIVATE" not in json.dumps(report["items"])
    summary = summarize(output, "internal-val")
    assert summary["trajectory_sr"] == 0 and summary["macro"] == report["metrics"]
    receipts = set((output / "target-outputs").glob("*.json"))
    assert first < receipts and len(receipts) == 2 and invoke(*args)["items"] == report["items"]
    assert set((output / "target-outputs").glob("*.json")) == receipts
    assert summary["complete_read"] and summary["warning"] is None
    with (output / "archive.jsonl").open("ab") as stream:
        stream.write(b'{"sequence":')
    partial = summarize(output, "internal-val")
    assert partial["macro"] == summary["macro"]
    assert not partial["complete_read"] and "Incomplete archive tail" in partial["warning"]


@pytest.mark.parametrize("strict", [False, True])
def test_runner_failure_and_committed_evidence(tmp_path, config, strict, monkeypatch):
    if strict:
        recipe = yaml.safe_load(config.read_text(encoding="utf-8"))
        recipe["target"]["adapter"].update(
            module="tests.system_tests.examples.mind2web.test_mind2web", name="StrictTarget",
        )
        config.write_text(yaml.safe_dump(recipe), encoding="utf-8")
    output = tmp_path / "failed"
    (tmp_path / "seed/run.py").write_text("raise SystemExit(9)\n", encoding="utf-8")
    result = evaluate_recipe(config, output)
    assert result["status"] == "no-score"
    assert result["steps"]["valid"] == 0 and result["steps"]["errors"] > 0
    assert result["micro"] is result["macro"] is result["trajectory_sr"] is None

    with monkeypatch.context() as patch:
        patch.setattr("examples.mind2web.summarize.committed_prepared", lambda archive: None)
        with pytest.raises(ValueError, match="Missing committed"):
            summarize(output, "internal-val")

    archive = output / "archive.jsonl"
    records = [json.loads(line) for line in archive.read_bytes().splitlines()]
    event = next(r["event"] for r in records if r["event"]["kind"] == "evaluation_recorded")

    def save():
        archive.write_text("".join(json.dumps(row) + "\n" for row in records), encoding="utf-8")

    report_path = event["metadata"].pop("report_path")
    save()
    with pytest.raises(ValueError, match="report path"):
        summarize(output, "internal-val")
    event["metadata"]["report_path"] = report_path
    fact = next(f for f in event["artifacts"] if f["path"] == report_path)
    path = output / report_path
    payload = json.loads(path.read_bytes())
    assert payload["report"]["complete"] is (not strict)
    payload["report"]["items"][0]["reason"] = "inconsistent evidence"
    path.write_text(json.dumps(payload), encoding="utf-8")
    fact["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
    save()
    with pytest.raises(ValueError, match="differs from its committed items"):
        summarize(output, "internal-val")
