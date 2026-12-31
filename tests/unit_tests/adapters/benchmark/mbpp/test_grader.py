# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for the isolated Docker MBPP Python grader (mocked, no live Docker)."""

import json
import subprocess
import sys
import time

import pytest

from corsi.adapters.benchmark.mbpp import grader

SAMPLE_REFERENCE = {
    "entry_point": "add",
    "test_setup_code": "",
    "test_list": ["assert add(1, 2) == 3", "assert add(-1, 1) == 0", "assert add(0, 0) == 0"],
}
VALID_SRC = "def add(a, b):\n    return a + b\n"


def _events(token: str, *events: dict[str, object]) -> bytes:
    return ("\n".join(json.dumps({"token": token, **e}) for e in events) + "\n").encode("utf-8")


def _flag(cmd: list[str], flag: str) -> str:
    return cmd[cmd.index(flag) + 1]


def _res(code=0, stdout=b"", stderr=b"", timed_out=False):
    return {"code": code, "stdout": stdout, "stderr": stderr, "timed_out": timed_out}


def _clean(code=0, stderr="", timed_out=False):
    return _res(code, stderr=stderr.encode(), timed_out=timed_out)


def _patch_docker(monkeypatch, run_binary, run_cleanup=None):
    monkeypatch.setattr(grader.shutil, "which", lambda name: "/usr/bin/docker" if name == "docker" else None)
    def dispatch(cmd, **kw):
        if cmd[1] == "run":
            return run_binary(cmd, **kw)
        if cmd[1] == "ps":
            return _res()
        return run_cleanup(cmd, **kw) if run_cleanup else _res()

    monkeypatch.setattr(grader, "_docker", dispatch)


def _passed_binary(seen=None):
    def fake(cmd, *, cwd=None, timeout, env=None, data=None):
        payload = json.loads(data)
        if seen is not None:
            seen.append((cmd, timeout, payload))
        return _res(stdout=_events(payload["token"], {"event": "started"}, {"event": "passed", "tests_run": 3}))

    return fake


def _timeout_binary(started=True, seen=None):
    def fake(cmd, *, cwd=None, timeout, env=None, data=None):
        payload = json.loads(data)
        if seen is not None:
            seen.append((cmd, timeout, payload))
        out = _events(payload["token"], {"event": "started"}) if started else b""
        return _res(code=-9, stdout=out, timed_out=True)

    return fake


def test_grade_code_passes_raw_python_and_enforces_docker_isolation(monkeypatch):
    seen, cleanup_calls = [], []
    _patch_docker(monkeypatch, _passed_binary(seen), lambda cmd, **kw: cleanup_calls.append((cmd, kw)))
    assert grader.grade_code(VALID_SRC, SAMPLE_REFERENCE, timeout=15.0) is True
    assert cleanup_calls == []
    cmd, run_timeout, payload = seen[0]
    assert 0 < run_timeout < 15.0
    assert cmd[:2] == ["/usr/bin/docker", "run"]
    assert all(flag in cmd for flag in ("--rm", "-i", "--read-only", "--log-driver=none", grader.DOCKER_IMAGE))
    expected_flags = {
        "--pull": "never",
        "--network": "none",
        "--user": "65534:65534",
        "--cap-drop": "ALL",
        "--security-opt": "no-new-privileges:true",
        "--cpus": grader.CPU_LIMIT,
        "--memory": grader.MEMORY_LIMIT,
        "--memory-swap": grader.MEMORY_LIMIT,
        "--pids-limit": grader.PIDS_LIMIT,
    }
    assert {flag: _flag(cmd, flag) for flag in expected_flags} == expected_flags
    assert _flag(cmd, "--name").startswith("corsi-mbpp-") and "@sha256:" in grader.DOCKER_IMAGE
    assert "nodev" in _flag(cmd, "--tmpfs") and "nofile=512:512" in cmd and "fsize=2097152:2097152" in cmd
    assert payload["code"] == VALID_SRC and payload["entry_point"] == "add" and payload["test_setup_code"] == ""
    assert payload["test_list"] == SAMPLE_REFERENCE["test_list"]
    assert 0 < payload["timeout"] < run_timeout
    assert isinstance(payload["token"], str) and len(payload["token"]) >= 32


