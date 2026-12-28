# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""No network, Docker daemon or private payloads required for the contract suite."""

import datetime
import io
from types import SimpleNamespace

import openpyxl
import pytest
import yaml

from corsi.adapters.benchmark.pinned_data import encode
from corsi.adapters.benchmark.spreadsheetbench import cells, data, sandbox
from corsi.adapters.benchmark.spreadsheetbench.benchmark import SpreadsheetBench
from corsi.contracts.benchmark import AdapterError, Task
from corsi.harness.liteagent import benchmark_files, materialize_benchmark
from corsi.substrate.preparation import PreparationContext
from tests.support.paths import PROJECT


def xlsx(value, title="Sheet", unrelated=None):
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = title
    sheet["A1"] = value
    sheet["C1"] = unrelated
    with io.BytesIO() as stream:
        book.save(stream)
        return stream.getvalue()


def test_published_split_identity_order_and_small_selection():
    full = data.selection(dict.fromkeys(data.SIZES, "all"), 42)
    members = full["members"]
    assert [v[0] for v in members.values()] == ["32438", "45635", "52532"]
    assert [len(v) for v in members.values()] == [80, 40, 280]
    assert len(set(sum(members.values(), []))) == 400
    small = data.selection(dict(train=2, val=1, test=1), 42)
    assert small == data.selection(small["counts"], 42)
    assert small["members"]["train"] == ["31915", "325-44"]
    assert all(set(ids) <= set(members[key]) for key, ids in small["members"].items())
    assert data.definition()["revision"] == "ab0b742b0fc95b946f212d80ac7771b5531272e4"


@pytest.mark.parametrize("count", [0, -1, 81, True, "1"])
def test_bad_counts(count):
    with pytest.raises(ValueError):
        data.selection(dict(train=count, val=1, test=1), 42)


@pytest.mark.parametrize("version", [True, 1.0, "1", 2])
def test_manifest_rejects_invalid_schema_before_reading_payloads(tmp_path, version):
    path = tmp_path / "manifest.json"
    path.write_bytes(encode(dict(data.selection(data.SIZES, 42), schema_version=version)))
    with pytest.raises(ValueError, match="selection changed"):
        data.verified(path)


def test_offline_missing_and_manifest_tampering(tmp_path):
    with pytest.raises(ValueError, match="Offline"):
        data.sources(tmp_path, offline=True)
    manifest = data.selection(data.SIZES, 42)
    manifest["members"]["test"][0] = manifest["members"]["train"][0]
    path = tmp_path / "manifest.json"
    path.write_bytes(encode(manifest))
    with pytest.raises(ValueError, match="changed"):
        data.verified(path)
    with pytest.raises(ValueError, match="pinned"):
        list(data.cases(manifest, b"untrusted"))


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("02.3001", 2.30),
        (True, 1.0),
        ("", None),
        (datetime.datetime(1900, 1, 1), 2.0),
        (datetime.time(2, 4, 5), "02:04"),
        ("2,300", "2,300"),
        (10**400, 10**400),
    ],
)
def test_skillopt_value_rules(value, expected):
    assert cells.normalize(value) == expected


@pytest.mark.parametrize("text", ["NaN", "-Infinity", "1e400"])
def test_nonfinite_numeric_text_is_compared_literally(text):
    workbook = xlsx(text)
    assert cells.compare(workbook, workbook, "A1")
    assert not cells.compare(workbook, xlsx("1e500"), "A1")


def test_numeric_values_and_sheet_ranges():
    gold = xlsx(2.3, "one, two", "private value")
    output = xlsx("2.301", "one, two")
    assert cells.compare(gold, output, "'one, two'!A1:A1")
    assert not cells.compare(gold, output, "'one, two'!A1:C1")
    assert not cells.compare(gold, xlsx(2.3), "'one, two'!A1")
    assert not cells.compare(gold, b"not xlsx", "A1")
    assert cells.compare(xlsx(1), xlsx("1.00"), "A1:2")
    assert cells.compare(xlsx(1), xlsx("1.00"), "'Sheet!'A1:A2'")
    assert not cells.compare(xlsx(1), xlsx(0), "'Sheet'!A:A")
    with pytest.raises(ValueError):
        cells.compare(xlsx(1), xlsx(1), "")


