# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Real Chromium, LiteAgent and official evaluator on an isolated synthetic page."""

import asyncio
import json
import time
from contextlib import AsyncExitStack, suppress
from copy import deepcopy
from urllib.parse import urlsplit

import httpx
import pytest
import yaml
from filelock import Timeout

from corsi.adapters.benchmark.binding import create_instance, resolve_type
from corsi.adapters.benchmark.pinned_data import encode
from corsi.adapters.benchmark.webarena_verified.benchmark import ARTIFACT, invoke, preparation, task_digest
from corsi.adapters.benchmark.webarena_verified.browser import clean_har
from corsi.adapters.benchmark.webarena_verified.environment import BrowserEnvironment
from corsi.adapters.target.local import LocalTarget
from corsi.contracts.benchmark import AdapterError, Task
from corsi.contracts.evaluation import ExecutionUncertain
from corsi.harness.liteagent import materialize_benchmark
from corsi.substrate.preparation import PreparationContext, ScoringContext
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore
from tests.support.liteagent_http import provider
from tests.support.paths import PROJECT
from tests.support.replay import dynamic_replay_server

pytestmark = pytest.mark.live_env
PYTHON = PROJECT / ".venvs/webarena/bin/python"
ANSWER = dict(task_type="RETRIEVE", status="SUCCESS", retrieved_data=["violet"])
SYNTHETIC = dict(
    task_id=90001,
    intent_template_id=90001,
    sites=["shopping_admin"],
    revision=1,
    intent="Report the label after opening the form.",
    intent_template="Open the form.",
    instantiation_dict={},
    start_urls=["__SHOPPING_ADMIN__"],
    eval=[
        dict(
            evaluator="AgentResponseEvaluator",
            expected=ANSWER,
            results_schema={"type": "array", "items": {"type": "string"}},
        ),
        dict(evaluator="NetworkEventEvaluator", expected={"url": "__SHOPPING_ADMIN__/form"}),
    ],
)


def test_cancelled_browser_launch_joins_and_reaps(tmp_path, monkeypatch):
    from types import SimpleNamespace

    playwright = pytest.importorskip("playwright.async_api")
    from corsi.adapters.benchmark.webarena_verified.environment import launch_chromium
    from corsi.substrate.process.process_scope import close_admission, records

    monkeypatch.setenv("CORSI_EXECUTION_SCOPES", str(tmp_path))

    async def exercise():
        async with playwright.async_playwright() as driver:
            ready, release = asyncio.Event(), asyncio.Event()
            browsers = []

            async def launch(**options):
                browsers.append(await driver.chromium.launch(**options))
                ready.set()
                await release.wait()
                return browsers[0]

            wrapped = SimpleNamespace(chromium=SimpleNamespace(launch=launch))
            task = asyncio.create_task(launch_chromium(wrapped))
            await asyncio.wait_for(ready.wait(), 15)
            task.cancel()
            await asyncio.sleep(0)
            task.cancel()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert not browsers[0].is_connected()
            (record,) = records(tmp_path)
            assert record["source"] == "webarena-chromium" and record["confirmed_empty"]
            close_admission(tmp_path, time.monotonic() + 2)

    asyncio.run(exercise())


def test_detach_failure_after_registration_reaps_chromium(tmp_path, monkeypatch):
    playwright = pytest.importorskip("playwright.async_api")
    from corsi.adapters.benchmark.webarena_verified.environment import launch_chromium
    from corsi.substrate.process.process_scope import close_admission, records

    async def fail_detach(_session):
        raise RuntimeError("detach failed")

    monkeypatch.setenv("CORSI_EXECUTION_SCOPES", str(tmp_path))
    monkeypatch.setattr(playwright.CDPSession, "detach", fail_detach)

    async def exercise():
        async with playwright.async_playwright() as driver:
            with pytest.raises(RuntimeError, match="detach failed"):
                await launch_chromium(driver)
            (record,) = records(tmp_path)
            assert record["source"] == "webarena-chromium" and record["confirmed_empty"]
            close_admission(tmp_path, time.monotonic() + 2)

    asyncio.run(exercise())


