# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Offline coverage, including an opt-in pinned SDK trial with a scripted user."""

import json
import os
import subprocess
import sys
from collections import Counter
from dataclasses import replace
from pathlib import Path

import pytest

from corsi.adapters.benchmark.registration import registration
from corsi.adapters.benchmark.tau_bench import catalog, sierra, worker
from corsi.adapters.benchmark.tau_bench.benchmark import TauBench, reward
from corsi.adapters.target.tau_bench import TauTarget
from corsi.contracts.benchmark import AdapterError, Task
from corsi.substrate.metering.llm_meter import BudgetExhausted, CallContext, UsageMeter
from corsi.substrate.preparation import PreparationContext, ScoringContext
from corsi.substrate.storage.snapshot_store import FileRules, FileState, SnapshotStore, build_snapshot


@pytest.fixture
def data(tmp_path, monkeypatch):
    folder = tmp_path / "data/tau2/domains/airline"
    folder.mkdir(parents=True)
    train = [str(i) for i in range(30)]
    split = dict(train=train, test=["held-out"], base=train + ["held-out"])
    (folder / "split_tasks.json").write_text(json.dumps(split))
    monkeypatch.setitem(catalog.PINS, "airline", catalog.fingerprint(folder))
    return tmp_path


@pytest.mark.parametrize("domains", [[], ["telecom_full"], ["telecom", "telecom-workflow"], ["retail", "retail"]])
def test_invalid_domains(domains):
    with pytest.raises(ValueError):
        TauBench.resolve_config(dict(root=".", domains=domains), base_dir=".")


def test_pinned_catalog(data):
    assert registration("tau_bench").name == "TauBench"
    split = catalog.partition(data, "airline")
    assert split.get("test") == ["held-out"]
    assert len(split.get("val")) == 10
    assert len(set(split.get("train")) | set(split.get("val"))) == 30
    (data / "data/tau2/domains/airline/split_tasks.json").write_text("{}")
    with pytest.raises(ValueError, match="v1.0.1"):
        catalog.partition(data, "airline")


def test_judge_model_is_frozen_in_comparison_and_target(data, tmp_path):
    first = TauBench.prepare(dict(root=str(data), domains=["airline"], judge_model="judge-a"),
                             PreparationContext(tmp_path / "one", "run", "prepare", None))
    second = TauBench.prepare(dict(root=str(data), domains=["airline"], judge_model="judge-b"),
                              PreparationContext(tmp_path / "two", "run", "prepare", None))
    a, b = first["conditions"], second["conditions"]
    assert a["runtime_id"] != b["runtime_id"]
    assert a["execution"]["judge_model"] == "judge-a"
    runtime = dict(directory=tmp_path, run_id="run", conditions=a["execution"])
    config = dict(python="python", agent_model="agent", user_model="user", judge_model="judge-b")
    with pytest.raises(ValueError, match="judge model"):
        TauTarget.from_runtime(config, runtime)
    config["judge_model"] = "judge-a"
    assert TauTarget.from_runtime(config, runtime).config["judge_model"] == "judge-a"


@pytest.mark.parametrize("bad", [None, True, -1, 1.1, float("nan"), "1"])
def test_invalid_reward(bad):
    with pytest.raises(AdapterError):
        reward(bad)


def case(tmp_path, root, python):
    directory = tmp_path / "run"
    prepared = TauBench.prepare(dict(root=str(root), domains=["airline"]),
                                PreparationContext(directory, "run", "prepare", None))
    task = Task(**prepared.get("tasks")[0])
    assert task.public_input == {"domain": "airline", "mode": "text"}
    context = ScoringContext(prepared, {}, directory=directory, run_id="run", root_id="root")
    store = SnapshotStore(directory, FileRules(lambda _: True, "test"))
    files = ("prompt.md", "skills/common/SKILL.md", "skills/airline/SKILL.md")
    snapshot = store.save(build_snapshot({f: FileState(f.encode()) for f in files}))
    target = TauTarget.from_runtime(
        dict(python=str(python), agent_model="gpt-4.1", user_model="gpt-4.1"),
        dict(directory=directory, run_id="run", conditions=prepared.get("conditions").get("execution")),
    )
    return task, snapshot.snapshot_id, target, TauBench.create(prepared, context)


