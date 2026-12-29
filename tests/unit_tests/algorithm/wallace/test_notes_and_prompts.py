# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for Wallace RSI model bridge, NoteWriter, prompts, lineage trimming, and API reference."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from openjiuwen.core.foundation.llm import AssistantMessage

from corsi.algorithm.wallace.checks import package_checks
from corsi.algorithm.wallace.digester import Wrapper
from corsi.algorithm.wallace.proposer import (
    EXAMPLES,
    BoundChatModel,
    BoundOpenJiuwenModel,
    NoteWriter,
    call_chat_model,
    lookup,
    render_examples,
    render_harness,
    render_lineage_sections,
    trim_lineage,
)
from corsi.algorithm.wallace.proposer.system_prompts.agent_prompt import agent_system_prompt
from corsi.algorithm.wallace.surfaces import HarnessSurfaces, PromptSectionItem, SkillItem
from corsi.contracts.benchmark import AdapterError

pytestmark = pytest.mark.unit


class _FakeBoundModel:
    model_name = "fake-wallace-model"

    def __init__(self, responses: list[Any]) -> None:
        self._responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    async def invoke(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        item = self._responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


def test_bound_openjiuwen_model_and_call_chat_model_retries() -> None:
    async def _run() -> None:
        fake = _FakeBoundModel(
            [
                AdapterError("429 rate limit", retryable=True),
                AssistantMessage(content=""),
                AssistantMessage(content="recovered answer"),
            ]
        )
        model = BoundOpenJiuwenModel(fake)
        assert model.model_client_config is None
        assert model.model_config.model_name == "fake-wallace-model"

        chat = BoundChatModel(model)
        reply = await call_chat_model(
            chat,
            [{"role": "user", "content": "hi"}],
            stage="test",
            operation_name="test_op",
            max_retries=3,
            retry_delay=0.001,
        )
        assert reply == "recovered answer"
        assert len(fake.calls) == 3

        # Streaming fallback when bound model has no stream() method.
        stream_fake = _FakeBoundModel([AssistantMessage(content="streamed")])
        stream_model = BoundOpenJiuwenModel(stream_fake)
        chunks = [chunk async for chunk in stream_model.stream([{"role": "user", "content": "hi"}])]
        assert len(chunks) == 1
        assert chunks[0].content == "streamed"

    asyncio.run(_run())


def test_note_writer_hypothesis_and_explanation_retries(tmp_path: Path) -> None:
    surfaces = HarnessSurfaces(
        layout="deepagent",
        prompt_sections=(PromptSectionItem(name="identity", text="You are helpful.", file="prompt_sections/id.md"),),
        skills=(
            SkillItem(
                name="triage",
                description="Triage errors",
                body="Check tracebacks first.",
                directory="skills/triage",
                files={"SKILL.md": "---\nname: triage\ndescription: Triage errors\n---\n\nCheck tracebacks first.\n"},
            ),
        ),
    )

    replies = [
        "not json at all",
        json.dumps({"claims": ["Agent skips pytest on t1 before submitting."]}),
        RuntimeError("transient error on round 1"),
        json.dumps({"explanation": "Added verification prompt section targeting t1."}),
    ]

    async def fake_call(messages: list[dict[str, str]], *, stage: str) -> str:
        _ = (messages, stage)
        nxt = replies.pop(0)
        if isinstance(nxt, BaseException):
            raise nxt
        return nxt

    async def _run() -> None:
        writer = NoteWriter(call=fake_call, max_item_chars=2000, max_diff_chars=4000)
        record: dict[str, Any] = {}

        skipped = await writer.hypothesis(
            node_id="seed",
            surfaces=surfaces,
            parent_results={"t1": {"passes": 0, "episodes": 4}},
            focus_task_ids=["t1"],
            digests={},
            folder=tmp_path / "skip",
            record=record,
        )
        assert skipped == ""
        assert record["hypothesis"]["status"] == "skipped"

        hyp = await writer.hypothesis(
            node_id="seed",
            surfaces=surfaces,
            parent_results={"t1": {"passes": 0, "episodes": 4}},
            focus_task_ids=["t1"],
            digests={"t1": "⟦Episode outcome⟧ failed"},
            folder=tmp_path / "draw1",
            record=record,
            wrapper=Wrapper(prefix=("Always return JSON.",), suffix=()),
        )
        assert hyp == "- Agent skips pytest on t1 before submitting."
        assert record["hypothesis"]["status"] == "written"
        assert record["hypothesis"]["unreadable_replies"] == 1

        exp = await writer.explanation(
            node_id="attempt-00000001",
            derived_from_id="seed",
            surfaces=surfaces,
            diff_text="--- a/prompt_sections/id.md\n+++ b/prompt_sections/id.md\n+Verify tests.\n",
            hypothesis=hyp,
            notes=[
                {
                    "operation": "modify",
                    "surface": "prompt_section",
                    "name": "identity",
                    "target_task_ids": ["t1"],
                    "explanation": "Force running tests before finish",
                }
            ],
            summaries=[{"round": 0, "text": "Updated identity section."}],
            folder=tmp_path / "draw1",
            record=record,
        )
        assert exp == "Added verification prompt section targeting t1."
        assert record["explanation"]["rounds"] == 2
        assert record["explanation"]["status"] == "written"

    asyncio.run(_run())


def test_lineage_rendering_trimming_and_dual_layout_prompts() -> None:
    surfaces = HarnessSurfaces(
        layout="liteagent",
        prompt_sections=(PromptSectionItem(name="system", text="Base prompt", file="prompts/system.md", priority=10),),
    )
    rendered = render_harness("seed", surfaces, max_item_chars=500)
    assert "## Parent harness (node seed)" in rendered
    assert '<prompt_section name="system" priority="10">' in rendered

    lineage = [
        {
            "node_id": "seed",
            "derived_from": "blank-root",
            "results": {"t1": {"passes": 0, "episodes": 4}},
            "diff": "",
            "hypothesis": "",
            "explanation": "",
        },
        {
            "node_id": "attempt-00000001",
            "derived_from": "seed",
            "results": {"t1": {"passes": 2, "episodes": 4}},
            "diff": "+step one\n" * 60,
            "hypothesis": "H1",
            "explanation": "E1",
        },
        {
            "node_id": "attempt-00000002",
            "derived_from": "attempt-00000001",
            "results": {"t1": {"passes": 3, "episodes": 4}},
            "diff": "+step two\n",
            "hypothesis": "H2",
            "explanation": "E2",
        },
    ]
    sections = render_lineage_sections(lineage, root_surfaces=surfaces, task_ids=["t1"], max_item_chars=500)
    trimmed, dropped = trim_lineage(sections, room=600)
    assert "seed" in dropped
    assert any(sec.name == "lineage_trimmed" for sec in trimmed)
    assert any(sec.name == "lineage_node:attempt-00000002" for sec in trimmed)

    deep_sys = agent_system_prompt(
        surfaces=("prompt_section", "skill", "tool", "rail"),
        focus_task_ids=("t1",),
        max_item_chars=4000,
        rules={"task_episodes": 4, "pass_threshold": 3, "gain_gap": 2, "require_gain": False, "net_passes": 2},
        max_iterations=20,
        max_research_calls=6,
        write_tool="write_draft",
        edit_tool="edit_draft",
        commit_tool="commit_draft",
        remove_tool="remove_item",
        read_tool="read_harness",
        task_tool="task_tool",
        researcher="task_researcher",
        layout="deepagent",
        lookup_tool="lookup_api",
        example_files=render_examples(("tool", "rail"), layout="deepagent"),
    )
    assert "ToolCard" in deep_sys
    assert "JsonCheckTool" in deep_sys
    assert "folder of files" in deep_sys
    assert "pinned into every model call" in deep_sys

    lite_sys = agent_system_prompt(
        surfaces=("prompt_section", "skill", "tool", "rail"),
        focus_task_ids=("t1",),
        max_item_chars=4000,
        rules={"task_episodes": 4, "pass_threshold": 3, "gain_gap": 2, "require_gain": False, "net_passes": 2},
        max_iterations=20,
        max_research_calls=6,
        write_tool="write_draft",
        edit_tool="edit_draft",
        commit_tool="commit_draft",
        remove_tool="remove_item",
        read_tool="read_harness",
        task_tool="task_tool",
        researcher="task_researcher",
        layout="liteagent",
        lookup_tool="lookup_api",
        example_files=render_examples(("tool", "rail"), layout="liteagent"),
    )
    assert "literal list named TOOLS" in lite_sys
    assert "json_check.py" in lite_sys
    assert "before_model_call" in lite_sys and "before_invoke" in lite_sys
    assert "SKILL.md" in lite_sys
    assert "supporting files" not in lite_sys
    assert "pinned" not in lite_sys.lower()


def test_api_reference_lookup_and_examples_pass_static_checks() -> None:
    from corsi.algorithm.wallace.proposer.api_reference import DEEPAGENT_API, LITEAGENT_API

    for class_name in DEEPAGENT_API:
        source = lookup(class_name, layout="deepagent")
        assert f"class {class_name}" in source
    for class_name in LITEAGENT_API:
        source = lookup(class_name, layout="liteagent")
        assert f"class {class_name}" in source
    assert "is not listed" in lookup("ToolCard", layout="liteagent")
    assert "is not listed" in lookup("NonExistentClass")

    # Verify DeepAgent examples pass package_checks
    deep_tool = (EXAMPLES / "deepagent/tools/JsonCheckTool.py.txt").read_bytes()
    deep_rail = (EXAMPLES / "deepagent/rails/RepeatedCallRail.py.txt").read_bytes()
    deep_manifest = json.dumps(
        {
            "id": "example-pkg",
            "name": "example-pkg",
            "version": "1.0.0",
            "package_type": "plugin",
            "prompt_sections": [],
            "skills": [],
            "tools": [{"file": "tools/JsonCheckTool.py", "class_name": "JsonCheckTool"}],
            "rails": [{"file": "rails/RepeatedCallRail.py", "class_name": "RepeatedCallRail"}],
        }
    ).encode("utf-8")
    deep_files = {
        "manifest.json": deep_manifest,
        "tools/JsonCheckTool.py": deep_tool,
        "rails/RepeatedCallRail.py": deep_rail,
    }
    assert package_checks("agent", deep_files, layout="deepagent") == []

    # Verify LiteAgent examples pass package_checks and use real LiteAgent skip mechanism
    lite_tool = (EXAMPLES / "liteagent/tools/json_check.py.txt").read_bytes()
    lite_rail = (EXAMPLES / "liteagent/rails/repeated_call.py.txt").read_bytes()
    assert b"_jev_skip_tool_result" in lite_rail
    assert b'["_skip_tool"]' not in lite_rail
    lite_files = {
        "agent.yaml": b"prompts:\n  system: prompts/system.md\ntools:\n  - json_check\nrails:\n  - repeated_call\n",
        "prompts/system.md": b"You are a helpful agent.\n",
        "tools/json_check.py": lite_tool,
        "rails/repeated_call.py": lite_rail,
    }
    assert package_checks("agent", lite_files, layout="liteagent") == []


def test_model_bridge_context_window_examples_comments_and_search_section() -> None:
    from types import SimpleNamespace

    from corsi.algorithm.wallace.proposer.model_bridge import BoundOpenJiuwenModel
    from corsi.algorithm.wallace.proposer.system_prompts import agent_prompt

    # W-049: BoundOpenJiuwenModel propagates configured context_window to model_config for CompactionRail.
    wrapped = SimpleNamespace(
        model="fake-model",
        client=SimpleNamespace(model=SimpleNamespace(model_config=SimpleNamespace(context_window=131_072))),
    )
    bridged = BoundOpenJiuwenModel(wrapped)
    assert bridged.model_config is not None
    assert bridged.model_config.context_window == 131_072

    # W-044: render_examples strips leading copyright headers and retains teaching comments.
    deep_rendered = render_examples(("tool", "rail"), layout="deepagent")
    assert "Copyright" not in deep_rendered
    assert "The harness builds the class with no arguments." in deep_rendered
    assert "The class is built with no arguments, once for each episode" in deep_rendered
    assert "Refuse the call:" in deep_rendered

    lite_rendered = render_examples(("tool", "rail"), layout="liteagent")
    assert "Copyright" not in lite_rendered
    assert "TOOLS must be a literal list of dicts" in lite_rendered
    assert "_jev_skip_tool_result" in lite_rendered

    # W-047: search_section renders cleanly from canonical rules keys without blank_root_* aliases.
    rendered_search = agent_prompt.search_section(
        {"task_episodes": 4, "pass_threshold": 3, "gain_gap": 2, "require_gain": False, "net_passes": 2},
        for_researcher=True,
    )
    assert "4 episodes" in rendered_search
    assert "at least 2 more tasks than its parent" in rendered_search
    ignored_alias = agent_prompt.search_section({"blank_root_net_passes": 9})
    assert "9 more tasks" not in ignored_alias
    assert "4 episodes" in ignored_alias

    # BoundOpenJiuwenModel drops per-call max_tokens and max_completion_tokens (D-05 / D-11).
    bound = _FakeBoundModel([AssistantMessage(content="uncapped")])
    oj_model = BoundOpenJiuwenModel(bound)
    asyncio.run(
        oj_model.invoke(
            [{"role": "user", "content": "hi"}],
            max_tokens=123,
            max_completion_tokens=456,
            temperature=0.0,
        )
    )
    assert "max_tokens" not in bound.calls[0]
    assert "max_completion_tokens" not in bound.calls[0]
    assert bound.calls[0]["temperature"] == 0.0

    # call_chat_model honors AdapterError(wait<=60) and stops immediately on wait>60 or insufficient_quota.
    transient_attempts = {"n": 0}

    async def _flaky_wait(messages):
        _ = messages
        transient_attempts["n"] += 1
        if transient_attempts["n"] == 1:
            raise AdapterError("rate limited", retryable=True, wait=0.01)
        return "recovered"

    assert (
        asyncio.run(call_chat_model(_flaky_wait, [{"role": "user", "content": "hi"}], retry_delay=0.001)) == "recovered"
    )
    assert transient_attempts["n"] == 2

    long_wait_attempts = {"n": 0}

    async def _too_long_wait(messages):
        _ = messages
        long_wait_attempts["n"] += 1
        raise AdapterError("retry much later", retryable=True, wait=61.0)

    with pytest.raises(AdapterError, match="retry much later"):
        asyncio.run(
            call_chat_model(_too_long_wait, [{"role": "user", "content": "hi"}], max_retries=4, retry_delay=0.001)
        )
    assert long_wait_attempts["n"] == 1

    quota_attempts = {"n": 0}

    async def _insufficient_quota(messages):
        _ = messages
        quota_attempts["n"] += 1
        raise AdapterError("HTTP 429: insufficient_quota", retryable=True, wait=0.01)

    with pytest.raises(AdapterError, match="insufficient_quota"):
        asyncio.run(
            call_chat_model(_insufficient_quota, [{"role": "user", "content": "hi"}], max_retries=4, retry_delay=0.001)
        )
    assert quota_attempts["n"] == 1


def test_note_writer_propagates_budget_exhausted() -> None:
    from types import SimpleNamespace

    from corsi.algorithm.wallace.proposer.notes import NoteWriter
    from corsi.substrate.metering.llm_meter import BudgetExhausted

    async def _fail_budget(_messages, **_kw):
        raise BudgetExhausted("Observed run budget exhausted")

    writer = NoteWriter(call=_fail_budget)
    empty_surfaces = SimpleNamespace(
        prompt_sections=(), skills=(), tools=(), rails=(), items=lambda _s: (), names=lambda _s: ()
    )
    with pytest.raises(BudgetExhausted):
        asyncio.run(
            writer.hypothesis(
                node_id="n1",
                surfaces=empty_surfaces,
                parent_results={"t1": {"passes": 0, "episodes": 1}},
                focus_task_ids=["t1"],
                digests={"t1": "failed trace"},
            )
        )
    with pytest.raises(BudgetExhausted):
        asyncio.run(
            writer.explanation(
                node_id="n1",
                derived_from_id="seed",
                surfaces=empty_surfaces,
                diff_text="+ line",
                hypothesis="- fix",
                notes=(),
                summaries=(),
            )
        )


def test_bound_openjiuwen_model_stream_and_context_window_with_real_bound_model(monkeypatch) -> None:
    from types import SimpleNamespace

    from openjiuwen.core.foundation.llm import AssistantMessage

    from corsi.algorithm.wallace.proposer.model_bridge import BoundOpenJiuwenModel, _bound_context_window
    from corsi.substrate.metering.agent_core_meter import BoundModel, MeteredModel
    from corsi.substrate.metering.model_client import AgentCoreClient

    monkeypatch.setenv("DUMMY_H1_KEY", "test-key")
    client = AgentCoreClient(
        client_provider="OpenAI",
        api_key_env="DUMMY_H1_KEY",
        model="gpt-4o",
        api_base="https://api.example.com/v1",
        context_window=128_000,
    )

    class _FakeMeter:
        run_id = "r1"

        def check_budget(self) -> None:
            return None

        def record(self, *args, **kwargs) -> None:
            return None

    async def _fake_invoke(**_kw):
        return AssistantMessage(content="stream-fallback-ok")

    monkeypatch.setattr(client, "invoke", _fake_invoke)
    metered = MeteredModel(client, _FakeMeter(), provider="openai-compatible", model_name="gpt-4o")
    bound = BoundModel(metered, SimpleNamespace(run_id="r1", scope_id="s1"))
    assert _bound_context_window(bound) == 128_000

    bridged = BoundOpenJiuwenModel(bound)
    assert bridged.model_config.context_window == 128_000

    async def _collect():
        return [chunk async for chunk in bridged.stream([{"role": "user", "content": "hi"}])]

    chunks = asyncio.run(_collect())
    assert len(chunks) == 1
    assert chunks[0].content == "stream-fallback-ok"
