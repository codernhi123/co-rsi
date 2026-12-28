# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Synthetic fixtures exercise protocol invariants only."""

import hashlib
import io
import json
from copy import deepcopy

import pytest

from corsi.adapters.benchmark.mind2web import data
from corsi.adapters.benchmark.mind2web.benchmark import Mind2Web, score
from corsi.adapters.benchmark.mind2web.tasks import partition, prepare_steps
from corsi.contracts.benchmark import AdapterError, Task
from corsi.kernel.evaluation.evaluator import _execution_result
from corsi.substrate.preparation import PreparationContext, ScoringContext
from examples.mind2web.summarize import aggregate

pytestmark = pytest.mark.unit


def trajectory(name, count=1):
    actions = [
        dict(
            action_uid=f"{name}-uid-{i}",
            operation=dict(op="TYPE", value="SECRET_ANSWER"),
            cleaned_html=(
                '<html><button backend_node_id="23" is_original_target="SECRET_FLAG">Send</button>'
                '<input backend_node_id="12" placeholder="Search"/></html>'
            ),
            raw_html="SECRET_RAW",
            pos_candidates=[dict(backend_node_id="12", attributes="SECRET_ATTRIBUTES")],
            neg_candidates=[dict(backend_node_id="23")],
        )
        for i in range(count)
    ]
    return dict(
        website="shop", domain="shopping", confirmed_task=f"Find {name}", annotation_id=name,
        actions=actions, action_reprs=[f"action-{i}" for i in range(count)],
    )


def fixture(directory, *rows, split="train"):
    header = dict(dataset="osunlp/Mind2Web", revision=data.REVISION, split=split, shards={"10": data.SHARDS[10]})
    path = directory / "train.jsonl"
    body = "".join(json.dumps(row) + "\n" for row in rows)
    header["sha256"] = hashlib.sha256(body.encode()).hexdigest()
    path.write_text(json.dumps(header) + "\n" + body, encoding="utf-8")
    return Mind2Web.resolve_config({"train": "train.jsonl"}, base_dir=directory)


def test_blind_candidates_and_only_five_past_actions(tmp_path):
    row = trajectory("first", 7)
    config = fixture(tmp_path, row, trajectory("second"))
    tasks, answers, _ = prepare_steps(config)
    first, last = tasks[0], tasks[6]
    assert {task["split"] for task in tasks[:7]} == {first["split"]}
    assert tasks[7]["split"] != first["split"]
    assert not any(secret in json.dumps(tasks) for secret in ("SECRET", "pos_candidates", "action_uid", "backend_node_id"))
    assert set(last["public_input"]) == {"prompt"}
    observation = json.loads(last["public_input"]["prompt"].split("\n", 1)[1])
    assert observation["history"] == [f"action-{i}" for i in range(1, 6)]
    assert "action-0" not in first["public_input"]["prompt"]
    assert "Send" in observation["candidates"][0][1] and "Search" in observation["candidates"][1][1]
    assert answers[last["task_id"]]["correct"] == [2]
    for action in row["actions"]:
        action["pos_candidates"], action["neg_candidates"] = action["neg_candidates"], action["pos_candidates"]
        action["operation"] = dict(op="SELECT", value="DIFFERENT")
    other, changed, _ = prepare_steps(fixture(tmp_path, row, trajectory("second")))
    assert tasks == other
    assert changed[last["task_id"]]["correct"] == [1]


def test_nested_holdouts_are_deterministic_and_disjoint():
    rows = {
        "a": ("x", "one", "book"),
        "b": ("x", "one", "buy"),
        "c": ("x", "one", "book"),
        "d": ("y", "one", "click"),
        "e": ("z", "two", "click"),
    }
    with pytest.raises(ValueError, match="Insufficient"):
        partition({"a": rows["a"], "e": rows["e"]}, "cross_website", 17)


@pytest.mark.parametrize(("mode", "key"), [("cross_task", 2), ("cross_website", 0), ("cross_domain", 1)])
def test_nested_holdout_modes_are_deterministic_and_disjoint(mode, key):
    rows = {
        "a": ("x", "one", "book"),
        "b": ("x", "one", "buy"),
        "c": ("x", "one", "book"),
        "d": ("y", "one", "click"),
        "e": ("z", "two", "click"),
    }
    result = partition(rows, mode, 17)
    assert result == partition(dict(reversed(list(rows.items()))), mode, 17)
    assert result["a"] == result["c"]
    dev, val = [{row[key] for name, row in rows.items() if result[name] == split} for split in ("train", "val")]
    assert dev and val and dev.isdisjoint(val)
    if mode == "cross_task":
        assert result["d"] == result["e"] == "train"
    elif mode == "cross_website":
        assert result["e"] == "train" and result["d"] != result["a"]


