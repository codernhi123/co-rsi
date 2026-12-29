# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Selection, isolation, evidence and terminal-state invariants."""

import asyncio
import json
from copy import deepcopy
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
import yaml

from corsi.adapters.benchmark.binding import resolve_type
from corsi.adapters.benchmark.pinned_data import digest, encode
from corsi.adapters.benchmark.webarena_verified import benchmark, environment, official
from corsi.adapters.benchmark.webarena_verified.benchmark import (
    ARTIFACT,
    WebArenaVerifiedBenchmark,
    check_report,
    identity,
    preparation,
    task_digest,
)
from corsi.adapters.benchmark.webarena_verified.browser import Episode, clean_har
from corsi.adapters.benchmark.webarena_verified.environment import BrowserEnvironment
from corsi.application.experiment import ExperimentError, load_experiment
from corsi.contracts.benchmark import AdapterError, Task
from corsi.contracts.evaluation import ExecutionUncertain
from corsi.kernel.evaluation.outcomes import verdict_summary_from_items
from corsi.substrate.preparation import PreparationContext, ScoringContext
from corsi.substrate.storage.archive import Archive
from tests.support.paths import PROJECT

EXAMPLE = PROJECT / "examples/webarena_verified/experiment.yaml"
ROW = dict(
    task_id=90001,
    intent="Open page",
    revision=1,
    start_urls=["__SHOPPING_ADMIN__"],
    sites=["shopping_admin"],
    eval=[{"expected": "private-only"}],
)


def example():
    return yaml.safe_load(EXAMPLE.read_bytes())["evaluation"]["benchmark"]


def test_timeout_budget_includes_explicit_tasks_and_repetitions():
    example_config = load_experiment(EXAMPLE)["config"]
    assert example_config["evaluation"]["total_timeout"] >= 960 + 60
    config = yaml.safe_load(EXAMPLE.read_bytes())
    config["evaluation"]["benchmark"]["config"]["task_ids"] = [90001, 90002, 90003]
    config["evaluation"]["repetitions"] = 2
    config["evaluation"].pop("total_timeout", None)
    config["loop"].pop("stage_timeout", None)
    loaded = load_experiment(EXAMPLE, content=yaml.safe_dump(config).encode())["config"]
    assert loaded["evaluation"]["total_timeout"] == loaded["loop"]["stage_timeout"] == 6 * 1020 + 60
    config["evaluation"]["total_timeout"] = 55
    assert (
        load_experiment(EXAMPLE, content=yaml.safe_dump(config).encode())["config"]["evaluation"]["total_timeout"] == 55
    )


def test_interactive_recipe_uses_standard_host_target(tmp_path):
    load_experiment(EXAMPLE)
    config = yaml.safe_load(EXAMPLE.read_bytes())
    config["target"]["runtime"]["container_image"] = "python:3.12"
    path = tmp_path / "experiment.yaml"
    path.write_text(yaml.safe_dump(config), encoding="utf-8")
    with pytest.raises(ExperimentError, match="host execution"):
        load_experiment(path)


def test_swapped_task_fails_before_browser_or_reset(tmp_path):
    start = {"start_url": "http://localhost/admin"}
    task = Task("fixture", "synthetic", "test", {}, execution_input={"environment": start})
    settings = dict(site_url=start["start_url"], task_digests={task.task_id: task_digest(task)})
    env = BrowserEnvironment(settings, "run")
    other = Task(**dict(task.to_record(), public_input={"prompt": "Different instruction"}))
    options = dict(snapshot_id="candidate", working_dir=tmp_path, deadline=float("inf"))
    with pytest.raises(ValueError, match="identity mismatch"):
        asyncio.run(env.start(other, start, **options))
    with pytest.raises(ValueError, match="environment mismatch"):
        asyncio.run(env.start(task, {"start_url": "http://localhost/admin/other"}, **options))


