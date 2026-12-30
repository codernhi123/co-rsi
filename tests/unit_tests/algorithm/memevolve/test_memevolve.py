# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit and contract tests for MemEvolve (provider_code + declarative modes)."""

from __future__ import annotations

import asyncio
import json
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from corsi.algorithm.memevolve import prompt_templates, validator
from corsi.algorithm.memevolve.config import (
    normalize_config,
    resolve_evolution_mode,
    validate_loop,
    validate_scope,
)
from corsi.algorithm.memevolve.operators.diagnose.analyzer import MemEvolveAnalyzer
from corsi.algorithm.memevolve.operators.optimize.proposal import MemEvolveGenerator, MemoryProposal
from corsi.algorithm.memevolve.policy import (
    AGENT_CONFIG_PATH,
    MEMORY,
    POLICY,
    RAIL_PATH,
    STORE_PATH,
    objective,
    rank,
    retrieve,
    valid_memory,
    valid_policy,
)
from corsi.application.experiment import plan_experiment
from corsi.contracts.models import DiagnoseInput, EditTask, OperatorContext
from corsi.harness.liteagent import RESOURCES as LITEAGENT_RESOURCES
from corsi.harness.liteagent.resources.runtime import workspace as liteagent_workspace
from corsi.harness.liteagent.runner import validate_directory as validate_liteagent_directory
from corsi.substrate.configuration import ConfigurationError
from tests.support.paths import PROJECT

pytestmark = pytest.mark.unit


class _MemoryCandidate:
    parent_id = "snap-0"

    def __init__(self, files: dict[str, bytes]) -> None:
        self.files = dict(files)

    def read_bytes(self, path: str) -> bytes:
        if path not in self.files:
            raise FileNotFoundError(path)
        return self.files[path]

    def write_bytes(self, path: str, content: bytes) -> None:
        self.files[path] = bytes(content)


class _StubModel:
    def __init__(self, responses: list[str]) -> None:
        self.responses = list(responses)
        self.calls: list[list[dict[str, str]]] = []

    async def invoke(self, *, messages):
        self.calls.append(messages)
        content = self.responses.pop(0)
        return SimpleNamespace(
            content=content,
            usage_metadata={"input_tokens": 12, "output_tokens": 8, "total_tokens": 20},
            response_model="stub",
        )


def _make_ctx(model: _StubModel) -> tuple[OperatorContext, dict[str, dict]]:
    artifacts: dict[str, dict] = {}
    ctx = OperatorContext(
        call_id="attempt-0:op",
        llm=model,
        record=lambda name, payload: artifacts.__setitem__(name, payload),
    )
    return ctx, artifacts


def test_retrieval_policy_changes_order():
    entries = ["bridge old town", "bridge town: check both passages"]
    assert retrieve("bridge town", entries, dict(ranking="overlap", limit=1)) == entries[:1]
    assert retrieve("bridge town", entries, dict(ranking="phrase", limit=1)) == entries[1:]
    assert retrieve("bridge town", entries, dict(ranking="recent", limit=1)) == [entries[1]]


def test_memory_and_policy_validation():
    assert valid_memory(["X" + " " * 511])
    assert not valid_memory(["X" + " " * 512])
    assert not valid_memory([" " * 10])
    assert valid_policy({"ranking": "phrase", "limit": 3})
    assert not valid_policy({"ranking": "bm25", "limit": 3})
    assert not valid_policy({"ranking": "overlap", "limit": 0})


def test_tournament_pareto_and_accuracy_token_ranking():
    scores = dict(parent=(0.8, 10, 1.0), better=(1.0, 10, 1.0), cheap=(0.5, 5, 1.0), tied=(1.0, 10, 1.0))
    assert rank(scores, selection_mode="pareto") == ["better", "tied", "cheap", "parent"]
    assert rank(scores, selection_mode="accuracy_token") == ["better", "tied", "parent", "cheap"]


