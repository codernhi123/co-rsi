# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Office binding, score isolation and optional rubric behavior without network calls."""

import asyncio
import hashlib
import io
import json
import tarfile
from types import SimpleNamespace

import pytest

from corsi.adapters.benchmark.binding import create_instance, resolve_type
from corsi.adapters.benchmark.judge.client import empty_usage
from corsi.adapters.benchmark.workbuddy import benchmark, composite, rule
from corsi.contracts.benchmark import AdapterError, Task, execution_spec, validate_execution_input

KEY = "health-quote-L2-003"
IMAGE = "sha256:" + "9" * 64
CONFIG = dict(tasks=[KEY], archive="office.tar.gz", image=IMAGE)


@pytest.mark.parametrize("changes", [
    dict(tasks=[]), dict(tasks=[KEY, KEY]), dict(tasks=["unknown"]), dict(image="latest"),
    dict(include_inputs=1), dict(splits={}), dict(splits={KEY: "prod"}), dict(judge={"model": "m"}),
])
def test_rule_rejects_ambiguous_config(changes, tmp_path):
    with pytest.raises(ValueError):
        resolve_type({"use": "workbuddy_rule"}).resolve_config({**CONFIG, **changes}, base_dir=tmp_path)


@pytest.mark.parametrize("opts", [{"model": ""}, {"model": "m", "parallelism": 9},
                                 {"model": "m", "retries": False}, {"model": "m", "api_key": "x"}])
def test_judge_options(opts):
    with pytest.raises(ValueError):
        composite.options(opts)


@pytest.mark.parametrize("url", ["", "http://host", "https://key@host", "https://host?token=x"])
def test_unsafe_route(monkeypatch, url):
    monkeypatch.setenv("WORKBUDDY_JUDGE_BASE_URL", url)
    with pytest.raises(ValueError):
        composite.endpoint()


@pytest.fixture
def office_archive(tmp_path, monkeypatch):
    archive = tmp_path / CONFIG["archive"]
    with tarfile.open(archive, "w:gz") as stream:
        for name, payload in [("instruction.md", b"question"), ("environment/workspace.tar.gz", b"input"),
                              ("tests/private", b"secret")]:
            info = tarfile.TarInfo(f"{rule.DATASET}/tasks/{KEY}/{name}")
            info.size = len(payload)
            stream.addfile(info, io.BytesIO(payload))
    with pytest.raises(ValueError, match="digest"):
        rule.dataset_bytes(archive)
    monkeypatch.setattr(rule, "ARCHIVE_SHA", hashlib.sha256(archive.read_bytes()).hexdigest())
    return archive


@pytest.mark.parametrize("name", ["workbuddy_rule", "workbuddy"])
def test_kernel_preparation_round_trip(name, office_archive, monkeypatch):
    from corsi.kernel.assembly import PreparationCall

    cls = resolve_type(dict(use=name))
    options = dict(CONFIG)
    if cls.uses_rubric:
        options["judge"] = dict(model="test")
        monkeypatch.setattr(benchmark.worker, "runtime", lambda config: dict(config=config))
    root = office_archive.parent
    config = cls.resolve_config(options, base_dir=root)
    reference = dict(module=cls.__module__, name=cls.__name__, metering=cls.metering, config=config)
    context = dict(directory=root, run_id="test", execution_id="prepare", deadline=None)
    prepared = PreparationCall.prepare(reference, context)
    conditions = prepared["conditions"]
    assert conditions["grading_metering"] == dict(mode=cls.metering, no_model=cls.no_model)
    assert isinstance(cls.create(prepared, SimpleNamespace()), cls)
    conditions["grading_metering"]["no_model"] = not cls.no_model
    with pytest.raises(ValueError, match="Office preparation changed"):
        cls.create(prepared, SimpleNamespace())