@pytest.mark.parametrize("bad", ["duplicate", "action_id", "history", "candidate", "overlap", "op", "dom", "empty"])
def test_bad_data_cannot_shrink_denominators(tmp_path, bad):
    first, second = trajectory("first"), trajectory("second")
    action = second["actions"][0]
    if bad == "duplicate":
        second["annotation_id"] = "first"
    elif bad == "action_id":
        action["action_uid"] = first["actions"][0]["action_uid"]
    elif bad == "history":
        second["action_reprs"] = []
    elif bad == "candidate":
        action["pos_candidates"][0]["backend_node_id"] = "missing"
    elif bad == "overlap":
        action["neg_candidates"] = action["pos_candidates"]
    elif bad == "op":
        action["operation"]["op"] = "HOVER"
    elif bad == "dom":
        action["cleaned_html"] = "<incomplete>"
    else:
        second["actions"] = []
    with pytest.raises(ValueError, match="line 3"):
        prepare_steps(fixture(tmp_path, first, second))


def test_train_only_and_resource_binding(tmp_path):
    with pytest.raises(ValueError, match="split"):
        prepare_steps(fixture(tmp_path, trajectory("first"), split="test"))
    with pytest.raises(ValueError):
        Mind2Web.resolve_config({"train": "test.jsonl"}, base_dir=tmp_path)
    with pytest.raises(ValueError):
        Mind2Web.resolve_config({"train": "train.jsonl", "mode": "random"}, base_dir=tmp_path)
    config = fixture(tmp_path, trajectory("first"), trajectory("second"))
    assert Mind2Web.input_resources(config) == [dict(field="train", path=str(tmp_path / "train.jsonl"), kind="file")]
    with pytest.raises(ValueError, match="overlaps"):
        data.prepare(tmp_path, [0, 10], include_prefix=True)
    with pytest.raises(ValueError, match="distinct"):
        data.prepare(tmp_path, [-1])
    (tmp_path / "train_10.json").write_text("[]")
    original = (tmp_path / "train.jsonl").read_bytes()
    with pytest.raises(ValueError, match="corrupt"):
        data.prepare(tmp_path, [10])
    assert (tmp_path / "train.jsonl").read_bytes() == original


def test_streamed_array_preserves_rows_and_rejects_truncation():
    rows = [trajectory("first"), trajectory("second")]
    rows[0]["actions"][0]["raw_html"] = "x" * (4 * 1024 * 1024)
    records = list(data.annotations(io.StringIO(json.dumps(rows))))
    assert records == rows
    assert "raw_html" not in data.project(records[0])["actions"][0]
    with pytest.raises(ValueError):
        list(data.annotations(io.StringIO('[{"partial":')))


@pytest.mark.parametrize(("prediction", "expected"), [
    ('{"element":2,"op":"TYPE","value":"a b b"}', (1, 1, 1)),
    ('{"element":1,"op":"TYPE","value":"b a"}', (0, 1, 0)),
    ('{"element":2,"op":"TYPE","value":"a C"}', (1, 2 / 3, 0)),
    ('{"element":2,"op":"TYPE","value":"A B"}', (1, 1 / 3, 0)),
    ('{"element":3,"op":"TYPE","value":"a b"}', (1, 1, 1)),
    ('{"element":2,"op":"CLICK"}', (1, 0, 0)),
    ('{"element":2,"op":"ENTER"}', (1, 0, 0)),
    ('{"element":4,"op":"TYPE","value":"a b"}', (0, 0, 0)),
    ('{"element":2,"element":3,"op":"TYPE"}', (0, 0, 0)),
    ('{"element":true,"op":"TYPE"}', (0, 0, 0)),
    ("", (0, 0, 0)),
])
def test_multichoice_set_f1_and_element_independence(prediction, expected):
    reference = dict(count=3, correct=[2, 3], target="TYPE a b")
    assert score(prediction, reference) == dict(zip(("element_acc", "op_f1", "step_sr"), expected, strict=True))
    assert score(prediction, dict(reference, correct=[])) == dict(element_acc=0, op_f1=0, step_sr=0)