def test_registered_example_and_recovery(tmp_path):
    reference = example()
    cls = resolve_type(reference)
    assert cls is WebArenaVerifiedBenchmark
    config = cls.resolve_config(reference["config"], base_dir=EXAMPLE.parent)
    assert config["webarena_python"] == str(PROJECT / ".venvs/webarena/bin/python")
    assert config["task_ids"] == [107]
    config["task_ids"] = [90001]
    writer = PreparationContext(tmp_path, "run", "prepare", None)
    ref = writer.write_bytes("private/tasks.json", encode([ROW]))
    prepared = preparation(config, [ROW], ref)
    prepared["conditions"]["grading_metering"] = dict(mode="none", no_model=True)
    assert not prepared["public_artifacts"]
    assert "private-only" not in json.dumps(prepared)
    assert prepared["tasks"][0]["split"] == "test"
    context = ScoringContext(prepared, config, directory=tmp_path, run_id="run", root_id="root")
    cls.create(prepared, context)
    changed = deepcopy(prepared)
    changed["conditions"]["execution"]["workspace"]["config"]["max_steps"] += 1
    with pytest.raises(ValueError, match="conditions"):
        cls.create(changed, context)
    (tmp_path / ref["path"]).write_bytes(b"[]")
    with pytest.raises(ValueError, match="digest"):
        cls.create(prepared, context)


@pytest.mark.parametrize(
    "values",
    [
        {"task_ids": []},
        {"task_ids": [1, 1]},
        {"task_ids": [True]},
        {"max_steps": 0},
        {"reset_after": 1},
        {"reset_after": "true"},
        {"site_url": "http://user:secret@localhost/admin"},
        {"site_url": "file:///admin"},
        {"reset_url": "http://localhost:7780/reset"},
        {"counts": {"train": 1}},
    ],
)
def test_invalid_configuration(values):
    with pytest.raises(ValueError):
        WebArenaVerifiedBenchmark.resolve_config(dict(example()["config"], **values), base_dir=PROJECT)


def test_allowlist_checked_before_reading_and_only_admin(tmp_path):
    dataset = tmp_path / "fixture.json"
    with pytest.raises(ValueError, match="reserved"):
        official.select_tasks(dataset, [90002], [90001], "unused")
    dataset.write_bytes(encode([ROW, dict(ROW, task_id=90002, sites=["shopping_admin", "map"])]))
    checksum = digest(dataset.read_bytes())
    assert official.select_tasks(dataset, [90001], [90001], checksum) == [ROW]
    with pytest.raises(ValueError, match="changed"):
        official.select_tasks(dataset, [90001], [90001], "other")
    with pytest.raises(ValueError, match="unsupported"):
        official.select_tasks(dataset, [90002], [90002], checksum)
    with pytest.raises(ValueError, match="Unknown"):
        official.select_tasks(dataset, [99999], [99999], checksum)


def test_terminal_state_is_immutable():
    async def exercise():
        episode = Episode(None, None, 1)
        answer = dict(task_type="NAVIGATE", status="SUCCESS")
        await episode.call("submit", answer)
        await episode.call("submit", dict(answer, status="UNKNOWN_ERROR"))
        await episode.call("browser", {"action": "click"})
        assert episode.response == answer and episode.remaining == 1
        limited = Episode(None, None, 1)
        with pytest.raises(ValueError):
            await limited.call("browser", {"action": "unknown"})
        await limited.call("submit", answer)
        assert limited.termination == "submitted" and limited.response == answer

    asyncio.run(exercise())


@pytest.mark.parametrize("timeout", [0, 60])
def test_grading_timeout_only_retries_offline_grading(tmp_path, monkeypatch, timeout):
    entry = dict(request=dict(url=example()["config"]["site_url"], method="GET"), response=dict(status=200))
    grader, task, result = grading_case(tmp_path, [entry])
    calls = []

    async def expire(*args, **kwargs):
        calls.append(kwargs["timeout"])
        raise TimeoutError("synthetic process timeout")

    monkeypatch.setattr("corsi.adapters.benchmark.webarena_verified.benchmark.ProcessRun.execute", expire)
    with pytest.raises(AdapterError, match="grading") as failure:
        grader.grade(task, result, timeout=timeout)
    error = failure.value
    assert not error.fatal
    assert error.retryable is (timeout > 0) and error.cancelled is (timeout <= 0)
    if timeout:
        assert isinstance(error.__cause__, TimeoutError)
        assert len(calls) == 1 and 0 < calls[0] <= timeout - 6
    else:
        assert not calls


