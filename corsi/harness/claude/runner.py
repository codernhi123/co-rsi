# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Claude Code using the trusted Messages Broker."""

import asyncio
import os
import subprocess
from dataclasses import asdict, is_dataclass

from corsi.adapters.target.harness.pinned import PinnedBrokerAdapter
from corsi.harness.claude import bundled_cli, release_identity, validate_resources
from corsi.harness.source_artifact import sha256_file
from corsi.substrate.metering.external_usage import UsageStats


class ClaudeAdapter(PinnedBrokerAdapter):
    name = "claude"
    wire_api = "messages"
    release_identity = staticmethod(release_identity)


def _cli(expected, env, timeout):
    if expected != release_identity():
        raise ValueError("Claude Code Task release differs from frozen control-plane identity")
    cli = bundled_cli(expected)
    reported = subprocess.check_output(
        [str(cli), "--version"],
        env=env,
        timeout=min(timeout, 15),
        text=True,
        stderr=subprocess.PIPE,
    ).split()
    if not reported or reported[0] != expected["cli_version"]:
        raise ValueError("Bundled Claude Code CLI differs from frozen release")
    return cli


def _stage(source):
    if source is None:
        return "", {}
    skills = validate_resources(source)
    return (source / "AGENTS.md").read_text(), {source / "plugins" / plugin: names for plugin, names in skills.items()}


async def _query(model, question, working, instructions, plugins, tools_enabled, cli, steps):
    from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient, ResultMessage

    skills = sorted(name for names in plugins.values() for name in names)
    tools = ["Read", "Edit", "Write", "Bash"] if tools_enabled else []
    options = ClaudeAgentOptions(
        cli_path=cli,
        cwd=working,
        model=model,
        system_prompt=instructions or "Complete the CO-RSI task.",
        setting_sources=[],
        strict_mcp_config=True,
        permission_mode="dontAsk",
        tools=tools + (["Skill"] if skills else []),
        allowed_tools=tools,
        skills=skills or None,
        plugins=[dict(type="local", path=str(path)) for path in sorted(plugins)],
        extra_args={"no-session-persistence": None},
    )
    async with ClaudeSDKClient(options) as client:
        info = await client.get_server_info()
        commands = {command["name"] for command in (info or {}).get("commands", [])}
        missing = set(skills) - commands
        if missing:
            raise ValueError("Claude Code did not load local Skills: " + ", ".join(sorted(missing)))
        steps.append(dict(type="extension_inventory", agent_id="claude", skills=skills))
        await client.query("CO-RSI task instruction follows.\n\n" + question)
        async for event in client.receive_response():
            if is_dataclass(event):
                steps.append(
                    dict(
                        type="runtime_event", agent_id="claude", record=dict(type=type(event).__name__, **asdict(event))
                    )
                )
            if isinstance(event, ResultMessage):
                if event.is_error or event.subtype != "success" or event.result is None:
                    raise RuntimeError("Claude Code task failed: " + (event.result or event.subtype))
                return event.result
    raise RuntimeError("Claude Code SDK stream ended without a terminal result")


async def run_task(question, source, working, private, *, llm, expected, timeout, tools_enabled):
    answer, steps, error = "", [], None
    try:
        config_dir = private / "state"
        config_dir.mkdir()
        env = {
            "HOME": str(private),
            "CLAUDE_CONFIG_DIR": str(config_dir),
            "PATH": "/usr/bin:/bin",
            "ANTHROPIC_API_KEY": llm["api_key"],
            "ANTHROPIC_BASE_URL": llm["base_url"].removesuffix("/v1"),
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            "DISABLE_AUTOUPDATER": "1",
            "CLAUDE_CODE_MAX_OUTPUT_TOKENS": str(llm["max_tokens"]),
        }
        cli = _cli(expected, env, timeout)
        instructions, plugins = _stage(source)
        # The SDK merges options.env into its parent environment.
        os.environ.clear()
        os.environ.update(env)
        steps.append(dict(type="runtime_identity", agent_id="claude", release=expected, cli_sha256=sha256_file(cli)))
        async with asyncio.timeout(timeout):
            answer = await _query(
                llm["model_name"], question, working, instructions, plugins, tools_enabled, cli, steps
            )
    except Exception as failure:
        error = str(failure) or type(failure).__name__
    return dict(output=answer, steps=steps, usage=asdict(UsageStats(usage_unknown=True)), error=error)
