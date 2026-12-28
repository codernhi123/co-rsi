"""Synthetic inputs only. Never use benchmark answers in unit tests."""

import hashlib
import json
import math

import pytest

from corsi.adapters.benchmark.evalplus import benchmark as shared
from corsi.adapters.benchmark.evalplus.official import ScoringError, interpret
from corsi.adapters.benchmark.mbppplus import __main__ as cli
from corsi.adapters.benchmark.mbppplus import benchmark as mod
from corsi.adapters.benchmark.mbppplus.benchmark import MBPPPlus
from corsi.contracts.benchmark import AdapterError, Task
from corsi.substrate.preparation import PreparationContext, ScoringContext

SCHEMA = "mbppplus.native.v1"


@pytest.fixture
def config(tmp_path, monkeypatch):
    path = tmp_path / "synthetic.jsonl"
    rows = [
        dict(
            task_id=f"Mbpp/{i}",
            prompt="def f(x):\n",
            canonical_solution="    return x",
            entry_point="f",
            base_input=[[1]],
            plus_input=extra,
            atol=0,
        )
        for i, extra in (
            (2, [[1]]),
            (11, [[2]]),
            (404, [[math.inf]]),
            (510, [[-math.inf], [math.nan]]),
            (511, [[4]]),
            (793, {}),
        )
    ]
    path.write_text("\n".join(map(json.dumps, rows)))
    monkeypatch.setattr(mod, "SHA256", hashlib.sha256(path.read_bytes()).hexdigest())
    monkeypatch.setattr(shared, "image_identity", lambda _: "sha256:pinned")
    monkeypatch.setattr(cli, "image_identity", lambda _: "sha256:pinned")
    return MBPPPlus.resolve_config(dict(dataset=path.name, image="local"), base_dir=tmp_path)


def test_frozen_scope_and_pin(config, tmp_path):
    with pytest.raises(ValueError, match="official"):
        MBPPPlus.read_records(config | {"dataset": __file__})


@pytest.mark.parametrize("bad", [{"scope": "train"}, {"split": "val"}, {"task_splits": {}}])
def test_frozen_scope_rejects_overrides(config, tmp_path, bad):
    with pytest.raises(ValueError):
        MBPPPlus.resolve_config(config | bad, base_dir=tmp_path)


def test_prepare_restore_and_grade(config, tmp_path, monkeypatch):
    p = MBPPPlus.prepare(config, PreparationContext(tmp_path, "test-run", "prepare-1", None))
    assert [t["task_id"] for t in p["tasks"]] == ["Mbpp/11", "Mbpp/404", "Mbpp/510"]
    for item in p["tasks"]:
        assert item["split"] == "test"
        assert set(item["public_input"]) == {"entry_point", "prompt", "answer_format"}
    ctx = ScoringContext(p, config, directory=tmp_path, run_id="test-run", root_id="root")
    b = MBPPPlus.create(p, ctx)
    t = Task(**p["tasks"][1])
    monkeypatch.setenv("CORSI_EXECUTION_ID", "grade-1")
    result = dict(
        task_id=t.task_id, content_id=t.content_id, repetition=0, status="completed", answer="def f(x): return x"
    )

    def evaluate(row, solution, **kwargs):
        assert row["plus_input"] == [[math.inf]]
        assert kwargs["schema"] == SCHEMA and kwargs["runner_bytes"] == MBPPPlus.runner_source()
        assert solution == result["answer"]
        return dict(scores=dict(base_pass=1, plus_pass=0, correct=0))

    monkeypatch.setattr(mod, "evaluate_solution", evaluate)
    assert b.grade(t, result, timeout=60)["scores"]["correct"] == 0
    with pytest.raises(AdapterError):
        b.grade(t, result | {"task_id": "Mbpp/510"}, timeout=60)


def test_empty_suite_exception_only_for_official_row(config):
    records, ids = MBPPPlus.read_records(config | {"scope": "full"})
    assert len(ids) == 6
    row = records["Mbpp/793"]
    assert row["plus_input"] == []
    report = dict(
        schema=SCHEMA,
        evaluator="evalplus:0.3.1",
        task_id=row["task_id"],
        suites=dict(base=dict(total=1, passed=1, status="pass"), plus=dict(total=0, passed=0, status="pass")),
    )
    assert interpret(report, row, schema=SCHEMA, empty_plus_id=MBPPPlus.empty_plus_id)["correct"] == 1
    with pytest.raises(ScoringError):
        interpret(report, row, schema=SCHEMA)
    with pytest.raises(ScoringError):
        interpret(
            report | {"task_id": "Mbpp/11"},
            row | {"task_id": "Mbpp/11"},
            schema=SCHEMA,
            empty_plus_id=MBPPPlus.empty_plus_id,
        )


