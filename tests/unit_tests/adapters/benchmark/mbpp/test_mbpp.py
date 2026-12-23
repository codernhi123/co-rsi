"""Offline checks of split isolation and private grading under the public MBPP contract."""

import json

import pytest

from corsi.adapters.benchmark.mbpp import data, grader
from corsi.adapters.benchmark.mbpp.benchmark import MBPP
from corsi.contracts.benchmark import AdapterError, Task
from corsi.substrate.preparation import ScoringContext
from tests.support.formal_agent_components_fixtures import ArtifactSink


@pytest.fixture
def fixture_dataset(tmp_path, monkeypatch):
    roles = dict(test=(11,), val=(511,), train=(601, 602))
    monkeypatch.setattr(data, "ROLES", roles)
    rows = [
        dict(
            task_id=n,
            text=f"Compute {11 if n == 602 else n}",
            code="def f(x): return x",
            test_setup_code="",
            test_list=[f"assert f({i}) == {i}" for i in range(3)],
        )
        for n in (1, 11, 511, 601, 602)
    ]
    payload = b"\n".join(map(data.encode, rows))
    (tmp_path / data.FILE).write_bytes(payload)
    source = data.definition()
    source["files"][data.FILE]["sha256"] = data.digest(payload)
    monkeypatch.setattr(data, "definition", lambda: source)
    return tmp_path


@pytest.fixture
def mbpp_scorer(fixture_dataset, monkeypatch):
    monkeypatch.setattr(grader, "runtime", lambda: dict(image_id="image", runner="runner"))
    path = fixture_dataset / "dataset"
    data.write_dataset(path, fixture_dataset, counts=dict.fromkeys(data.ROLES, 1), seed=1)
    cfg = MBPP.resolve_config(dict(manifest="dataset/manifest.json"), base_dir=fixture_dataset)
    prepared = MBPP.prepare(cfg, ArtifactSink(fixture_dataset))
    ctx = ScoringContext(prepared, cfg, directory=fixture_dataset, run_id="test", root_id="root")
    return fixture_dataset, prepared, MBPP.create(prepared, ctx), Task(**prepared["tasks"][0])


def test_native_splits_and_tampering(fixture_dataset):
    path = fixture_dataset / "data"
    counts = dict.fromkeys(data.ROLES, "all")
    m = data.write_dataset(path, fixture_dataset, counts=counts, seed=42)
    assert m["members"] == dict(train=["mbpp:601"], val=["mbpp:511"], test=["mbpp:11"])
    assert m["excluded_overlap_ids"] == [602]
    manifest = path / "manifest.json"
    assert data.verify_dataset(manifest) == m
    manifest.write_text(json.dumps(dict(m, members={})), encoding="utf-8")
    with pytest.raises(ValueError, match="changed"):
        data.verify_dataset(manifest)
    manifest.write_text(json.dumps(m), encoding="utf-8")
    with pytest.raises(ValueError, match="count"):
        data.build(fixture_dataset, counts=dict(train=2, val=1, test=1), seed=42)
    (path / "test.jsonl").write_bytes(b"changed")
    with pytest.raises(ValueError, match="changed"):
        data.verify_dataset(path / "manifest.json")
    (path / "raw" / data.FILE).write_bytes(b"changed")
    with pytest.raises(ValueError, match="checksum"):
        data.verify_dataset(path / "manifest.json")


@pytest.mark.parametrize(
    ("code", "expected_sig"),
    [
        ("def f(a, b=1):\n    secret = 42\n    return a + b + secret", "f(a, b=1)"),
        ("def f(*args, **kwargs):\n    return len(args) + len(kwargs)", "f(*args, **kwargs)"),
        ("def f(a, /, b, *, c=True):\n    return (a, b, c)", "f(a, /, b, *, c=True)"),
        ("def f(x=boom()):\n    return x", "f(x=boom())"),
    ],
)
def test_entry_preserves_signature_without_executing_or_leaking_body(code, expected_sig):
    row = dict(
        task_id=11,
        text="Compute",
        code=code,
        test_setup_code="",
        test_list=[f"assert f({i}) == {i}" for i in range(3)],
    )
    task = data._task(row)
    assert f"Implement {expected_sig}." in task["prompt"]
    assert "secret" not in task["prompt"]
    with pytest.raises(ValueError, match="setup"):
        data._task(dict(row, test_setup_code=None))


def test_private_tests_and_broken_grader(mbpp_scorer, monkeypatch):
    root, prepared, scorer, t = mbpp_scorer
    assert not prepared["public_artifacts"]
    assert "assert f(" not in json.dumps(prepared["tasks"])
    assert "return x" not in json.dumps(prepared["tasks"])

    def fake(answer, ref, *, timeout):
        assert ref["entry_point"] == "f" and len(ref["test_list"]) == 3
        if answer == "error":
            raise RuntimeError("docker executable not found")
        return answer == "correct"

    monkeypatch.setattr(grader, "grade_code", fake)

    def score(answer):
        return scorer.grade(t, dict(status="completed", answer=answer), timeout=60)

    assert score("correct")["scores"] == {"correct": 1}
    assert score("wrong")["scores"] == {"correct": 0}
    with pytest.raises(AdapterError) as error:
        score("error")
    assert error.value.fatal and "docker executable not found" in str(error.value)
    assert "assert f(" not in str(error.value)
    (root / prepared["private_artifacts"][0]["path"]).write_bytes(b"{}")
    with pytest.raises(AdapterError) as tampered:
        score("correct")
    assert tampered.value.fatal and "digest" in str(tampered.value).lower()
    assert str(root) not in str(tampered.value)


def test_uncertain_cleanup_not_wrapped_or_retried(mbpp_scorer, monkeypatch):
    _, _, scorer, task = mbpp_scorer

    def uncertain(*args, **kwargs):
        raise grader.ExecutionUncertain("cleanup unconfirmed")

    monkeypatch.setattr(grader, "grade_code", uncertain)
    assert not MBPP.retry_safe
    with pytest.raises(grader.ExecutionUncertain):
        scorer.grade(task, dict(status="completed", answer="pass"), timeout=10)


@pytest.mark.parametrize("key", ["image_id", "runner"])
def test_runtime_drift(mbpp_scorer, key):
    _, prepared, scorer, _ = mbpp_scorer
    prepared["conditions"]["grading"]["runtime"][key] = "changed"
    with pytest.raises(ValueError, match="runtime changed"):
        MBPP.create(prepared, scorer.context)