def test_missing_chromium_does_not_leave_pending_scope(tmp_path, monkeypatch):
    from types import SimpleNamespace

    playwright = pytest.importorskip("playwright.async_api")
    from corsi.adapters.benchmark.webarena_verified.environment import launch_chromium
    from corsi.substrate.process.process_scope import close_admission

    monkeypatch.setenv("CORSI_EXECUTION_SCOPES", str(tmp_path))

    async def exercise():
        async with playwright.async_playwright() as driver:

            async def launch(**options):
                return await driver.chromium.launch(executable_path=str(tmp_path / "missing-browser"), **options)

            with pytest.raises(playwright.Error, match="executable doesn't exist"):
                await launch_chromium(SimpleNamespace(chromium=SimpleNamespace(launch=launch)))
            close_admission(tmp_path, time.monotonic() + 2)

    asyncio.run(exercise())


def test_public_demo_preparation_and_recovery(tmp_path):
    if not PYTHON.is_file():
        pytest.skip("Install the isolated evaluator as documented in examples/webarena_verified")
    example = PROJECT / "examples/webarena_verified/experiment.yaml"
    reference = yaml.safe_load(example.read_bytes())["evaluation"]["benchmark"]
    cls = resolve_type(reference)
    config = cls.resolve_config(reference["config"], base_dir=example.parent)
    assert config["task_ids"] == [107]
    prepared = cls.prepare(config, PreparationContext(tmp_path, "run", "demo", None))
    (task,) = prepared["tasks"]
    assert task["task_id"] == "webarena-verified:107" and task["split"] == "test"
    assert task["public_input"].keys() == {"prompt"}
    assert not prepared["public_artifacts"]
    assert prepared["conditions"]["execution"]["workspace"]["kind"] == "interactive_env"
    assert prepared["conditions"]["execution"]["result"]["kind"] == "env_artifacts"
    context = ScoringContext(prepared, config, directory=tmp_path, run_id="run", root_id="demo")
    create_instance(cls, prepared, context)


@pytest.mark.parametrize("key, expected", [("a" * 64, 1), ("bad-key", 0)])
def test_scrubbed_magento_keys_preserve_official_verdict(tmp_path, key, expected):
    if not PYTHON.is_file():
        pytest.skip("Install the isolated evaluator")
    site = "http://localhost:7780/admin"
    row = deepcopy(SYNTHETIC)
    response = dict(task_type="MUTATE", status="SUCCESS", retrieved_data=None)
    row["eval"][0]["expected"] = response
    row["eval"][1]["expected"] = dict(
        url="^__SHOPPING_ADMIN__/save/key/[0-9a-f]{64}/?$",
        headers={"referer": "^__SHOPPING_ADMIN__/form/key/[0-9a-f]{64}/?$"},
        http_method="POST",
        post_data={"label": "violet"},
    )
    referer_key = "b" * 64
    req = dict(
        url=f"{site}/save/key/{key}/",
        method="POST",
        headers=[dict(name="Referer", value=f"{site}/form/key/{referer_key}/")],
        postData=dict(
            mimeType="multipart/form-data; boundary=abc",
            text='--abc\nContent-Disposition: form-data; name="label"\n\nviolet\n--abc--\n',
        ),
    )
    res = dict(status=200, headers=[], redirectURL=f"{site}/list/key/{referer_key}/")
    raw = dict(log=dict(entries=[dict(request=req, response=res)]))
    path = tmp_path / "network.har"
    path.write_bytes(encode(raw))
    cleaned = clean_har(path, urlsplit(site))
    assert key not in json.dumps(cleaned) and referer_key not in json.dumps(cleaned)

    def grade(har):
        request = dict(task=row, response=response, har=har, site_url=site)
        return asyncio.run(invoke(str(PYTHON), request, timeout=20))

    original = grade(raw)
    assert original["score"] == expected
    assert grade(cleaned) == original