def test_true_and_false_submissions_are_distinct_from_infrastructure_failure(monkeypatch):
    requests = []

    async def isolate(files, program, timeout):
        requests.append((files, program))
        if program == "submission.py":
            assert "expected.xlsx" not in files
            return b"result"
        assert "answer.py" not in files
        assert files["candidate.xlsx"] == b"result"
        return b"PASS\n"

    monkeypatch.setattr(sandbox, "_run", isolate)
    assert sandbox.evaluate(b"import openpyxl", b"input", b"private", "A1", {}, 90) == (True, "graded")
    assert len(requests) == 2
    assert sandbox.evaluate(b"", b"input", b"private", "A1", {}, 90) == (False, "invalid_submission")
    with pytest.raises(AdapterError):
        sandbox.evaluate(b"x", b"input", b"private", "A1", {}, 1)

    async def unavailable(*args):
        raise AdapterError("missing runtime", fatal=True)

    monkeypatch.setattr(sandbox, "_run", unavailable)
    with pytest.raises(AdapterError, match="missing runtime"):
        sandbox.evaluate(b"x", b"input", b"private", "A1", {}, 90)


def test_private_preparation_and_grading(tmp_path, monkeypatch):
    fake = {data.ARCHIVE: b"raw", **dict.fromkeys(data.WHEELS, b"x")}
    monkeypatch.setattr(data, "verified", lambda *_: ({"origin": "sample"}, fake))
    monkeypatch.setattr(data, "WHEELS", {key: ("", data.digest(b"x")) for key in data.WHEELS})
    monkeypatch.setattr(data, "cases", lambda *_: [("train", "1", "sum", "A1", (xlsx("visible"), xlsx("SECRET")))])
    prep = SpreadsheetBench.prepare({"manifest": "unused"}, PreparationContext(tmp_path, "run", "p", None))
    assert not prep["public_artifacts"]
    task = Task(**prep["tasks"][0])
    assert "visible" in task.public_input["prompt"] and "SECRET" not in str(prep["tasks"])
    received = []

    def evaluate(code, initial, expected, region, wheels, timeout):
        received.append(code)
        return True, "graded"

    monkeypatch.setattr(sandbox, "evaluate", evaluate)
    context = SimpleNamespace(
        read_artifact=lambda ref: (tmp_path / ref["path"]).read_bytes(),
        write_artifact=lambda path, data: dict(path=path),
    )
    for missing in prep["private_artifacts"]:  # test-lint: allow-loop (checks removing each dynamically prepared private artifact)
        remaining = [ref for ref in prep["private_artifacts"] if ref != missing]
        with pytest.raises(ValueError, match="private"):
            SpreadsheetBench.create(dict(prep, private_artifacts=remaining), context)
    grader = SpreadsheetBench.create(prep, context)
    result = dict(
        task_id=task.task_id,
        content_id=task.content_id,
        repetition=0,
        answer="```python\npass\n```",
        status="completed",
    )
    assert grader.grade(task, result, timeout=75)["scores"] == {"hard": 1}
    for mismatch in ({"task_id": "wrong"}, {"content_id": "other"}, {"repetition": 1}):  # test-lint: allow-loop (reuses prepared grader/task fixture across identity mismatch fields)
        with pytest.raises(AdapterError, match="identity"):
            grader.grade(task, dict(result, **mismatch), timeout=75)
    with pytest.raises(AdapterError, match="public task"):
        grader.grade(Task("1", task.content_id, "train", {"prompt": "changed"}), result, timeout=75)
    assert received == [b"pass"]

    def expired(*args):
        raise TimeoutError("transport expired")

    with monkeypatch.context() as patch:
        patch.setattr(sandbox, "evaluate", expired)
        with pytest.raises(AdapterError, match="infrastructure") as error:
            grader.grade(task, result, timeout=75)
        assert error.value.fatal and isinstance(error.value.__cause__, TimeoutError)

    with pytest.raises(AdapterError, match="identity"):
        grader.grade(Task("1", task.content_id, "test", task.public_input), result, timeout=75)
    with pytest.raises(AdapterError, match="completed"):
        grader.grade(task, dict(result, status="failed"), timeout=75)
    changed = tmp_path / "changed_comparator.py"
    changed.write_text("# incompatible comparator")
    with monkeypatch.context() as patch:
        patch.setattr(cells, "__file__", str(changed))
        with pytest.raises(ValueError, match="identity"):
            SpreadsheetBench.create(prep, context)
    prep["conditions"]["grading"]["image"] = "moved"
    with pytest.raises(ValueError, match="identity"):
        SpreadsheetBench.create(prep, context)