@pytest.mark.parametrize(
    "fenced",
    [f"```{lang}\n{VALID_SRC.strip()}\n```" for lang in ("python", "py")]
    + [f"\n  ```Python\n{VALID_SRC.strip()}\n```  \n"],
)
def test_grade_code_extracts_single_python_fence(monkeypatch, fenced):
    seen = []
    _patch_docker(monkeypatch, _passed_binary(seen))
    assert grader.grade_code(fenced, SAMPLE_REFERENCE, timeout=10.0) is True
    assert [row[2]["code"] for row in seen] == [VALID_SRC.strip()]


def test_extract_code_preserves_raw_python_with_backticks_in_docstring():
    source = 'def add(a, b):\n    """\n    ```python\n    add(1, 2)\n    ```\n    """\n    return a + b\n'
    assert grader.extract_code(source) == source


@pytest.mark.parametrize(
    "bad_answer",
    [
        "",
        "   \n\t  ",
        "```python\n\n```",
        "```\ndef add(a, b): return a + b\n```",
        "```javascript\nfunction add(a, b) { return a + b; }\n```",
        "```python\ndef add(a, b): return a + b\n```\n```python\ndef sub(a, b): return a - b\n```",
        "```python\ndef add(a, b): return a + b\n```\nextra trailing prose",
    ],
)
def test_grade_code_rejects_empty_or_invalid_fences_without_running_docker(monkeypatch, bad_answer):
    monkeypatch.setattr(grader, "_docker", lambda *a, **kw: pytest.fail("Unexpected Docker run"))
    assert grader.grade_code(bad_answer, SAMPLE_REFERENCE, timeout=10.0) is False


@pytest.mark.parametrize(
    ("exit_code", "event", "count"),
    [(1, "failed", 2), (0, "passed", 2), (0, None, 0), (1, None, 0), (137, None, 0), (125, None, 0)],
    ids=["failed", "incomplete", "early-success", "early-failure", "killed", "candidate-exit-125"],
)
def test_grade_code_rejects_incomplete_or_failed_execution(monkeypatch, exit_code, event, count):
    def fake(cmd, *, cwd=None, timeout, env=None, data=None):
        token = json.loads(data)["token"]
        ev = [{"event": "started"}] + ([{"event": event, "tests_run": count}] if event else [])
        return _res(code=exit_code, stdout=_events(token, *ev))

    _patch_docker(monkeypatch, fake)
    assert grader.grade_code("def add(a, b): return a - b", SAMPLE_REFERENCE, timeout=10.0) is False


@pytest.mark.parametrize("code,stderr,started,cleanup_code", [
    (-9, b"", False, 0), (-9, b"", True, 0), (-9, b"", True, 1),
    (125, b"docker: Error response from daemon: unavailable", True, 0),
    (1, b"error during connect: unavailable", True, 0),
])
def test_docker_failure_cleanup(monkeypatch, code, stderr, started, cleanup_code):
    def interrupted(cmd, **kw):
        stdout = _events(json.loads(kw["data"])["token"], {"event": "started"}) if started else b""
        return _res(code, stdout, stderr)

    cleanups = []
    _patch_docker(monkeypatch, interrupted, lambda cmd, **kw: cleanups.append(cmd) or _clean(cleanup_code))
    with pytest.raises(RuntimeError, match="Failed to clean up" if cleanup_code else "Docker failure"):
        grader.grade_code(VALID_SRC, SAMPLE_REFERENCE, timeout=10)
    assert len(cleanups) == 1 and cleanups[0][1:3] == ["rm", "-f"]