def test_expired_worker_deadline_cancels_grading(tmp_path, monkeypatch):
    entry = dict(request=dict(url=example()["config"]["site_url"], method="GET"), response=dict(status=200))
    grader, task, result = grading_case(tmp_path, [entry])
    monkeypatch.setenv("CORSI_EXECUTION_DEADLINE", "1")
    with pytest.raises(AdapterError, match="deadline") as failure:
        grader.grade(task, result, timeout=60)
    error = failure.value
    assert error.cancelled and not error.retryable and not error.fatal


@pytest.mark.parametrize("worker_expired", [False, True])
def test_grading_evidence_read_exceeds_call_budget(tmp_path, monkeypatch, worker_expired):
    entry = dict(request=dict(url=example()["config"]["site_url"], method="GET"), response=dict(status=200))
    grader, task, result = grading_case(tmp_path, [entry])
    ticks = iter([0.0, 1.1])
    monkeypatch.setattr(benchmark, "time", SimpleNamespace(monotonic=ticks.__next__, time=lambda: 10.0))
    monkeypatch.setenv("CORSI_EXECUTION_DEADLINE", "9" if worker_expired else "60")
    with pytest.raises(AdapterError, match="grading") as failure:
        grader.grade(task, result, timeout=1)
    error = failure.value
    assert not error.fatal
    assert error.cancelled is worker_expired and error.retryable is not worker_expired


def test_uncertain_grader_cleanup_is_never_retried(tmp_path, monkeypatch):
    entry = dict(request=dict(url=example()["config"]["site_url"], method="GET"), response=dict(status=200))
    grader, task, result = grading_case(tmp_path, [entry])

    async def uncertain(*args, **kwargs):
        raise ExecutionUncertain("unconfirmed")

    monkeypatch.setattr("corsi.adapters.benchmark.webarena_verified.benchmark.ProcessRun.execute", uncertain)
    with pytest.raises(ExecutionUncertain, match="unconfirmed"):
        grader.grade(task, result, timeout=1)


def test_credential_scrubbing(tmp_path):
    path = tmp_path / "network.har"
    req = dict(
        method="GET",
        url="http://localhost/admin",
        headers=[dict(name="Cookie", value="private"), dict(name="x-m2-admin-auto-login", value="private")],
    )
    res = dict(
        status=200,
        headers=[dict(name="Set-Cookie", value="private")],
        cookies=[dict(name="admin", value="private"), dict(name="mage-messages", value="ok")],
    )
    path.write_bytes(encode(dict(log=dict(entries=[dict(request=req, response=res)]))))
    trace = clean_har(path, urlsplit(req["url"]))
    assert "private" not in json.dumps(trace)
    assert trace["log"]["entries"][0]["response"]["cookies"] == [dict(name="mage-messages", value="ok")]


@pytest.mark.parametrize(
    "mime, body",
    [
        ("application/json", '{"label":"violet","nested":[{"access_token":"private"}]}'),
        ("application/x-www-form-urlencoded", "login%5Bpassword%5D=private&form_key=private&label=violet"),
        (
            "multipart/form-data; boundary=abc",
            '--abc\r\nContent-Disposition: form-data; name="form_key"\r\n\r\nprivate\r\n'
            '--abc\r\nContent-Disposition: form-data; name="label"\r\n\r\nviolet\r\n--abc--\r\n',
        ),
        (
            "multipart/form-data; boundary=abc",
            '--abc\r\nContent-Type: text/plain; name="safe.txt"\r\n'
            'Content-Disposition: form-data; name="form_key"\r\n\r\nprivate\r\n'
            '--abc\r\nContent-Disposition: form-data; name="label"\r\n\r\nviolet\r\n--abc--\r\n',
        ),
        (
            "multipart/form-data; boundary=abc",
            '--abc\nContent-Type: text/plain; name="note"\n\nprivate\n'
            '--abc\nContent-Disposition: form-data; name="note"; name="password"\n\nprivate\n'
            '--abc\ncontent-disposition: form-data; name="label"\n\nviolet\n--abc--\n',
        ),
    ],
)
def test_har_keeps_business_fields_without_credentials(tmp_path, mime, body):
    path = tmp_path / "network.har"
    url = "http://localhost/admin/save/key/private/?page=2&%74oken=private"
    fields = [dict(name="token", value="private")]
    req = dict(
        method="POST",
        url=url,
        queryString=fields,
        headers=[dict(name="Referer", value=url), dict(name="X-CSRF-Token", value="private")],
        postData=dict(mimeType=mime, text=body, params=fields),
    )
    res = dict(
        status=200,
        headers=[dict(name="Location", value=url)],
        redirectURL=url,
        content=dict(mimeType="application/json; charset=utf-8", text='{"saved":true,"formKey":"private"}'),
    )
    path.write_bytes(encode(dict(log=dict(entries=[dict(request=req, response=res)], pages=[dict(title="private")]))))
    trace = clean_har(path, urlsplit(url))
    assert "private" not in json.dumps(trace)
    entry = trace["log"]["entries"][0]
    assert "violet" in entry["request"]["postData"]["text"]
    assert "page=2" in entry["request"]["url"] and "page=2" in entry["response"]["redirectURL"]
    assert json.loads(entry["response"]["content"]["text"])["saved"] is True