def shopping(request):
    headers = {"content-type": "text/html"}
    if request.raw_headers.get("X-M2-Admin-Auto-Login") == "fake:fixture":
        headers["Set-Cookie"] = "admin=fixture-only; Path=/"
    elif "admin=fixture-only" not in request.raw_headers.get("cookie", ""):
        return dict(status=403, headers=headers, body_text="Access denied")
    if request.path == "/admin/save":
        headers = {"Set-Cookie": "mage-messages=saved; Path=/", "Content-Type": "application/json"}
        return dict(status=200, headers=headers, body_json=dict(result="saved", token="response-secret"))
    html = "<p>violet</p>"
    if request.path == "/admin":
        html = """<a href="/admin/form">Open</a>
        <input aria-label="Label" id="label"><div data-bind="click: save" onclick="if(confirm('Save?'))
        fetch('/admin/save',{method:'POST',headers:{'Content-Type':'application/json'},
        body:JSON.stringify({label:document.querySelector('#label').value,form_key:'request-secret'})})">Save</div>"""
    return dict(status=200, headers=headers, body_text=html)


def run_target(tmp_path, monkeypatch, task, prepared, actions, *, rate_limit_after_write=False):
    source = materialize_benchmark(tmp_path / "candidate", profile="resources")
    delegated = actions[0][0] == "delegate"
    if delegated:
        # A candidate fixture, not a target.seed overlay (which only accepts prompts and skills).
        config = source / "agent.yaml"
        agent = yaml.safe_load(config.read_bytes())
        agent["sub_agents"] = ["operator"]
        config.write_text(yaml.safe_dump(agent), encoding="utf-8")
        (source / "sub_agents").mkdir()
        (source / "sub_agents/operator.md").write_text(
            "---\nname: operator\ndescription: Operate the browser\ntools: [browser]\nmax_turns: 2\n---\n"
            "Read the label and return it to the caller.",
            encoding="utf-8",
        )
    store = SnapshotStore(tmp_path, FileRules(lambda _: True, "test"))
    paths = [p.relative_to(source).as_posix() for p in source.rglob("*") if p.is_file()]
    snapshot = store.capture(source, paths)

    def reply(response):
        turn = len(requests) - 1 - int(rate_limit_after_write and len(requests) > 3)
        if turn >= len(actions):
            return
        if actions[turn] is None:
            response["choices"][0]["message"]["content"] = "Observed label: violet"
            return
        name, arguments = actions[turn]
        call = dict(id=f"call-{turn}", type="function", function=dict(name=name, arguments=json.dumps(arguments)))
        response["choices"][0].update(
            message=dict(role="assistant", content=None, tool_calls=[call]), finish_reason="tool_calls"
        )

    with provider(transform=reply, failure_at=3 if rate_limit_after_write else None, failure_status=429) as (
        llm,
        requests,
    ):
        monkeypatch.setenv("OPENAI_API_KEY", llm["api_key"])
        monkeypatch.setenv("OPENAI_BASE_URL", llm["base_url"])
        monkeypatch.setenv("MODEL_NAME", llm["model_name"])
        target = LocalTarget.from_runtime(
            dict(backend="liteagent", max_turns=6, timeout=50, max_tokens=512),
            dict(directory=tmp_path, run_id="run", conditions=prepared["conditions"]["execution"]),
        )
        result = target.execute(snapshot.snapshot_id, task, timeout=50)
    assert len(requests) == len(actions) + 1 + int(rate_limit_after_write)
    if rate_limit_after_write:
        assert requests[2] == requests[3]
        assert result["output"]["recovered_gateway_rate_limit"]
        assert result["output"]["usage"]["missing_usage_calls"] == 1
    if delegated:
        assert {item["function"]["name"] for item in requests[1]["tools"]} == {"browser"}
        assert "violet" in requests[2]["messages"][-1]["content"]
        assert "Observed label: violet" in requests[3]["messages"][-1]["content"]
        assert "/admin/form" in requests[4]["messages"][-1]["content"]
    assert "fixture-only" not in json.dumps(requests)
    assert "NetworkEventEvaluator" not in json.dumps(requests)
    return dict(
        result,
        snapshot_id=snapshot.snapshot_id,
        task_id=task.task_id,
        content_id=task.content_id,
        repetition=0,
        payload=None,
    )