def execute(task, snapshot, target):
    result = target.execute(snapshot, task, timeout=90)
    return dict(result, snapshot_id=snapshot, task_id=task.task_id,
                content_id=task.content_id, repetition=task.repetition)


def test_grade_and_replay(data, monkeypatch):
    task, snapshot, target, scorer = case(data, data, "python")

    def run(request, timeout):
        assert request.get("guidance").split() == ["prompt.md", "skills/common/SKILL.md", "skills/airline/SKILL.md"]
        assert request.get("judge_model") == "gpt-4.1-2025-04-14"
        return dict(reward=0, termination="user_stop", messages=2)

    monkeypatch.setattr(target, "_run", run)
    result = execute(task, snapshot, target)
    assert scorer.grade(task, result, timeout=10).get("scores") == {"reward": 0}
    with pytest.raises(AdapterError, match="receipt"):
        scorer.grade(task, dict(result, snapshot_id="other"), timeout=10)
    with pytest.raises(AdapterError, match="receipt"):
        scorer.grade(replace(task, seed=9), result, timeout=10)
    monkeypatch.setattr(target, "_run", lambda *_: dict(reward=0, termination="infrastructure_error"))
    with pytest.raises(AdapterError, match="Unscored"):
        execute(task, snapshot, target)


@pytest.mark.parametrize("index", [b"[]", b"null", b"1"])
def test_grade_rejects_non_object_index(data, monkeypatch, index):
    task, snapshot, target, scorer = case(data, data, "python")
    monkeypatch.setattr(target, "_run", lambda *_: dict(reward=1, termination="user_stop", messages=2))
    result = execute(task, snapshot, target)
    monkeypatch.setattr(ScoringContext, "read_artifact", lambda self, ref: index)
    with pytest.raises(AdapterError, match="Invalid tau index") as caught:
        scorer.grade(task, result, timeout=10)
    assert caught.value.fatal


def test_isolated_worker_bootstrap(data):
    task, snapshot, target, _ = case(data, data, sys.executable)
    with pytest.raises(AdapterError, match="source fingerprint mismatch .*exit 10") as error:
        execute(task, snapshot, target)
    assert error.value.fatal
    assert error.value.facts.get("token_usage").get("complete") is False


@pytest.mark.parametrize("reason,fatal", [
    ("agent_error", False), ("user_error", True), ("infrastructure_error", True), ("timeout", True),
])
def test_failure_boundary(reason, fatal):
    with pytest.raises(AdapterError, match=reason) as error:
        TauTarget._validate(dict(termination=reason, token_usage={"complete": False}))
    assert error.value.fatal is fatal
    assert not error.value.retryable


@pytest.mark.parametrize("timed_out", [True, False])
def test_worker_failure_keeps_partial_usage(data, monkeypatch, timed_out):
    task, snapshot, target, _ = case(data, data, sys.executable)

    def fail(command, *, cwd, **kwargs):
        assert command[1:] == ["-I", worker.__file__]
        usage = dict(complete=True, call_count=1, usage=dict(input_tokens=11, output_tokens=2))
        (Path(cwd) / "usage.json").write_text(json.dumps(usage))
        if timed_out:
            raise subprocess.TimeoutExpired(command, 90, stderr=b"private payload")
        return subprocess.CompletedProcess(command, 18, stderr=b"private payload")

    monkeypatch.setattr(subprocess, "run", fail)
    with pytest.raises(AdapterError, match="timed out" if timed_out else "rate limited") as caught:
        execute(task, snapshot, target)
    error = caught.value
    assert error.fatal and "private payload" not in str(error)
    billing = error.facts.get("token_usage")
    assert not billing.get("complete") and billing.get("usage").get("input_tokens") == 11


@pytest.mark.parametrize("mode,missing", [("voice", False), ("text", True)])
def test_unknown_usage_retains_observed_tokens(tmp_path, monkeypatch, mode, missing):
    from types import SimpleNamespace

    monkeypatch.chdir(tmp_path)
    meter = sierra.Observation(mode)
    meter.record(SimpleNamespace(prompt_tokens=4, completion_tokens=3))
    if missing:
        meter.record(SimpleNamespace(prompt_tokens=0, completion_tokens=0))
    receipt = json.loads((tmp_path / "usage.json").read_bytes())
    assert not receipt.get("complete")
    assert receipt.get("usage") == {"input_tokens": 4, "output_tokens": 3}