def test_registry_preparation_and_binding(office_archive):
    tmp_path = office_archive.parent
    cls = resolve_type(dict(use="workbuddy_rule"))
    assert cls.no_model and cls.metering == "none"
    assert resolve_type(dict(use="workbuddy")).metering == "external"
    ctx = SimpleNamespace(write_bytes=lambda path, data: dict(path="preparation/" + path, sha256=hashlib.sha256(data).hexdigest()))
    cfg = cls.resolve_config(dict(CONFIG, include_inputs=True, splits={KEY: "val"}), base_dir=tmp_path)
    prep = cls.prepare(cfg, ctx)
    task = Task(**prep["tasks"][0])
    assert task.split == "val" and "secret" not in str(task)
    assert "public_input_hex" not in task.public_input
    assert task.execution_input["workspace"]["public_bundle"] == prep["public_artifacts"][0]
    assert prep["public_artifacts"][0]["sha256"] == hashlib.sha256(b"input").hexdigest()
    spec = execution_spec(prep["conditions"]["execution"])
    assert validate_execution_input(spec, task.execution_input)["image"] == IMAGE
    instance = create_instance(cls, prep, ctx)
    with pytest.raises(AdapterError, match="identity"):
        instance.grade(task, {}, timeout=1)


@pytest.mark.parametrize(
    "path,invalid",
    [
        (("private_artifacts",), []),
        (("conditions", "metrics"), {}),
        (("conditions", "primary_metric"), "hacked"),
        (("conditions", "grading", "image"), "latest"),
    ],
)
def test_office_create_rejects_tampered_preparation(office_archive, path, invalid):
    tmp_path = office_archive.parent
    cls = resolve_type(dict(use="workbuddy_rule"))
    ctx = SimpleNamespace(write_bytes=lambda p, data: dict(path="preparation/" + p, sha256=hashlib.sha256(data).hexdigest()))
    cfg = cls.resolve_config(dict(CONFIG, include_inputs=True, splits={KEY: "val"}), base_dir=tmp_path)
    prep = cls.prepare(cfg, ctx)
    target = prep
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = invalid
    with pytest.raises(ValueError, match="changed"):
        cls.create(prep, ctx)


@pytest.mark.parametrize("submitted", [True, False])
def test_grade_scores_and_usage(monkeypatch, submitted):
    key = dict(task_id=KEY, content_id="id", repetition=0, split="val")
    settings = dict(config=dict(model="judge"))
    ctx = SimpleNamespace(read_artifact=lambda ref: b"data", read_execution_artifact=lambda *a: b"output",
                          write_artifact=lambda path, data: json.loads(data))
    grading = dict(tasks=[key], image=IMAGE, judge=settings, packages={KEY: dict(sha256="a" * 64)})
    grade = benchmark.CompositeOffice(grading, ctx).grade
    result = dict(key, status="completed", result_artifacts={"deliverable": {}} if submitted else {})

    def run(data, task_id, output, *, judge, **kwargs):
        assert (judge is not None) == submitted
        if submitted:
            return dict(passed=2, total=2, reward=1, overall=0.9, rubric=0.5, rubric_passed=1, rubric_total=2)
        return dict(passed=0, total=2, reward=0)

    monkeypatch.setattr(benchmark, "run_rule", run)
    out = grade(SimpleNamespace(**key), result, timeout=10)
    assert out["scores"] == dict(rule=int(submitted), rubric=0.5*submitted, reward=0.9*submitted, success=0)
    assert out["artifacts"][0]["submitted"] == submitted
    assert out["token_usage"]["call_count"] == 0

    def fail(*args, **kwargs):
        raise TimeoutError()

    monkeypatch.setattr(benchmark, "run_rule", fail)
    with pytest.raises(AdapterError, match="unavailable"):
        grade(SimpleNamespace(**key), result, timeout=10)


def _write_evidence_manifest(tmp_path, text_path):
    text = tmp_path / "artifact_text"
    text.mkdir(exist_ok=True)
    (text / "a.txt").write_text("data")
    record = dict(source_path=rule.SAMPLE[KEY], text_path=text_path, sha256="x", extract_status="ok")
    (tmp_path / "artifact_manifest.json").write_text(json.dumps(dict(artifacts=[record])))


def test_evidence_path_and_digest(tmp_path):
    _write_evidence_manifest(tmp_path, "artifact_text/a.txt")
    composite.evidence(tmp_path, KEY, "x")
    with pytest.raises(ValueError):
        composite.evidence(tmp_path, KEY, "y")


@pytest.mark.parametrize("unsafe", ["../a.txt", "/etc/passwd", "artifact_text/../a.txt"])
def test_evidence_rejects_unsafe_text_path(tmp_path, unsafe):
    _write_evidence_manifest(tmp_path, unsafe)
    with pytest.raises(ValueError):
        composite.evidence(tmp_path, KEY, "x")