@pytest.mark.parametrize(
    "scenario",
    [
        "success",
        "delegated",
        "wrong-answer",
        "missing-event",
        "reset-error",
        "no-submit",
        "mutate",
        "mutate-429",
        "navigate",
    ],
)
def test_browser_and_official_grading(tmp_path, monkeypatch, scenario):
    rate_limit_after_write = scenario == "mutate-429"
    if rate_limit_after_write:
        scenario = "mutate"
    pytest.importorskip("playwright")
    if not PYTHON.is_file():
        pytest.skip("Install the isolated evaluator as documented in examples/webarena_verified")
    resets = []

    def restore(request):
        resets.append((request.method, request.path, request.body))
        return dict(status=200, body_json=dict(success=scenario != "reset-error", site_url=site_url))

    with dynamic_replay_server(shopping) as site, dynamic_replay_server(restore) as control:
        site_url = site.root_url + "/admin"
        auth = tmp_path / "auth"
        auth.write_text("fake:fixture", encoding="utf-8")
        cls = resolve_type({"use": "webarena_verified"})
        config = cls.resolve_config(
            dict(
                task_ids=[90001],
                site_url=site_url,
                reset_url=control.root_url + "/reset",
                auth_file=str(auth),
                webarena_python=str(PYTHON),
            ),
            base_dir=tmp_path,
        )
        writer = PreparationContext(tmp_path, "run", "fixture", None)
        row = deepcopy(SYNTHETIC)
        if scenario in ("mutate", "navigate"):
            row["intent"] = "Save the label violet." if scenario == "mutate" else "Go to the form."
            row["eval"][0]["expected"] = dict(task_type=scenario.upper(), status="SUCCESS", retrieved_data=None)
            if scenario == "mutate":
                row["eval"][1]["expected"] = dict(
                    url="__SHOPPING_ADMIN__/save",
                    http_method="POST",
                    post_data={"label": "violet"},
                    response_content={"result": "saved"},
                    response_cookies={"mage-messages": "saved"},
                )
        ref = writer.write_bytes("private/synthetic.json", encode([row]))
        prepared = preparation(config, [row], ref)
        task = Task(**prepared["tasks"][0])
        actions = [] if scenario == "missing-event" else [("browser", dict(action="click", element=0))]
        if scenario == "delegated":
            delegate = ("delegate", dict(name="operator", task="Click element 0 and report the label."))
            actions = [delegate, *actions, None, ("browser", dict(action="observe"))]
        if scenario == "mutate":
            actions = [
                ("browser", dict(action="fill", element=1, value="violet")),
                ("browser", dict(action="click_confirm", element=2)),
            ]
        if scenario != "no-submit":
            actions.append(
                (
                    "submit",
                    dict(ANSWER, retrieved_data=["orange"])
                    if scenario == "wrong-answer"
                    else row["eval"][0]["expected"],
                )
            )
        if scenario == "reset-error":
            monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))
            with pytest.raises(ExecutionUncertain, match="reset readiness unknown"):
                run_target(tmp_path, monkeypatch, task, prepared, actions)
            assert len(list(tmp_path.glob("*.pending"))) == 1
            assert not site.requests
            return
        result = run_target(
            tmp_path, monkeypatch, task, prepared, actions, rate_limit_after_write=rate_limit_after_write
        )
        if rate_limit_after_write:
            assert sum(request["path"] == "/admin/save" for request in site.requests) == 1
        assert resets == [("POST", "/reset", {"site_url": site_url})]
    context = ScoringContext(prepared, config, directory=tmp_path, run_id="run", root_id="fixture")
    raw = context.read_execution_artifact(result, ARTIFACT)
    assert b"fixture-only" not in raw and b"fake:fixture" not in raw
    assert b"request-secret" not in raw and b"response-secret" not in raw
    assert json.loads(raw)["termination"] == ("ended" if scenario == "no-submit" else "submitted")
    grader = create_instance(cls, prepared, context)
    monkeypatch.setenv("CORSI_EXECUTION_ID", "grade")
    score = grader.grade(task, result, timeout=20)
    assert score["scores"] == {"success": int(scenario in ("success", "delegated", "mutate", "navigate"))}
    evidence = json.loads((tmp_path / score["artifacts"][0]["path"]).read_bytes())
    checks = evidence["report"]["checks"]
    assert checks[1] == ("failure" if scenario == "missing-event" else "success")
    assert checks[0] == ("failure" if scenario in ("wrong-answer", "no-submit") else "success")
    with pytest.raises(AdapterError):
        grader.grade(task, dict(result, snapshot_id="swapped"), timeout=10)
    path = tmp_path / result["result_artifacts"][ARTIFACT]["path"]
    path.write_bytes(b"{}")
    with pytest.raises(AdapterError):
        grader.grade(task, result, timeout=10)