def test_grade_code_blocks_output_spoofing(monkeypatch):
    def fake(cmd, *, cwd=None, timeout, env=None, data=None):
        token = json.loads(data)["token"]
        spoofed = json.dumps({"token": "forged-token", "event": "passed", "tests_run": 3}).encode("utf-8")
        return _res(stdout=_events(token, {"event": "started"}) + spoofed + b"\n")

    _patch_docker(monkeypatch, fake)
    assert grader.grade_code("print('passed')", SAMPLE_REFERENCE, timeout=10.0) is False


@pytest.mark.parametrize(("total_timeout", "started"), [(2.0, True), (2.0, False), (15.0, True), (60.0, True)])
def test_grade_code_forces_cleanup_and_reserves_headroom_on_timeout(monkeypatch, total_timeout, started):
    seen, cleanup_calls = [], []
    def cleanup(cmd, *, timeout, **kw):
        cleanup_calls.append((cmd, timeout))
        return _clean()
    _patch_docker(monkeypatch, _timeout_binary(started, seen), cleanup)
    if started:
        assert grader.grade_code("while True: pass", SAMPLE_REFERENCE, timeout=total_timeout) is False
    else:
        with pytest.raises(RuntimeError, match="startup timed out"):
            grader.grade_code("while True: pass", SAMPLE_REFERENCE, timeout=total_timeout)
    cmd, run_timeout, _ = seen[0]
    assert len(cleanup_calls) == 1 and cleanup_calls[0][0] == ["/usr/bin/docker", "rm", "-f", _flag(cmd, "--name")]
    assert run_timeout > 0 and cleanup_calls[0][1] > 0 and run_timeout + cleanup_calls[0][1] < total_timeout


def test_grade_code_forces_cleanup_and_reraises_on_runner_exception(monkeypatch):
    cleanup_calls = []

    def boom(*args, **kwargs):
        raise OSError("spawn failed")

    _patch_docker(monkeypatch, boom, lambda cmd, **kw: cleanup_calls.append(cmd) or _clean())
    with pytest.raises(OSError, match="spawn failed"):
        grader.grade_code(VALID_SRC, SAMPLE_REFERENCE, timeout=5.0)
    assert len(cleanup_calls) == 1 and cleanup_calls[0][:3] == ["/usr/bin/docker", "rm", "-f"]


def test_grade_code_raises_when_docker_executable_missing(monkeypatch):
    monkeypatch.setattr(grader.shutil, "which", lambda name: None)
    with pytest.raises(RuntimeError, match="docker executable not found"):
        grader.grade_code(VALID_SRC, SAMPLE_REFERENCE, timeout=10.0)


@pytest.mark.parametrize(
    ("exit_code", "stderr"),
    [
        (125, b"Unable to find image 'python:3.11-slim' locally"),
        (125, b"Cannot connect to the Docker daemon at unix:///var/run/docker.sock"),
        (127, b"python3: executable file not found in $PATH"),
        (0, b""),
    ],
)
def test_grade_code_raises_on_missing_image_or_infra_error(monkeypatch, exit_code, stderr):
    _patch_docker(monkeypatch, lambda *a, **kw: _res(code=exit_code, stderr=stderr))
    with pytest.raises(RuntimeError, match="MBPP isolated grader"):
        grader.grade_code(VALID_SRC, SAMPLE_REFERENCE, timeout=10.0)


def _bad_ref(**overrides):
    return {**SAMPLE_REFERENCE, **overrides}


IN_PROGRESS = _clean(1, "Error response from daemon: removal of container x is already in progress")


@pytest.mark.parametrize(
    ("answer", "ref", "timeout", "exc_type", "match"),
    [
        *[(VALID_SRC, SAMPLE_REFERENCE, t, ValueError, "timeout") for t in (0, float("nan"), float("inf"))],
        *[(VALID_SRC, SAMPLE_REFERENCE, t, TypeError, "timeout") for t in (True, None)],
        *[
            (VALID_SRC, _bad_ref(**kw), 10.0, ValueError, "reference")
            for kw in (
                {"entry_point": ""},
                {"entry_point": "123bad"},
                {"test_setup_code": None},
                {"test_list": []},
                {"test_list": ["   "]},
            )
        ],
        (VALID_SRC, "not-a-dict", 10.0, TypeError, "reference"),
        (123, SAMPLE_REFERENCE, 10.0, TypeError, "answer"),
    ],
)
def test_grade_code_input_validation(answer, ref, timeout, exc_type, match):
    with pytest.raises(exc_type, match=match):
        grader.grade_code(answer, ref, timeout=timeout)


