"""Stage tool admission and native transport, without an external model."""

import json
import os
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from corsi.adapters.worker.agentic.benchmark_tools import ToolSession, native_arguments, serve
from corsi.adapters.worker.agentic.tool_relay import exchange
from corsi.contracts.benchmark_tools import ToolContext, ToolResult, ToolSpec


def session(tmp_path):
    records = []
    tool = SimpleNamespace(
        spec=ToolSpec("sample", "Return a public marker", {"type": "object"}, {"type": "object"}),
        invoke=lambda arguments, *, context: ToolResult("validation_failed", {"marker": context.call_id}),
    )
    available = {"sample": tool, "other": tool}
    context = ToolContext(
        "owning-call",
        tmp_path,
        time.monotonic() + 20,
        lambda name, value: records.append((name, value)),
        None,
        {},
        tmp_path,
        4096,
    )
    return ToolSession(available, ["sample"], context), records


def test_authorized_tool_and_validation_failure_are_distinct(tmp_path):
    bound, records = session(tmp_path)
    assert [t["name"] for t in bound.dispatch({"method": "tools/list"})["tools"]] == ["benchmark_sample"]
    with pytest.raises(ValueError, match="not authorized"):
        bound.dispatch({"method": "tools/call", "params": {"name": "benchmark_other"}})
    assert not records
    result = bound.dispatch({"method": "tools/call", "params": {"name": "benchmark_sample"}})
    assert not result["isError"]
    assert json.loads(result["content"][0]["text"]) == {"marker": "owning-call"}
    assert [name for name, _ in records] == ["benchmark-tool-1-started", "benchmark-tool-1-result"]
    assert records[-1][1]["status"] == "validation_failed"


def test_peer_in_another_launch_cannot_use_tool_socket(tmp_path):
    bound, records = session(tmp_path)
    owning_group = os.getpgrp()
    with serve(bound, process_group=lambda: owning_group) as endpoint:
        assert exchange(str(endpoint), {"method": "tools/list"})["tools"]
        owning_group = -1
        peer = subprocess.check_output(
            [
                sys.executable,
                "-c",
                """
import json, socket, sys
with socket.socket(socket.AF_UNIX) as conn:
    conn.connect(sys.argv[1])
    conn.sendall(b'{"method":"tools/call","params":{"name":"benchmark_sample"}}\\n')
    print(conn.makefile("r").readline())
""",
                str(endpoint),
            ],
            text=True,
            start_new_session=True,
            timeout=5,
        )
    assert json.loads(peer)["isError"] and not records


def test_unsupported_profile_and_duplicate_registration_fail_before_launch(tmp_path, monkeypatch):
    from corsi.orchestration.operator.optimize.agentic_mutator import normalize

    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    (tmp_path / "config.toml").write_text('[mcp_servers.corsi_stage]\ncommand="example"')
    with pytest.raises(ValueError, match="Reserved MCP"):
        native_arguments({"backend": "codex", "args": []}, tmp_path, tmp_path / "socket")
    with pytest.raises(ValueError, match="Duplicate benchmark_tools"):
        normalize(dict(benchmark_tools=["sample", "sample"], agent=dict(backend="codex")))
    with pytest.raises(ValueError, match="do not support"):
        normalize(
            dict(
                benchmark_tools=["sample"],
                agent=dict(backend="codex"),
                sandbox=dict(profile="container", image="test", gateway_ref="test"),
            )
        )
    with pytest.raises(ValueError, match="do not support"):
        normalize(
            dict(
                benchmark_tools=["practice"],
                agent=dict(backend="command", command="python", args=["--prompt", "{prompt_file}"]),
            )
        )