@pytest.mark.parametrize(
    "body",
    [
        None,
        dict(mimeType=None, text="private"),
        dict(mimeType="application/json", text=None),
        dict(mimeType="application/json", text='"private"'),
        dict(mimeType="application/json", text='["private"]'),
    ],
)
def test_har_omits_unusable_bodies(tmp_path, body):
    url = "http://localhost/admin"
    req = dict(url=url, method="POST", headers=[], postData=body)
    res = dict(status=200, content=body)
    path = tmp_path / "network.har"
    path.write_bytes(encode(dict(log=dict(entries=[dict(request=req, response=res)]))))
    entry = clean_har(path, urlsplit(url))["log"]["entries"][0]
    assert not entry["request"]["postData"] and not entry["response"]["content"]


def grading_case(tmp_path, entries):
    cls = WebArenaVerifiedBenchmark
    config = dict(example()["config"], task_ids=[90001])
    writer = PreparationContext(tmp_path, "run", "prepare", None)
    ref = writer.write_bytes("private/tasks.json", encode([ROW]))
    prepared = preparation(config, [ROW], ref)
    task = Task(**prepared["tasks"][0])
    context = ScoringContext(prepared, config, directory=tmp_path, run_id="run", root_id="root")
    grader = cls.create(prepared, context)
    episode = dict(
        identity=identity(task, "root", grader.settings),
        termination="ended",
        response=None,
        har=dict(log=dict(entries=entries)),
    )
    artifact = Archive(tmp_path, "run").write_artifact("target-outputs/episode.json", encode(episode))
    result = dict(
        status="completed",
        task_id=task.task_id,
        content_id=task.content_id,
        snapshot_id="root",
        repetition=0,
        artifacts=[artifact],
        result_artifacts={ARTIFACT: artifact},
    )
    return grader, task, result


@pytest.mark.parametrize(
    "entries", [[], [{}], [{"request": {"url": "http://other/", "method": "GET"}, "response": {"status": 200}}]]
)
def test_invalid_trace_has_no_verdict(tmp_path, entries):
    grader, task, result = grading_case(tmp_path, entries)
    with pytest.raises(AdapterError) as failure:
        grader.grade(task, result, timeout=1)
    assert failure.value.fatal
    assert isinstance(failure.value.__cause__, (KeyError, ValueError))


def _official_failure_report():
    return dict(
        task_id=90001,
        revision=1,
        version=official.VERSION,
        evaluator=official.EVALUATOR_SHA,
        score=0,
        status="failure",
        checks=["failure"],
    )


def test_official_error_and_scored_failure_are_distinct():
    report = _official_failure_report()
    assert check_report(ROW, report) == 0
    summary = verdict_summary_from_items(
        [
            dict(task_id="a", status="graded", scores={"success": 0}),
            dict(task_id="b", status="error", scores={"success": 0}),
        ],
        "success",
    )
    assert summary["no_verdict_count"] == 1 and summary["judged_mean_score"] == 0


@pytest.mark.parametrize(
    "changes",
    [dict(status="error"), dict(checks=["error"]), dict(checks=[]), dict(score=1)],
)
def test_check_report_rejects_invalid_official_report(changes):
    report = _official_failure_report()
    with pytest.raises(ValueError):
        check_report(ROW, dict(report, **changes))


