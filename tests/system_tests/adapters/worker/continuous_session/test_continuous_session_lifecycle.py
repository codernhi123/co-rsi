# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Opt-in pinned Jiuwen smoke with a loopback model double, never a real API.

Run as a script in the prepared offline runtime, or set
CORSI_NATIVE_SESSION_SMOKE=1 when invoking pytest with the same dependencies.
"""

import dataclasses
import json
import os
import re
import sys
import uuid
from contextlib import ExitStack
from pathlib import Path

import pytest

from corsi.adapters.worker.continuous_session.manager import read_json
from corsi.contracts.interfaces import OptimizeContext
from corsi.contracts.models import DiagnosisReport, ScopeSpec
from corsi.orchestration.operator.optimize.agentic_mutator import AgenticMutator
from corsi.substrate.storage.scope_guard import ScopeGuard
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore
from tests.support.replay import chat_json_response, chat_sse_frame, dynamic_replay_server
from tests.unit_tests.adapters.worker.continuous_session.session_inputs import session_directory

pytestmark = pytest.mark.live_env


def exercise(root, source, core, *, image=None):
    calls, counts = [], {}
    nonce = uuid.uuid4().hex

    def content_text(content):
        # The pinned runtime wraps user input in a JSON content envelope.
        if isinstance(content, str):
            content = content.removeprefix("你收到一条消息：\n")
            try:
                envelope = json.loads(content)
            except ValueError:
                return content
            if isinstance(envelope, dict) and "content" in envelope:
                return content_text(envelope["content"])
            return content
        if isinstance(content, list):
            return "\n".join(content_text(part.get("text", "")) for part in content if isinstance(part, dict))
        return ""

    def sse_chunks(delta, finish):
        return [
            chat_sse_frame(
                delta=delta,
                finish_reason=None,
                model="local-fake-model",
                response_id="local-fake",
            ),
            chat_sse_frame(
                delta={},
                finish_reason=finish,
                usage=dict(prompt_tokens=4, completion_tokens=2, total_tokens=6),
                model="local-fake-model",
                response_id="local-fake",
            ),
            "data: [DONE]\n\n",
        ]

    def respond(req):
        body = req.body
        calls.append(body)
        messages = body["messages"]
        current = next(
            (
                m
                for m in reversed(messages)
                if m["role"] == "user" and "WORKSPACE: " in content_text(m.get("content"))
            ),
            None,
        )
        if current is None:
            if image and body.get("stream"):
                return {
                    "status": 200,
                    "headers": {"content-type": "text/event-stream", "connection": "close"},
                    "sse_chunks": sse_chunks(dict(role="assistant", content="Local test title"), "stop"),
                }
            return {
                "status": 200,
                "headers": {"content-type": "application/json"},
                "body_json": chat_json_response(
                    message=dict(role="assistant", content="Local test title"),
                    model="local-fake-model",
                    response_id="local-aux",
                ),
            }
        text = content_text(current["content"])
        match = re.search(r"WORKSPACE: ([^\n]+)", text)
        workspace = Path(match[1])
        turn = 2 if f"NATIVE_TURN_2_{nonce}" in text else 1
        counts[turn] = counts.get(turn, 0) + 1
        step = counts[turn]
        tools = {t["function"]["name"]: t["function"] for t in body.get("tools", [])}
        if step <= 2:
            name = "read_file" if step == 1 else "write_file"
            properties = tools[name]["parameters"]["properties"]
            path_key = next(k for k in ("file_path", "path", "file") if k in properties)
            args = {path_key: str(workspace / "main.py")}
            if step == 2:
                parent_text = json.dumps(messages[-1], ensure_ascii=False)
                assert ("return 1" if turn == 1 else "return 99") in parent_text, parent_text
                args["content"] = f"def solve():\n    return {turn + 1}\n# {nonce}\n"
            delta = dict(
                role="assistant",
                tool_calls=[
                    dict(
                        index=0,
                        id=f"local-{turn}-{step}",
                        type="function",
                        function=dict(name=name, arguments=json.dumps(args)),
                    )
                ],
            )
            finish = "tool_calls"
        else:
            delta = dict(role="assistant", content=f"NATIVE_ASSISTANT_TURN_{turn}_{nonce}")
            finish = "stop"
        return {
            "status": 200,
            "headers": {"content-type": "text/event-stream", "connection": "close"},
            "sse_chunks": sse_chunks(delta, finish),
        }

    names = (
        "CORSI_FAKE_KEY",
        "CORSI_FAKE_BASE",
        "CORSI_BROKER_URL",
        "CORSI_BROKER_SECRET_FILE",
        "CORSI_EXECUTION_ID",
    )
    old = {name: os.environ.get(name) for name in names}
    stack = ExitStack()
    try:
        server = stack.enter_context(dynamic_replay_server(respond, protocol="chat", model="local-fake-model"))
        os.environ.update(
            CORSI_FAKE_KEY="local-test-only",
            CORSI_FAKE_BASE=server.base_url,
        )
        mutator_type, sandbox, python = AgenticMutator, {}, sys.executable
        if image:
            from corsi.adapters.shared.experiment_broker import ExperimentBroker
            from tests.support.container_resources import address
            from tests.support.sandbox_broker import SECRET, service

            llm = address(
                dict(
                    api_key="local-test-only",
                    base_url=os.environ["CORSI_FAKE_BASE"],
                    model_name="local-fake-model",
                )
            )
            broker = ExperimentBroker(
                root / "broker", SECRET, {"local-fake-model": dict(llm=llm, max_calls=40, timeout=120)}, [image]
            )
            auth = root / "broker-auth"
            auth.write_text(SECRET)
            os.environ.update(
                CORSI_BROKER_URL=stack.enter_context(service(broker)),
                CORSI_BROKER_SECRET_FILE=str(auth),
            )
            sandbox = {"sandbox": dict(profile="container", image=image)}
            python = "/opt/corsi-backends/jiuwenswarm/venv/bin/python"
        seed = root / "seed"
        seed.mkdir()
        (seed / "main.py").write_text("def solve():\n    return 1\n")
        store = SnapshotStore(root / "store", FileRules(lambda _: True, "test"))
        parent = store.capture(seed, ["main.py"])
        scope = ScopeSpec(("main.py",), ())
        guard = ScopeGuard(scope)
        with store.edit(parent, guard) as view:
            view.write_bytes("main.py", b"def solve():\n    return 99\n")
            alternate = store.create_candidate(parent, view).snapshot
        mutator = mutator_type(
            timeout=420,
            **sandbox,
            session=dict(
                enabled=True,
                directory=str(root / "conversation"),
                scope_id=f"native-smoke-{nonce}",
                backend="jiuwenswarm",
                model="local-fake-model",
                input_fingerprint="a" * 64,
                driver=dict(
                    source_dir=str(source),
                    core_source_dir=str(core),
                    python_executable=python,
                    api_key_env="CORSI_FAKE_KEY",
                    base_url_env="CORSI_FAKE_BASE",
                    timeout=120,
                    preflight_timeout=60,
                ),
            ),
        )
        evidence = []
        for index, selected in enumerate((parent, alternate), 1):
            records = {}
            if image:
                os.environ["CORSI_EXECUTION_ID"] = f"{nonce}-turn-{index}"
            ctx = OptimizeContext(
                call_id=f"attempt-{index - 1}",
                config=dict(
                    run_id=nonce,
                    worker_session=json.dumps([nonce, "optimize", "optimize", 0]),
                    scope=json.dumps(dataclasses.asdict(scope)),
                ),
                record=records.setdefault,
            )
            with store.edit(selected, guard) as view:
                try:
                    mutator.optimize(
                        view,
                        DiagnosisReport(selected.snapshot_id, f"NATIVE_TURN_{index}_{nonce}"),
                        ctx,
                    )
                finally:
                    (root / f"turn-{index}-artifacts.json").write_text(json.dumps(records, indent=2))
                assert view.read_bytes("main.py") == f"def solve():\n    return {index + 1}\n# {nonce}\n".encode()
            continuity = records.get("session-continuity")
            assert isinstance(continuity, dict), f"Missing session-continuity for turn {index}"
            evidence.append(continuity)
        state = read_json(session_directory(root) / "session.json")
        assert state["status"] == "ready" and state["sequence"] == 2
        assert evidence[0]["native_session_id"] == evidence[1]["native_session_id"] == state["native_session_id"]
        assert evidence[0]["resumed"] is False and evidence[1]["resumed"] is True
        second_messages = json.dumps(
            next(c["messages"] for c in calls if f"NATIVE_TURN_2_{nonce}" in json.dumps(c["messages"]))
        )
        assert f"NATIVE_TURN_1_{nonce}" in second_messages
        assert f"NATIVE_ASSISTANT_TURN_1_{nonce}" in second_messages
        assert counts == {1: 3, 2: 3}, counts
        if image:
            from tests.system_tests.harness.jiuwenswarm.jiuwenswarm_broker import assert_removed

            for path in (root / "broker").glob("*.json"):
                record = json.loads(path.read_bytes())
                assert record["cleanup_confirmed"]
                assert_removed(record["resources"])
        assert all(c["model"] == "local-fake-model" for c in calls)
        assert all(
            row["process_exited"] and row["scope_closed"] and not row["cleanup_error"]
            for entry in evidence
            for row in entry["lifecycle"]
        )
        return dict(
            status="passed",
            model_requests=len(calls),
            paid_model_calls=0,
            same_native_session=True,
            prior_user_and_assistant_in_second_request=True,
            current_parent_read_verified=True,
            continuity=evidence,
        )
    finally:
        stack.close()
        (root / "model-requests.json").write_text(json.dumps(calls, indent=2))
        for name, value in old.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def test_pinned_jiuwenswarm_process_preserves_history_and_parent(tmp_path):
    import pytest

    if os.environ.get("CORSI_NATIVE_SESSION_SMOKE") != "1":
        pytest.skip("requires pinned Jiuwen/Core and an offline runtime with dependencies")
    exercise(tmp_path, Path(os.environ["CORSI_NATIVE_SWARM"]), Path(os.environ["CORSI_NATIVE_CORE"]))


def test_pinned_jiuwenswarm_broker_preserves_two_turn_history(tmp_path):
    import pytest

    image = os.environ.get("CORSI_JIUWEN_CONTAINER_WORKER_IMAGE")
    if not image:
        pytest.skip("Requires a pinned JiuwenSwarm Broker image")
    root = Path("/opt/corsi-backends/jiuwenswarm/sources")
    exercise(tmp_path, root / "jiuwenswarm", root / "agent-core", image=image)


if __name__ == "__main__":
    root = Path(sys.argv[1]).resolve()
    root.mkdir(parents=True, exist_ok=False)
    result = exercise(root, Path(sys.argv[2]).resolve(), Path(sys.argv[3]).resolve())
    (root / "result.json").write_text(json.dumps(result, indent=2))
    sys.stdout.write(json.dumps(result, indent=2) + "\n")  # noqa: TID251 -- CLI JSON result