def test_site_exclusion_and_control_channel(tmp_path):
    pytest.importorskip("playwright")
    auth = tmp_path / "auth"
    auth.write_text("fake:fixture", encoding="utf-8")

    async def exercise(settings):
        start = dict(start_url=settings["site_url"])
        task = Task("fixture", "synthetic", "test", {}, execution_input={"environment": start})
        settings["task_digests"] = {task.task_id: task_digest(task)}
        async with AsyncExitStack() as stack:
            owner = BrowserEnvironment(settings, "first")
            contender = BrowserEnvironment(settings, "second")
            stack.push_async_callback(owner.close)
            stack.push_async_callback(contender.close)
            keywords = dict(snapshot_id="a", working_dir=tmp_path, deadline=time.time() + 45)
            handle = await owner.start(task, start, **keywords)
            with pytest.raises(Timeout):
                await contender.start(task, start, **keywords)
            endpoint = handle.endpoint
            async with httpx.AsyncClient(trust_env=False) as client:
                call = dict(name="browser", arguments=dict(action="observe"))
                assert (await client.post(endpoint.url, json=call)).status_code == 401
                client.headers["Authorization"] = f"Bearer {endpoint.token}"
                assert (await client.post(endpoint.url + "/other", json=call)).status_code == 404
                assert (await client.post(endpoint.url, content=b"x" * 65536)).status_code == 413
                assert (await client.post(endpoint.url, content=b"{")).status_code == 400
                assert (await client.post(endpoint.url, json={"name": "reset", "arguments": {}})).status_code == 400
                output = await client.post(endpoint.url, json=call)
                assert json.loads(output.json()["output"])["actions_left"] == 0
                assert "limit" in (await client.post(endpoint.url, json=call)).json()["output"]
                await client.post(endpoint.url, json=dict(name="submit", arguments=ANSWER))
                ref = await owner.finish(task, snapshot_id="a", archive_dir=tmp_path, deadline=time.time() + 10)
                episode = json.loads((tmp_path / ref["path"]).read_bytes())
                assert episode["termination"] == "submitted" and episode["response"] == ANSWER
                assert (await client.post(endpoint.url, json=call)).status_code == 409
            # An incomplete request must not outlive the owner or hold the site lock.
            port = httpx.URL(endpoint.url).port
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            try:
                async with asyncio.timeout(1):
                    while not owner.clients:
                        await asyncio.sleep(0)
                writer.write(b"POST /call HTTP/1.1\r\n")
                await writer.drain()
                await asyncio.wait_for(owner.close(), timeout=3)
                assert not owner.clients
                # A socket with an unread partial request can close by reset or EOF.
                with suppress(ConnectionResetError):
                    assert not await asyncio.wait_for(reader.read(), timeout=1)
            finally:
                writer.close()
                with suppress(ConnectionResetError):
                    await writer.wait_closed()
            await contender.start(task, start, **keywords)

    def restore(request):
        return dict(status=200, body_json=dict(request.body, success=True, ready=True))

    with dynamic_replay_server(shopping) as site, dynamic_replay_server(restore) as control:
        asyncio.run(
            exercise(
                dict(
                    site_url=site.root_url + "/admin",
                    reset_url=control.root_url + "/reset",
                    auth_file=str(auth),
                    max_steps=1,
                    reset_snapshot="clean",
                    reset_after=True,
                )
            )
        )
        assert len(control.requests) == 4
        assert len({row["body"]["request_id"] for row in control.requests}) == 4
        assert all(row["body"]["snapshot_id"] == "clean" for row in control.requests)


