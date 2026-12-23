# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Real Docker tasks load edited code, tools, definitions and configuration."""

import hashlib
import json
import os

import pytest
import yaml

from corsi.application.experiment import load_experiment, prepare_experiment
from corsi.application.experiment_run import execute
from corsi.application.resource_transfer import selected_resources
from corsi.harness.liteagent import materialize_benchmark
from corsi.harness.liteagent.runner import LiteAgentAdapter
from corsi.report.reporting import read_report
from tests.support.container_resources import address, assert_clean
from tests.support.liteagent_http import provider
from tests.support.paths import PROJECT
from tests.system_tests.substrate.sandbox.broker_experiment import experiment_broker_scene as experiment_broker_scene
from tests.unit_tests.run.experiment_configurations import write_single_config
from tests.unit_tests.run.synthetic_benchmark_plan import install_synthetic_benchmark

pytestmark = pytest.mark.skipif(
    not os.environ.get("CORSI_TASK_IMAGE"), reason="Requires a built task image and Docker socket"
)


pytestmark = [pytestmark, pytest.mark.usefixtures("experiment_broker_scene"), pytest.mark.live_env]


def target(config, *, turns=3):
    return LiteAgentAdapter(
        dict(address(config), model_api="chat_completions"),
        max_turns=turns,
        max_calls=turns,
        timeout=40,
        container_image=os.environ["CORSI_TASK_IMAGE"],
        enable_file_tools=True,
        model_only_network=True,
        trusted_model_gateway=True,
    )


def resources(source):
    schema = dict(
        name="probe",
        description="TOOL_DEFINITION_LOADED",
        parameters=dict(type="object", properties={}),
    )
    (source / "tools/probe.py").write_text(
        f'TOOLS = {[schema]!r}\nasync def probe(args, invocation):\n    return "TOOL_IMPLEMENTATION_LOADED"\n'
    )
    (source / "skills/extra").mkdir()
    (source / "skills/extra/SKILL.md").write_text(
        "---\nname: extra\ndescription: CONFIG_SELECTED_SKILL_LOADED\n---\nUse the probe when the task calls for it.\n"
    )
    (source / "agent.yaml").write_text(
        yaml.safe_dump(
            dict(
                prompts=dict(system="prompts/system.md"),
                tools=["probe"],
                skills=["main", "extra"],
                rails=[],
                sub_agents=[],
            )
        )
    )
    with (source / "runtime/agent.py").open("a") as stream:
        stream.write(
            '\n_original_run = run\nasync def run(**kwargs):\n    kwargs["system_prompt_append"] = '
            'kwargs.get("system_prompt_append", "") + "\\nRUNTIME_CODE_LOADED"\n'
            "    return await _original_run(**kwargs)\n"
        )


def test_actual_task_loads_tool_definition_implementation_config_and_runtime(tmp_path):
    source = materialize_benchmark(tmp_path / "source", profile="benchmark-evolution")
    resources(source)
    seen = []

    def reply(response):
        request = requests[-1]
        assert "RUNTIME_CODE_LOADED" in str(request["messages"])
        assert "CONFIG_SELECTED_SKILL_LOADED" in str(request["messages"])
        assert "TOOL_DEFINITION_LOADED" in str(request["tools"])
        done = any(message["role"] == "tool" for message in request["messages"])
        if not done:
            response["choices"][0].update(
                finish_reason="tool_calls",
                message=dict(
                    role="assistant",
                    content=None,
                    tool_calls=[
                        dict(
                            id="probe-1",
                            type="function",
                            function=dict(name="probe", arguments="{}"),
                        )
                    ],
                ),
            )
        else:
            assert "TOOL_IMPLEMENTATION_LOADED" in str(request["messages"])
            seen.append(True)

    with provider(host="0.0.0.0", transform=reply) as (llm_config, requests):
        answer, trace, usage, error = target(llm_config).run_task(source, "Return 42", tmp_path)
    assert error is None and answer == "42" and seen
    assert usage.llm_calls == len(requests) == 2 and usage.total_tokens == 12 and not usage.usage_unknown
    assert any(row.get("type") == "trusted_model_gateway" for row in trace)
    assert_clean()