def test_coverage_and_fail_closed(config, tmp_path, monkeypatch):
    path, output = tmp_path / "solutions", tmp_path / "report"
    line = json.dumps(dict(task_id="Mbpp/11", solution="pass")) + "\n"
    path.write_text(line * 2)
    with pytest.raises(ValueError):
        cli.score(config, path, output)
    path.write_text(line)

    def fail(*args, **kwargs):
        raise ScoringError("environment")

    monkeypatch.setattr(mod, "evaluate_solution", fail)
    with pytest.raises(ScoringError):
        cli.score(config, path, output)
    assert not output.read_text()
    monkeypatch.setattr(
        mod, "evaluate_solution", lambda *a, **kw: dict(scores=dict(base_pass=1, plus_pass=0, correct=0))
    )
    summary = cli.score(config, path, tmp_path / "other")
    assert summary["coverage"] == 1 / 3
    assert summary["mean_over_scored"] == dict(base_pass=1, plus_pass=0, correct=0)


def test_public_export(config, tmp_path, monkeypatch):
    path = tmp_path / "public"
    monkeypatch.setattr(
        "sys.argv", ["mbppplus", "--dataset", config["dataset"], "--export-prompts", "--output", str(path)]
    )
    assert cli.main() == 0
    assert path.read_bytes().endswith(b"\n")
    public = [json.loads(line) for line in path.read_text().splitlines()]
    assert len(public) == 3
    assert all(set(row) == {"task_id", "prompt", "entry_point"} for row in public)
    with pytest.raises(FileExistsError):
        cli.export_prompts(config, path)


@pytest.mark.parametrize("bad", ["null", "[]", "{}", '{"task_id":[]}', '{"task_id":"Mbpp/404"}', "{", ""])
def test_bad_solution_reports_line(tmp_path, bad):
    path = tmp_path / "answers"
    path.write_text('{"task_id":"Mbpp/11","solution":"pass"}\n' + bad + "\n")
    with pytest.raises(ValueError, match="line 2"):
        cli.read_solutions(path, {"Mbpp/11", "Mbpp/404"})


def test_special_floats_are_not_bound_to_one_id(config, monkeypatch):
    records, _ = MBPPPlus.read_records(config)
    row = records["Mbpp/510"]
    monkeypatch.setattr(mod, "evaluate_solution", lambda r, *a, **kw: r)
    extra = MBPPPlus.evaluate(row, "pass")["plus_input"]
    assert extra[0] == [-math.inf] and math.isnan(extra[1][0])
    json.dumps(row, allow_nan=False)


@pytest.mark.parametrize(("count", "exit_code"), [(1, 2), (3, 0), (3, None)])
def test_cli_scoring(config, tmp_path, monkeypatch, capsys, count, exit_code):
    solutions, report = tmp_path / "answers", tmp_path / "scores"
    ids = ["Mbpp/11", "Mbpp/404", "Mbpp/510"][:count]
    solutions.write_text("\n".join(json.dumps(dict(task_id=k, solution="pass")) for k in reversed(ids)))
    args = ["mbppplus", "--dataset", config["dataset"], "--solutions", str(solutions), "--output", str(report)]
    monkeypatch.setattr("sys.argv", args)

    def evaluate(row, solution, **kwargs):
        if exit_code is None and row["task_id"] == ids[1]:
            # The first JSONL record must be readable before the stream closes.
            assert json.loads(report.read_text())["report"]["task_id"] == ids[0]
            raise ScoringError("interrupted")
        return dict(
            report=dict(task_id=row["task_id"]),
            solution_sha256=hashlib.sha256(solution.encode()).hexdigest(),
            scores=dict(base_pass=1, plus_pass=0, correct=0),
        )

    monkeypatch.setattr(mod, "evaluate_solution", evaluate)
    if exit_code is None:
        with pytest.raises(ScoringError, match="interrupted"):
            cli.main()
        assert capsys.readouterr().out == ""
        assert json.loads(report.read_text())["report"]["task_id"] == ids[0]
        return
    assert cli.main() == exit_code
    assert report.read_bytes().endswith(b"\n")
    *rows, last = map(json.loads, report.read_text().splitlines())
    assert [r["report"]["task_id"] for r in rows] == ids
    assert last["summary"] == json.loads(capsys.readouterr().out)
    assert last["summary"]["coverage"] == count / 3
    assert last["summary"]["mean_over_scored"] == dict(correct=0, base_pass=1, plus_pass=0)


