# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Run Dsh using the trusted Broker."""

import hashlib
import json
import os
import subprocess
from dataclasses import asdict
from importlib.metadata import version
from pathlib import Path

from corsi.adapters.target.harness.pinned import PinnedBrokerAdapter
from corsi.adapters.target.harness.source import NodeSourceTarget
from corsi.harness.dsh import materialize_benchmark, release_identity, validate_resources
from corsi.harness.dsh.source import CORE_FILE
from corsi.harness.dsh.source.build import candidate_artifact
from corsi.substrate.metering.external_usage import UsageStats


class DshAdapter(PinnedBrokerAdapter):
    name = "dsh"
    wire_api = "messages"
    release_identity = staticmethod(release_identity)


class DshSourceAdapter(NodeSourceTarget, DshAdapter):
    name = "dsh-source"
    core_file = CORE_FILE
    candidate_artifact = staticmethod(candidate_artifact)
    materialize_peripherals = staticmethod(materialize_benchmark)


def bundled_runtime():
    from deepseek_harness_runtime import resolve_bundled_launch_args

    return resolve_bundled_launch_args(mode="exe")[0]


def verify_installation(expected, runtime, env, timeout):
    if expected != release_identity():
        raise ValueError("DSH Task release differs from the frozen control-plane identity")
    for package, key in (
        ("deepseek-harness-sdk", "sdk_version"),
        ("deepseek-harness-runtime-bin", "runtime_version"),
    ):
        if version(package) != expected[key]:
            raise ValueError(f"DSH installed {package} differs from the frozen release")
    reported = subprocess.check_output(
        [runtime, "--version"],
        env=env,
        timeout=min(timeout, 15),
        text=True,
        stderr=subprocess.PIPE,
    ).strip()
    if reported != expected["version"]:
        raise ValueError("DSH executable version differs from the frozen release")


def _plugin_entry(plugin, directory, index):
    """Make successful Cordis activation observable before admitting a prompt."""
    module = json.dumps(plugin.as_uri())
    receipt = directory / f"plugin-{index}.ready"
    wrapper = directory / f"plugin-{index}.mjs"
    wrapper.write_text(
        f"import {{apply as install}} from {module};\n"
        f"export * from {module};\n"
        "import {writeFileSync} from 'node:fs';\n"
        "export async function apply(ctx, config) {\n"
        "  const cleanup = await install(ctx, config);\n"
        f"  writeFileSync({json.dumps(str(receipt))}, 'ready');\n"
        "  return cleanup;\n"
        "}\n"
    )
    return dict(id=f"corsi-local-{index}", name=str(wrapper)), receipt


def _stage(source, private, tools_enabled):
    # The official profile otherwise attaches a second copy of the local
    # session log and package inventory to each upstream inference request.
    disabled_plugins = ("session-log-deepseek", "plugin-package-inventory-deepseek")
    rows = [dict(id=plugin, disabled=True) for plugin in disabled_plugins]
    receipts = {}
    if not tools_enabled:
        rows.append(dict(id="persistent-bash", disabled=True))
    if source is not None:
        validate_resources(source)
        instructions = source / "instructions.mjs"
        instructions.write_text(
            "export const inject = ['systemPrompt'];\n"
            "export function apply(ctx) { ctx.systemPrompt.section({name: 'corsi-instructions', "
            "order: 190, interpolate: false, text: " + json.dumps((source / "AGENTS.md").read_text()) + "}); }\n"
        )
        plugins = [instructions, *sorted((source / "plugins").glob("*.mjs"))]
        entries = []
        for index, plugin in enumerate(plugins):
            entry, receipt = _plugin_entry(plugin, private, index)
            entries.append(entry)
            receipts[plugin.relative_to(source).as_posix()] = receipt
        rows.append(dict(insert=entries))
    patch = private / "runtime.patch.yml"
    patch.write_text(json.dumps(rows))
    return patch, receipts


def run_task(question, source, working, private, *, llm, expected, timeout, tools_enabled, artifact=None, settle=None):
    output, steps, error = "", [], None
    try:
        home = private / "dsh"
        home.mkdir()
        env = {
            "HOME": str(private),
            "DSH_HOME": str(home),
            "PATH": "/usr/bin:/bin",
            "DSH_TELEMETRY_MODE": "off",
            "DSH_PRIMARY_RUNTIME": "",
        }
        if artifact is not None:
            from corsi.harness.dsh.source import checked_runtime

            runtime = checked_runtime(artifact, private)
        else:
            runtime = bundled_runtime()
        verify_installation(expected, runtime, env, timeout)
        patch, receipts = _stage(source, private, tools_enabled)
        # The official SDK inherits os.environ. Replace it before importing
        # the SDK and giving the runtime access to candidate JavaScript.
        os.environ.clear()
        os.environ.update(env)
        from deepseek_harness import DeepSeekHarness

        with Path(runtime).open("rb") as executable:
            runtime_digest = hashlib.file_digest(executable, "sha256").hexdigest()
        steps.append(
            dict(
                type="runtime_identity",
                agent_id="dsh",
                release=expected,
                launcher_sha256=runtime_digest,
                artifact=artifact,
            )
        )
        with DeepSeekHarness(
            dsh_bin=runtime,
            dsh_home=str(home),
            cwd=str(working),
            runtime_cwd=str(working),
            profile="sdk-minimal",
            patches=(str(patch),),
            base_url=llm["base_url"],
            api_key=llm["api_key"],
            model=llm["model_name"],
            max_tokens=llm["max_tokens"],
            reasoning_effort=llm.get("reasoning_effort"),
            request_timeout_seconds=timeout,
        ) as harness:
            missing = [name for name, path in receipts.items() if not path.is_file()]
            if missing:
                raise RuntimeError("DSH plugin did not activate: " + ", ".join(missing))
            result = harness.run(
                "CO-RSI task instruction follows.\n\n" + question,
                session_id="corsi-task",
            )
        steps.extend(dict(type="runtime_event", agent_id="dsh", record=event) for event in result.events)
        if settle is not None:
            settle()
            steps.append(dict(type="dsh_workspace_settled", finish_reason=result.finish_reason))
        if result.finish_reason != "completed":
            raise RuntimeError(f"DSH turn ended with {result.finish_reason}: {result.final_response}")
        output = result.final_response
    except Exception as failure:
        error = str(failure)
    receipt = dict(
        output=output,
        error=error,
        steps=steps,
        usage=asdict(UsageStats(usage_unknown=True)),
    )
    return receipt
