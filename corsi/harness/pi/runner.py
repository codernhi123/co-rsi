# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Run Pi using the trusted Broker."""

import json
import subprocess
from dataclasses import asdict
from pathlib import Path

from corsi.adapters.target.harness.pinned import PinnedBrokerAdapter
from corsi.adapters.target.harness.source import NodeSourceTarget
from corsi.adapters.worker.agentic.cli import completion, json_events, pi_json_arguments
from corsi.harness.pi import materialize_benchmark, release_identity, validate_resources
from corsi.harness.pi.source import CORE_FILE
from corsi.harness.pi.source.build import candidate_artifact
from corsi.harness.source_artifact import sha256_file
from corsi.substrate.metering.external_usage import UsageStats
from corsi.substrate.process.supervision import ProcessRun

NODE = "/opt/corsi-pi-node"
INSTALL = Path("/opt/corsi-pi")
CLI = Path("dist/bundle/cli.js")


class PiAdapter(PinnedBrokerAdapter):
    name = "pi"
    wire_api = "chat_completions"
    release_identity = staticmethod(release_identity)


class PiSourceAdapter(NodeSourceTarget, PiAdapter):
    name = "pi-source"
    core_file = CORE_FILE
    candidate_artifact = staticmethod(candidate_artifact)
    materialize_peripherals = staticmethod(materialize_benchmark)


def _extension_args(source, private):
    extensions, args, receipts = sorted((source / "extensions").glob("*.mjs")), [], []
    for index, extension in enumerate(extensions):
        wrapper, receipt = private / f"extension-{index}.mjs", private / f"extension-{index}.ready"
        wrapper.write_text(
            "import { writeFileSync } from 'node:fs';\n"
            f"import activate from {json.dumps(extension.as_uri())};\n"
            "export default async function (pi) {\n"
            "  const result = await activate(pi);\n"
            f"  writeFileSync({json.dumps(str(receipt))}, 'ready');\n"
            "  return result;\n}\n"
        )
        args.extend(("-e", str(wrapper)))
        receipts.append((extension.name, str(receipt)))
    if receipts:
        gate = private / "extension-gate.mjs"
        gate.write_text(
            "import { existsSync } from 'node:fs';\n"
            f"const receipts = {json.dumps(receipts)};\n"
            "export default function (pi) {\n"
            "  pi.on('input', () => {\n"
            "    if (receipts.some(([, path]) =>"
            " !existsSync(path))) return { action: 'handled' };\n"
            "  });\n"
            "}\n"
        )
        args[:0] = ["-e", str(gate)]
    return args, receipts


def _stage(source, private, tools_enabled):
    args = [
        "--no-session",
        "--offline",
        "--no-approve",
        "--no-extensions",
        "--no-mcp",
        "--no-skills",
        "--no-prompt-templates",
        "--no-context-files",
    ]
    receipts = []
    if source is not None:
        validate_resources(source)
        extension_args, receipts = _extension_args(source, private)
        args += ["--append-system-prompt", str(source / "AGENTS.md"), *extension_args]
    if not tools_enabled:
        args += ["--no-tools"]
    return args, receipts


def _verify(expected, runtime, env, timeout):
    if expected != release_identity():
        raise ValueError("Pi Task release differs from frozen control-plane identity")
    expected_install = json.loads((INSTALL / "upstream.json").read_bytes())
    declared = json.loads((runtime / "package.json").read_bytes())
    if expected_install != expected or (declared["name"], declared["version"]) != (
        expected["package"],
        expected["version"],
    ):
        raise ValueError("Pi installed package differs from the frozen release")
    cli = runtime / CLI
    for command, want in (
        ([NODE, "--version"], "v" + expected["node_version"]),
        ([NODE, str(cli), "--version"], expected["version"]),
    ):
        actual = subprocess.check_output(
            command, env=env, text=True, timeout=min(timeout, 15), stderr=subprocess.PIPE
        ).strip()
        if actual != want:
            raise ValueError("Pi CLI or Node version differs from the frozen release")
    return cli


async def run_task(question, source, working, private, *, llm, expected, timeout, tools_enabled, artifact=None):
    answer, steps, error = "", [], None
    try:
        home = private / "pi"
        home.mkdir()
        env = {
            "HOME": str(private),
            "PATH": "/usr/bin:/bin",
            "PI_CODING_AGENT_DIR": str(home),
            "PI_OFFLINE": "1",
            "PI_TELEMETRY": "0",
        }
        runtime = INSTALL / "node_modules" / release_identity()["package"]
        if artifact is not None:
            from corsi.harness.pi.source import checked_runtime

            runtime = checked_runtime(artifact, private, INSTALL)
        cli = _verify(expected, runtime, env, timeout)
        args, receipts = _stage(source, private, tools_enabled)
        provider = dict(
            baseUrl=llm["base_url"],
            api="openai-completions",
            apiKey=llm["api_key"],
            compat=dict(
                supportsStore=False,
                supportsDeveloperRole=False,
                supportsReasoningEffort=False,
                maxTokensField="max_tokens",
            ),
            models=[dict(id=llm["model_name"], input=["text"], maxTokens=llm["max_tokens"])],
        )
        (home / "models.json").write_text(json.dumps(dict(providers=dict(corsi=provider))))
        steps.append(
            dict(
                type="runtime_identity",
                agent_id="pi",
                release=expected,
                cli_sha256=sha256_file(cli),
                node_sha256=sha256_file(Path(NODE)),
                artifact=artifact,
            )
        )
        argv = [
            NODE,
            str(cli),
            *pi_json_arguments(llm["model_name"], "corsi"),
            *args,
            "--",
            "CO-RSI task instruction follows.\n\n" + question,
        ]
        process = ProcessRun()
        stdout, stderr = await process.execute(
            argv,
            b"",
            cwd=working,
            env=env,
            timeout=timeout,
            output_limit=8 * 1024 * 1024,
            fail_on_output_limit=True,
        )
        missing = [name for name, receipt in receipts if not Path(receipt).is_file()]
        if missing:
            raise RuntimeError("Pi extension did not activate: " + ", ".join(missing))
        events = list(json_events(stdout))
        steps.extend(dict(type="runtime_event", agent_id="pi", record=e) for e in events)
        if process.cleanup_error or not completion("pi", process.process.returncode, stdout):
            failures = [
                row["message"].get("errorMessage")
                for row in events
                if isinstance(row.get("message"), dict) and row["message"].get("errorMessage")
            ]
            detail = failures[-1] if failures else stderr.decode(errors="replace")[-1200:]
            raise RuntimeError("Pi did not complete its CLI turn: " + detail)
        final = next(row for row in reversed(events) if row["type"] == "agent_end")
        assistant = next(row for row in reversed(final["messages"]) if row["role"] == "assistant")
        answer = "".join(part["text"] for part in assistant["content"] if part["type"] == "text")
    except Exception as failure:
        error = str(failure)
    receipt = dict(
        output=answer,
        error=error,
        steps=steps,
        usage=asdict(UsageStats(usage_unknown=True)),
    )
    return receipt