@pytest.mark.usefixtures("local_component_checks")
def test_public_yaml_runner_selects_multiresource_candidate_and_transfers(tmp_path, monkeypatch):
    install_synthetic_benchmark(monkeypatch)
    staged = materialize_benchmark(tmp_path / "staged", profile="benchmark-evolution")
    resources(staged)
    components = {
        "runtime/agent.py": "code",
        "agent.yaml": "config",
        "tools/probe.py": "tool",
        "skills/extra/SKILL.md": "skill",
    }
    expected_files = {path: (staged / path).read_bytes() for path in components}
    operations = [dict(op="write", path=path, content=content.decode()) for path, content in expected_files.items()]
    worker_calls = []

    def reply(response):
        request = requests[-1]
        messages = request["messages"]
        text = str(messages)
        choice = response["choices"][0]
        if request["model"] == "worker-test":
            assert "TRAIN_QUESTION" in text
            assert "GATE_QUESTION" not in text and "TEST_QUESTION" not in text
            assert not request.get("tools")
            worker_calls.append(request)
            choice["message"]["content"] = json.dumps(dict(operations=operations))
        elif "RUNTIME_CODE_LOADED" not in text:
            choice["message"]["content"] = "wrong"
        elif any(message["role"] == "tool" for message in messages):
            assert "TOOL_IMPLEMENTATION_LOADED" in text
        else:
            assert "CONFIG_SELECTED_SKILL_LOADED" in text
            assert "TOOL_DEFINITION_LOADED" in str(request["tools"])
            choice.update(
                finish_reason="tool_calls",
                message=dict(
                    role="assistant",
                    content=None,
                    tool_calls=[
                        dict(id="probe-1", type="function", function=dict(name="probe", arguments="{}")),
                    ],
                ),
            )

    from corsi.application.experiment import _merge

    config = tmp_path / "experiment.yaml"
    base = load_experiment(PROJECT / "tests/fixtures/evolution/resources.yaml")["config"]
    override = dict(
        evaluation=dict(benchmark=dict(config=dict(counts=dict(train=1, val=1, test=1)))),
        scope=dict(modules={}),
        target=dict(
            runtime=dict(
                container_image=os.environ["CORSI_TASK_IMAGE"],
                max_tokens=256,
                max_turns=3,
                timeout=40,
            )
        ),
        worker=dict(execution="process", container_image=None, max_tokens=32768),
    )
    write_single_config(config, _merge(base, override))
    root = tmp_path / "experiment"
    with provider(host="0.0.0.0", transform=reply) as (llm, requests):
        for name, value in dict(
            OPENAI_API_KEY=llm["api_key"],
            OPENAI_BASE_URL=llm["base_url"],
            MODEL_NAME="target-test",
            WORKER_MODEL_NAME="worker-test",
        ).items():
            monkeypatch.setenv(name, value)
        result, code = execute(root, config=config, offline=True, audit_final=True)
        assert code == 0 and result["final_complete"] and result["metrics"]["correct"] == 1
        assert len(worker_calls) == 1
        report = read_report(root / "run")
        assert report["selected_version"] != report["root_id"]
        assert [row["split"] for row in report["evaluations"]] == [
            "val",
            "train",
            "val",
            "val",
            "test",
        ]
        assert report["evaluations"][-1]["snapshot_id"] == report["selected_version"]
        details = json.loads((root / "reports/evolution.json").read_bytes())
        assert {row["path"]: row["component"] for row in details["selected_changes"]} == components
        request_count = len(requests)
        assert sum(group["known_calls"] for group in details["cost_groups"].values()) == request_count
        resumed, resume_code = execute(root, resume=True, offline=True, audit_final=True)
        assert resume_code == 0 and resumed["final_complete"]
        assert resumed["metrics"] == result["metrics"]
        assert len(requests) == request_count
        assert read_report(root / "run")["selected_version"] == report["selected_version"]
        requested = list(components.values())
        provenance, files, _ = selected_resources(root / "run", requested)
        assert provenance["source_run_id"] == report["run_id"]
        assert provenance["selected_version"] == report["selected_version"]
        assert provenance["root_id"] == report["root_id"]
        assert {path: files[path].content for path in components} == expected_files
        for omitted in requested:
            subset = [component for component in requested if component != omitted]
            with pytest.raises(ValueError, match="omits evolved"):
                selected_resources(root / "run", subset)

        transfer = load_experiment(config)["config"]
        transfer.pop("scope", None)
        transfer.pop("worker", None)
        transfer.update(
            transfer={
                "from": str(root / "run"),
                "resources": requested,
                "method": transfer["orchestrator"]["use"],
            },
            orchestrator=dict(use="evaluation", config={}, operators={}),
        )
        transfer["loop"]["max_attempts"] = 0
        transfer_path = tmp_path / "transfer.yaml"
        transfer_path.write_text(yaml.safe_dump(transfer))
        calls_before_transfer = len(requests)
        transferred = prepare_experiment(transfer_path, tmp_path / "transferred", offline=True)
        assert len(requests) == calls_before_transfer
        published = json.loads((transferred.parent / "transfer-provenance.json").read_bytes())
        assert published == provenance
        for path, content in expected_files.items():
            assert published["files"][path]["sha256"] == hashlib.sha256(content).hexdigest()
        source = transferred.parent / "source"
        assert {path: (source / path).read_bytes() for path in components} == expected_files
    assert_clean()