def test_frozen_grading_and_failed_execution(tmp_path):
    config = fixture(tmp_path, trajectory("first"), trajectory("second"))
    prepared = Mind2Web.prepare(config, PreparationContext(tmp_path, "r", "p", None))
    assert not prepared["public_artifacts"] and "SECRET" not in json.dumps(prepared)
    context = ScoringContext(prepared, config, directory=tmp_path, run_id="r", root_id="s")
    benchmark = Mind2Web.create(prepared, context)
    task = Task(**prepared["tasks"][0])
    (tmp_path / "train.jsonl").unlink()
    answer = json.dumps(dict(element=2, op="TYPE", value="SECRET_ANSWER"))
    receipt = dict(status="completed", elapsed=0.1, output=answer, answer=answer)
    result = _execution_result(receipt, task, "s", object)
    graded = benchmark.grade(task, result, timeout=1)
    assert graded == dict(scores=dict(step_sr=1, element_acc=1, op_f1=1), artifacts=[])
    for mismatch in [dict(status="failed"), dict(task_id="wrong"), dict(repetition=1), dict(answer=None)]:  # test-lint: allow-loop (reuses prepared grader/task fixture across mismatch fields)
        with pytest.raises(AdapterError):
            benchmark.grade(task, dict(result, **mismatch), timeout=1)
    (tmp_path / prepared["private_artifacts"][0]["path"]).write_text("{}")
    with pytest.raises(AdapterError, match="artifact"):
        benchmark.grade(task, result, timeout=1)


def test_trajectory_macro_counts_repetitions_and_withholds_incomplete_metrics():
    items = [
        dict(task_id=name, repetition=rep, scores=dict.fromkeys(Mind2Web.metrics, value), status="graded")
        for name, rep, value in (("a-0", 0, 1), ("a-1", 0, 0), ("b-0", 0, 1),
                                 ("a-0", 1, 1), ("a-1", 1, 1), ("b-0", 1, 0))
    ]
    report = aggregate(list(reversed(items)))
    assert report["trajectory_sr"] == 0.5
    assert report["macro"]["step_sr"] == 0.625
    partial = deepcopy(items)
    partial[1]["status"] = "error"
    assert aggregate(partial) == dict(trajectories=dict(planned=4, graded=3), macro=None, trajectory_sr=None)


@pytest.mark.parametrize("tamper", ["truncated", "modified"])
def test_projection_detects_lost_trajectory_and_changed_content(tmp_path, tamper):
    rows = [trajectory(key) for key in ("one", "two", "three")]
    path = tmp_path / "train.jsonl"
    data.write_projection(path, {"10": data.SHARDS[10]}, rows)
    config = Mind2Web.resolve_config({"train": "train.jsonl"}, base_dir=tmp_path)
    tasks, _, header = prepare_steps(config)
    lines = path.read_bytes().splitlines(keepends=True)
    assert len(tasks) == 3 and header["sha256"] == hashlib.sha256(b"".join(lines[1:])).hexdigest()
    changed = b"".join(lines[:-1]) if tamper == "truncated" else b"".join(lines).replace(b"Find one", b"Find any")
    path.write_bytes(changed)
    with pytest.raises(ValueError, match="digest changed"):
        prepare_steps(config)


def test_reject_identical_steps_across_held_out_sites(tmp_path):
    first = trajectory("first")
    second = trajectory("second")
    second.update(website="other", confirmed_task=first["confirmed_task"])
    config = fixture(tmp_path, first, second)
    with pytest.raises(ValueError, match="Duplicate public step"):
        prepare_steps(dict(config, mode="cross_website"))


@pytest.mark.parametrize("key,value", [("mode", "random"), ("train", "other.jsonl")])
def test_configuration_identifies_field(tmp_path, key, value):
    from corsi.substrate.configuration import ConfigurationError

    with pytest.raises(ConfigurationError) as error:
        Mind2Web.resolve_config({"train": "train.jsonl", key: value}, base_dir=tmp_path)
    assert error.value.path == key


def test_read_time_rejects_overlap_and_replaced_input(tmp_path):
    config = fixture(tmp_path, trajectory("a"), trajectory("b"))
    path = tmp_path / "train.jsonl"
    original = path.rename(tmp_path / "original")
    path.symlink_to(original)
    with pytest.raises(ValueError, match="regular file"):
        prepare_steps(config)
    path.unlink()
    data.write_projection(path, {"0": data.SHARDS[0], "0:first2": data.PREFIX_SHA256},
                          [trajectory("a"), trajectory("b")])
    with pytest.raises(ValueError, match="overlap"):
        prepare_steps(config)