def test_rubric_cache_and_errors(tmp_path, monkeypatch):
    calls = []
    verdict = SimpleNamespace(item_id="one", status=SimpleNamespace(value="pass"), metadata={})
    plan = SimpleNamespace(task_id=KEY, judges=[SimpleNamespace(item_ids=["one"])])

    async def run_official(root, active_plan, pending, config, usage, base, secret):
        assert active_plan is plan and config["retries"] == 2
        calls.append(list(pending))
        return SimpleNamespace(verdicts=[verdict], metadata={"judge_status": "completed"})

    monkeypatch.setattr(composite, "run_official", run_official)
    monkeypatch.setenv("WORKBUDDY_JUDGE_CACHE", str(tmp_path))
    monkeypatch.setenv("WORKBUDDY_JUDGE_BASE_URL", "https://judge.invalid/v1")
    monkeypatch.delenv("WORKBUDDY_JUDGE_API_KEY", raising=False)
    settings = dict(config=composite.options({"model": "m"}), endpoint=composite.digest(composite.endpoint()))

    def run(prompt):
        return asyncio.run(composite.evaluate(tmp_path, plan, "sha", settings, empty_usage(), prompt))

    with pytest.raises(AdapterError, match="credentials"):
        run("first")
    monkeypatch.setenv("WORKBUDDY_JUDGE_API_KEY", "test-only")
    assert run("first") == run("first") == [True]
    assert calls == [["one"]]
    verdict.metadata.update(error_type="format_error")
    with pytest.raises(AdapterError, match="unavailable"):
        run("second")
    verdict.metadata.clear()
    verdict.status.value = "fail"
    assert run("second") == [False]
    assert len(calls) == 3
    assert all("test-only" not in path.read_text() for path in tmp_path.rglob("*.json"))


def test_failed_grading_keeps_external_receipt(monkeypatch):
    key = dict(task_id=KEY, content_id="id", repetition=0, split="val")
    settings = dict(config=dict(model="judge"))
    ctx = SimpleNamespace(read_artifact=lambda ref: b"data", read_execution_artifact=lambda *a: b"output")
    grading = dict(tasks=[key], image=IMAGE, judge=settings, packages={KEY: dict(sha256="a" * 64)})
    grade = benchmark.CompositeOffice(grading, ctx).grade
    result = dict(key, status="completed", result_artifacts={"deliverable": {}})

    def failed(data, task_id, output, *, judge, **kwargs):
        usage = judge.keywords["usage"]
        usage.update(requests=2, input_tokens=20, output_tokens=10, n_unknown=1, cache_unknown=1)
        raise AdapterError("rubric unavailable", fatal=True)

    monkeypatch.setattr(benchmark, "run_rule", failed)
    with pytest.raises(AdapterError) as exc:
        grade(SimpleNamespace(**key), result, timeout=10)
    meter = exc.value.facts["token_usage"]
    assert meter["call_count"] == 2 and not meter["complete"]
    assert meter["usage"]["input_tokens"] == 20
    assert "scores" not in exc.value.facts


def test_replay_with_named_artifact_and_missing(tmp_path, monkeypatch):
    from corsi.adapters.benchmark.judge.quality import diagnose
    from examples.workbuddy.replay import replay

    data = b"frozen"
    sha = hashlib.sha256(data).hexdigest()
    path = tmp_path / sha
    path.write_bytes(data)
    rows = [dict(task_id=KEY, candidate_id="a", sha256=sha, reward=1),
            dict(task_id=KEY, candidate_id="b", missing=True)]
    config = dict(use="workbuddy_rule", config=CONFIG)
    archive = tmp_path / CONFIG["archive"]
    with tarfile.open(archive, "w:gz") as stream:
        info = tarfile.TarInfo(f"{rule.DATASET}/tasks/{KEY}/instruction.md")
        info.size = 1
        stream.addfile(info, io.BytesIO(b"x"))
    monkeypatch.setattr(rule, "ARCHIVE_SHA", hashlib.sha256(archive.read_bytes()).hexdigest())

    def run(archive, task_id, output, **kwargs):
        assert output in (data, None)
        return dict(passed=int(output is not None), total=2, reward=float(output is not None)/2)

    monkeypatch.setattr(benchmark, "run_rule", run)
    args = dict(base_dir=tmp_path, directory=tmp_path)
    report = diagnose(replay(config, rows, **args))
    assert report["false_full"] == 1 and report["reference"]["mean"] == 0.25
    assert report["missing"] == 1 and report["graded"] == 1
    path.write_bytes(b"changed")
    with pytest.raises(ValueError, match="Changed Office submission"):
        replay(config, rows, **args)
    with pytest.raises(ValueError, match="unique"):
        replay(config, rows * 2, **args)
    with pytest.raises(ValueError, match="digest"):
        replay(config, [dict(rows[0], sha256="../x")], **args)