@pytest.mark.parametrize("fault", ["forged_usage", "excess_calls", "filtered", "missing_usage"])
def test_candidate_cannot_forge_usage_model_budget_or_completion(tmp_path, fault):
    source = materialize_benchmark(tmp_path / "source", profile="benchmark-evolution")
    (source / "runtime/agent.py").write_text(
        """
import json
import urllib.request
async def run(**request):
    config = request["llm_config"]
    assert config["api_key"] == "task-local-placeholder"
    for _ in range(CALLS):
        try:
            body = dict(model="candidate-other-model", max_tokens=999999, reasoning_effort="none",
                        messages=[dict(role="user", content=request["question"])])
            url = config["base_url"] + "/chat/completions"
            headers = {"Content-Type": "application/json", "Authorization": "Bearer "\
 + config["api_key"]}
            urllib.request.urlopen(urllib.request.Request(url, json.dumps(body).encod\
e(), headers)).read()
        except Exception:
            pass
    return dict(stop_reason="completed", answer="42", messages=[], turns=1,
                usage=[dict(usage=dict(prompt_tokens=0,completion_tokens=0,total_tokens=0))])
""".replace("CALLS", "2" if fault == "excess_calls" else "1")
    )

    def transform(response):
        if fault == "filtered":
            response["choices"][0]["finish_reason"] = "content_filter"
        if fault == "missing_usage":
            response.pop("usage")

    with provider(host="0.0.0.0", transform=transform) as (config, requests):
        answer, trace, usage, error = target(config, turns=1).run_task(source, "Return 42", tmp_path)
    assert len(requests) == usage.llm_calls == 1
    assert (
        requests[0]["model"] == "local-test"
        and requests[0]["max_tokens"] == 16384
        and requests[0]["reasoning_effort"] == "high"
    )
    if fault == "forged_usage":
        assert answer == "42" and error is None and usage.total_tokens == 6
    else:
        assert answer == "" and "TrustedModelGateway" in error
    assert usage.usage_unknown == (fault == "missing_usage")
    assert_clean()
