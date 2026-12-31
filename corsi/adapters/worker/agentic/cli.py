# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""CLI protocols for external coding Agents, independent of a benchmark."""

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

COMMANDS = dict(
    workswarm="jiuwenswarm-process",
    codex="codex",
    pi="pi",
    jiuwenswarm_isolated="/opt/corsi-env/bin/python",
    jiuwenswarm="jiuwenswarm-acp",
    claude="claude",
    dsh="dsh",
)
ACP_BACKENDS = frozenset(("workswarm", "jiuwenswarm", "codex", "pi", "claude", "dsh"))
NATIVE_TOOL_BACKENDS = frozenset(("workswarm", "codex", "pi", "jiuwenswarm_isolated"))
BASE_ENV = (
    "PATH",
    "HOME",
    "USERPROFILE",
    "SYSTEMROOT",
    "WINDIR",
    "COMSPEC",
    "PATHEXT",
    "TEMP",
    "TMP",
    "TMPDIR",
    "LANG",
    "LC_ALL",
)


def normalize_agent(config):
    from corsi.substrate.configuration import fields, text

    agent = fields(
        config,
        dict(backend="workswarm", command="", args=[], model="", provider="", env=[], stdin=False),
    )
    if agent["backend"] not in (*COMMANDS, "command"):
        raise ValueError("Unknown Agent backend")
    for key in ("command", "model", "provider"):
        if not isinstance(agent[key], str):
            raise ValueError(f"agent.{key} requires text")
        if agent[key] and not agent[key].strip():
            raise ValueError(f"agent.{key} cannot contain only whitespace")
    if not isinstance(agent["stdin"], bool):
        raise ValueError("agent.stdin requires boolean")
    for key in ("args", "env"):
        if not isinstance(agent[key], list) or any(not isinstance(v, str) for v in agent[key]):
            raise ValueError(f"agent.{key} requires a string list")
    if any(not name.isidentifier() for name in agent["env"]):
        raise ValueError("agent.env accepts environment variable names, not values")
    placeholders = {
        "workspace",
        "state_dir",
        "prompt_file",
        "prompt",
        "session_id",
        "model",
        "provider",
        "python",
    }
    if any(set(re.findall(r"\{([a-z_]+)\}", arg)) - placeholders for arg in agent["args"]):
        raise ValueError("Unknown Agent argument placeholder")
    if any(re.match(r"^--(?:api-key|password|token|authorization)(?:=|$)", arg, re.I) for arg in agent["args"]):
        raise ValueError("Pass credentials through agent.env or Agent configuration, not CLI arguments")
    if agent["backend"] == "command":
        text(agent["command"], "agent.command")
        if not agent["stdin"] and not any("{prompt_file}" in a or "{prompt}" in a for a in agent["args"]):
            raise ValueError("Custom command must receive {prompt_file}, {prompt}, or stdin")
    elif agent["stdin"]:
        raise ValueError("stdin is controlled by the built-in backend protocol")
    elif agent["provider"] and agent["backend"] != "pi":
        raise ValueError("provider is a Pi option; configure other providers in the Agent or args")
    if agent["backend"] == "pi" and agent["provider"] and not agent["model"]:
        raise ValueError("Pi provider requires model")
    return agent


def pi_json_arguments(model="", provider="", *, session_dir=None, session_id=None):
    """The shared Pi single-shot JSON CLI protocol."""
    argv = ["--print", "--mode", "json"]
    if session_dir is not None:
        argv += ["--session-dir", str(session_dir), "--session-id", session_id]
    if model:
        argv += ["--model", model]
    if provider:
        argv += ["--provider", provider]
    return argv


def json_events(output):
    for line in output.splitlines() if isinstance(output, (str, bytes)) else output:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            yield event


def _is_python_executable(candidate):
    path = Path(candidate)
    return path.is_absolute() and path.name.startswith("python") and path.is_file() and os.access(path, os.X_OK)


def _interpreter_from_exec(tokens):
    if not tokens or tokens[0] != "exec":
        return None
    index = 1
    while index < len(tokens):
        token = tokens[index]
        if token == "--":
            index += 1
            break
        if token == "-a":
            index += 2
            continue
        if token in ("-c", "-l"):
            index += 1
            continue
        break
    if index < len(tokens) and _is_python_executable(tokens[index]):
        return tokens[index]
    return None


def _interpreter_from_script(entry):
    if not entry.is_file():
        return None
    try:
        with entry.open("rb") as stream:
            raw = stream.read(4096)
    except OSError:
        return None
    if not raw.startswith(b"#!"):
        return None
    lines = raw.decode("utf-8", errors="replace").splitlines()
    if not lines:
        return None
    try:
        shebang_tokens = shlex.split(lines[0][2:].strip())
    except ValueError:
        shebang_tokens = []
    if shebang_tokens and _is_python_executable(shebang_tokens[0]):
        return shebang_tokens[0]
    for line in lines[1:]:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        try:
            tokens = shlex.split(stripped, comments=True)
        except ValueError:
            continue
        resolved = _interpreter_from_exec(tokens)
        if resolved is not None:
            return resolved
    return None


def _resolve_workswarm_interpreter(executable):
    if not executable:
        return sys.executable
    entry = Path(executable)
    from_script = _interpreter_from_script(entry)
    if from_script is not None:
        return from_script
    for directory in (entry.resolve().parent, entry.parent):
        installed = directory / "python"
        if installed.is_file():
            return str(installed)
    return sys.executable