def test_filter_requires_final_source_and_ordered_ablation():
    from corsi.adapters.benchmark.cannbench.tools import delivery_source_digest
    from examples.cannbench.src.checks import check_artifact

    files = {
        "project/build.sh": b"build",
        "project/setup.py": b"setup",
        "project/cann_bench/__init__.py": b"parent",
    }
    parent = SimpleNamespace(snapshot_id="parent", files=files)
    candidate = SimpleNamespace(
        snapshot_id="candidate",
        files=dict(
            files,
            **{
                "project/cann_bench/__init__.py": b"candidate",
            },
        ),
    )
    source = delivery_source_digest(candidate.files)
    correct = dict(build_status="passed", correctness_status="passed", delivery_source_sha256=source)
    pair = dict(
        name="benchmark_compare_sources", status="ok", sequence=2, public=dict(build_status="passed", verdict="PASS")
    )
    probe = dict(name="benchmark_profile", status="ok", sequence=1, public=correct)
    complete = dict(
        name="benchmark_validate_public",
        status="ok",
        sequence=3,
        public=dict(correct, complete=True, operator_matches=True),
    )

    def check(policy, receipts, delivered=candidate):
        return check_artifact(
            parent,
            delivered,
            None,
            None,
            SimpleNamespace(),
            validation=policy,
            benchmark_tool_receipts=receipts,
        )

    assert not check("ablation", [pair, probe]).accepted
    assert check("ablation", [pair, dict(probe, sequence=3)]).accepted
    assert not check("public", [pair, probe]).accepted
    assert check("public", [complete]).accepted
    assert not check("public", [complete], delivered=parent).accepted
    assert not check("public", [dict(complete, status="validation_failed")]).accepted
    complete_parent = dict(
        complete, public=dict(complete["public"], delivery_source_sha256=delivery_source_digest(parent.files))
    )
    assert check("public", [complete_parent], delivered=parent).accepted


def test_workswarm_resolves_native_cli_from_its_installed_environment(tmp_path, monkeypatch):
    from corsi.adapters.worker.agentic.cli import launch, normalize_agent

    environment = tmp_path / "venv/bin"
    environment.mkdir(parents=True)
    executable = environment / "jiuwenswarm-process"
    executable.touch(mode=0o755)
    interpreter = environment / "python"
    interpreter.touch(mode=0o755)
    shims = tmp_path / "shims"
    shims.mkdir()
    (shims / "python").touch(mode=0o755)
    (shims / executable.name).symlink_to(executable)
    monkeypatch.setenv("PATH", str(shims))
    state = tmp_path / "state"
    state.mkdir()
    prompt = state / "TASK.md"
    prompt.write_text("Measure the authorized case")
    arguments = native_arguments({"backend": "workswarm"}, state, tmp_path / "socket")
    request = launch(normalize_agent({}), tmp_path, state, prompt, "session", tool_arguments=arguments)
    assert request["argv"][0] == str(interpreter)
    assert request["argv"][1].endswith("/workswarm_tools.py")
    assert request["argv"][2:4] == [str(tmp_path / "socket"), "1200"]


@pytest.mark.skipif(sys.platform != "linux", reason="Container shell dispatch uses Linux paths")
def test_container_dispatch_discovers_and_calls_platform_checkpoint_in_native_environment(tmp_path):
    from corsi.adapters.worker.agentic.attempts import AttemptJournal
    from tests.support.paths import PROJECT

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "source.py").write_bytes(b"new source")
    records = {}
    candidate = SimpleNamespace(access=lambda p: "editable")
    journal = AttemptJournal(
        candidate, {"source.py": b"old source"}, tmp_path / "checkpoints", records.__setitem__, "smoke"
    )
    context = ToolContext(
        "smoke",
        workspace,
        time.monotonic() + 20,
        records.__setitem__,
        candidate,
        {},
        tmp_path,
        10000,
        dict(attempt_journal=journal),
    )
    bound = ToolSession({}, [], context)
    sdk = tmp_path / "sdk"
    package = sdk / "jiuwenswarm/channels/process_cli"
    package.mkdir(parents=True)
    for path in [sdk / "jiuwenswarm", sdk / "jiuwenswarm/channels", package]:
        (path / "__init__.py").touch()
    (package / "main.py").write_text("""import sys,json
frame=json.loads(sys.stdin.readline())
assert frame.get('session_id') is None, 'A fresh native run must not resume a fabricated session'
assert any(t['name']=='platform_checkpoint' for t in frame['host_tools'])
event=dict(session_id=frame['session_id'],event_type='host_tool.requested',
 payload=dict(name='platform_checkpoint',arguments=dict(purpose='native shim smoke'),call_id='check'))
print(json.dumps(event),flush=True)
response=json.loads(sys.stdin.readline())
assert response['result']['source_id'] and not response['result']['submitted']
print(json.dumps(dict(event_type='run.completed',python=sys.executable)),flush=True)
""")
    prompt = tmp_path / "TASK.md"
    prompt.write_text("fixture")
    script = (
        (PROJECT / "examples/cannbench/docker/agent_dispatch.sh")
        .read_text()
        .replace(
            "/opt/corsi/corsi/adapters/worker/agentic/workswarm_tools.py",
            str(PROJECT / "corsi/adapters/worker/agentic/workswarm_tools.py"),
        )
    )
    # Exercise the image's interpreter selection with a local SDK interpreter.
    native_python = sdk / "bin/python"
    native_python.parent.mkdir()
    native_python.symlink_to(sys.executable)
    script = script.replace("/opt/corsi-backends/jiuwenswarm/venv/bin/python", '"' + str(native_python) + '"')
    dispatch = tmp_path / "dispatch.sh"
    dispatch.write_text(script)
    with serve(bound, require_listing=True) as endpoint:
        result = subprocess.run(
            [
                "/bin/sh",
                str(dispatch),
                "--corsi-stage-tools",
                str(endpoint),
                "10",
                "--_prompt-file",
                str(prompt),
                "--session",
                "fixture",
                "--cwd",
                str(tmp_path),
                "--project-dir",
                str(workspace),
            ],
            capture_output=True,
            text=True,
            env=dict(os.environ, PYTHONPATH=str(sdk)),
            timeout=15,
        )
        assert result.returncode == 0, result.stderr
    assert journal.entries[0]["purpose"] == "native shim smoke"


