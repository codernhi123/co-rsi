# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Run the locked JiuwenSwarm workspace runtime inside one sandbox."""

import json
import logging
import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile
from uuid import uuid4

import yaml

ROOT = Path(__file__).resolve().parent
SOURCE = ROOT / "sources/jiuwenswarm"


def _required(path):
    value = path.read_text(encoding="utf-8")
    if not value.strip():
        raise ValueError(f"Empty sandbox input: {path}")
    return value


def _request(workspace):
    return dict(
        schema_version="0.1",
        type="run",
        request_id=uuid4().hex,
        mode="agent.code.normal",
        system_prompt=_required(workspace / "prompts/system.md"),
        input=_required(workspace / "instruction.md"),
        workspace=dict(cwd=str(workspace), project_dir=str(workspace), trusted_dirs=[str(workspace)]),
        skills=[],
        mcp=[],
    )


def _environment(home):
    config_dir = home / "data/config"
    config_dir.mkdir(parents=True)
    logs = home / "logs"
    logs.mkdir()
    env = {"HOME": str(home), "PATH": os.environ["PATH"], "LANG": "C.UTF-8", "PYTHONUTF8": "1"}
    for key in ("OPENAI_BASE_URL", "OPENAI_API_KEY", "OPENAI_MODEL"):
        value = os.environ.get(key, "").strip()
        if not value:
            raise ValueError(f"Missing sandbox variable: {key}")
        env[key] = value
    config = yaml.safe_load(_required(SOURCE / "jiuwenswarm/resources/config.yaml"))
    config.update(preferred_language="en", progressive_tool_enabled=False, setup_guide={"enabled": False})
    config["models"] = {
        "defaults": [
            dict(
                model_id="sandbox",
                is_default=True,
                model_client_config=dict(
                    api_key="${OPENAI_API_KEY}",
                    api_base="${OPENAI_BASE_URL}",
                    model_name="${OPENAI_MODEL}",
                    client_provider="OpenAI",
                    verify_ssl=True,
                ),
                model_config_obj={},
            )
        ]
    }
    # Keep background model calls and cross-task learning out of the sandbox budget.
    for section in ("rsi", "symphony", "task_memory", "auto_recap"):
        config[section]["enabled"] = False
    config["symphony"]["evolution"]["flow"]["enabled"] = False
    config["react"]["evolution"]["skill_evolution"] = False
    config["react"]["ttse"].update(enabled=False, evolve_enabled=False, dream_enabled=False)
    config["memory"]["engine"] = "none"
    config["memory"].setdefault("plugin", {})["default_enabled"] = False
    config["modes"]["agent"]["memory"]["enabled"] = False
    # agent.code.normal defaults to project memory independently of agent.memory.
    code_memory = config["modes"].setdefault("code", {}).setdefault("memory", {})
    code_memory.update(enabled=False, auto_coding_memory=False)
    (config_dir / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    return dict(
        env,
        JIUWENSWARM_DATA_DIR=str(config_dir.parent),
        JIUWENSWARM_CONFIG_DIR=str(config_dir),
        JIUWENSWARM_HOME=str(home),
        JIUWENSWARM_EVAL_SKIP_PROCESS_HISTORY="1",
        CORSI_JIUWEN_LOG_DIR=str(logs),
        OPENJIUWEN_RUNTIME_LOG_DIR=str(logs),
        OPENJIUWEN_RUNTIME_LOG_FILE=str(logs / "runtime.log"),
        CORSI_JIUWEN_SOURCE=str(SOURCE),
        CORSI_CORE_SOURCE=str(ROOT / "sources/agent-core"),
    )


def _check_result(output, request_id):
    terminal = None
    for line in output:
        row = json.loads(line)
        if terminal or row.get("request_id") != request_id or row.get("schema_version") != "0.1":
            raise RuntimeError("Unexpected JiuwenSwarm response")
        if row.get("type") == "result":
            terminal = row
        elif row.get("type") != "event":
            raise RuntimeError("Unexpected JiuwenSwarm record")
    if not terminal or terminal.get("status") != "completed":
        raise RuntimeError("Missing successful JiuwenSwarm result")
    code = terminal.get("exit_code")
    if type(code) is not int or code != 0 or terminal.get("error") is not None:
        raise RuntimeError("JiuwenSwarm did not complete the sandbox task")


def _diagnose(errors, env, reason):
    # Only relay the tail of stderr; JSONL events contain task and model content.
    size = errors.seek(0, os.SEEK_END)
    errors.seek(max(0, size - 4096))
    detail = errors.read().decode("utf-8", errors="replace")
    for name in ("OPENAI_API_KEY", "OPENAI_BASE_URL"):
        detail = detail.replace(env[name], "[redacted]")
    logging.getLogger(__name__).error("JiuwenSwarm: %s\n%s", reason, detail[-3000:])


def main(workspace=None):
    workspace = workspace or Path.cwd()
    request = _request(workspace)
    with TemporaryDirectory(prefix="sandbox-", dir="/tmp" if os.name == "posix" else None) as directory:
        home = Path(directory)
        env = _environment(home)
        # Avoid copying traces or model credentials into the graded workspace.
        with TemporaryFile(dir=home) as output, TemporaryFile(dir=home) as errors:
            result = subprocess.run(
                [sys.executable, "-B", str(ROOT / "runtime/run_agent.py"), "--workspace-agentos"],
                cwd=home,
                env=env,
                input=json.dumps(request).encode(),
                stdout=output,
                stderr=errors,
                check=False,
            )
            try:
                output.seek(0)
                _check_result(output, request["request_id"])
            except (RuntimeError, ValueError, AttributeError) as exc:
                _diagnose(errors, env, str(exc))
                return result.returncode or 1
            if result.returncode:
                _diagnose(errors, env, f"Process exited with code {result.returncode}")
                return result.returncode
    return 0


if __name__ == "__main__":
    sys.exit(main())