@pytest.mark.skipif(not all(os.getenv(k) for k in ("TAU_TEST_ROOT", "TAU_TEST_PYTHON")),
                    reason="requires both Sierra v1.0.1 root and its isolated interpreter")
def test_official_base_and_scripted_trial(tmp_path, monkeypatch):
    root = Path(os.environ.get("TAU_TEST_ROOT"))
    prepared = TauBench.prepare(dict(root=str(root)), PreparationContext(tmp_path / "all", "run", "prepare", None))
    assert Counter(t.get("split") for t in prepared.get("tasks")) == {"train": 178, "val": 70, "test": 127}
    assert len({t.get("task_id") for t in prepared.get("tasks")}) == 375
    assert catalog.partition(root, "telecom") == catalog.partition(root, catalog.WORKFLOW)
    # Keep the real interpreter and -I. Stub only the provider before the worker loads Sierra.
    script = tmp_path / "offline.py"
    script.write_text(f"""
import os, runpy, socket, sys
assert sys.flags.isolated and 'tau2' not in sys.modules
def deny(*args, **kwargs):
    raise RuntimeError('network disabled')
socket.socket.connect = deny
os.environ['LITELLM_LOCAL_MODEL_COST_MAP'] = 'True'
import litellm
from litellm.types.utils import ModelResponse, Usage
answers = iter(['Please help with my booking.', 'What would you like to change?', '###STOP###'])
def reply(model, messages, **kwargs):
    answer = next(answers)
    prompt = messages[0]['content']
    for marker in ('prompt.md', 'skills/common/SKILL.md', 'skills/airline/SKILL.md'):
        assert (marker in prompt) == (answer == 'What would you like to change?')
    return ModelResponse(model=model, choices=[dict(message=dict(role='assistant', content=answer))],
                         usage=Usage(prompt_tokens=11, completion_tokens=3, total_tokens=14))
litellm.completion = reply
runpy.run_path({str(worker.__file__)!r}, run_name='__main__')
""")
    monkeypatch.setattr(worker, "__file__", str(script))
    task, snapshot, target, scorer = case(tmp_path, root, os.environ.get("TAU_TEST_PYTHON"))
    result = execute(task, snapshot, target)
    assert result.get("output").get("termination") == "user_stop"
    assert result.get("output").get("messages") >= 4
    billing = result.get("token_usage")
    assert billing.get("complete") and billing.get("call_count") == 3
    assert billing.get("usage") == {"input_tokens": 33, "output_tokens": 9}
    facts = []
    meter = UsageMeter("run", facts.append, token_limit=42)
    receipt = billing.copy()
    counts = receipt.pop("usage")
    meter.record("trial", CallContext("run", "target_usage", "execute"), counts, metering=target.metering, **receipt)
    assert meter.summary().get("known_tokens") == 42
    with pytest.raises(BudgetExhausted):
        meter.check_budget()
    assert scorer.grade(task, result, timeout=10).get("scores") == {"reward": 1.0}


def test_empty_provider_receipt_is_unknown(tmp_path, monkeypatch):
    from corsi.adapters.target.tau_bench import _billing

    monkeypatch.chdir(tmp_path)
    sierra.Observation("text").record(None)
    billing = _billing(tmp_path, finished=True)
    assert billing.get("usage") is None and billing.get("call_count") is None
    assert not billing.get("complete")


def test_bad_trial_does_not_lose_billing():
    facts = dict(complete=False, usage=dict(input_tokens=8))
    with pytest.raises(AdapterError, match="reward") as caught:
        TauTarget._validate(dict(termination="user_stop", reward=None, messages=2, token_usage=facts))
    assert caught.value.fatal and caught.value.facts.get("token_usage") == facts