def test_workswarm_resolves_wrapper_exec_and_shebang_interpreters(tmp_path, monkeypatch):
    from corsi.adapters.worker.agentic.cli import _resolve_workswarm_interpreter, launch, normalize_agent

    venv_bin = tmp_path / "my venv/bin"
    venv_bin.mkdir(parents=True)
    venv_python = venv_bin / "python"
    venv_python.touch(mode=0o755)
    venv_python.chmod(0o755)

    decoy_dir = tmp_path / "usr_local_bin"
    decoy_dir.mkdir()
    decoy_python = decoy_dir / "python"
    decoy_python.touch(mode=0o755)
    decoy_python.chmod(0o755)

    wrapper = decoy_dir / "jiuwenswarm-process"
    wrapper.write_text(
        f'#!/bin/sh\n# exec "{decoy_python}"\nexec "{venv_python}" /opt/jiuwenswarm-process "$@"\n',
        encoding="utf-8",
    )
    wrapper.chmod(0o755)

    monkeypatch.setenv("PATH", str(decoy_dir))
    state = tmp_path / "state"
    state.mkdir()
    prompt = state / "TASK.md"
    prompt.write_text("Check wrapper resolution", encoding="utf-8")
    arguments = native_arguments({"backend": "workswarm"}, state, tmp_path / "socket")
    request = launch(normalize_agent({}), tmp_path, state, prompt, "session", tool_arguments=arguments)
    assert request["argv"][0] == str(venv_python)

    shebang_bin = tmp_path / "py3_venv/bin"
    shebang_bin.mkdir(parents=True)
    py3 = shebang_bin / "python3"
    py3.touch(mode=0o755)
    py3.chmod(0o755)
    console_script = decoy_dir / "console-script"
    console_script.write_text(f"#!{py3}\nimport sys\n", encoding="utf-8")
    console_script.chmod(0o755)
    assert _resolve_workswarm_interpreter(str(console_script)) == str(py3)

    binary = tmp_path / "binary-only/jiuwenswarm-process"
    binary.parent.mkdir()
    binary.write_bytes(b"\x7fELF\x02\x01\x01\x00")
    binary.chmod(0o755)
    assert _resolve_workswarm_interpreter(str(binary)) == sys.executable


def test_workswarm_tools_model_connection_env_validation(monkeypatch):
    from corsi.adapters.worker.agentic import workswarm_tools

    base = [
        "/tmp/sock",
        "30",
        "--_prompt-file",
        "/tmp/TASK.md",
        "--cwd",
        "/tmp",
        "--project-dir",
        "/tmp/project",
    ]
    parser = workswarm_tools.build_parser()

    plain_args = parser.parse_args(base)
    assert workswarm_tools._model_connection_env(plain_args, base_env={}) is None

    monkeypatch.delenv("API_BASE", raising=False)
    monkeypatch.delenv("API_KEY", raising=False)
    monkeypatch.delenv("MODEL_NAME", raising=False)
    monkeypatch.delenv("MODEL_PROVIDER", raising=False)

    valid_args = parser.parse_args(
        [
            *base,
            "--model",
            "deepseek-test",
            "--api-base",
            "https://gateway.example/v1",
            "--api-key-env",
            "CUSTOM_SWARM_KEY",
            "--model-provider",
            "Anthropic",
        ]
    )
    child_env = workswarm_tools._model_connection_env(valid_args, base_env={"CUSTOM_SWARM_KEY": "tok-123"})
    assert child_env["API_BASE"] == "https://gateway.example/v1"
    assert child_env["API_KEY"] == "tok-123"
    assert child_env["MODEL_NAME"] == "deepseek-test"
    assert child_env["MODEL_PROVIDER"] == "Anthropic"
    assert "API_KEY" not in os.environ

    default_provider_args = parser.parse_args(
        [*base, "--model", "m", "--api-base", "http://127.0.0.1:8080/v1", "--api-key-env", "K"]
    )
    assert workswarm_tools._model_connection_env(default_provider_args, base_env={"K": "v"})["MODEL_PROVIDER"] == (
        "OpenAI"
    )

    with pytest.raises(SystemExit):
        parser.parse_args([*base, "--unknown-flag", "1"])