@pytest.mark.parametrize("markup", [
    '<html><button backend_node_id="23"/><input backend_node_id="12"/><div backend_node_id="23"/></html>',
    '<!DOCTYPE html><html><button backend_node_id="23"/><input backend_node_id="12"/></html>',
])
def test_reject_ambiguous_or_unsafe_dom(tmp_path, markup):
    row = trajectory("a")
    row["actions"][0]["cleaned_html"] = markup
    with pytest.raises(ValueError, match="line 2"):
        prepare_steps(fixture(tmp_path, row, trajectory("b")))


def test_click_null_first_line_and_empty_positives(tmp_path):
    row = trajectory("a", 3)
    click, text, missing = row["actions"]
    click["operation"] = dict(op="CLICK", value=None)
    text["operation"]["value"] = "first line\nsecond"
    missing["pos_candidates"] = []
    tasks, answers, _ = prepare_steps(fixture(tmp_path, row, trajectory("b")))
    references = [answers[t["task_id"]] for t in tasks[:3]]
    assert len(tasks) == 4 and references[0]["target"] == "CLICK"
    assert references[1]["target"] == "TYPE first line"
    assert score(json.dumps(dict(element=2, op="TYPE", value="line first\nextra")), references[1])["step_sr"] == 1
    assert not references[2]["correct"]
    assert score('{"element":1,"op":"TYPE","value":"SECRET_ANSWER"}', references[2]) == dict.fromkeys(Mind2Web.metrics, 0)


def test_site_cannot_cross_domains():
    with pytest.raises(ValueError, match="multiple domains"):
        partition({"a": ("shop", "one", "a"), "b": ("shop", "two", "b")}, "cross_domain", 42)


def test_train_prefix_requires_exact_size_and_digest(tmp_path, monkeypatch):
    path = tmp_path / "train_0.prefix"
    rows = [trajectory("a"), trajectory("b")]
    prefix = json.dumps(rows).encode()[:-1].ljust(7522510)
    monkeypatch.setattr(data, "PREFIX_SHA256", hashlib.sha256(prefix).hexdigest())
    path.write_bytes(prefix)
    assert data.sample_rows(tmp_path) == rows
    path.write_bytes(prefix + b"]")
    with pytest.raises(ValueError, match="first two Train annotations"):
        data.sample_rows(tmp_path)
    path.write_bytes(prefix[:-1] + b"\n")
    with pytest.raises(ValueError, match="prefix digest"):
        data.sample_rows(tmp_path)


def test_seed_no_candidates():
    from examples.mind2web.seed.run import predict

    assert predict(dict(task="Search", candidates=[])) == dict(element=None, op="CLICK", value="")


def test_local_runner_projects_shard_and_binds_real_recipe(tmp_path, monkeypatch):
    import yaml

    from examples.mind2web import run
    from examples.mind2web.seed.run import predict

    payload = json.dumps([trajectory("a"), trajectory("b")]).encode()
    (tmp_path / "train_10.json").write_bytes(payload)
    monkeypatch.setitem(data.SHARDS, 10, hashlib.sha256(payload).hexdigest())

    def inspect_recipe(config, output):
        recipe = yaml.safe_load(config.read_text(encoding="utf-8"))
        target = recipe["target"]
        assert target["include"] == recipe["scope"]["editable"] == ["run.py"]
        assert target["source"] == str(run.HERE / "seed")
        spec = recipe["evaluation"]["benchmark"]
        assert (spec["module"], spec["name"]) == (Mind2Web.__module__, Mind2Web.__name__)
        options = Mind2Web.resolve_config(spec["config"], base_dir=config.parent)
        assert options["mode"] == "cross_task" and options["seed"] == 42
        assert options["train"] == str(output.parent / "train.jsonl")
        tasks, _, _ = prepare_steps(options)
        assert len(tasks) == 2 and {t["split"] for t in tasks} == {"train", "val"}
        observation = json.loads(tasks[0]["public_input"]["prompt"].split("\n", 1)[1])
        observation["task"] = "Search"
        assert predict(observation) == dict(element=2, op="CLICK", value="")
        return dict(status="scored")

    monkeypatch.setattr(run, "evaluate_recipe", inspect_recipe)
    assert run.evaluate(tmp_path, "cross_task", [10], False)["status"] == "scored"
