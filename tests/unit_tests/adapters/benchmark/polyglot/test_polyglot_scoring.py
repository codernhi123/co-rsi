import asyncio
import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from corsi.adapters.benchmark.polyglot import container_runner, data, scoring
from corsi.adapters.benchmark.polyglot.benchmark import PolyglotBenchmark
from corsi.contracts.benchmark import AdapterError, Task
from corsi.substrate.preparation import PreparationContext, ScoringContext
from corsi.substrate.process.supervision import ExecutionUncertain

FIXTURE = dict(language="python", files={"s_test.py": "private"}, tests=["s_test.py"], outputs=["s.py"])
FILES = {"s.py": "never run on host"}


@pytest.mark.parametrize(
    "answer",
    [
        "",
        "null",
        "[]",
        "not json",
        '{"s.py":"ok","s.py":"override"}',
        '{"../s.py":"x"}',
        '{"s.py":1}',
        '{"s.py":""}',
        '{"s.py":"x","s_test.py":"evil"}',
        '{"s.py":"\\ud800"}',
        '{"s.py":"\\u0000"}',
        "a" * (scoring.MAX_BYTES + 1),
    ],
)
def test_one_exact_file_mapping(answer):
    assert scoring.submission(answer, FIXTURE["outputs"]) is None


@pytest.mark.parametrize("endpoint", ["tcp://localhost:2375", "ssh://host", "unix://relative", "https://host", ""])
def test_docker_ignores_nonlocal_endpoints_and_home(monkeypatch, endpoint):
    monkeypatch.setattr(scoring.platform, "system", lambda: "Linux")
    monkeypatch.setenv("DOCKER_HOST", endpoint)
    monkeypatch.setenv("DOCKER_CONFIG", "/fake")
    monkeypatch.setenv("FAKE_SECRET", "never")
    env = scoring._docker_environment()
    assert set(env) <= {"PATH", "HOME", "CORSI_EXECUTION_SCOPES"}
    assert env["HOME"] == "/nonexistent"


def test_docker_desktop_local_socket(monkeypatch, tmp_path):
    monkeypatch.setattr(scoring.platform, "system", lambda: "Darwin")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.setattr(Path, "is_socket", lambda self: self == tmp_path / ".docker/run/docker.sock")
    assert scoring._docker_environment()["DOCKER_HOST"] == f"unix://{tmp_path}/.docker/run/docker.sock"
    monkeypatch.setenv("DOCKER_HOST", "unix:///tmp/custom.sock")
    assert scoring._docker_environment()["DOCKER_HOST"] == "unix:///tmp/custom.sock"


def test_docker_transport_timeout_is_fatal(monkeypatch):
    async def expired(self, *args, **kwargs):
        raise TimeoutError("transport expired")

    monkeypatch.setattr(scoring.shutil, "which", lambda name: "/fake/docker")
    monkeypatch.setattr(scoring.ProcessRun, "execute", expired)
    with pytest.raises(AdapterError, match="timed out") as error:
        asyncio.run(scoring._docker(["version"], b"", timeout=1))
    assert error.value.fatal and isinstance(error.value.__cause__, TimeoutError)


def docker_replies(monkeypatch, *responses):
    calls = []
    replies = iter(responses)

    async def fake(args, payload, timeout):
        calls.append((args, payload, timeout))
        result = next(replies)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(scoring.shutil, "which", lambda name: "/fake/docker")
    monkeypatch.setattr(scoring, "_docker", fake)
    return calls