@pytest.mark.usefixtures("local_component_checks")
def test_recipe_entry(config, tmp_path, recipe_config):
    from corsi.kernel.recipe import normalize_recipe

    recipe_config["evaluation"].update(
        benchmark=dict(module=mod.__name__, name="MBPPPlus", config=dict(dataset=config["dataset"], image="local")),
        primary_metric="correct",
        grading_timeout=180,
    )
    recipe_config["worker"] = None
    recipe_config["loop"]["max_attempts"] = 0
    recipe = normalize_recipe(recipe_config, base_dir=tmp_path)
    assert recipe.config["evaluation"]["benchmark"]["config"] == config


def test_cli_pins_actual_container_script(config, tmp_path, monkeypatch):
    from pathlib import Path

    from corsi.adapters.benchmark.evalplus import official

    runner = tmp_path / "runner.py"
    runner.write_bytes(b"v1")
    monkeypatch.setattr(mod, "RUNNER", runner)
    frozen = MBPPPlus.runner_source()
    seen = []

    def simulate(command, **kwargs):
        mount = command[command.index("--mount") + 1]
        root = Path(mount.split("src=", 1)[1].split(",dst=", 1)[0])
        assert "--interactive" in command
        assert not (root / "request.json").exists()
        row = json.loads(kwargs["data"])["row"]
        seen.append((root / "runner.pyz").read_bytes())
        runner.write_bytes(b"v2")
        suite = dict(status="pass", passed=1, total=1)
        return json.dumps(
            dict(schema=SCHEMA, task_id=row["task_id"], evaluator="evalplus:0.3.1", suites=dict(base=suite, plus=suite))
        )

    monkeypatch.setattr(official, "run_supervised", simulate)
    monkeypatch.setattr(official, "run", lambda *a, **kw: dict(timed_out=False, code=0, stdout=""))
    answers = tmp_path / "answers"
    answers.write_text("\n".join(json.dumps(dict(task_id=f"Mbpp/{i}", solution="pass")) for i in (11, 404)))
    summary = cli.score(config, answers, tmp_path / "out")
    assert seen == [frozen, frozen]
    assert summary["runner_sha256"] == hashlib.sha256(frozen).hexdigest()


def test_preflight_size_in_utf8(config, tmp_path, monkeypatch):
    answers, output = tmp_path / "answers", tmp_path / "report"
    first = json.dumps(dict(task_id="Mbpp/11", solution="pass"))
    exact = "é" * (512 * 1024)
    answers.write_text(first + "\n" + json.dumps(dict(task_id="Mbpp/404", solution=exact + "x")))
    monkeypatch.setattr(cli, "image_identity", lambda *_: pytest.fail("preflight must precede Docker"))
    with pytest.raises(ValueError, match="line 2.*1 MiB"):
        cli.score(config, answers, output)
    assert not output.exists()
    answers.write_text(json.dumps(dict(task_id="Mbpp/11", solution=exact)))
    assert cli.read_solutions(answers, {"Mbpp/11"})["Mbpp/11"] == exact


@pytest.mark.parametrize("contents", ["", '{"task_id":"Mbpp/511","solution":"pass"}'])
def test_reject_empty_or_out_of_scope(config, tmp_path, contents):
    path = tmp_path / "answers"
    path.write_text(contents)
    with pytest.raises(ValueError):
        cli.score(config, path, tmp_path / "report")
    assert not (tmp_path / "report").exists()


def test_recipe_runner_drift(config, tmp_path, monkeypatch):
    runner = tmp_path / "kernel"
    runner.write_bytes(b"original")
    monkeypatch.setattr(mod, "RUNNER", runner)
    prepared = MBPPPlus.prepare(config, PreparationContext(tmp_path, "run", "prepare", None))
    context = ScoringContext(prepared, config, directory=tmp_path, run_id="run", root_id="root")
    instance = MBPPPlus.create(prepared, context)
    frozen = MBPPPlus.runner_source()
    runner.write_bytes(b"changed")
    with pytest.raises(ValueError, match="grading conditions changed"):
        MBPPPlus.create(prepared, context)
    monkeypatch.setattr(mod, "evaluate_solution", lambda *a, **kw: kw["runner_bytes"])
    assert instance.evaluate_prepared({}, "pass") == frozen