@pytest.mark.parametrize(
    ("extra_args", "env"),
    [
        (["--api-base", "https://gateway.example/v1", "--api-key-env", "K"], {"K": "v"}),
        (["--model", "m", "--api-base", "https://gateway.example/v1"], {"K": "v"}),
        (["--model", "m", "--model-provider", "OpenAI"], {}),
        (["--model", "m", "--api-base", "https://user:pass@gateway.example/v1", "--api-key-env", "K"], {"K": "v"}),
        (["--model", "m", "--api-base", "https://gateway.example/v1", "--api-key-env", "NOT-VALID"], {}),
        (["--model", "m", "--api-base", "https://gateway.example/v1", "--api-key-env", "MISSING_KEY"], {}),
        (["--model", "m", "--api-base", "https://gateway.example/v1", "--api-key-env", "K"], {"K": "a\nb"}),
    ],
)
def test_workswarm_tools_model_connection_env_rejects_invalid(extra_args, env):
    from corsi.adapters.worker.agentic import workswarm_tools

    parser = workswarm_tools.build_parser()
    base = [
        "/tmp/sock",
        "30",
        "--_prompt-file",
        "/tmp/TASK.md",
        "--cwd",
        "/tmp",
        "--project-dir",
        "/tmp/project",
    ]
    parsed = parser.parse_args([*base, *extra_args])
    with pytest.raises(ValueError):
        workswarm_tools._model_connection_env(parsed, base_env=env)


@pytest.mark.skipif(os.name != "posix", reason="Unix domain stage tool socket requires POSIX")
def test_workswarm_tools_main_forwards_model_connection_env_to_child(tmp_path, monkeypatch):
    from corsi.adapters.worker.agentic import workswarm_tools

    bound, _ = session(tmp_path)
    sdk = tmp_path / "sdk"
    package = sdk / "jiuwenswarm/channels/process_cli"
    package.mkdir(parents=True)
    for directory in (sdk / "jiuwenswarm", sdk / "jiuwenswarm/channels", package):
        (directory / "__init__.py").touch()
    receipt = tmp_path / "child_env.json"
    (package / "main.py").write_text(
        f"""import json, os, sys
from pathlib import Path
frame = json.loads(sys.stdin.readline())
Path({str(receipt)!r}).write_text(json.dumps({{
    "API_BASE": os.environ.get("API_BASE"),
    "API_KEY": os.environ.get("API_KEY"),
    "MODEL_NAME": os.environ.get("MODEL_NAME"),
    "MODEL_PROVIDER": os.environ.get("MODEL_PROVIDER"),
    "frame_model": frame.get("model"),
}}), encoding="utf-8")
print(json.dumps({{"event_type": "run.completed"}}), flush=True)
""",
        encoding="utf-8",
    )
    prompt = tmp_path / "TASK.md"
    prompt.write_text("Deliver change", encoding="utf-8")
    monkeypatch.setenv("PYTHONPATH", str(sdk))
    monkeypatch.setenv("WORKSWARM_TEST_KEY", "secret-val")
    monkeypatch.delenv("API_KEY", raising=False)
    with serve(bound, require_listing=True) as endpoint:
        rc = workswarm_tools.main(
            [
                str(endpoint),
                "15",
                "--_prompt-file",
                str(prompt),
                "--cwd",
                str(tmp_path),
                "--project-dir",
                str(tmp_path),
                "--model",
                "model-x",
                "--api-base",
                "http://127.0.0.1:18787/v1",
                "--api-key-env",
                "WORKSWARM_TEST_KEY",
                "--model-provider",
                "OpenAI",
            ]
        )
    assert rc == 0
    observed = json.loads(receipt.read_text(encoding="utf-8"))
    assert observed == {
        "API_BASE": "http://127.0.0.1:18787/v1",
        "API_KEY": "secret-val",
        "MODEL_NAME": "model-x",
        "MODEL_PROVIDER": "OpenAI",
        "frame_model": "model-x",
    }
    assert "API_KEY" not in os.environ