@pytest.mark.parametrize("usage", [dict(input_tokens=20, output_tokens=2), dict(output_tokens=2)])
def test_objective_requires_complete_target_counts(usage):
    result = dict(elapsed=0.01, token_usage=dict(complete=True, usage=usage))
    item = dict(status="graded", calls=[dict(stage="execute", result=result)])
    report = dict(complete=True, metrics=dict(correct=1), items=[item])
    expected = (1.0, 22, 0.01) if "input_tokens" in usage else None
    assert objective(report, "correct") == expected
    item["calls"] *= 2
    expected_retry = (1.0, 44, 0.02) if "input_tokens" in usage else None
    assert objective(report, "correct") == expected_retry


def test_config_and_scope_validation():
    defaults = normalize_config({})
    assert defaults["rounds"] == 1
    assert defaults["selection_mode"] == "pareto"
    assert defaults["evolution_mode"] == "auto"
    assert defaults["seed"] is None

    with pytest.raises(ConfigurationError):
        normalize_config(dict(batch_size=1, resample=2))
    with pytest.raises(ConfigurationError):
        normalize_config(dict(selection_mode="unknown"))
    with pytest.raises(ConfigurationError):
        normalize_config(dict(evolution_mode="unknown"))
    with pytest.raises(ConfigurationError):
        normalize_config(dict(pareto_weights=[0.0, 0.0, 0.0]))
    with pytest.raises(ConfigurationError):
        normalize_config(dict(creativity_index=1.5))
    with pytest.raises(ConfigurationError):
        normalize_config(dict(batch_size=2, smoke_eval_size=3))

    assert resolve_evolution_mode(defaults, editable=[MEMORY, POLICY]) == "declarative"
    assert resolve_evolution_mode(defaults, editable=["rails/**", "middleware/**", "agent.yaml"]) == "provider_code"

    validate_scope(defaults, {"editable": [MEMORY, POLICY], "readonly": []})
    validate_scope(defaults, {"editable": ["rails/**", "middleware/**", "agent.yaml"], "readonly": ["prompts/**"]})
    with pytest.raises(ConfigurationError, match="requires editable access"):
        validate_scope(defaults, {"editable": ["prompts/system.md"], "readonly": []})
    with pytest.raises(ConfigurationError, match="at least one full candidate tournament"):
        validate_loop(normalize_config({"candidates": 3}), {"max_attempts": 2})


def test_static_validator_contracts():
    assert validator.validate_provider_code(validator.DEFAULT_MEMORY_RAIL_TEMPLATE) == []
    assert any("SyntaxError" in msg for msg in validator.validate_provider_code("def broken(:"))
    assert any("Rail" in msg for msg in validator.validate_provider_code("class Other: pass\n"))

    bad_init = (
        "from runtime.rail_base import AgentRail\n"
        "class Rail(AgentRail):\n"
        "    def __init__(self, required_arg): pass\n"
        "    def init(self, agent): pass\n"
    )
    assert any("zero required arguments" in msg for msg in validator.validate_provider_code(bad_init))

    bad_import = (
        "import subprocess\n"
        "from runtime.rail_base import AgentRail\n"
        "class Rail(AgentRail):\n"
        "    def init(self, agent): pass\n"
    )
    assert any("Disallowed import" in msg for msg in validator.validate_provider_code(bad_import))

    bad_eval = (
        "from runtime.rail_base import AgentRail\n"
        "class Rail(AgentRail):\n"
        "    def init(self, agent): eval('1+1')\n"
    )
    assert any("Disallowed builtin call" in msg for msg in validator.validate_provider_code(bad_eval))

    parsed, issues = validator.validate_memory_store({"entries": [{"content": "tip"}]}, max_entries=4)
    assert issues == [] and parsed is not None and len(parsed["entries"]) == 1
    _, over_issues = validator.validate_memory_store([{"content": "a"}] * 5, max_entries=4)
    assert over_issues

    enabled = validator.ensure_memory_rail_enabled(b"prompts:\n  system: prompts/system.md\nrails: []\n")
    assert yaml.safe_load(enabled)["rails"] == ["memory"]