@pytest.mark.parametrize(
    "case",
    [
        "loading",
        "admin-loading",
        "stuck-mask",
        "form-after-click",
        "grid-after-click",
        "viewport",
        "paged",
        "controls",
        "actions",
        "popup",
    ],
)
def test_capture_page_and_interaction_boundaries(tmp_path, case, monkeypatch):
    _run_capture_boundary_case(tmp_path, case, monkeypatch)


@pytest.mark.parametrize(
    "case",
    [
        "blocked",
        "late",
        "poll",
        "redirect",
        "foreign-redirect",
        "pending",
        "submit-post",
        "limit-post",
        "bad-submit",
        "scope",
    ],
)
def test_capture_network_and_lifecycle_boundaries(tmp_path, case, monkeypatch):
    _run_capture_boundary_case(tmp_path, case, monkeypatch)


def _run_capture_boundary_case(tmp_path, case, monkeypatch):
    pytest.importorskip("playwright")
    login = "fake:fixture"
    auth = tmp_path / "auth"
    auth.write_text(login, encoding="utf-8")

    def restore(request):
        return dict(status=200, body_json=dict(success=True, site_url=request.body["site_url"]))

    def respond(request):
        if case == "foreign-redirect":
            return dict(status=302, headers={"Location": control.root_url + "/admin/"}, body_text="")
        if case == "redirect" and request.path == "/admin":
            return dict(status=301, headers={"Location": "/admin/"}, body_text="")
        result = shopping(request)
        if request.path == "/late":
            return dict(status=500, body_text="after submit")
        if request.path == "/slow":
            time.sleep(1.5)
        if request.path == "/admin":
            html = {
                "loading": '<div class="loading-mask" style="position:fixed;inset:0;z-index:9"></div>'
                '<script>addEventListener("load", () => setTimeout(() => document.querySelector(".loading-mask").remove(), 650))</script>',
                "admin-loading": '<div class="admin__form-loading-mask" style="position:fixed;inset:0;z-index:9"></div>'
                '<script>addEventListener("load", () => setTimeout(() => document.querySelector(".admin__form-loading-mask").remove(), 650))</script>',
                "stuck-mask": '<div class="loading-mask" style="position:fixed;inset:0;z-index:9">Loading</div>',
                "blocked": f'<img src="{control.root_url}/offsite"><script src="/bundle.js"></script><img src="/A.PNG">',
                "controls": '<li role="option">Pick</li><svg width="110" height="50"><a href="/link"><rect width="90" height="40"/></a></svg>',
                "actions": '<input type="radio" checked><input type="checkbox"><input type="number">'
                f'<a href="{control.root_url}/offsite">Outside</a><input type="text">',
                "popup": '<a target="_blank" href="/popup">New</a><button onclick="window.open(\'/popup\')">Open</button>'
                '<a target="_BLANK" href="/popup">Other</a>',
                "limit-post": """<button onclick="fetch('/allowed',{method:'POST',body:'ok'})">Write</button>""",
                "poll": "<script>setInterval(() => fetch('/poll'), 120)</script>",
                "late": "<script>setTimeout(() => fetch('/late'), 800)</script>",
                "pending": "<script>fetch('/slow')</script>",
                "paged": '<button style="width:20px;height:20px">N</button>' * 160,
                "viewport": '<button style="position:absolute;left:-900px">off</button>' * 160,
            }
            if case in ("form-after-click", "grid-after-click"):
                mask = "admin__form-loading-mask" if case == "form-after-click" else "admin__data-grid-loading-mask"
                html[case] = f"""
                    <div class="{mask}" hidden style="position:fixed;inset:0;z-index:9">Loading</div>
                    <script>
                    addEventListener("click", () => {{
                        const overlay = document.querySelector(".{mask}");
                        overlay.hidden = false;
                        setTimeout(() => {{
                            overlay.hidden = true;
                            document.querySelector("button").textContent = "Saved";
                        }}, 900);
                    }});
                    </script>"""
            result["body_text"] = html.get(case, "") + "<button>Save</button>"
        return result

    async def exercise(url):
        start = dict(start_url=url)
        task = Task("fixture", "synthetic", "test", {}, execution_input={"environment": start})
        settings = dict(
            site_url=url,
            reset_url=control.root_url + "/reset",
            auth_file=str(auth),
            task_digests={task.task_id: task_digest(task)},
            max_steps=1 if case == "limit-post" else 8,
        )
        if case == "scope":
            from corsi.substrate.process.process_scope import records

            scopes = tmp_path / "scopes"
            scopes.mkdir()
            monkeypatch.setenv("CORSI_EXECUTION_SCOPES", str(scopes))
        env = BrowserEnvironment(settings, "run")
        try:
            handle = await env.start(task, start, snapshot_id="a", working_dir=tmp_path, deadline=time.time() + 30)
            if case in ("loading", "admin-loading", "stuck-mask"):
                initial = json.loads(handle.prompt_addon.split("Initial state:\n", 1)[1])
                if case != "stuck-mask":
                    assert [el["label"] for el in initial["elements"]] == ["Save"]
                else:
                    assert "Loading" in initial["text"] and initial["total_controls"] == 0
            if case == "scope":
                assert any(item["source"] == "webarena-chromium" for item in records(scopes))
            if case == "controls":
                elements = json.loads(await env.episode.observe())["elements"]
                assert elements[0]["label"] == "Pick"
                assert elements[1]["href"].endswith("/link")
            if case in ("submit-post", "limit-post"):
                # Place a deterministic late write inside the freeze/close boundary.
                close = env._close_context

                async def interleave():
                    await env.episode.page.evaluate(
                        "() => fetch('/late-write', {method:'POST',body:'late'}).catch(()=>null)"
                    )
                    await close()

                monkeypatch.setattr(env, "_close_context", interleave)
            if case == "paged":
                observation = json.loads(await env.episode.call("browser", dict(action="observe", offset=150)))
                assert observation["total_controls"] == 161
                assert observation["elements"][-1]["label"] == "Save"
            if case == "viewport":
                observation = json.loads(await env.episode.observe())
                assert [item["label"] for item in observation["elements"]] == ["Save"]
            endpoint = handle.endpoint
            async with httpx.AsyncClient(trust_env=False) as client:
                headers = {"Authorization": f"Bearer {endpoint.token}"}

                async def act(action, element, value="x"):
                    data = dict(name="browser", arguments=dict(action=action, element=element, value=value))
                    return await client.post(endpoint.url, headers=headers, json=data)

                if case in ("form-after-click", "grid-after-click"):
                    response = await act("click", 0)
                    assert response.status_code == 200
                    state = json.loads(response.json()["output"])
                    assert [item["label"] for item in state["elements"]] == ["Saved"]
                if case == "actions":
                    for action, element in [("uncheck", 0), ("fill", 1), ("fill", 2)]:
                        assert (await act(action, element)).status_code == 400
                    assert (await act("click", 3)).status_code in (200, 400)
                    assert (await act("fill", 4)).status_code == 200
                    assert not env.episode.failed
                if case == "popup":
                    for element in (0, 1, 2):
                        assert (await act("click", element)).status_code in (200, 400)
                    assert env.context.pages == [env.episode.page]
                if case == "limit-post":
                    assert (await act("click", 0)).status_code == 200
                if case == "bad-submit":
                    for extra in ('"status":"SUCCESS"', '"retrieved_data":[NaN]', '"error_details":42'):
                        body = '{"name":"submit","arguments":{"task_type":"RETRIEVE","status":"SUCCESS",' + extra + "}}"
                        assert (await client.post(endpoint.url, headers=headers, content=body)).status_code == 400
                        assert env.episode.termination is None
                call = dict(name="submit", arguments=ANSWER)
                assert (await client.post(endpoint.url, headers=headers, json=call)).status_code == 200
                if case == "late":
                    await asyncio.sleep(1.1)
                duplicate = dict(name="submit", arguments=dict(ANSWER, retrieved_data=[]))
                await client.post(endpoint.url, headers=headers, json=duplicate)
            ref = await env.finish(task, snapshot_id="a", archive_dir=tmp_path, deadline=time.time() + 2)
            record = json.loads((tmp_path / ref["path"]).read_bytes())
            assert record["response"] == ANSWER
            assert login.encode() not in env.har_path.read_bytes()
            entries = record["har"]["log"]["entries"]
            assert not any(entry.get("_apiRequest") for entry in entries)
            assert not any(
                e["request"]["url"].endswith(("/late", "/bundle.js", "/A.PNG", "/late-write", "/popup"))
                for e in entries
            )
            assert not any(request["path"] in ("/late", "/late-write", "/popup") for request in site.requests)
            if case == "limit-post":
                assert sum(e["request"]["url"].endswith("/allowed") for e in entries) == 1
            assert not any(request["path"] == "/offsite" for request in control.requests)
        finally:
            await env.close()
        if case == "scope":
            assert all(item["confirmed_empty"] for item in records(scopes))

    with dynamic_replay_server(respond) as site, dynamic_replay_server(restore) as control:
        if case == "foreign-redirect":
            with pytest.raises(RuntimeError, match="outside the site"):
                asyncio.run(exercise(site.root_url + "/admin"))
            assert [request["path"] for request in control.requests] == ["/reset"]
        else:
            asyncio.run(exercise(site.root_url + "/admin"))


