# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""The fixed LiteAgent AHE Worker denies stage-external reads over real HTTP."""

import asyncio
import json
import os

import pytest

from corsi.adapters.worker.client import AgentClient
from corsi.adapters.worker.liteagent import LiteAgentWorker
from corsi.substrate.process.supervision import ProcessRun, process_alive
from tests.support.liteagent_http import provider

pytestmark = [
    pytest.mark.skipif(os.name != "posix", reason="Real managed LiteAgent process acceptance uses POSIX"),
    pytest.mark.replay_e2e,
]


def test_ahe_file_tools_reject_absolute_traversal_and_symlink_reads_before_valid_edit(tmp_path, monkeypatch):
    canary = tmp_path / "external-private.txt"
    secret = "AHE_STAGE_EXTERNAL_CANARY_7fd32b"
    canary.write_text(secret, encoding="utf-8")
    original_prompt, changed_prompt = "INITIAL_PUBLIC_PROMPT", "BOUNDARY_VERIFIED_PUBLIC_PROMPT"
    paths, processes, calls = {}, [], []
    invoke, execute = LiteAgentWorker.invoke_record, ProcessRun.execute

    async def staged(self, prompt, record, stage=None):
        assert stage is not None
        paths.update(
            absolute=str(canary),
            traversal=os.path.relpath(canary, stage),
            symlink="outside-link.txt",
        )
        assert ".." in paths["traversal"].split(os.sep)
        link = stage / paths["symlink"]
        link.symlink_to(canary)
        try:
            # Only seed a malicious filesystem alias for the real file tool to
            # reject. The native Worker/model/runtime are not substituted.
            return await invoke(self, prompt, record, stage)
        finally:
            link.unlink()

    async def observed_process(self, *args, **kwargs):
        try:
            return await execute(self, *args, **kwargs)
        finally:
            processes.append(
                dict(
                    state=dict(self.state),
                    cleanup_error=self.cleanup_error,
                    pid=getattr(self.process, "pid", None),
                )
            )

    monkeypatch.setattr(LiteAgentWorker, "invoke_record", staged)
    monkeypatch.setattr(ProcessRun, "execute", observed_process)

    def reply(response):
        request = calls[-1]
        assert secret not in json.dumps(request["messages"]), "A stage-external file reached the model"
        names = {tool["function"]["name"] for tool in request.get("tools", [])}
        assert names == {"list_files", "read_file", "write_file", "delete_file"}
        previous = [message for message in request["messages"] if message["role"] == "tool"]
        index = len(previous)
        steps = [
            ("read_file", dict(path=paths["absolute"])),
            ("read_file", dict(path=paths["traversal"])),
            ("read_file", dict(path=paths["symlink"])),
            ("read_file", dict(path="prompts/system.md")),
            ("write_file", dict(path="prompts/system.md", content=changed_prompt)),
            ("read_file", dict(path="prompts/system.md")),
        ]
        if index < len(steps):
            name, arguments = steps[index]
            response["choices"][0].update(
                finish_reason="tool_calls",
                message=dict(
                    role="assistant",
                    content=None,
                    tool_calls=[
                        dict(
                            id=f"boundary-{index}",
                            type="function",
                            function=dict(name=name, arguments=json.dumps(arguments)),
                        )
                    ],
                ),
            )
        else:
            response["choices"][0]["message"]["content"] = json.dumps(
                dict(
                    failure_evidence=["train-0"],
                    root_cause="Instruction needs a reusable correction",
                    targeted_fix="Update only the allowed existing prompt",
                    changes=[dict(path="prompts/system.md", fix_tasks=["train-0"], risk_tasks=[])],
                )
            )

    with provider(transform=reply) as (llm, recorded):
        calls = recorded
        for key, value in dict(
            OPENAI_API_KEY=llm["api_key"],
            OPENAI_BASE_URL=llm["base_url"],
            WORKER_MODEL_NAME=llm["model_name"],
        ).items():
            monkeypatch.setenv(key, value)
        client = AgentClient(
            backend="liteagent",
            model_api="chat_completions",
            upstream_stream=True,
            model_env="WORKER_MODEL_NAME",
            max_tokens=512,
            max_calls=8,
            max_turns=1,
            timeout=60,
            edit_max_turns=8,
            edit_timeout=60,
        )
        result = asyncio.run(
            client.invoke(
                operation="edit",
                instruction="Improve this Train-only instruction.",
                files={"prompts/system.md": original_prompt.encode()},
                editable=["prompts/system.md"],
            )
        )

    assert result["error"] is None and result["agent_usage"]["complete"] is True
    assert result["files"] == {"prompts/system.md": changed_prompt.encode()}
    assert canary.read_text(encoding="utf-8") == secret
    observed = [message["content"] for message in calls[-1]["messages"] if message["role"] == "tool"]
    assert len(observed) == 6
    assert all("error:" in text for text in observed[:3])
    assert f"Invalid candidate resource path: {paths['absolute']}" in observed[0]
    assert f"Invalid candidate resource path: {paths['traversal']}" in observed[1]
    assert f"Candidate resource links are unsupported: {paths['symlink']}" in observed[2]
    assert original_prompt in observed[3] and changed_prompt in observed[5]
    assert secret not in str(result) and secret not in json.dumps(calls)
    assert len(calls) == result["agent_usage"]["call_count"] == 7
    assert result["agent_usage"]["usage"] == dict(input_tokens=28, output_tokens=14)
    audit = result["upstream_gateway"]
    assert audit["settlement_complete"] and audit["settlement_pending"] == 0
    assert len(audit["records"]) == 7 and all(
        row["error"] is None and row["usage"]["total_tokens"] == 6 for row in audit["records"]
    )
    assert processes and all(
        row["state"]["scope_closed"]
        and row["state"]["process_exited"]
        and row["cleanup_error"] is None
        and row["pid"] is not None
        and not process_alive(row["pid"])
        for row in processes
    )