def test_voice_refreshes_cached_prompt_without_changing_policy(monkeypatch):
    from types import SimpleNamespace

    class VoiceAgent:
        domain_policy = "official policy"
        system_prompt = "voice: official policy</policy>"

    runner = SimpleNamespace(agent=VoiceAgent(), task=object(), environment=SimpleNamespace(policy="official policy"))

    def evaluate(orchestrator, *, env_kwargs):
        assert env_kwargs == {"variant": "bm25"}
        assert orchestrator.agent.system_prompt.startswith("voice: official policy")
        assert orchestrator.agent.system_prompt.endswith("candidate advice</policy>")
        assert orchestrator.environment.policy == "official policy"
        return "evaluated"

    def environment(config, task):
        assert task is runner.task
        return {"variant": config}

    monkeypatch.setitem(sys.modules, "tau2.runner.build", SimpleNamespace(_build_env_kwargs=environment))
    monkeypatch.setitem(sys.modules, "tau2.runner.simulation", SimpleNamespace(run_simulation=evaluate))
    assert sierra.run("bm25", runner, "candidate advice", "voice") == "evaluated"


def test_timeout_defaults_and_template_config():
    from corsi.kernel.recipe import load_recipe

    assert TauTarget.execution_timeout == 3600
    normalized = TauTarget.normalize_config(dict(python="python", agent_model="m", user_model="u"), base_dir=".")
    assert normalized.get("timeout") == 3600
    assert normalized.get("judge_model") == "gpt-4.1-2025-04-14"
    custom = TauTarget.normalize_config(
        dict(python="python", agent_model="m", user_model="u", judge_model="openai/judge"), base_dir="."
    )
    assert custom.get("judge_model") == "openai/judge"
    with pytest.raises(ValueError):
        TauTarget.normalize_config(dict(python="python", agent_model="m", user_model="u", judge_model=""), base_dir=".")

    template_path = Path(__file__).resolve().parents[4] / "examples/tau_bench/base.template.yaml"
    template = load_recipe(template_path, components=False).config
    assert Path(template["target"]["source"]) == template_path.parent / "seed"
    assert template["target"]["adapter"]["config"]["timeout"] == 3600
    assert template["target"]["adapter"]["config"]["judge_model"] == "gpt-4.1-2025-04-14"
    assert template["evaluation"]["execution_timeout"] == 3660
    assert template["loop"]["stage_timeout"] == 3600
    assert template["evaluation"]["total_timeout"] == 48 * 3600
    assert template["loop"]["total_timeout"] == 120 * 3600
    assert template["evaluation"]["benchmark"]["name"] == "TauBench"


def _write_guidance(root: Path, *, prompt: bytes = b"prompt", common: bytes = b"common", domain: bytes = b"airline"):
    (root / "skills/common").mkdir(parents=True, exist_ok=True)
    (root / "skills/airline").mkdir(parents=True, exist_ok=True)
    (root / "prompt.md").write_bytes(prompt)
    (root / "skills/common/SKILL.md").write_bytes(common)
    (root / "skills/airline/SKILL.md").write_bytes(domain)


@pytest.mark.parametrize("bad_bytes", [b"   \n\t ", b"\xff\xfe", b"a" * 32769])
def test_guidance_rejects_invalid_candidate_non_fatally(tmp_path, bad_bytes):
    from corsi.adapters.target.tau_bench import guidance

    _write_guidance(tmp_path, prompt=bad_bytes)
    with pytest.raises(AdapterError, match="Invalid tau guidance file") as caught:
        guidance(tmp_path, "airline")
    assert caught.value.fatal is False
    assert caught.value.retryable is False


def test_guidance_rejects_symlink_non_fatally(tmp_path):
    from corsi.adapters.target.tau_bench import guidance

    _write_guidance(tmp_path)
    target_file = tmp_path / "other.md"
    target_file.write_text("secret", encoding="utf-8")
    (tmp_path / "prompt.md").unlink()
    (tmp_path / "prompt.md").symlink_to(target_file)
    with pytest.raises(AdapterError, match="Invalid tau guidance file") as caught:
        guidance(tmp_path, "airline")
    assert caught.value.fatal is False
    assert caught.value.retryable is False