def test_configuration_canonicalizes_origins_and_declares_auth_file(tmp_path):
    config = dict(example()["config"], site_url="http://LOCALHOST:80/admin/")
    options = WebArenaVerifiedBenchmark.resolve_config(config, base_dir=tmp_path)
    assert options["site_url"] == "http://localhost/admin"
    assert {item["field"] for item in WebArenaVerifiedBenchmark.input_resources(options)} == {
        "auth_file",
        "webarena_python",
    }
    with pytest.raises(ValueError, match="independent"):
        WebArenaVerifiedBenchmark.resolve_config(dict(config, reset_url="http://localhost/reset"), base_dir=tmp_path)


def _har_entry(site, method, status, **extra):
    return dict(
        request=dict(url=site.geturl(), method=method, headers=[]),
        response=dict(status=status, headers=[], **extra),
    )


def test_capture_discards_only_cancelled_reads(tmp_path):
    site = urlsplit("http://localhost/admin")
    path = tmp_path / "network.har"
    good = _har_entry(site, "GET", 200)
    path.write_bytes(encode(dict(log=dict(entries=[good, _har_entry(site, "GET", -1, _failureText="net::ERR_ABORTED")]))))
    assert len(clean_har(path, site)["log"]["entries"]) == 1

    blocked = {("POST", site.geturl()): 1}
    rejected = _har_entry(site, "POST", -1, _failureText="net::ERR_BLOCKED_BY_CLIENT.Inspector")
    path.write_bytes(encode(dict(log=dict(entries=[good, rejected]))))
    assert len(clean_har(path, site, blocked)["log"]["entries"]) == 1


@pytest.mark.parametrize(
    "method,status,response_extra,entry_extra",
    [
        ("POST", -1, {}, {}),
        ("GET", -1, {"_failureText": "net::ERR_CONNECTION_REFUSED"}, {}),
        ("GET", 200, {}, {"_apiRequest": True}),
    ],
)
def test_clean_har_rejects_invalid_entries(tmp_path, method, status, response_extra, entry_extra):
    site = urlsplit("http://localhost/admin")
    path = tmp_path / "network.har"
    good = _har_entry(site, "GET", 200)
    item = dict(_har_entry(site, method, status, **response_extra), **entry_extra)
    path.write_bytes(encode(dict(log=dict(entries=[good, item]))))
    with pytest.raises(ValueError):
        clean_har(path, site)


@pytest.mark.parametrize(
    "extra",
    [
        {},
        {"_failureText": "net::ERR_FAILED"},
        {"_failureText": "net::ERR_BLOCKED_BY_CLIENT.Inspector"},
    ],
)
def test_clean_har_rejects_invalid_blocked_responses(tmp_path, extra):
    site = urlsplit("http://localhost/admin")
    path = tmp_path / "network.har"
    good = _har_entry(site, "GET", 200)
    blocked = {("POST", site.geturl()): 1}
    rejected = _har_entry(site, "POST", -1, _failureText="net::ERR_BLOCKED_BY_CLIENT.Inspector")
    invalid = _har_entry(site, "POST", -1, **extra)
    path.write_bytes(encode(dict(log=dict(entries=[good, invalid, rejected]))))
    with pytest.raises(ValueError, match="Invalid browser response"):
        clean_har(path, site, blocked)


def test_navigation_retry_repeats_only_observation(monkeypatch):
    from unittest.mock import AsyncMock

    page = SimpleNamespace(url="http://localhost/admin", wait_for_load_state=AsyncMock())
    error = RuntimeError("Execution context was destroyed, most likely because of a navigation")
    page.evaluate = AsyncMock(side_effect=[error, {"title": "Saved"}])
    episode = Episode(page, urlsplit(page.url), 2, browser_error=RuntimeError)
    action = AsyncMock()
    monkeypatch.setattr(episode, "act", action)
    result = asyncio.run(episode.call("browser", {"action": "click", "element": 1}))
    assert json.loads(result)["title"] == "Saved"
    action.assert_awaited_once()
    assert page.evaluate.await_count == 2
    page.evaluate = AsyncMock(side_effect=RuntimeError("Browser closed"))
    with pytest.raises(RuntimeError, match="Browser closed"):
        asyncio.run(episode.observe())
    page.evaluate.assert_awaited_once()