def test_default_memory_rail_loads_and_executes_in_liteagent(tmp_path: Path, monkeypatch):
    ws = tmp_path / "liteagent_seed"
    shutil.copytree(LITEAGENT_RESOURCES, ws)
    (ws / RAIL_PATH).write_text(validator.DEFAULT_MEMORY_RAIL_TEMPLATE, encoding="utf-8")
    (ws / STORE_PATH).write_text(
        json.dumps(
            {
                "schema_version": 1,
                "entries": [
                    {
                        "id": "m1",
                        "title": "Bridge Reasoning",
                        "content": "Cross-check both bridge passages before finalizing the numeric answer.",
                        "phase": "both",
                        "tags": ["bridge", "passages"],
                        "importance": 1.2,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    (ws / AGENT_CONFIG_PATH).write_bytes(
        validator.ensure_memory_rail_enabled((ws / AGENT_CONFIG_PATH).read_bytes())
    )

    validate_liteagent_directory(ws)
    monkeypatch.syspath_prepend(str(ws))
    bundle = liteagent_workspace.load(ws)
    memory_rails = [rail for rail in bundle.rails if type(rail).__module__ == "_liteagent_rail_memory"]
    assert len(memory_rails) == 1
    rail = memory_rails[0]

    fake_ctx = SimpleNamespace(
        workspace=bundle,
        question="Verify bridge passages for the town number",
        turn=1,
        tool_history=[],
    )
    fake_agent = SimpleNamespace(config={"context": fake_ctx})
    rail.init(fake_agent)
    assert "Retrieved Memory Guidance" in bundle.system_prompt
    assert "Cross-check both bridge passages" in bundle.system_prompt

    fake_ctx.turn = 2
    fake_ctx.tool_history = [{"tool": "search", "result": "bridge passages found"}]
    messages = [{"role": "system", "content": bundle.system_prompt}, {"role": "user", "content": fake_ctx.question}]
    cb_ctx = SimpleNamespace(config={"context": fake_ctx}, inputs=SimpleNamespace(messages=messages))
    asyncio.run(rail.before_model_call(cb_ctx))
    assert any("Contextual Execution Memory" in msg["content"] for msg in messages)


def test_analyzer_and_generator_provider_code_with_repair():
    assert MemoryProposal is MemEvolveGenerator
    analyzer_model = _StubModel(
        [
            "### PART 1: IMPLEMENTATION ANALYSIS\nBM25 baseline.\n"
            "### PART 2: STRENGTHS AND WEAKNESSES\nNeeds phrase boost.\n"
            "### PART 3: IMPROVEMENT RECOMMENDATIONS\nAdd phrase boost.\nREADY_TO_GENERATE"
        ]
    )
    analyzer = MemEvolveAnalyzer()
    a_ctx, a_artifacts = _make_ctx(analyzer_model)
    parent_view = SimpleNamespace(
        snapshot_id="snap-0",
        files={
            RAIL_PATH: validator.DEFAULT_MEMORY_RAIL_TEMPLATE.encode("utf-8"),
            STORE_PATH: b'{"schema_version": 1, "entries": []}',
        },
    )
    diagnosis = analyzer.run(
        DiagnoseInput(
            parent=parent_view,
            rollout={},
            stage_notes={
                "mode": "provider_code",
                "slot": 0,
                "train": [{"task_id": "t1", "input": "q1", "score": 0.0, "outputs": [{"answer": "wrong"}]}],
            },
        ),
        a_ctx,
    )
    assert "READY_TO_GENERATE" in diagnosis.summary
    assert a_artifacts["memevolve-analysis"]["ready"] is True

    broken_payload = json.dumps(
        {
            "system_name": "phrase_boost_memory",
            "design_summary": "Boost exact bigrams.",
            "provider_code": "import os\nfrom runtime.rail_base import AgentRail\nclass Rail(AgentRail):\n    def init(self, agent): pass\n",
            "memory_store": {"schema_version": 1, "entries": [{"content": "Check exact dates."}]},
        }
    )
    repaired_payload = json.dumps({"provider_code": validator.DEFAULT_MEMORY_RAIL_TEMPLATE})
    gen_model = _StubModel([broken_payload, repaired_payload])
    generator = MemEvolveGenerator(max_fix_attempts=2)
    candidate = _MemoryCandidate({AGENT_CONFIG_PATH: b"prompts:\n  system: prompts/system.md\nrails: []\n"})
    g_ctx, g_artifacts = _make_ctx(gen_model)
    generator.edit(
        candidate,
        EditTask(
            instruction=diagnosis.summary,
            stage_notes={
                "mode": "provider_code",
                "slot": 0,
                "train": [{"task_id": "t1", "input": "q1", "score": 0.0, "outputs": [{"answer": "wrong"}]}],
                "creativity_index": 0.6,
                "clear_storage_per_round": True,
                "max_fix_attempts": 2,
            },
        ),
        g_ctx,
    )
    assert g_artifacts["proposal"]["reason"] == "applied"
    assert g_artifacts["proposal"]["repairs_used"] == 1
    assert g_artifacts["proposal"]["system_name"] == "phrase_boost_memory"
    assert RAIL_PATH in candidate.files
    assert STORE_PATH in candidate.files
    assert yaml.safe_load(candidate.files[AGENT_CONFIG_PATH])["rails"] == ["memory"]


def test_parse_markdown_fallback_and_example_yaml_plan(tmp_path: Path):
    md = (
        "## Provider Information\n**Enum Value**: graph_memory_v1\n"
        "## Provider Code\n```python\n"
        + validator.DEFAULT_MEMORY_RAIL_TEMPLATE
        + "\n```\n## Memory Store\n```json\n{\"entries\": [{\"content\": \"verify units\"}]}\n```"
    )
    parsed = prompt_templates.parse_provider_generation(md)
    assert parsed is not None
    assert parsed["system_name"] == "graph_memory_v1"
    assert validator.validate_provider_code(parsed["provider_code"]) == []

    planned = plan_experiment(
        PROJECT / "examples/searchqa/variants/liteagent-searchqa-memevolve.yaml",
        tmp_path / "plan",
    )
    assert planned["recipe"]["orchestrator"]["use"] == "memevolve"
    assert planned["recipe"]["orchestrator"]["operators"]["diagnose"]["name"] == "MemEvolveAnalyzer"
    assert planned["recipe"]["orchestrator"]["operators"]["optimize"]["name"] == "MemEvolveGenerator"


def test_review_regressions_pareto_objective_validator_and_custom_rail(tmp_path: Path, monkeypatch):
    # 1. Pareto must not let a 0-score candidate beat a 0.65-score candidate via tiny token/time delta.
    pair = dict(zero=(0.0, 100, 1.00), strong=(0.65, 101, 1.01))
    assert rank(pair, selection_mode="pareto") == ["strong", "zero"]

    # 2. objective() accepts error items (failure_policy: score) including failed execute calls and non-[0,1] scores.
    ok_res = dict(elapsed=0.2, token_usage=dict(complete=True, usage=dict(input_tokens=10, output_tokens=5)))
    incomplete_err_res = dict(elapsed=0.4, token_usage=dict(complete=False, usage=dict()))
    report = dict(
        complete=True,
        metrics=dict(score=1.5),
        items=[
            dict(status="graded", calls=[dict(stage="execute", result=ok_res)]),
            dict(status="error", calls=[dict(stage="execute", result=None)]),
            dict(status="error", calls=[dict(stage="execute", result=incomplete_err_res)]),
            dict(status="error", calls=[]),
        ],
    )
    assert objective(report, "score") == pytest.approx((1.5, 15, 0.15))
    strict_graded_bad = dict(
        complete=True,
        metrics=dict(score=1.0),
        items=[dict(status="graded", calls=[dict(stage="execute", result=incomplete_err_res)])],
    )
    assert objective(strict_graded_bad, "score") is None

    # 3. Static validator allows list.remove(), enforces sync/async hook signatures, blocks builtins/dunders.
    ok_list_remove = (
        "from runtime.rail_base import AgentRail\n"
        "class Rail(AgentRail):\n"
        "    def init(self, agent):\n"
        "        items = ['a', 'b']\n"
        "        items.remove('a')\n"
        "    async def before_model_call(self, ctx):\n"
        "        return None\n"
    )
    assert validator.validate_provider_code(ok_list_remove) == []

    bad_async_init = (
        "from runtime.rail_base import AgentRail\n"
        "class Rail(AgentRail):\n"
        "    async def init(self, agent): pass\n"
    )
    assert any("synchronous" in msg for msg in validator.validate_provider_code(bad_async_init))

    bad_sync_hook = (
        "from runtime.rail_base import AgentRail\n"
        "class Rail(AgentRail):\n"
        "    def before_model_call(self, ctx): pass\n"
    )
    assert any("asynchronous" in msg for msg in validator.validate_provider_code(bad_sync_hook))

    bad_builtins = (
        "import builtins\n"
        "from runtime.rail_base import AgentRail\n"
        "class Rail(AgentRail):\n"
        "    def init(self, agent): getattr(builtins, 'ev' + 'al')('1')\n"
    )
    assert any("Disallowed import" in msg for msg in validator.validate_provider_code(bad_builtins))

    # 4. Default Rail merges IN-phase memory into messages[0] system message without appending extra system roles.
    ws = tmp_path / "liteagent_in_merge"
    shutil.copytree(LITEAGENT_RESOURCES, ws)
    (ws / RAIL_PATH).write_text(validator.DEFAULT_MEMORY_RAIL_TEMPLATE, encoding="utf-8")
    (ws / STORE_PATH).write_text(
        json.dumps({"schema_version": 1, "entries": [{"content": "bridge verification rule", "phase": "both"}]}),
        encoding="utf-8",
    )
    (ws / AGENT_CONFIG_PATH).write_bytes(validator.ensure_memory_rail_enabled((ws / AGENT_CONFIG_PATH).read_bytes()))
    monkeypatch.syspath_prepend(str(ws))
    bundle = liteagent_workspace.load(ws)
    rail = [r for r in bundle.rails if type(r).__module__ == "_liteagent_rail_memory"][0]
    fake_ctx = SimpleNamespace(workspace=bundle, question="bridge", turn=2, tool_history=[{"result": "bridge"}])
    messages = [{"role": "system", "content": "Base sys"}, {"role": "user", "content": "Q"}]
    asyncio.run(rail.before_model_call(SimpleNamespace(config={"context": fake_ctx}, inputs=SimpleNamespace(messages=messages))))
    fake_ctx.turn = 3
    asyncio.run(rail.before_model_call(SimpleNamespace(config={"context": fake_ctx}, inputs=SimpleNamespace(messages=messages))))
    assert [m["role"] for m in messages] == ["system", "user"]
    assert messages[0]["content"].count("Contextual Execution Memory") == 1

    # 5. Custom rail_path derives rail_name from stem when updating agent.yaml.
    custom_payload = json.dumps(
        {
            "system_name": "custom_rail_v1",
            "design_summary": "Custom rail path test.",
            "provider_code": validator.DEFAULT_MEMORY_RAIL_TEMPLATE,
            "memory_store": {"schema_version": 1, "entries": [{"content": "tip"}]},
        }
    )
    gen_model = _StubModel([custom_payload])
    candidate = _MemoryCandidate({AGENT_CONFIG_PATH: b"prompts:\n  system: prompts/system.md\nrails: []\n"})
    g_ctx, g_artifacts = _make_ctx(gen_model)
    MemEvolveGenerator().edit(
        candidate,
        EditTask(
            instruction="READY_TO_GENERATE",
            stage_notes={"mode": "provider_code", "rail_path": "rails/custom_mem.py", "train": []},
        ),
        g_ctx,
    )
    assert g_artifacts["proposal"]["reason"] == "applied"
    assert "rails/custom_mem.py" in candidate.files
    assert yaml.safe_load(candidate.files[AGENT_CONFIG_PATH])["rails"] == ["custom_mem"]