def launch(agent, workspace, state, prompt_file, session_id, *, trusted_dirs=(), tool_arguments=()):
    values = dict(
        workspace=str(workspace),
        state_dir=str(state),
        prompt_file=str(prompt_file),
        session_id=session_id,
        model=agent["model"],
        provider=agent["provider"],
        python=sys.executable,
        prompt=prompt_file.read_text(encoding="utf-8"),
    )
    args = []
    for argument in agent["args"]:
        for name, value in values.items():
            argument = argument.replace("{" + name + "}", value)
        args.append(argument)
    backend = agent["backend"]
    raw_command = agent["command"] or COMMANDS.get(backend, "")
    argv = [raw_command.replace("{python}", sys.executable), *args]
    stdin = None
    if backend == "workswarm":
        if tool_arguments:
            if not agent["command"] or Path(agent["command"]).name == "jiuwenswarm-process":
                shim = str(Path(__file__).with_name("workswarm_tools.py"))
                interpreter = _resolve_workswarm_interpreter(shutil.which(agent["command"] or COMMANDS[backend]))
                argv = [interpreter, shim, *tool_arguments[1:], *args]
            else:
                # Container and custom isolation launchers implement this dispatch flag.
                argv[1:1] = tool_arguments
        project_dir = state / "project"
        project_dir.mkdir(exist_ok=True)
        argv += [
            "--_prompt-file",
            str(prompt_file),
            "--session",
            session_id,
            "--cwd",
            str(state),
            "--project-dir",
            str(project_dir),
            "--trusted-dir",
            str(workspace),
            "--mode",
            "code",
        ]
        for directory in trusted_dirs:
            argv += ["--trusted-dir", str(directory)]
        if agent["model"]:
            argv += ["--model", agent["model"]]
    elif backend == "codex":
        argv += [
            "exec",
            "--json",
            "--sandbox",
            "workspace-write",
            "--cd",
            str(workspace),
            "--skip-git-repo-check",
            "--config",
            'approval_policy="never"',
            "--output-last-message",
            str(state / "last-message.txt"),
        ]
        argv += tool_arguments
        if agent["model"]:
            argv += ["--model", agent["model"]]
        argv += ["-"]
        stdin = values["prompt"]
    elif backend == "pi":
        argv += pi_json_arguments(
            agent["model"], agent["provider"], session_dir=state / "sessions", session_id=session_id
        )
        argv += tool_arguments
        argv += ["--", "Read " + str(prompt_file) + " and complete the source delivery task in it."]
    elif backend == "jiuwenswarm_isolated":
        argv = [
            agent["command"] or COMMANDS[backend],
            "-m",
            "corsi.adapters.worker.isolated.cli",
            "--workspace",
            str(workspace),
            "--state-dir",
            str(state),
            "--prompt-file",
            str(prompt_file),
            "--model",
            agent["model"],
            *args,
            *tool_arguments,
        ]
    elif agent["stdin"]:
        stdin = values["prompt"]
    return dict(argv=argv, stdin=stdin, cwd=str(state if backend == "workswarm" else workspace))


def completion(backend, code, output):
    """Exit status is delivery status, never a correctness or performance claim."""
    if code != 0:
        return False
    if backend in ("codex", "pi"):
        events = []
        failed = False
        for event in json_events(output):
            events.append(event.get("type"))
            message = event.get("message", {})
            if isinstance(message, dict) and message.get("stopReason") in ("error", "aborted"):
                failed = True
        if backend == "codex":
            return "turn.completed" in events and not any(t in events for t in ("turn.failed", "error"))
        return "agent_end" in events and not failed and "error" not in events
    return True


class AgentCommand:
    """Run inside a nested ProcessExecutor worker and inherit its process group.

    The existing supervisor bounds execution and kills the CLI's entire group,
    including on parent death and after a successful leader leaves children.
    """

    @staticmethod
    def run(request):
        outer_scopes = request.get("outer_scopes")
        if outer_scopes:
            from corsi.substrate.process.process_scope import admission, register

            directory = Path(outer_scopes)
            with admission(directory):
                register(directory, os.getpgrp(), source="nested-agent")
        env = {name: os.environ[name] for name in (*BASE_ENV, *request["env"]) if name in os.environ}
        temporary = request.get("temporary_directory")
        if temporary is not None:
            # Platform-created, per-call state; the UID launcher also consumes
            # CORSI_AGENT_TMP before clearing ambient environment.
            directory = Path(temporary)
            if not directory.is_absolute() or not directory.is_dir():
                raise ValueError("Agent temporary directory must exist and be absolute")
            env.update({name: str(directory) for name in ("TMPDIR", "TMP", "TEMP", "CORSI_AGENT_TMP")})
        with Path(request["log"]).open("wb") as stream:
            process = subprocess.Popen(
                request["argv"],
                cwd=request["workspace"],
                env=env,
                stdin=subprocess.PIPE if request["stdin"] is not None else subprocess.DEVNULL,
                stdout=stream,
                stderr=subprocess.STDOUT,
            )
            process.communicate(None if request["stdin"] is None else request["stdin"].encode())
        return dict(code=process.returncode)