def test_cache_excludes_only_elapsed_time():
    score = {"test_pass_rate": 1, "wall_time_sec": 2}
    original = composite.cache_identity("do", score, "sheet")
    score["wall_time_sec"] = 3
    assert composite.cache_identity("do", score, "sheet") == original
    assert score["wall_time_sec"] == 3
    assert composite.cache_identity("do", score, "changed") != original
    assert composite.cache_identity("other", score, "sheet") != original
    score["test_pass_rate"] = 0
    assert composite.cache_identity("do", score, "sheet") != original


@pytest.mark.parametrize("rule_weight,expected", [(0.85, 0.925), (0.8, 0.9)])
def test_official_merge_if_installed(rule_weight, expected):
    pytest.importorskip("shared.verifier.scoring")
    weights = dict(method="weighted_sum", rule_weight=rule_weight, llm_weight=1-rule_weight)
    assert composite.merge(1, 1, 2, weights)["overall"] == expected
    with pytest.raises(ValueError, match="counts"):
        composite.merge(1, 0, 0, weights)


def test_formal_entry_requires_official_rubric(tmp_path):
    cls = resolve_type(dict(use="workbuddy"))
    assert cls is benchmark.CompositeOffice and cls.uses_rubric
    assert not cls.no_model and not cls.retry_safe and cls.metering == "external"
    with pytest.raises(ValueError, match="judge"):
        cls.resolve_config(CONFIG, base_dir=tmp_path)
    settings = cls.resolve_config(dict(CONFIG, judge=dict(model="m")), base_dir=tmp_path)
    assert settings["judge"]["model"] == "m"
    assert set(cls.metrics) == {"rule", "rubric", "reward", "success"}
    rule_only = resolve_type(dict(use="workbuddy_rule"))
    assert rule_only is benchmark.WorkBuddyOffice and not rule_only.uses_rubric
    assert set(rule_only.metrics) == {"reward", "success"}


def test_partial_official_failure_retries_only_unresolved_items(tmp_path, monkeypatch):
    plan = SimpleNamespace(task_id=KEY, judges=[SimpleNamespace(item_ids=["a", "b"])])
    monkeypatch.setenv("WORKBUDDY_JUDGE_CACHE", str(tmp_path))
    monkeypatch.setenv("WORKBUDDY_JUDGE_BASE_URL", "https://judge.invalid/v1")
    monkeypatch.setenv("WORKBUDDY_JUDGE_API_KEY", "test-only")
    settings = dict(config=composite.options({"model": "m"}), endpoint=composite.digest(composite.endpoint()))
    batches = []

    async def run_official(root, active_plan, pending, config, usage, base, secret):
        batches.append(list(pending))
        verdicts = [
            SimpleNamespace(
                item_id=item, status=SimpleNamespace(value="pass" if item == "a" else "fail"),
                metadata={"error_type": "api_error"} if item == "b" and len(batches) == 1 else {},
            )
            for item in reversed(pending)
        ]
        status = "partial" if len(batches) == 1 else "completed"
        return SimpleNamespace(verdicts=verdicts, metadata={"judge_status": status})

    monkeypatch.setattr(composite, "run_official", run_official)

    def grade():
        return asyncio.run(composite.evaluate(tmp_path, plan, "sha", settings, empty_usage(), "inputs"))

    with pytest.raises(AdapterError, match="unavailable"):
        grade()
    settings["config"].update(timeout=80, retries=0, parallelism=4)
    assert grade() == grade() == [True, False]
    assert batches == [["a", "b"], ["b"]]


def test_replay_output_is_one_json_object_per_line():
    from examples.workbuddy.replay import write_jsonl

    stream = io.StringIO()
    observations = [{"task_id": "报价表", "reward": 0.5}, {"status": "missing"}]
    write_jsonl(stream, observations)
    assert stream.getvalue().endswith("\n")
    assert [json.loads(line) for line in stream.getvalue().splitlines()] == observations
    with pytest.raises(ValueError):
        write_jsonl(stream, [{"reward": float("nan")}])