@pytest.mark.parametrize(
    ("outcomes", "should_raise", "expire_after_two"),
    [
        ([_clean(1, "Cannot connect to the Docker daemon")], True, False),
        ([_clean(-9, timed_out=True)], True, False),
        ([OSError("docker rm failed")], True, False),
        ([_clean(1, "Error: No such container: corsi-mbpp-x")], False, False),
        ([IN_PROGRESS, _clean(1, "No such container: x")], False, False),
        ([IN_PROGRESS, _clean(0)], False, False),
        ([IN_PROGRESS, _clean(1, "Cannot connect to daemon")], True, False),
        ([IN_PROGRESS, IN_PROGRESS], True, True),
    ],
)
def test_cleanup_outcomes_and_race_confirmation(monkeypatch, outcomes, should_raise, expire_after_two):
    calls = 0

    def fake_run(cmd, **kw):
        nonlocal calls
        outcome = outcomes[min(calls, len(outcomes) - 1)]
        calls += 1
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(grader.time, "sleep", lambda _: None)
    if expire_after_two:
        ticks = iter([0.0] * 7 + [20.0, 20.0])
        monkeypatch.setattr(grader.time, "monotonic", lambda: next(ticks, 20.0))
    def dispatch(cmd, **kw):
        if cmd[1] == "run":
            return _timeout_binary(True)(cmd, **kw)
        if cmd[1] == "ps":
            return _res(stdout=b"container" if calls < len(outcomes) else b"")
        return fake_run(cmd, **kw)

    monkeypatch.setattr(grader.shutil, "which", lambda _: "/usr/bin/docker")
    monkeypatch.setattr(grader, "_docker", dispatch)
    if should_raise:
        with pytest.raises(grader.ExecutionUncertain, match=r"clean(?:ing)? up MBPP container"):
            grader.grade_code("while True: pass", SAMPLE_REFERENCE, timeout=10.0)
    else:
        assert grader.grade_code("while True: pass", SAMPLE_REFERENCE, timeout=10.0) is False
    assert calls == len(outcomes)


def test_grade_code_clamps_to_outer_execution_deadline(monkeypatch):
    seen = []
    _patch_docker(monkeypatch, _passed_binary(seen))
    monkeypatch.setenv("CORSI_EXECUTION_DEADLINE", str(time.time() + 2.0))
    assert grader.grade_code(VALID_SRC, SAMPLE_REFERENCE, timeout=60.0) is True
    assert 0 < seen[0][1] < 2.0 and 0 < seen[0][2]["timeout"] < seen[0][1]

    monkeypatch.setenv("CORSI_EXECUTION_DEADLINE", str(time.time() - 1.0))
    with pytest.raises(RuntimeError, match="deadline expired"):
        grader.grade_code(VALID_SRC, SAMPLE_REFERENCE, timeout=60.0)


