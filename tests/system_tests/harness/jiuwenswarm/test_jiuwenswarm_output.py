# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Pinned Jiuwen Runtime and native file tool through a local SSE model endpoint."""

import asyncio
import json

import pytest
import yaml

from corsi.harness.jiuwenswarm.runner import JiuwenSwarmAdapter
from corsi.substrate.process.supervision import process_alive
from tests.system_tests.harness.jiuwenswarm.jiuwenswarm_lifecycle import candidate as candidate_fixture
from tests.system_tests.harness.jiuwenswarm.jiuwenswarm_lifecycle import complete, sse_provider
from tests.system_tests.harness.jiuwenswarm.jiuwenswarm_lifecycle import native as native_fixture

pytestmark = pytest.mark.live_env

__all__ = ["candidate_fixture", "native_fixture"]

LIMIT = 4 * 1024 * 1024


LARGE_CHUNKS = 12000


def large_fragment(index):
    return f"{index:05x}中😀;"


def records(steps, event_type=None):
    selected = [step["record"] for step in steps if step.get("type") == "upstream_record"]
    return selected if event_type is None else [row for row in selected if row.get("event_type") == event_type]


def texts(steps, event_type):
    return "".join(row["payload"]["content"] for row in records(steps, event_type))


def checked_lifecycle(steps):
    (lifecycle,) = [step["lifecycle"] for step in steps if step.get("type") == "process_lifecycle"]
    assert lifecycle["scope_assigned"] and lifecycle["scope_closed"] and lifecycle["process_exited"]
    assert lifecycle["cleanup_error"] is None and not process_alive(lifecycle["pid"])
    return lifecycle


def projection(steps):
    (audit,) = records(steps, "corsi.output_projection")
    value = audit["payload"]
    assert value["origin"] == "corsi" and value["policy"] == "adjacent_text_utf8_blocks"
    assert value["block_bytes"] == 8192
    for text in value["text"].values():
        assert text["input_utf8_bytes"] == text["output_utf8_bytes"]
    native_records = records(steps)
    assert native_records[-2] == audit and native_records[-1]["type"] == "result"
    return value


def run(native, candidate, temporary, script, *, completion_tokens=2, allowed_tools=()):
    working = temporary / "work"
    working.mkdir(parents=True, exist_ok=True)
    with sse_provider(script, completion_tokens=completion_tokens) as (config, calls, _):
        output, steps, usage, error = JiuwenSwarmAdapter(
            config, **native, allowed_tools=allowed_tools, timeout=120, runs_root=temporary / "runs"
        ).run_task(candidate, "Return exactly 42, using an available file tool when requested.", working)
    assert error is None, error
    assert calls and all(call["stream"] and call["stream_options"]["include_usage"] for call in calls)
    return output, steps, usage, calls


def test_native_sse_reasoning_originally_above_four_mib_completes(native, candidate, tmp_path):
    expected = "".join(large_fragment(index) for index in range(LARGE_CHUNKS))

    def script(request, ordinal):
        for index in range(LARGE_CHUNKS):
            yield dict(reasoning_content=large_fragment(index))
        yield dict(content="42")

    output, steps, usage, calls = run(native, candidate, tmp_path, script, completion_tokens=LARGE_CHUNKS + 2)
    assert output == "42" and len(calls) == 1
    assert texts(steps, "chat.reasoning") == expected
    assert len(records(steps, "chat.reasoning")) < 100
    assert not usage.usage_unknown and usage.llm_calls == 1
    assert usage.prompt_tokens == 4 and usage.completion_tokens == LARGE_CHUNKS + 2
    assert usage.total_tokens == LARGE_CHUNKS + 6
    complete(steps)
    audit = projection(steps)
    assert audit["input_event_wire_bytes"] > LIMIT
    assert audit["output_event_wire_bytes"] < LIMIT
    assert audit["text"]["chat.reasoning"]["input_events"] == LARGE_CHUNKS
    assert audit["text"]["chat.reasoning"]["output_events"] < 100
    assert audit["text"]["chat.reasoning"]["input_utf8_bytes"] == len(expected.encode())
    (protocol,) = (tmp_path / "runs").glob("*/protocol.jsonl")
    assert protocol.stat().st_size < LIMIT