@pytest.mark.parametrize(
    "failure,steps",
    [
        ("slow-load", 1),
        ("slow-load", 2),
        ("second-navigation", 2),
        ("evaluate-timeout", 1),
    ],
)
def test_post_action_navigation_stays_recoverable(failure, steps):
    from unittest.mock import AsyncMock

    async def exercise():
        env = BrowserEnvironment(example()["config"], "mock")
        env.deadline = float("inf")
        page = SimpleNamespace(url=env.site.geturl(), wait_for_load_state=AsyncMock())
        changed = RuntimeError("Execution context was destroyed")
        errors = [changed]
        if failure == "slow-load":
            page.wait_for_load_state.side_effect = TimeoutError("loading")
        elif failure == "second-navigation":
            errors.append(changed)
        else:
            errors = [TimeoutError("document not ready")]
        page.evaluate = AsyncMock(side_effect=[*errors, {"title": "Saved"}])
        env.episode = Episode(page, env.site, steps, browser_error=RuntimeError)
        env.episode.act = AsyncMock()
        data = encode(dict(name="browser", arguments=dict(action="click", element=0)))
        status, result = await env._call(data)
        assert status == 200 and not env.episode.failed
        env.episode.act.assert_awaited_once()
        assert env.episode.remaining == steps - 1
        if steps == 1:
            assert "Only submit" in result["output"]
        else:
            assert "Saved" in await env.episode.call("browser", {"action": "observe"})
        await env.episode.call("submit", dict(task_type="MUTATE", status="SUCCESS"))
        assert env.episode.termination == "submitted"

    asyncio.run(exercise())


@pytest.mark.parametrize("fault", ["foreign", "failed", "disconnected"])
def test_post_action_site_errors_still_fail(fault):
    from unittest.mock import AsyncMock

    page = SimpleNamespace(url="http://localhost/admin", evaluate=AsyncMock(side_effect=RuntimeError("Browser closed")))
    episode = Episode(page, urlsplit(page.url), 1, browser_error=RuntimeError)
    episode.act = AsyncMock()
    if fault == "foreign":
        page.url = "http://other.invalid/admin"
    episode.failed = fault == "failed"
    with pytest.raises(RuntimeError, match="unavailable|closed"):
        asyncio.run(episode.call("browser", {"action": "click"}))