@pytest.mark.parametrize(("status", "expected"), [(20, "passed"), (21, "failed"), (22, "timed_out")])
def test_single_isolated_grading_and_cleanup(monkeypatch, status, expected):
    calls = docker_replies(monkeypatch, (status, b""), (0, b""))
    assert scoring.run_tests(FIXTURE, FILES, timeout=50) == expected
    (args, payload, remaining), (query, _, _) = calls
    assert 0 < remaining <= 45
    assert args[0] == "run" and query[0] == "ps"
    assert args[args.index("--name") + 1] in query[-1]
    assert {
        "--network=none",
        "--rm",
        "--pull=never",
        "--read-only",
        "--user=65534:65534",
        "--cap-drop=ALL",
        "--cpus=1",
        "--memory=1g",
        "--pids-limit=128",
        "--security-opt=no-new-privileges",
    } <= set(args)
    assert not set(args) & {"--volume", "-v", "--mount", "--env", "-e", "--privileged", "--env-file"}
    assert json.loads(payload)["files"] == {**FILES, **FIXTURE["files"]}
    assert FILES["s.py"] not in str(args)
    assert scoring.PYTHON_IMAGE in args


@pytest.mark.parametrize("reply", [(0, b"passed"), (20, b"passed"), (125, b""), (1, b"private"), (137, b"")])
def test_spoofed_output_or_docker_failure_is_not_a_score(monkeypatch, reply):
    docker_replies(monkeypatch, reply, (0, b""))
    with pytest.raises(AdapterError) as error:
        scoring.run_tests(FIXTURE, FILES, timeout=40)
    assert error.value.fatal and "private" not in str(error.value)


def test_only_own_container_is_removed_on_failure(monkeypatch):
    cid = b"e" * 64
    calls = docker_replies(monkeypatch, AdapterError("timeout", fatal=True), (0, cid), (0, cid), (0, b""))
    with pytest.raises(AdapterError, match="timeout"):
        scoring.run_tests(FIXTURE, FILES, timeout=40)
    assert calls[2][0] == ["rm", "--force", cid.decode()]
    assert calls[1][0] == calls[3][0]


def test_auto_removal_race_preserves_original_error(monkeypatch):
    cid = b"a" * 64
    calls = docker_replies(monkeypatch, AdapterError("timeout", fatal=True), (0, cid), (1, b""), (0, b""))
    with pytest.raises(AdapterError, match="timeout"):
        scoring.run_tests(FIXTURE, FILES, timeout=40)
    assert calls[2][0] == ["rm", "--force", cid.decode()]
    assert calls[1][0] == calls[3][0]
    assert 0 < calls[3][2] <= calls[2][2]


@pytest.mark.parametrize("recheck", [(0, b"a" * 64), (1, b""), AdapterError("unavailable")])
def test_failed_removal_requires_confirmed_absence(monkeypatch, recheck):
    calls = docker_replies(monkeypatch, (20, b""), (0, b"a" * 64), (1, b""), recheck)
    with pytest.raises(ExecutionUncertain):
        scoring.run_tests(FIXTURE, FILES, timeout=40)
    assert calls[1][0] == calls[3][0]


@pytest.mark.parametrize("query", [(1, b""), (0, b"ambiguous"), AdapterError("unavailable")])
def test_unconfirmed_cleanup_blocks_scoring(monkeypatch, query):
    docker_replies(monkeypatch, (20, b""), query)
    with pytest.raises(ExecutionUncertain):
        scoring.run_tests(FIXTURE, FILES, timeout=40)


def fake_clock(monkeypatch, *ticks):
    # Replace only the grader's clock, leaving asyncio's event loop clock intact.
    monkeypatch.setattr(scoring, "time", SimpleNamespace(monotonic=iter(ticks).__next__))


@pytest.mark.parametrize(
    ("language", "before_encode", "before_run"),
    [("python", 2.2, 2.2), ("go", 2.1, 2.1), ("python", 0, 5.1), ("python", 0, 5.2)],
)
def test_exhausted_budget_never_launches(monkeypatch, language, before_encode, before_run):
    image = "sha256:" + "a" * 64
    inspect = [(0, image.encode())] if language != "python" else []
    calls = docker_replies(monkeypatch, *inspect, (22, b""), (0, b""))
    fake_clock(monkeypatch, 0, before_encode, before_run, before_run)
    with pytest.raises(AdapterError, match="Insufficient Polyglot grading time") as error:
        scoring.run_tests(dict(FIXTURE, language=language), FILES, timeout=10.1, toolchain=image)
    assert error.value.fatal
    assert [args[0] for args, _, _ in calls] == (["image"] if inspect else [])


