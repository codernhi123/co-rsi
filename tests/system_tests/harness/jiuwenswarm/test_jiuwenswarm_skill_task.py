# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""One formal isolated Task before exercising search, with local HTTP only."""

import json
import os
import re
import uuid

import pytest
import yaml

from corsi.harness.jiuwenswarm import materialize_benchmark
from corsi.harness.jiuwenswarm.runner import JiuwenSwarmAdapter
from tests.support.liteagent_http import provider
from tests.system_tests.harness.jiuwenswarm.jiuwenswarm_broker import jiuwenswarm_broker

pytestmark = [
    pytest.mark.skipif(
    not os.environ.get("CORSI_JIUWEN_TASK_IMAGE"),
    reason="Select the explicit native Skill Task image",
),
    pytest.mark.live_env,
]


@pytest.mark.parametrize("deny", [False, True])
def test_formal_skill_task_consumes_only_the_selected_file(tmp_path, monkeypatch, deny):
    candidate = materialize_benchmark(tmp_path / "candidate", profile="resources")
    (candidate / "skills/strict_output").rename(candidate / "skills/format_rules")
    selected_skill = candidate / "skills/format_rules/SKILL.md"
    selected_skill.write_text(selected_skill.read_text().replace("name: strict_output", "name: format_rules"))
    (candidate / "prompts/alternate.md").write_text("SELECTED_NATIVE_PROMPT_68cab. Use the selected Skill.")
    (candidate / "prompts/system.md").unlink()
    (candidate / "agent.yaml").write_text(
        yaml.safe_dump(
            dict(
                mode="agent.work.normal",
                tools=["read_file"],
                skills=["format_rules"],
                prompts=dict(system="prompts/alternate.md"),
            )
        )
    )
    calls = []

    def reply(response):
        request = calls[-1]
        choice = response["choices"][0]
        if len(calls) == 1:
            assert "SELECTED_NATIVE_PROMPT_68cab" in request["messages"][0]["content"]
            paths = re.findall(
                r'(/[^\s`"<>]+/skills/format_rules/SKILL\.md)',
                json.dumps(request["messages"]).replace("\\n", "\n"),
            )
            assert paths, "The actual Skill absolute path must be present in trusted model input"
            selected = "/etc/passwd" if deny else paths[0]
            choice.update(
                finish_reason="tool_calls",
                message=dict(
                    role="assistant",
                    content=None,
                    tool_calls=[
                        dict(
                            id="skill-read",
                            type="function",
                            function=dict(name="read_file", arguments=json.dumps(dict(file_path=selected))),
                        )
                    ],
                ),
            )
        else:
            assert not deny, "A rejected read must not dispatch another model request"
            assert "requested decimal precision" in json.dumps(request["messages"])
            choice["message"]["content"] = "42"

    with (
        provider(host="0.0.0.0", transform=reply) as (llm, recorded),
        jiuwenswarm_broker(tmp_path, monkeypatch, llm, model_name="skill-task-target", timeout=120) as scene,
    ):
        calls = recorded
        adapter = JiuwenSwarmAdapter(
            dict(
                api_key="task-local-placeholder",
                base_url="http://model-egress:8080/v1",
                model_name="skill-task-target",
                max_tokens=256,
            ),
            allowed_tools=("read_file",),
            prompt_profile="qa_skill_v1",
            container_image=scene.image,
            model_only_network=True,
            trusted_model_gateway=True,
            upstream_stream=True,
            max_calls=3,
            gateway_reasoning_effort="high",
            max_turns=3,
            timeout=120,
        )
        work = tmp_path / "work"
        work.mkdir()
        output, steps, usage, error = adapter.run_task(
            candidate,
            "Use the response-format Skill.",
            work,
            ctx=dict(run_id="skill-task-test", execution_id=uuid.uuid4().hex),
        )
        assert not usage.usage_unknown
        assert usage.llm_calls == len(calls) == (1 if deny else 2)
        tasks = [s for s in steps if s.get("type") == "task_container"]
        assert len(tasks) == 1 and tasks[0]["mounts"] == 0 and tasks[0]["removed"] and tasks[0]["model_only_network"]
        if deny:
            assert error is not None and "root:x:0:0:" not in json.dumps(steps)
        else:
            assert error is None, error
            assert output == "42"
            (audit,) = [s["audit"] for s in steps if s.get("type") == "effective_prompt_audit"]
            assert audit["skill_read_requests"] and len(audit["records"]) == 2