def test_normalize_config_none_base_dir_and_input_resources():
    from corsi.substrate.input_resources import declarations

    normalized = TauTarget.normalize_config(
        dict(python="venv/bin/python", agent_model="m", user_model="u"),
        base_dir=None,
    )
    assert normalized["python"] == str((Path.cwd() / "venv/bin/python").absolute())
    assert declarations(TauTarget, normalized) == [
        dict(field="python", path=normalized["python"], kind="file"),
    ]


def test_configure_judge_sets_model_and_rejects_empty(monkeypatch):
    from types import SimpleNamespace

    nl_mod = SimpleNamespace(DEFAULT_LLM_NL_ASSERTIONS="old")
    monkeypatch.setitem(sys.modules, "tau2.evaluator", SimpleNamespace(evaluator_nl_assertions=nl_mod))
    monkeypatch.setitem(sys.modules, "tau2.evaluator.evaluator_nl_assertions", nl_mod)
    sierra.configure_judge("openai/custom-judge")
    assert nl_mod.DEFAULT_LLM_NL_ASSERTIONS == "openai/custom-judge"


@pytest.mark.parametrize("bad", ["", "   ", None])
def test_configure_judge_rejects_empty(monkeypatch, bad):
    from types import SimpleNamespace

    nl_mod = SimpleNamespace(DEFAULT_LLM_NL_ASSERTIONS="old")
    monkeypatch.setitem(sys.modules, "tau2.evaluator", SimpleNamespace(evaluator_nl_assertions=nl_mod))
    monkeypatch.setitem(sys.modules, "tau2.evaluator.evaluator_nl_assertions", nl_mod)
    with pytest.raises(ValueError, match="judge"):
        sierra.configure_judge(bad)


@pytest.mark.skipif(not os.environ.get("TAU_TEST_PYTHON"), reason="pinned Sierra interpreter not configured")
def test_pinned_nl_judge_model_and_usage():
    script = r"""
import importlib.util, json, os, sys, tempfile
from pathlib import Path
from tau2.evaluator import evaluator_nl_assertions as nl
from tau2.utils import llm_utils
spec=importlib.util.spec_from_file_location('sierra',sys.argv[1])
s=importlib.util.module_from_spec(spec);spec.loader.exec_module(s)
s.configure_judge('openai/test-judge')
def stub(*args,**kwargs):
 from litellm.types.utils import ModelResponse, Usage
 assert kwargs.get('model')=='openai/test-judge'
 response = {'results': [{'expectedOutcome': 'expected', 'metExpectation': True, 'reasoning': 'ok'}]}
 choices = [dict(message=dict(role='assistant', content=json.dumps(response)))]
 return ModelResponse(
  model=kwargs['model'], choices=choices,
  usage=Usage(prompt_tokens=11, completion_tokens=3, total_tokens=14),
 )
llm_utils.completion=stub
with tempfile.TemporaryDirectory() as d:
 os.chdir(d)
 with s.observe('text'):
  checks=nl.NLAssertionsEvaluator.evaluate_nl_assertions([],['expected'])
 assert len(checks)==1 and checks[0].met
 usage=json.loads(Path('usage.json').read_text())
 assert usage=={'complete':True,'usage':{'input_tokens':11,'output_tokens':3},'call_count':1},usage
 print('pinned NL judge model and usage verified',usage)
"""
    subprocess.run(
        [os.environ["TAU_TEST_PYTHON"], "-I", "-c", script, sierra.__file__],
        check=True, capture_output=True, timeout=90,
    )


def test_grade_rejects_receipt_from_other_judge(data, monkeypatch):
    task, snapshot, target, _ = case(data, data, "python")
    monkeypatch.setattr(target, "_run", lambda *_: dict(reward=1, termination="user_stop", messages=2))
    result = execute(task, snapshot, target)
    prepared = TauBench.prepare(dict(root=str(data), domains=["airline"], judge_model="other"),
                                PreparationContext(data / "other", "run", "prepare", None))
    context = ScoringContext(prepared, {}, directory=target.directory, run_id="run", root_id="root")
    with pytest.raises(AdapterError, match="receipt"):
        TauBench.create(prepared, context).grade(task, result, timeout=10)
    prepared["conditions"]["execution"]["judge_model"] = target.config["judge_model"]
    with pytest.raises(ValueError, match="runtime identity"):
        TauBench.create(prepared, context)