def test_cleanup_deadline_expires_before_recheck(monkeypatch):
    calls = docker_replies(monkeypatch, (0, b"a" * 64), (1, b""))
    fake_clock(monkeypatch, 0, 1, 2)
    with pytest.raises(ExecutionUncertain, match="deadline exceeded"):
        asyncio.run(scoring._cleanup("test", deadline=2))
    assert [args[0] for args, _, _ in calls] == ["ps", "rm"]


def test_removal_transport_error_blocks_scoring(monkeypatch):
    failure = AdapterError("Docker unavailable", fatal=True)
    docker_replies(monkeypatch, (20, b""), (0, b"a" * 64), failure)
    with pytest.raises(ExecutionUncertain) as error:
        scoring.run_tests(FIXTURE, FILES, timeout=40)
    assert error.value.__cause__ is failure


@pytest.mark.parametrize(
    ("update", "timeout"),
    [
        (dict(language="missing"), 50),
        (dict(tests=[]), 50),
        (dict(files={"../x": "y"}), 50),
        (dict(files=FILES), 50),
        ({}, 0),
    ],
)
def test_bad_context_never_launches(monkeypatch, update, timeout):
    calls = docker_replies(monkeypatch)
    with pytest.raises(AdapterError):
        scoring.run_tests({**FIXTURE, **update}, FILES, timeout=timeout)
    assert not calls


def test_test_selection_is_not_limited_to_first_example():
    assert container_runner.activate_tests("java", "src/test/java/T.java", '@Disabled("skip")\n@Test') == "\n@Test"
    assert container_runner.activate_tests("javascript", "x.spec.js", "xtest(1);xit(2);test.skip(3)") == (
        "test(1);it(2);test(3)"
    )
    assert "--include-ignored" in container_runner.commands("rust", [])[0][0]
    assert "-DEXERCISM_RUN_ALL_TESTS" in container_runner.commands("cpp", [])[0][0]
    assert set(data.LANGUAGES) == {"python", "cpp", "rust", "go", "javascript", "java"}


def test_benchmark_identity_and_feedback_boundary(tmp_path, monkeypatch):
    manifest = {"members": {"train": ["python__foo"], "val": [], "test": []}}
    monkeypatch.setattr(data, "verified_exercises", lambda _: (manifest, {"python__foo": {}}))
    monkeypatch.setattr(data, "exercise", lambda *_: ({"prompt": "task"}, dict(FIXTURE)))
    config = {"manifest": "fake"}
    ready = PolyglotBenchmark.prepare(config, PreparationContext(tmp_path, "r", "e", None))
    context = ScoringContext(ready, config, directory=tmp_path, run_id="r", root_id="r")
    grader = PolyglotBenchmark.create(ready, context)
    task = Task(**ready["tasks"][0])
    result = dict(
        task_id=task.task_id, content_id=task.content_id, status="completed", repetition=0, answer=json.dumps(FILES)
    )
    calls = docker_replies(monkeypatch, (20, b""), (0, b""))
    assert grader.grade(task, result, timeout=30) == dict(
        scores={"pass_at_1": 1}, artifacts=[], public_feedback={"outcome": "passed"}
    )
    bad = grader.grade(task, dict(result, answer="bad"), timeout=30)
    assert bad["scores"] == {"pass_at_1": 0}
    assert bad["public_feedback"] == {"outcome": "invalid_submission"}
    with pytest.raises(AdapterError):
        grader.grade(replace(task, split="test"), result, timeout=30)
    (tmp_path / ready["private_artifacts"][0]["path"]).write_text("tampered")
    with pytest.raises(AdapterError, match="artifact"):
        grader.grade(task, result, timeout=30)
    assert len(calls) == 2