def test_small_multibyte_output_has_same_text_usage_and_terminal_with_different_chunks(native, candidate, tmp_path):
    reasoning, answer = "思路😀 e\u0301\n", "42\n中😀"
    observed = []
    for split in (False, True):

        def script(request, ordinal, *, split=split):
            for text in list(reasoning) if split else [reasoning]:
                yield dict(reasoning_content=text)
            for text in list(answer) if split else [answer]:
                yield dict(content=text)

        output, steps, usage, calls = run(native, candidate, tmp_path / str(split), script)
        terminal = complete(steps)
        assert texts(steps, "chat.reasoning") == reasoning
        assert output == answer and len(calls) == 1
        assert not usage.usage_unknown
        projection(steps)
        observed.append(
            (
                output,
                terminal["output"],
                usage.prompt_tokens,
                usage.completion_tokens,
                usage.total_tokens,
                usage.llm_calls,
            )
        )
    assert observed[0] == observed[1]


def test_tool_boundary_keeps_native_preamble_separate_from_final_answer(native, candidate, tmp_path):
    (candidate / "agent.yaml").write_text(
        yaml.safe_dump(dict(mode="agent.work.normal", tools=["read_file"], skills=[])),
        encoding="utf-8",
    )
    note = tmp_path / "execution/work/native-note.txt"
    note.parent.mkdir(parents=True)
    note.write_text("ACTUAL_NATIVE_READBACK_86d19c", encoding="utf-8")

    def script(request, ordinal):
        yield dict(reasoning_content="前😀" if ordinal == 1 else "后😀")
        if ordinal == 1:
            yield dict(content="PRE_TOOL_COMMENTARY")
            yield dict(
                tool_calls=[
                    dict(
                        index=0,
                        id="native-output-read",
                        type="function",
                        function=dict(name="read_file", arguments=json.dumps(dict(file_path=str(note)))),
                    )
                ]
            )
        else:
            assert ordinal == 2 and any(message["role"] == "tool" for message in request["messages"])
            assert "ACTUAL_NATIVE_READBACK_86d19c" in json.dumps(request["messages"])
            yield dict(content="42")

    output, steps, usage, calls = run(native, candidate, tmp_path / "execution", script, allowed_tools=("read_file",))
    assert output == "42" and len(calls) == 2
    assert texts(steps, "chat.reasoning") == "前😀后😀"
    assert usage.llm_calls == 2 and not usage.usage_unknown and usage.total_tokens == 12
    terminal = complete(steps)
    projection(steps)
    assert "PRE_TOOL_COMMENTARY" in terminal["output"]
    (tool,) = records(steps, "chat.tool_call")
    assert tool["payload"]["tool_call"]["name"] == "read_file"
    (tool_result,) = records(steps, "chat.tool_result")
    assert tool_result["payload"]["tool_name"] == "read_file"
    assert "ACTUAL_NATIVE_READBACK_86d19c" in tool_result["payload"]["rendered_result"]
    assert "用户拒绝" not in tool_result["payload"]["rendered_result"]


@pytest.mark.parametrize("case", ["native_timeout", "cancel"])
def test_partial_projected_stream_cannot_become_a_complete_answer(native, candidate, tmp_path, case):
    async def exercise():
        working = tmp_path / "work"
        working.mkdir()

        def script(request, ordinal):
            yield dict(reasoning_content="缓冲中的推理😀")

        with sse_provider(script, pause=True) as (config, calls, started):
            target = JiuwenSwarmAdapter(
                config,
                **native,
                allowed_tools=(),
                timeout=90,
                run_timeout=15 if case == "native_timeout" else 60,
                runs_root=tmp_path / "runs",
            )
            task = asyncio.create_task(target.arun_task(candidate, "Return briefly.", working))
            try:
                assert await asyncio.to_thread(started.wait, 60), "Native process did not reach local SSE"
                if case == "cancel":
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError) as error:
                        await task
                    output, steps, usage, failure = error.value.target_result
                else:
                    output, steps, usage, failure = await asyncio.wait_for(task, 45)
                    (terminal,) = [row for row in records(steps) if row["type"] == "result"]
                    assert terminal["status"] == "timed_out"
                    assert texts(steps, "chat.reasoning") == "缓冲中的推理😀"
                    projection(steps)
                assert calls and not output and failure and usage.usage_unknown
                lifecycle = checked_lifecycle(steps)
                assert lifecycle["termination_reason"] == ("cancelled" if case == "cancel" else "exited")
            finally:
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

    asyncio.run(exercise())