def test_empty_scope_does_not_lock_working_directory(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock

    from corsi.adapters.benchmark.webarena_verified.environment import launch_chromium

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CORSI_EXECUTION_SCOPES", "")
    browser = object()
    driver = SimpleNamespace(chromium=SimpleNamespace(launch=AsyncMock(return_value=browser)))
    assert asyncio.run(launch_chromium(driver)) == (browser, None)
    assert not (tmp_path / "admission.lock").exists()


def test_unconfirmed_launch_preserves_scope_evidence(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock

    from corsi.adapters.benchmark.webarena_verified.environment import launch_chromium

    monkeypatch.setenv("CORSI_EXECUTION_SCOPES", str(tmp_path))
    driver = SimpleNamespace(chromium=SimpleNamespace(launch=AsyncMock(side_effect=RuntimeError("driver lost"))))
    with pytest.raises(ExecutionUncertain):
        asyncio.run(launch_chromium(driver))
    assert len(list(tmp_path.glob("pending-*"))) == 1


@pytest.mark.parametrize("failure", ["cdp", "info", "register", "close"])
def test_unregistered_browser_preserves_scope_evidence(tmp_path, monkeypatch, failure):
    import time
    from unittest.mock import AsyncMock, Mock

    from corsi.substrate.process.process_scope import close_admission, records

    monkeypatch.setenv("CORSI_EXECUTION_SCOPES", str(tmp_path))
    session = SimpleNamespace(send=AsyncMock(return_value={"processInfo": [{"type": "browser", "id": 42}]}))
    browser = SimpleNamespace(new_browser_cdp_session=AsyncMock(return_value=session), close=AsyncMock())
    driver = SimpleNamespace(chromium=SimpleNamespace(launch=AsyncMock(return_value=browser)))
    register = Mock(side_effect=OSError("registration failed"))
    monkeypatch.setattr(environment, "register", register)
    if failure in ("cdp", "close"):
        browser.new_browser_cdp_session.side_effect = RuntimeError("CDP unavailable")
    if failure == "info":
        session.send.side_effect = RuntimeError("process info unavailable")
    if failure == "close":
        browser.close.side_effect = RuntimeError("browser disconnected")

    with pytest.raises(ExecutionUncertain) as error:
        asyncio.run(environment.launch_chromium(driver))
    browser.close.assert_awaited_once()
    assert register.call_count == (1 if failure == "register" else 0)
    assert isinstance(error.value.__cause__, OSError if failure == "register" else RuntimeError)
    (marker,) = tmp_path.glob("pending-*")
    assert json.loads(marker.read_bytes())["source"] == "webarena-chromium"
    assert not records(tmp_path)
    with pytest.raises(ExecutionUncertain, match="unresolved"):
        close_admission(tmp_path, time.monotonic() + 2)


def test_cancelled_close_still_waits_for_resources():
    async def exercise():
        env = BrowserEnvironment({"site_url": "http://localhost/admin"}, "fixture")
        started, release = asyncio.Event(), asyncio.Event()
        finished = []

        async def cleanup():
            started.set()
            await release.wait()
            finished.append(True)

        env.stack.push_async_callback(cleanup)
        closing = asyncio.create_task(env.close())
        await started.wait()
        closing.cancel()
        await asyncio.sleep(0)
        closing.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await closing
        await env.close()
        assert finished == [True]

    asyncio.run(exercise())


@pytest.mark.parametrize("fault", ["timeout", "stale", "not-ready", "wrong-site", "wrong-snapshot", "partial"])
def test_unconfirmed_reset_blocks_replay(tmp_path, monkeypatch, fault):
    import httpx

    from corsi.adapters.benchmark.webarena_verified.environment import reset
    from corsi.contracts.evaluation import ExecutionUncertain

    settings = dict(site_url="http://localhost/admin", reset_url="http://localhost:8080/reset", reset_snapshot="clean")
    pending = tmp_path / "site.pending"
    calls = []

    async def reply(self, url, *, json):
        calls.append(json)
        if fault == "timeout":
            raise httpx.ReadTimeout("delayed")
        receipt = dict(json, success=True, ready=True)
        receipt.update(
            {
                "stale": dict(request_id="previous"),
                "not-ready": dict(ready=False),
                "partial": dict(success=False, ready=False),
                "wrong-site": dict(site_url="http://other/admin"),
                "wrong-snapshot": dict(snapshot_id="dirty"),
            }[fault]
        )
        return httpx.Response(200, json=receipt, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx.AsyncClient, "post", reply)
    with pytest.raises(ExecutionUncertain):
        asyncio.run(reset(settings, 1, pending))
    with pytest.raises(ExecutionUncertain, match="unresolved"):
        asyncio.run(reset(settings, 1, pending))
    assert len(calls) == 1 and pending.read_text() == calls[0]["request_id"]


def test_last_action_timeout_allows_submission(monkeypatch):
    async def slow(_):
        raise TimeoutError("slow")

    async def exercise():
        episode = Episode(None, None, 1)
        monkeypatch.setattr(episode, "act", slow)
        output = await episode.call("browser", {"action": "wait"})
        assert "Only submit" in output
        await episode.call("submit", dict(task_type="NAVIGATE", status="SUCCESS"))
        assert episode.termination == "submitted"

    asyncio.run(exercise())


def test_recording_limit_checked_before_read(tmp_path):
    path = tmp_path / "oversize.har"
    with path.open("wb") as stream:
        stream.truncate(64 * 1024 * 1024 + 1)
    with pytest.raises(ValueError, match="too large"):
        clean_har(path, urlsplit("http://localhost/admin"))


@pytest.mark.parametrize("timeout", [0, -1])
def test_expired_reset_never_sends_or_locks(tmp_path, timeout, monkeypatch):
    import httpx

    from corsi.adapters.benchmark.webarena_verified.environment import reset

    def forbidden(*args, **kwargs):
        pytest.fail("reset dispatched after deadline")

    monkeypatch.setattr(httpx.AsyncClient, "post", forbidden)
    marker = tmp_path / "site.pending"
    with pytest.raises(TimeoutError):
        asyncio.run(reset(example()["config"], timeout, marker))
    assert not marker.exists()


@pytest.mark.parametrize("extra", [dict(unknown=True), dict(error_details=404), dict(retrieved_data=[[float("nan")]])])
def test_invalid_submission_remains_correctable(extra):
    answer = dict(task_type="RETRIEVE", status="SUCCESS", retrieved_data=["ok"])
    episode = Episode(None, None, 0)
    with pytest.raises(ValueError):
        asyncio.run(episode.call("submit", dict(answer, **extra)))
    assert episode.termination is None
    asyncio.run(episode.call("submit", answer))
    answer["retrieved_data"].clear()
    assert episode.response["retrieved_data"] == ["ok"]


@pytest.mark.parametrize("failure", ["browser", "reset"])
def test_release_failure_still_unwinds_stack(monkeypatch, tmp_path, failure):
    env = BrowserEnvironment(example()["config"], "mock")
    env.reset_after = True
    calls = []

    async def close():
        calls.append("browser")
        if failure == "browser":
            raise TimeoutError("close timeout")

    async def reset(*args):
        calls.append("reset")
        raise ExecutionUncertain("reset uncertain")

    async def stop():
        calls.append("driver")

    monkeypatch.setattr(environment, "reset", reset)
    env.stack.callback(calls.append, "unlock")
    env.stack.callback(calls.append, "tempdir")
    env.stack.push_async_callback(environment.bounded_close, stop)
    env.stack.push_async_callback(env._release, SimpleNamespace(close=close), None, tmp_path / ".pending")

    async def exercise():
        for _ in range(2):
            with pytest.raises(ExecutionUncertain, match="cleanup" if failure == "browser" else "reset uncertain"):
                await env.close()

    asyncio.run(exercise())
    expected = ["browser", "reset"] if failure == "reset" else ["browser"]
    assert calls == [*expected, "driver", "tempdir", "unlock"]


def test_cancelled_context_close_is_joined_once():
    async def exercise():
        env = BrowserEnvironment(example()["config"], "mock")
        entered, release = asyncio.Event(), asyncio.Event()
        calls = []

        async def close():
            calls.append("started")
            entered.set()
            await release.wait()
            calls.append("finished")

        env.context = SimpleNamespace(close=close)
        env.stack.push_async_callback(env._close_context)
        first = asyncio.create_task(env._close_context())
        await entered.wait()
        first.cancel()
        second = asyncio.create_task(env.close())
        await asyncio.sleep(0)
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await first
        await second
        assert calls == ["started", "finished"]

    asyncio.run(exercise())


def test_stalled_context_close_is_uncertain(monkeypatch):
    monkeypatch.setattr(environment, "CLOSE_TIMEOUT", 0.02)
    env = BrowserEnvironment(example()["config"], "mock")
    env.context = SimpleNamespace(close=asyncio.Event().wait)
    env.stack.push_async_callback(env._close_context)
    with pytest.raises(ExecutionUncertain):
        asyncio.run(env.close())


def test_verdicts_exposes_no_score_separately(monkeypatch):
    from examples.webarena_verified import verdicts

    summary = dict(
        evaluation_id="e",
        split="test",
        complete=False,
        planned=2,
        valid=1,
        coverage=0.5,
        judged_mean_score=0,
        no_verdict_count=1,
        not_started=0,
    )
    report = dict(recipe=dict(grader="webarena-verified:test"), evaluations=[summary], complete_read=True)
    monkeypatch.setattr(verdicts, "run_directory", lambda root: root)
    monkeypatch.setattr(verdicts, "read_report", lambda root: report)
    monkeypatch.setattr(verdicts, "committed_evaluation", lambda *args: summary)
    assert list(verdicts.verdicts("run")) == [summary]
    monkeypatch.setattr(verdicts, "committed_evaluation", lambda *args: {"valid": 0})
    with pytest.raises(ValueError, match="Incomplete committed"):
        list(verdicts.verdicts("run"))
    monkeypatch.setattr(verdicts, "committed_evaluation", lambda *args: summary)
    report["complete_read"] = False
    with pytest.warns(RuntimeWarning, match="incomplete"):
        assert list(verdicts.verdicts("run")) == [summary]
    report["complete_read"] = True
    monkeypatch.setattr(verdicts, "committed_evaluation", lambda *args: None)
    with pytest.raises(ValueError, match="Missing committed"):
        list(verdicts.verdicts("run"))