def test_candidate_is_one_directory_skill_without_shell(tmp_path):
    from corsi.application.harness import apply_seed_overlay
    from corsi.harness.registry import harness

    root = materialize_benchmark(tmp_path / "source", profile="resources")
    assert not yaml.safe_load((root / "agent.yaml").read_bytes())["tools"]
    apply_seed_overlay(
        root,
        PROJECT / "examples/spreadsheetbench/seed",
        harness("liteagent"),
        backend="liteagent",
        profile="resources",
    )
    files = sorted(str(f.relative_to(root)) for f in root.rglob("*") if f.is_file())
    assert files == sorted([*benchmark_files("resources"), "skills/spreadsheetbench/SKILL.md"])
    config = yaml.safe_load((PROJECT / "examples/spreadsheetbench/tsi.yaml").read_bytes())
    assert config["target"]["resources"] == "resources"
    assert config["target"]["seed"] == "./seed"
    assert config["target"]["components"] == {"skill": ["skills/spreadsheetbench/SKILL.md"]}
    assert config["orchestrator"]["operators"]["gate"]["config"]["quality_metric"] == "hard"
    assert (root / "skills/spreadsheetbench/SKILL.md").is_file()


def test_pinned_split_rejects_altered_bytes(tmp_path, monkeypatch):
    path = tmp_path / "split.json"
    path.write_bytes(data.SPLIT_FILE.read_bytes() + b" ")
    monkeypatch.setattr(data, "SPLIT_FILE", path)
    with pytest.raises(ValueError, match="checksum"):
        data.selection(data.SIZES, 42)


def test_submission_timeout_is_scored_but_transport_timeout_is_not(monkeypatch):
    async def timed_out(*args):
        return b"TIMEOUT"

    async def transport(*args):
        raise TimeoutError

    args = (b"pass", b"public", b"private", "A1", {}, 90)
    monkeypatch.setattr(sandbox, "_run", timed_out)
    assert sandbox.evaluate(*args) == (False, "submission_timeout")
    monkeypatch.setattr(sandbox, "_run", transport)
    with pytest.raises(TimeoutError):
        sandbox.evaluate(*args)


def test_resources_profile_allows_narrowing_and_rejects_code():
    from corsi.application.harness import resource_declaration
    from corsi.harness.registry import harness

    selected = harness("liteagent")
    profile = "resources"
    narrowed = {"skill": ["skills/spreadsheetbench/SKILL.md"]}
    assert resource_declaration(selected, narrowed, profile=profile) == narrowed
    with pytest.raises(ValueError, match="Unknown liteagent resource profile"):
        resource_declaration(selected, profile="spreadsheetbench")


@pytest.mark.parametrize(
    "expanded",
    [{"code": ["runtime/**"]}, {"tool": ["tools/**"]}, {"config": ["agent.yaml"]}],
)
def test_resources_profile_rejects_code_tool_config(expanded):
    from corsi.application.harness import resource_declaration
    from corsi.harness.registry import harness

    with pytest.raises(ValueError, match="prompt and skill"):
        resource_declaration(harness("liteagent"), expanded, profile="resources")


@pytest.mark.parametrize("position", ["B2:4", "B:B", "'Sheet'!$B$2:$B$4"])
def test_compatibility_ranges_do_not_silently_skip_cells(position):
    def make(value):
        book = openpyxl.Workbook()
        book.active["B2"] = value
        book.active["B4"] = 9
        stream = io.BytesIO()
        book.save(stream)
        book.close()
        return stream.getvalue()

    gold = make(3)
    assert cells.compare(gold, make(3), position)
    assert not cells.compare(gold, make(4), position)
