# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Native desktop resource creation and the framework-owned preparation boundary."""

import asyncio
import importlib.util
import json
from types import SimpleNamespace

import pytest

from tests.support.paths import PROJECT


def module(stem):
    path = PROJECT / f"plugins/rsi-lab/tools/{stem}.py"
    spec = importlib.util.spec_from_file_location(stem + "_native_test", path)
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


def test_sdk_creates_visible_persistent_resources_and_reuses_them(tmp_path):
    api = module("rsi_lab_api")
    core = api.load_core()
    bridge = module("rsi_lab_native")
    core.write_managed_json(tmp_path / "status.json", dict(id="sdk-test", kind="experiment-assistant"))
    calls = []

    class Client:
        async def send_request(self, request):
            calls.append(request)
            payload = (
                dict(project_id="native-project")
                if request.method == "project.create"
                else dict(session_id="native-session")
            )
            return SimpleNamespace(ok=True, payload=payload)

    async def run():
        native = bridge.NativeSessions(
            core,
            {"value": Client()},
            asyncio.get_running_loop(),
            "alice",
            envelope=lambda method, params, owner: SimpleNamespace(method=method, params=params, owner=owner),
        )
        first = await native.ensure_session(tmp_path)
        assert await native.ensure_session(tmp_path) == first
        assert [item.method for item in calls] == ["project.create", "session.create"]
        assert all(item.owner == "alice" for item in calls)
        assert calls[1].params["persist_session"] is True
        assert calls[1].params["project_id"] == "native-project"
        assert calls[1].params["create_token"] == "sdk-test"
        launched = []
        launch = native.launcher(lambda directory, port, **kwargs: launched.append(kwargs["action"]) or 0)
        assert await asyncio.to_thread(launch, tmp_path, 19000, action="revise") == 0
        assert launched == ["revise"] and len(calls) == 2

    asyncio.run(run())
    saved = json.loads((tmp_path / "native-session.json").read_text(encoding="utf-8"))
    assert saved["project_id"] == "native-project" and saved["session_id"] == "native-session"


def test_sdk_failure_retains_project_receipt_and_retry_creates_only_session(tmp_path):
    api, bridge = module("rsi_lab_api"), module("rsi_lab_native")
    core = api.load_core()
    core.write_managed_json(tmp_path / "status.json", dict(id="sdk-test", kind="experiment-assistant"))
    calls = []

    class Client:
        async def send_request(self, request):
            calls.append(request)
            if request == "project.create":
                return SimpleNamespace(ok=True, payload={"project_id": "native-project"})
            return SimpleNamespace(ok=self.ready, payload={"session_id": "native-session"})

        ready = False

    async def run():
        client = Client()

        def native(owner="alice"):
            return bridge.NativeSessions(
                core,
                client,
                asyncio.get_running_loop(),
                owner,
                envelope=lambda method, params, owner: method,
            )

        launch = native().launcher(
            lambda *args, **kwargs: pytest.fail("Chat must not start without a persistent session")
        )
        with pytest.raises(RuntimeError, match="session.create"):
            await asyncio.to_thread(launch, tmp_path, 19000)
        saved = core.read_managed_json(tmp_path / "native-session.json")
        assert saved["project_id"] == "native-project" and "session_id" not in saved
        with pytest.raises(RuntimeError, match="属于其他用户"):
            await native("bob").ensure_session(tmp_path)
        assert calls == ["project.create", "session.create"]
        assert core.read_managed_json(tmp_path / "native-session.json") == saved

        client.ready = True
        recovered = await native().ensure_session(tmp_path)
        assert recovered["project_id"] == "native-project"
        assert recovered["session_id"] == "native-session"
        assert core.read_managed_json(tmp_path / "native-session.json") == recovered
        assert calls == ["project.create", "session.create", "session.create"]

    asyncio.run(run())


def test_pipeline_never_rewrites_framework_prepared_recipe(tmp_path, monkeypatch):
    core = module("rsi_lab_api").load_core()
    root = tmp_path / "platform"
    run = root / "local_runs/gepa"
    recipe = run / "input/recipe.yaml"
    recipe.parent.mkdir(parents=True)
    original = b"operators:\n  optimize: {use: gepa_instruction}\n# framework-owned\n"
    recipe.write_bytes(original)
    core.save_jobs(root, dict(jobs={"gepa": dict(status="running")}))
    monkeypatch.setattr(core, "_start_step", lambda *args, env, cwd: object())
    monkeypatch.setattr(core, "_wait_step", lambda *args: 0)
    core._pipeline_steps(
        root,
        "gepa",
        [dict(step=step, argv=["offline"], log=str(run / f"logs/{step}.log")) for step in ("prepare", "run")],
    )
    assert recipe.read_bytes() == original
    assert core.read_jobs(root)["jobs"]["gepa"]["status"] == "completed"