def test_archive_error_keeps_observed_billing(data, monkeypatch):
    from corsi.substrate.storage.archive import Archive, ArchiveError

    task, snapshot, target, _ = case(data, data, "python")
    billing = dict(usage=dict(input_tokens=10, output_tokens=4), call_count=1, complete=True)
    trial = dict(reward=1, termination="user_stop", messages=2, token_usage=billing)
    monkeypatch.setattr(target, "_run", lambda *_: trial)

    def fail(*args):
        raise ArchiveError("private path")

    monkeypatch.setattr(Archive, "write_artifact", fail)
    with pytest.raises(AdapterError, match="publish tau receipt") as caught:
        execute(task, snapshot, target)
    assert caught.value.fatal and caught.value.facts["token_usage"] == billing
    assert "private path" not in str(caught.value)


@pytest.mark.parametrize("total", [50, None, 14.0])
def test_bad_total_keeps_counters_and_marks_entire_trial_incomplete(tmp_path, monkeypatch, total):
    from types import SimpleNamespace

    from corsi.adapters.target.tau_bench import _billing

    monkeypatch.chdir(tmp_path)
    meter = sierra.Observation("text")
    for value in (total, 14):
        meter.record(SimpleNamespace(prompt_tokens=10, completion_tokens=4, total_tokens=value))
    billing = _billing(tmp_path, finished=True)
    assert billing["usage"] == {"input_tokens": 20, "output_tokens": 8}
    assert not billing["complete"] and billing["call_count"] is None


@pytest.mark.parametrize("size,accepted", [(4097, True), (65536, True), (65537, False)])
def test_trial_and_usage_size_limits(data, monkeypatch, size, accepted):
    task, snapshot, target, _ = case(data, data, sys.executable)

    def simulate(command, *, cwd, **kwargs):
        trial = dict(reward=1, termination="user_stop", messages=2)
        (Path(cwd) / "trial.json").write_bytes(json.dumps(trial).encode().ljust(size))
        usage = dict(complete=True, call_count=1, usage=dict(input_tokens=11, output_tokens=2))
        (Path(cwd) / "usage.json").write_bytes(json.dumps(usage).encode().ljust(4097))
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(subprocess, "run", simulate)
    if accepted:
        result = execute(task, snapshot, target)
        assert result["token_usage"]["complete"] is False
        assert result["token_usage"]["usage"] is None
    else:
        with pytest.raises(AdapterError, match="Invalid Sierra trial artifact") as caught:
            execute(task, snapshot, target)
        assert caught.value.fatal


@pytest.mark.skipif(not all(os.getenv(k) for k in ("TAU_TEST_ROOT", "TAU_TEST_PYTHON")),
                    reason="requires Sierra v1.0.1 data and interpreter")
def test_pinned_workflow_uses_distinct_policy(tmp_path):
    root = Path(os.environ["TAU_TEST_ROOT"])
    native = catalog.partition(root, catalog.WORKFLOW)["train"][0]
    script = """
import os, runpy, socket, sys
from pathlib import Path
def deny(*args, **kwargs):
    raise RuntimeError("network disabled")
socket.socket.connect = deny
os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] = "True"
root = Path(sys.argv[2])
os.environ["TAU2_DATA_DIR"] = str(root / "data")
worker = runpy.run_path(sys.argv[1])
paths = sys.path.copy()
worker["load_module"]("tau2", root / "src/tau2/__init__.py")
assert sys.path == paths
policies = []
for domain in ("telecom", "telecom-workflow"):
    config, runner = worker["build"](dict(domain=domain, native=sys.argv[3], seed=42,
                                          user_model="gpt-4.1", agent_model="gpt-4.1", mode="text"))
    assert runner.task.id == sys.argv[3]
    assert config.domain == runner.environment.domain_name == domain
    policies.append(runner.agent.domain_policy)
assert policies[0] != policies[1]
"""
    subprocess.run([os.environ["TAU_TEST_PYTHON"], "-I", "-c", script, worker.__file__, str(root), native],
                   check=True, cwd=tmp_path, timeout=90)