@pytest.mark.parametrize("failures", [0, 1])
def test_public_demo_evaluate_and_resume_on_loopback(tmp_path, failures):
    import os
    import subprocess
    import sys

    from examples.webarena_verified.verdicts import verdicts

    pytest.importorskip("playwright")
    if not PYTHON.is_file():
        pytest.skip("Install the isolated evaluator")
    example = PROJECT / "examples/webarena_verified/experiment.yaml"
    config = yaml.safe_load(example.read_bytes())
    settings = config["evaluation"]["benchmark"]["config"]
    assert settings["task_ids"] == [107]
    root = tmp_path.resolve()
    output = root / "evaluation"
    auth = root / "auth"
    auth.write_text("fake:fixture", encoding="utf-8")

    def restore(request):
        return dict(status=200, body_json=dict(success=True, site_url=request.body["site_url"]))

    with (
        dynamic_replay_server(shopping) as site,
        dynamic_replay_server(restore) as control,
        provider(failures=failures, failure_status=429) as (llm, calls),
    ):
        settings.update(
            site_url=site.root_url + "/admin",
            reset_url=control.root_url + "/reset",
            webarena_python=str(PYTHON),
            auth_file=str(auth),
        )
        recipe = root / "experiment.yaml"
        recipe.write_text(yaml.safe_dump(config), encoding="utf-8")
        environ = dict(
            os.environ,
            OPENAI_BASE_URL=llm["base_url"],
            OPENAI_API_KEY=llm["api_key"],
            MODEL_NAME=llm["model_name"],
            NO_PROXY="127.0.0.1,localhost",
        )
        for args in (["--config", str(recipe), "--offline"], ["--resume"]):  # test-lint: allow-loop
            result = subprocess.run(
                [sys.executable, "-m", "corsi", "evaluate", "--output", str(output), *args],
                cwd=PROJECT,
                env=environ,
                capture_output=True,
                text=True,
                timeout=90,
                check=False,
            )
            assert result.returncode == 0, result.stdout[-1200:] + result.stderr[-1000:]
            assert "observation sink unavailable" not in result.stderr
            observations = output / "run" / "observability" / "events-00000000.jsonl"
            events = [json.loads(line)["kind"] for line in observations.read_text().splitlines()]
            assert events.count("run_entered") == events.count("run_left") > 0
            (summary,) = list(verdicts(output))
            assert summary["judged_mean_score"] == 0 and summary["no_verdict_count"] == 0
            assert summary["complete"] and summary["coverage"] == 1
            assert len(calls) == 1 + failures and calls[0] == calls[-1]
            assert len(control.requests) == 1