@pytest.mark.parametrize(
    ("code", "expect_pass"),
    [
        (
            "from __future__ import annotations\nfrom dataclasses import dataclass\n"
            "@dataclass\nclass Box:\n    v: int\ndef add(a, b): return Box(a + b).v\n",
            True,
        ),
        ("def add(a, b):\n    while True:\n        pass\n", False),
        (
            "import signal\nsignal.signal(signal.SIGALRM, signal.SIG_IGN)\ndef add(a, b):\n    while True:\n        pass\n",
            False,
        ),
        ("import os; os._exit(0)", False),
        ("import os, sys; os.write(int(sys.argv[1]), b'...'); os._exit(0)", False),
        ("import sys, os; sys._getframe(1).f_locals['_emit']('passed', 3); os._exit(0)", False),
    ],
)
def test_container_runner_self_limits_and_supports_dataclass_annotations(code, expect_pass):
    # The worker budget includes interpreter startup and dataclasses imports on busy CI workers.
    timeout = 3.0 if expect_pass else 0.15
    payload = json.dumps({**SAMPLE_REFERENCE, "token": "tok", "code": code, "timeout": timeout}).encode("utf-8")
    proc = subprocess.run(
        [sys.executable, "-I", "-B", "-u", "-c", grader._CONTAINER_RUNNER],
        input=payload,
        capture_output=True,
        timeout=5.0,
        check=False,
    )
    result = _res(code=proc.returncode, stdout=proc.stdout, stderr=proc.stderr)
    assert grader._evaluate_result(result, token="tok", expected_tests=3) is expect_pass, result


@pytest.mark.parametrize("expr", [
    "Counter(a=1)", "defaultdict(int, a=1)", "OrderedDict(a=1)",
    "dict(a=[namedtuple('Pair', 'x y')(1, Counter(b=2))])",
])
def test_container_subclasses_preserve_equality(expr):
    expected = "{'a': [(1, {'b': 2})]}" if "Pair" in expr else "{'a': 1}"
    src = "from collections import Counter, defaultdict, OrderedDict, namedtuple\ndef f(): return " + expr
    _run_worker(src, "", f"assert f() == {expected}")


def _run_worker(src, setup, assertion):
    payload = dict(entry_point="f", code=src, test_setup_code=setup, test_list=[assertion], token="tok", timeout=3)
    proc = subprocess.run([sys.executable, "-I", "-B", "-c", grader._CONTAINER_RUNNER],
                          input=json.dumps(payload).encode(), capture_output=True, timeout=6, check=False)
    assert grader._evaluate_result(_res(proc.returncode, proc.stdout), token="tok", expected_tests=1)


def test_tree_interface():
    _run_worker("def f(root): return root.left.val", "root = Node(1)\nroot.left = Node(2)", "assert f(root) == 2")


@pytest.mark.parametrize("mode", ["unavailable", "daemon", "exception", "unconfirmed", "residual"])
def test_cleanup_verification(monkeypatch, mode):
    calls = []

    def docker(cmd, **kw):
        calls.append(cmd[1])
        if cmd[1] == "run":
            if mode == "exception":
                raise OSError("start failed")
            output = _events(json.loads(kw["data"])["token"], {"event": "started"}, {"event": "unavailable"})
            return _res(125, output, b"docker: Error response from daemon: down" if mode == "daemon" else b"")
        if cmd[1] == "ps":
            return _res(int(mode == "unconfirmed"), b"id" if mode == "residual" and len(calls) == 3 else b"")
        return _res()

    monkeypatch.setattr(grader.shutil, "which", lambda _: "/usr/bin/docker")
    monkeypatch.setattr(grader, "_docker", docker)
    error = grader.ExecutionUncertain if mode == "unconfirmed" else (OSError if mode == "exception" else RuntimeError)
    with pytest.raises(error):
        grader.grade_code(VALID_SRC, SAMPLE_REFERENCE, timeout=10)
    assert calls == ["run", "rm", "ps"] + (["rm", "ps"] if mode == "residual" else [])


def test_docker_transport(monkeypatch):
    monkeypatch.setenv("DOCKER_HOST", "tcp://example.invalid")
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic")

    async def execute(self, cmd, payload, **kwargs):
        assert "OPENAI_API_KEY" not in kwargs["env"] and kwargs["env"]["HOME"] == "/nonexistent"
        assert not kwargs["env"].get("DOCKER_HOST", "").startswith("tcp:")
        assert kwargs["output_limit"] == 8192 and kwargs["fail_on_output_limit"]
        kwargs["on_stdout"](b"receipt")
        raise TimeoutError

    monkeypatch.setattr(grader.ProcessRun, "execute", execute)
    assert grader._docker(["docker"], timeout=2) == _res(-1, b"receipt", timed_out=True)
