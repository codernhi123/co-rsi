# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""SearchQA verifies native SDK, Gateway and HTTP request delivery through real Docker.

Select an existing image with CORSI_JIUWEN_TASK_IMAGE and the shared release-cache
root with CORSI_DATASET_CACHE. CORSI_TEST_PROVIDER_NETWORK and its matching ID
select an owned internal network shared by the validation controller/provider.
No dataset downloads or paid model calls occur.
"""

import json
import os
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

import pytest
import yaml

from corsi.adapters.benchmark.binding import resolve_reference
from corsi.application.experiment_run import execute
from corsi.substrate.sandbox.docker_api import DockerAPI
from tests.support.liteagent_http import provider
from tests.system_tests.harness.jiuwenswarm.jiuwenswarm_broker import assert_removed, jiuwenswarm_broker
from tests.unit_tests.run.experiment_configurations import configuration, write_single_config

pytestmark = [
    pytest.mark.skipif(
    not os.environ.get("CORSI_JIUWEN_TASK_IMAGE"),
    reason="Select an existing native Jiuwen Task image and mount Docker socket",
),
    pytest.mark.live_env,
]


@pytest.fixture
def release_cache():
    directory = os.environ.get("CORSI_DATASET_CACHE")
    if not directory:
        pytest.skip("Set CORSI_DATASET_CACHE to the verified benchmark cache root")
    root = Path(directory)
    assert root.is_dir(), "The explicitly selected release cache must exist"
    return root


@pytest.fixture
def local_provider_network(monkeypatch):
    name = os.environ.get("CORSI_TEST_PROVIDER_NETWORK")
    network_id = os.environ.get("CORSI_TEST_PROVIDER_NETWORK_ID")
    if not name or not network_id:
        pytest.skip("Select the owned internal Docker network for the local provider")
    network = DockerAPI().json("GET", f"/networks/{quote(name, safe='')}")
    assert network["Id"] == network_id and network["Internal"] is True
    assert network.get("Labels", {}).get("corsi.test.scope") == "qa-text-six-local"
    original = DockerAPI.request
    routed = []
    task_creations = []
    task_starts = []

    def internal_gateway(method, path, body=None, **kwargs):
        creating = method == "POST" and path.startswith("/containers/create?")
        role = body.get("Labels", {}).get("corsi.role") if isinstance(body, dict) else None
        if creating and role == "task":
            task_creations.append(parse_qs(urlsplit(path).query)["name"][0])
        if method == "POST" and path.endswith("/start"):
            container = path.removeprefix("/containers/").removesuffix("/start")
            if container in task_creations:
                task_starts.append(container)
        if creating and role == "gateway":
            body = deepcopy(body)
            assert body["HostConfig"]["NetworkMode"] == "bridge"
            body["HostConfig"]["NetworkMode"] = name
            routed.append(path)
        return original(method, path, body, **kwargs)

    # Only the local test provider's upstream route changes. Native Task and
    # Broker ownership, task network, gateway messages and grading stay real.
    monkeypatch.setattr(DockerAPI, "request", staticmethod(internal_gateway))
    return dict(
        name=name,
        network_id=network_id,
        gateway_creations=routed,
        task_creations=task_creations,
        task_starts=task_starts,
    )


def _rows(root):
    rows = {}
    for split in ("train", "val", "test"):
        text = (root / "input/dataset" / f"{split}.jsonl").read_text(encoding="utf-8")
        rows[split] = [json.loads(line) for line in text.splitlines() if line]
    return rows


def _evaluation(root):
    reports = []
    for path in (root / "run/evaluations").rglob("*.json"):
        fact = json.loads(path.read_bytes())
        if fact.get("kind") == "report":
            reports.append(fact["report"])
    assert len(reports) == 1
    return reports[0]


def _string_leaves(value):
    """Read actual structured-content text without Python repr escaping."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for child in value.values():
            yield from _string_leaves(child)
    elif isinstance(value, list):
        for child in value:
            yield from _string_leaves(child)


def _user_inputs(calls):
    # Pinned user_turn.UserTurn.render prepends HOST_USER_PROMPT_PREFIX_EN,
    # then json.dumps(envelope, ensure_ascii=False). Decode exactly that frame.
    prefix = "You receive a new message:\n"
    for call in calls:
        for message in call["messages"]:
            if message["role"] != "user":
                continue
            for text in _string_leaves(message["content"]):
                if text.startswith(prefix):
                    envelope = json.loads(text[len(prefix) :])
                    assert envelope["source"] == "process_cli"
                    assert envelope["type"] == "user input"
                    assert envelope["origin_kind"] == "external_user_authored"
                    assert isinstance(envelope["content"], str)
                    yield envelope["content"]