@pytest.mark.parametrize("update", [dict(task_id="other"), dict(status="failed"), dict(repetition=1)])
def test_benchmark_rejects_mismatched_result_identity(tmp_path, monkeypatch, update):
    manifest = {"members": {"train": ["python__foo"], "val": [], "test": []}}
    monkeypatch.setattr(data, "verified_exercises", lambda _: (manifest, {"python__foo": {}}))
    monkeypatch.setattr(data, "exercise", lambda *_: ({"prompt": "task"}, dict(FIXTURE)))
    config = {"manifest": "fake"}
    ready = PolyglotBenchmark.prepare(config, PreparationContext(tmp_path, "r", "e", None))
    context = ScoringContext(ready, config, directory=tmp_path, run_id="r", root_id="r")
    grader = PolyglotBenchmark.create(ready, context)
    task = Task(**ready["tasks"][0])
    result = dict(
        task_id=task.task_id, content_id=task.content_id, status="completed", repetition=0, answer=json.dumps(FILES)
    )
    docker_replies(monkeypatch)
    with pytest.raises(AdapterError):
        grader.grade(task, {**result, **update}, timeout=30)


@pytest.mark.parametrize(
    ("language", "filename", "report"),
    [
        ("javascript", ".jest.json", '{"success":true,"numTotalTests":3,"numPassedTests":3}'),
        ("java", ".junit/TEST-junit-jupiter.xml", '<testsuite tests="1" skipped="0" failures="0" errors="0"/>'),
        ("cpp", ".catch.xml", '<Catch><OverallResults successes="2" failures="0"/></Catch>'),
    ],
)
def test_structured_reports_required(monkeypatch, tmp_path, language, filename, report):
    monkeypatch.chdir(tmp_path)
    path = tmp_path / filename
    path.parent.mkdir(exist_ok=True)
    assert not container_runner.valid_report(language)
    path.write_text("passed")
    assert not container_runner.valid_report(language)
    path.write_text(report)
    assert container_runner.valid_report(language)
    path.write_text(report.replace('failures="0"', 'failures="1"').replace('"numPassedTests":3', '"numPassedTests":0'))
    assert not container_runner.valid_report(language)


def test_toolchain_is_resolved_then_executed_by_immutable_id(monkeypatch):
    image = "sha256:" + "a" * 64
    reply = (0, image.encode())
    calls = docker_replies(monkeypatch, reply, reply, (20, b""), (0, b""))
    identity = scoring.runtime(multilingual=True)
    assert identity["toolchain"] == image
    result = scoring.run_tests(dict(FIXTURE, language="go"), FILES, timeout=50, toolchain=identity["toolchain"])
    assert result == "passed"
    assert calls[0][0] == calls[1][0] == ["image", "inspect", "--format", "{{.Id}}", scoring.TOOLCHAIN_IMAGE]
    assert image in calls[2][0] and scoring.TOOLCHAIN_IMAGE not in calls[2][0]


@pytest.mark.parametrize("reply", [(1, b""), (0, b"bad-id"), (0, b"sha256:" + b"b" * 64)])
def test_missing_or_retagged_toolchain_never_scores(monkeypatch, reply):
    calls = docker_replies(monkeypatch, reply)
    with pytest.raises(AdapterError, match="toolchain") as failure:
        scoring.run_tests(dict(FIXTURE, language="java"), FILES, timeout=50, toolchain="sha256:" + "a" * 64)
    assert failure.value.fatal and len(calls) == 1


def test_polyglot_uses_shared_resources_profile():
    from corsi.application.harness import resource_declaration
    from corsi.harness.jiuwenswarm import validate_experiment_profile
    from corsi.harness.registry import harness

    backend = harness("jiuwenswarm")
    assert "polyglot" not in backend.resource_profiles
    assert "polyglot" not in backend.evolution_profiles
    with pytest.raises(ValueError, match="Unknown jiuwenswarm resource profile"):
        resource_declaration(backend, profile="polyglot")
    narrowed = {"skill": ["skills/strict_output/SKILL.md"]}
    assert resource_declaration(backend, narrowed, profile="resources") == narrowed
    validate_experiment_profile("resources", "text", {"prompt_profile": "qa_skill_v1"})
    assert resource_declaration(backend, profile="resources")["skill"] == ["skills/**"]
