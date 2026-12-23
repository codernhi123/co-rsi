# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Run the pinned SDK in a supervised process with a private environment."""

import hashlib
import json
import subprocess
import sys
from importlib.metadata import version
from pathlib import Path

from codex_cli_bin import bundled_codex_path
from openai_codex import ApprovalMode, Codex, CodexConfig, Sandbox


def emit(stream, record):
    stream.write(json.dumps(record) + "\n")
    stream.flush()


def main():
    request = json.load(sys.stdin)
    upstream = json.loads(Path(__file__).parents[1].joinpath("upstream.json").read_bytes())
    if request["runtime_identity"] != upstream:
        raise ValueError("Frozen official Codex runtime identity differs from the Task image release")
    sdk = version("openai-codex")
    runtime = version("openai-codex-cli-bin")
    if sdk != upstream["version"] or runtime != sdk:
        raise ValueError("Codex SDK and runtime must match the pinned official release")
    artifact = request.get("source_artifact")
    binary = Path("/opt/corsi-source/codex") if artifact is not None else bundled_codex_path()
    with binary.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    if artifact is not None and digest != artifact["sha256"]:
        raise ValueError("Mounted Codex source artifact identity changed")
    if request.get("local_plugins"):
        commands = [["marketplace", "add", request["cwd"]]]
        commands.extend(["add", plugin] for plugin in request["local_plugins"])
        for command in commands:
            subprocess.run(
                [str(binary), "plugin", "--disable", "remote_plugin", *command],
                cwd=request["cwd"],
                stdout=subprocess.PIPE,
                check=True,
            )
    config = CodexConfig(
        cwd=request["cwd"],
        config_overrides=tuple(request["overrides"]),
        codex_bin=str(binary) if artifact is not None else None,
    )
    with Codex(config) as codex:
        emit(
            sys.stdout,
            dict(
                type="codex.runtime",
                release=upstream,
                sdk=sdk,
                runtime=runtime,
                binary_sha256=digest,
                **({"source_artifact": artifact} if artifact is not None else {}),
                server=codex.metadata.model_dump(mode="json"),
            ),
        )
        thread = codex.thread_start(
            cwd=request["cwd"],
            model=request["model"],
            ephemeral=True,
            approval_mode=ApprovalMode.deny_all,
            **({"sandbox": Sandbox.full_access} if request["broker_owned"] else {}),
        )
        turn = thread.turn(request["prompt"])
        answer = ""
        for event in turn.stream():
            payload = event.payload
            record = (
                payload.model_dump(mode="json", by_alias=True) if hasattr(payload, "model_dump") else payload.params
            )
            emit(sys.stdout, dict(type=event.method, payload=record))
            if event.method == "item/completed" and record["item"]["type"] == "agentMessage":
                answer = record["item"]["text"]
            if event.method == "turn/completed":
                terminal = record["turn"]
                emit(
                    sys.stdout,
                    dict(
                        type="codex.completed",
                        output=answer,
                        status=terminal["status"],
                        error=terminal.get("error"),
                    ),
                )


if __name__ == "__main__":
    main()