@pytest.mark.parametrize("name", ("searchqa",))
def test_public_baseline_keeps_context_private_grading_report_and_resume(
    name, release_cache, local_provider_network, tmp_path, monkeypatch
):
    image = os.environ["CORSI_JIUWEN_TASK_IMAGE"]
    environment = os.environ.get("CORSI_JIUWEN_ENVIRONMENT", "/opt/corsi-backends/jiuwenswarm")
    config = tmp_path / "baseline.yaml"
    config.write_text(
        yaml.safe_dump(
            configuration(
                benchmark=name,
                method="component",
                mode="baseline",
                harness="jiuwenswarm",
                dataset="sampled",
                overrides=dict(
                    benchmark=dict(config=dict(counts=dict(train=1, val=1, test=1))),
                    agent=dict(
                        environment=environment,
                        target=dict(
                            container_image=image,
                            max_tokens=256,
                            max_turns=3,
                            max_calls=10,
                            timeout=120,
                        ),
                    ),
                    evaluation=dict(execution_timeout=150, recovery=dict(max_retries=0)),
                ),
            )
        ),
        encoding="utf-8",
    )
    document = yaml.safe_load(config.read_text())
    dataset = document["evaluation"]["benchmark"]["config"]
    if dataset.get("source") == "local":
        for split, supplied in dataset["splits"].items():
            path = tmp_path / f"{split}.jsonl"
            first = Path(supplied).read_bytes().split(b"\n", 1)[0]
            path.write_bytes(first + b"\n")
            dataset["splits"][split] = str(path)
    write_single_config(config, document)
    root = tmp_path / "experiment"
    cache = release_cache / name
    if dataset.get("source") != "local":
        assert cache.is_dir(), "The selected benchmark release cache must exist"

    # The local provider always returns 42, independently of private benchmark
    # labels. Correctness comes from the registered independent grader, while
    # successful execution/coverage must not depend on whether 42 is correct.
    with (
        provider(host="0.0.0.0") as (llm, calls),
        jiuwenswarm_broker(
            tmp_path, monkeypatch, llm, image=image, model_name="jiuwen-target-test", timeout=120
        ) as scene,
    ):
        for key, value in dict(
            OPENAI_API_KEY=scene.llm["api_key"],
            OPENAI_BASE_URL=scene.llm["base_url"],
            MODEL_NAME="jiuwen-target-test",
            WORKER_MODEL_NAME="jiuwen-worker-must-not-run",
        ).items():
            monkeypatch.setenv(key, value)
        prepared, code = execute(
            root,
            config=config,
            offline=True,
            dataset_cache=cache,
            prepare_only=True,
            evaluate_only=True,
        )
        assert code == 0 and prepared["model_calls"] == 0 and calls == []
        rows = _rows(root)
        assert all(len(members) == 1 for members in rows.values())
        recipe = yaml.safe_load((root / "input/recipe.yaml").read_text(encoding="utf-8"))
        binding = recipe["evaluation"]["benchmark"]
        assert (
            binding["use"] == name
            and binding.get("variant") == document["evaluation"]["benchmark"].get("variant")
        )
        resolved = resolve_reference(binding)
        assert resolved["module"] == f"corsi.adapters.benchmark.{name}.benchmark"
        assert (
            resolved["name"]
            == {
                "aime": "AIME",
                "searchqa": "SearchQA",
                "hotpotqa": "HotpotQA",
                "nq": "NaturalQuestions",
                "triviaqa": "TriviaQA",
                "musique": "MuSiQue",
            }[name]
        )
        assert recipe["target"]["adapter"]["module"] == "corsi.adapters.target.harness.legacy"
        assert recipe["target"]["adapter"]["config"]["backend"] == "jiuwenswarm"
        assert recipe["target"]["adapter"]["config"]["prompt_profile"] == "qa_skill_v1"
        target = recipe["target"]["adapter"]
        assert target["module"] == "corsi.adapters.target.local"
        assert target["name"] == "LocalTarget"
        assert target["config"]["backend"] == "jiuwenswarm"
        assert target["config"]["prompt_profile"] == "qa_skill_v1"

        result, code = execute(root, resume=True, offline=True, evaluate_only=True)
        assert code == 0 and result["final_complete"] and result["report_error"] is None
        report = json.loads((root / "reports/report.json").read_bytes())
        assert report["mode"] == "frozen_evaluation" and report["reason"] == "evaluation_only"
        assert report["attempts"] == [] and report["selected_version"] == report["root_id"]
        assert [evaluation["split"] for evaluation in report["evaluations"]] == ["test"]
        evaluation = report["evaluations"][0]
        assert evaluation["complete"] and evaluation["planned"] == evaluation["valid"] == 1
        assert evaluation["denominator"] == 1 and evaluation["failure_scored"] == 0
        assert evaluation["failures"] == [] and 0 <= result["metrics"]["correct"] <= 1

        detailed = _evaluation(root)
        (item,) = detailed["items"]
        assert item["status"] == "graded" and item["task_id"] == rows["test"][0]["task_id"]
        outputs = [
            call["result"]["output"] for call in item["calls"] if call["stage"] == "execute" and not call.get("error")
        ]
        (evidence,) = outputs
        assert evidence["answer"].strip() == "42" and evidence["external_usage_complete"] is True
        assert any(
            step.get("type") == "upstream_record"
            and step["record"].get("type") == "result"
            and step["record"].get("status") == "completed"
            for step in evidence["trace"]
        )
        task = next(step for step in evidence["trace"] if step.get("type") == "task_container")
        assert task["removed"] and task["mounts"] == 0 and task["model_only_network"]
        assert task["image_id"] == os.environ["CORSI_JIUWEN_TASK_IMAGE_ID"]
        assert_removed(task["resources"])

        assert len(calls) == 1 and all(call["model"] == "jiuwen-target-test" for call in calls)
        texts = list(_user_inputs(calls))
        assert texts == [rows["test"][0]["prompt"]]
        (profile_step,) = [step for step in evidence["trace"] if step.get("type") == "effective_prompt_audit"]
        (sdk,) = profile_step["audit"]["records"]
        assert not profile_step["audit"]["failures"] and sdk["validated"] is True
        assert set(sdk["sections"]) == {
            "identity",
            "safety",
            "output",
            "memory_forbidden",
            "skills",
        }
        assert profile_step["profile_identity"] == recipe["target"]["adapter"]["config"]["prompt_profile_identity"]
        (gateway,) = [step for step in evidence["trace"] if step.get("type") == "trusted_model_gateway"]
        (gateway_record,) = gateway["records"]
        wire = [dict(role=message["role"], content=message["content"]) for message in calls[0]["messages"]]
        wire_sha = sha256(
            json.dumps(wire, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")
        ).hexdigest()
        assert [message["role"] for message in wire] == ["system", "user", "user"]
        system_sha = sha256(wire[0]["content"].encode("utf-8")).hexdigest()
        public_sha = sha256(rows["test"][0]["prompt"].encode("utf-8")).hexdigest()
        assert sdk["public_input_sha256"] == public_sha
        assert sdk["messages_sha256"] == gateway_record["request_audit"]["messages_sha256"] == wire_sha
        assert sdk["system_sha256"] == gateway_record["request_audit"]["system_sha256"] == system_sha
        assert gateway_record["error"] is None and gateway_record["usage"]["total_tokens"] == 6
        assert [t["function"]["name"] for t in calls[0]["tools"]] == ["read_file"]
        assert len(local_provider_network["gateway_creations"]) == 1
        assert local_provider_network["task_creations"] == [task["resources"]["task"]]
        assert local_provider_network["task_starts"] == [task["resources"]["task"]]
        assert all(not any(rows[split][0]["prompt"] in text for text in texts) for split in ("train", "val"))
        assert result["usage"]["known_calls"] == len(calls)
        assert result["usage_context"]["incomplete_usage"] == 0
        assert result["usage_context"]["unknown_call_counts"] == 0
        assert result["usage_context"]["deterministic_grading_records"] == 1
        assert (root / "README.md").is_file() and "jiuwenswarm" in (root / "README.md").read_text(encoding="utf-8")
        assert not (root / "changes.md").exists()

        before_calls = len(calls)
        before_usage = report["usage"]
        before_records = sorted(path.name for path in scene.state.glob("*.json"))
        restored, code = execute(root, resume=True, offline=True, evaluate_only=True)
        assert code == 0 and restored["metrics"] == result["metrics"]
        assert len(calls) == before_calls and restored["usage"] == before_usage
        assert local_provider_network["task_creations"] == [task["resources"]["task"]]
        assert local_provider_network["task_starts"] == [task["resources"]["task"]]
        assert len(local_provider_network["gateway_creations"]) == 1
        assert sorted(path.name for path in scene.state.glob("*.json")) == before_records
        proof = dict(
            benchmark=name,
            task_image_id=task["image_id"],
            prompt_profile="qa_skill_v1",
            profile_identity=profile_step["profile_identity"],
            messages_sha256=dict(
                sdk=sdk["messages_sha256"],
                gateway=gateway_record["request_audit"]["messages_sha256"],
                http_provider=wire_sha,
            ),
            system_sha256=dict(
                sdk=sdk["system_sha256"],
                gateway=gateway_record["request_audit"]["system_sha256"],
                http_provider=system_sha,
            ),
            public_input_sha256=public_sha,
            public_input_characters=len(texts[0]),
            sections=sorted(sdk["sections"]),
            system_characters=sdk["system_characters"],
            grader=binding,
            graded=True,
            correct=result["metrics"]["correct"],
            known_calls=result["usage"]["known_calls"],
            total_tokens=6,
            task_launches=len(local_provider_network["task_starts"]),
            resume_new_calls=0,
            resources_removed_404=True,
            local_provider_internal_network_id=local_provider_network["network_id"],
            fixture_gateway_route_isolated=True,
            external_model_requests=0,
        )
        (tmp_path / "qa-profile-evidence.json").write_text(json.dumps(proof, indent=2) + "\n", encoding="utf-8")
