# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Command-line entry points for Recipe runs and committed reports."""

import argparse
import io
import json
import os
import signal
import sys
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from dataclasses import asdict
from pathlib import Path


class CliConfigurationError(ValueError):
    pass


class CliTerminationUncertain(RuntimeError):
    pass


class _ArgumentExit(Exception):
    def __init__(self, code, message):
        self.message = message or ""
        self.code = code
        super().__init__(code)


class _ArgumentParser(argparse.ArgumentParser):
    @staticmethod
    def exit(status=0, message=None):
        raise _ArgumentExit(status, message)


def _parser():
    from corsi import __version__
    from corsi.harness.registry import CLOSED_SOURCE_HARNESSES, HARNESSES

    parser = _ArgumentParser(
        prog="corsi",
        description="Prepare, run, and inspect CO-RSI experiments.",
        epilog="Use corsi COMMAND --help for options and examples.",
    )
    parser.add_argument("--version", action="version", version=f"corsi {__version__}")
    commands = parser.add_subparsers(dest="command", required=True, title="commands")
    meta = commands.add_parser(
        "meta-agent",
        help="[Experimental] Monitor and narrowly repair a running experiment.",
        description="[Experimental] Monitor and narrowly repair a running experiment.",
    )
    meta.add_argument("action", choices=("monitor", "tick", "status"))
    meta.add_argument("--output", required=True, type=Path)
    meta.add_argument("--workspace", required=True, type=Path)
    meta.add_argument("--config", required=True, type=Path)
    meta.add_argument("--format", choices=("text", "json"), default="json")
    hotfix = commands.add_parser(
        "hotfix",
        help="[Experimental] Queue a component patch for the next evolution round.",
        description="[Experimental] Queue a component patch for the next evolution round.",
    )
    hotfix.add_argument("--output", required=True, type=Path)
    hotfix.add_argument("--patch", type=Path, help="Recipe-shaped component/resource YAML patch; omit to inspect.")
    hotfix.add_argument("--reason", default="")
    hotfix.add_argument("--expected-revision", type=int)
    hotfix.add_argument(
        "--pythonpath",
        action="append",
        default=None,
        help="Workspace import root override for an existing relocated run (repeatable).",
    )
    hotfix.add_argument("--format", choices=("text", "json"), default="json")
    checkpoint = commands.add_parser("checkpoint", help="List or branch from recorded history.")
    actions = checkpoint.add_subparsers(dest="checkpoint_action", required=True)
    for action in ("list", "preview", "create"):
        sub = actions.add_parser(action)
        sub.add_argument("--source", type=Path, required=True)
        sub.add_argument("--format", choices=("text", "json"), default="json")
        sub.add_argument(
            "--pythonpath",
            action="append",
            default=None,
            help="Workspace import root override for a relocated source run (repeatable).",
        )
        if action != "list":
            sub.add_argument("--source-run-id", required=True)
            point = sub.add_mutually_exclusive_group(required=True)
            point.add_argument("--node-id")
            point.add_argument("--checkpoint-id")
            sub.add_argument("--snapshot-id")
            sub.add_argument("--override", type=Path, help="YAML mapping of Recipe overrides.")
            sub.add_argument("--output", type=Path, required=action == "create")
    summaries = {
        "prepare": "Prepare inputs and save the resolved Recipe.",
        "run": "Start or resume an evolution run.",
        "evaluate": "Evaluate a baseline or a recorded snapshot.",
        "report": "Read, compare, or summarize recorded results.",
    }
    descriptions = {
        "prepare": "Prepare an Experiment or Recipe without running evolution or evaluation.",
        "run": "Start from an Experiment YAML or Recipe, or resume from saved inputs in the original directory.",
        "evaluate": "Evaluate the initial snapshot of an Experiment or a snapshot already recorded in a run.",
        "report": "Read committed results by default. Use one of the report modes to publish or compare results.",
    }
    examples = {
        "prepare": (
            "Examples:\n"
            "  corsi prepare --config examples/searchqa/recipe.yaml --output run-dir\n"
            "  corsi prepare --resume --output run-dir\n"
            "  corsi prepare --resume --recipe recipe.yaml --output run-dir\n\n"
            "For a direct Recipe, pass the original --recipe if preparation stopped\n"
            "before saving the run identity. Experiments resume from saved configuration.\n"
            "If none was saved, rerun the original --config command in a new directory."
        ),
        "run": (
            "Examples:\n"
            "  corsi run --config examples/searchqa/recipe.yaml --output run-dir --audit-final\n"
            "  corsi run --recipe recipe.yaml --output recipe-run\n"
            "  corsi run --resume --output run-dir --audit-final\n\n"
            "A completed audit is shown as final_complete for an Experiment or\n"
            "final_audit.complete for a direct Recipe. Cumulative usage includes the audit."
        ),
        "evaluate": (
            "Examples:\n"
            "  corsi evaluate --config examples/searchqa/recipe.yaml --output baseline-dir\n"
            "  corsi evaluate --config eval.yaml --output transfer-dir --from-run source-dir\n"
            "  corsi evaluate --output run-dir --snapshot"
            " SNAPSHOT_ID --split val --evaluation-id check-1\n\n"
            "For a recorded snapshot, omit --config and --resume.\n"
            "Use the same evaluation ID, snapshot, and split to continue or reuse\n"
            "results under saved run conditions. Use a new ID for an independent repeat.\n"
            "Manual evaluations use the original run budget and deadline."
        ),
        "report": (
            "Examples:\n"
            "  corsi report --output run-dir --format json\n"
            "  corsi report --index --output experiments-dir\n"
            "  corsi report --output run-dir --compare baseline-dir\n\n"
            "For scripts, JSON results go to stdout and diagnostics to stderr.\n"
            "Exit 0 means the requested report operation succeeded. A readable run can\n"
            "still be incomplete or failed."
        ),
    }
    output_help = {
        "prepare": "Directory for prepared inputs. Use a new or empty directory, or the original path with --resume.",
        "run": (
            "Experiment output or direct Recipe run directory. With --resume, reuse the exact original --output path."
        ),
        "evaluate": (
            "Baseline Experiment output or the existing Experiment or Recipe directory that contains the snapshot."
        ),
        "report": (
            "Experiment or Recipe run directory. For --index, use a parent directory or a single managed Experiment."
        ),
    }
    resume_help = {
        "prepare": "Continue preparation in the original output directory. Omit --config. "
        "For a direct Recipe, pass the original --recipe if needed.",
        "run": "Resume in the original output directory, including a saved baseline Experiment.",
        "evaluate": "Resume a baseline in its original Experiment output directory.",
    }
    config_help = "Configuration YAML path (Agent or Workspace)."
    format_help = "Output format (default: text)."
    cache_help = "Directory to use for the Experiment dataset cache."
    for name, summary in summaries.items():
        command = commands.add_parser(
            name,
            help=summary,
            description=descriptions.get(name),
            epilog=examples.get(name),
            formatter_class=argparse.RawDescriptionHelpFormatter,
        )
        command.add_argument("--format", choices=("text", "json"), default="text", help=format_help)
        command.add_argument("--output", required=True, type=Path, help=output_help.get(name))
        if name != "report":
            inputs = command.add_mutually_exclusive_group()
            inputs.add_argument(
                "--config",
                type=Path,
                help=(
                    config_help + " Evaluates the initial snapshot on Test, including for evolution YAML."
                    if name == "evaluate"
                    else config_help
                ),
            )
            if name != "evaluate":
                inputs.add_argument(
                    "--recipe",
                    type=Path,
                    help="Alias for --config on direct Workspace configurations.",
                )
            if name == "prepare":
                command.add_argument(
                    "--recipe-base-dir",
                    type=Path,
                    help="Resolve relative inputs of a copied Workspace --recipe from its original directory.",
                )
            resume = command if name == "prepare" else inputs
            resume.add_argument("--resume", action="store_true", help=resume_help.get(name))
            command.add_argument("--dataset-cache", type=Path, help=cache_help)
            command.add_argument(
                "--offline",
                action="store_true",
                help="Use cached Experiment data only. Model access follows the configuration.",
            )
            if name in ("run", "evaluate"):
                pythonpath_help = (
                    "Workspace import root override when resuming a relocated run with --resume (repeatable)."
                    if name == "run"
                    else "Workspace import root override for an existing run with --resume or --snapshot (repeatable)."
                )
                command.add_argument(
                    "--pythonpath",
                    action="append",
                    default=None,
                    help=pythonpath_help,
                )
        if name in ("evaluate", "prepare"):
            command.add_argument(
                "--from-run",
                type=Path,
                help="Source run directory to extract evolved resources from for frozen transfer.",
            )
            command.add_argument(
                "--resources",
                action="append",
                help="Resource categories to transfer (comma-separated or repeatable). Requires --from-run.",
            )
        if name == "evaluate":
            command.add_argument("--snapshot", help="Recorded snapshot ID. Pass with --split and --evaluation-id.")
            command.add_argument(
                "--split",
                choices=("train", "val", "test"),
                help="Task split. Test requires finished evolution and a final eligible snapshot.",
            )
            command.add_argument(
                "--evaluation-id",
                help="Unique request ID within this run. baseline, test-audit, "
                "sealed-audit, and IDs starting with attempt- are reserved.",
            )
        if name == "run":
            command.add_argument(
                "--audit-final",
                action="store_true",
                help="Evaluate the selected final version on"
                " Test when the run is eligible. On resume, "
                "reuse a complete Test audit already recorded for the same selected snapshot.",
            )
        if name == "report":
            report_mode = command.add_mutually_exclusive_group()
            report_mode.add_argument(
                "--refresh",
                action="store_true",
                help="Regenerate reading pages for a managed Experiment or direct Recipe run.",
            )
            report_mode.add_argument(
                "--index",
                action="store_true",
                help="Write summaries and an index of managed Experiments.",
            )
            report_mode.add_argument(
                "--compare",
                type=Path,
                metavar="BASELINE",
                help="Compare the run at --output with BASELINE. Requires matched conditions "
                "and complete final Test results.",
            )
    plan_cmd = commands.add_parser(
        "plan",
        help="Expand a Recipe read-only, check compatibility, and show field provenance.",
        description="Resolve Agent or Workspace Recipe defaults and validate combinations without side effects.",
    )
    plan_cmd.add_argument("--config", required=True, type=Path, help=config_help)
    plan_cmd.add_argument("--format", choices=("text", "json"), default="text", help=format_help)

    init_cmd = commands.add_parser(
        "init",
        help="Initialize a clean editable CO-RSI project directory.",
        description="Generate a minimal recipe.yaml, .env.example, and README.md in a clean workspace directory.",
        epilog="Examples:\n  corsi init ./demo\n  corsi init --dir ./demo --backend liteagent --preset gepa",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    init_cmd.add_argument(
        "directory",
        nargs="?",
        type=Path,
        default=None,
        help="Destination directory (default: ./corsi-project).",
    )
    init_cmd.add_argument(
        "--dir",
        type=Path,
        default=None,
        help="Destination directory alias (default: ./corsi-project).",
    )
    init_cmd.add_argument(
        "--backend",
        default="liteagent",
        help="Target backend in recipe.yaml (default: %(default)s).",
    )
    init_cmd.add_argument("--preset", default="gepa", help="Orchestrator preset in recipe.yaml (default: %(default)s).")
    init_cmd.add_argument(
        "--template",
        choices=("agent", "custom"),
        default="agent",
        help="Starter project template (default: %(default)s).",
    )
    init_cmd.add_argument("--force", action="store_true", help="Overwrite an existing non-empty destination.")
    init_cmd.add_argument("--format", choices=("text", "json"), default="text", help=format_help)
    doctor = commands.add_parser(
        "doctor",
        help="Inspect configuration and run selected diagnostics.",
        description="Inspect host and configuration without launching"
        " probes by default. Select checks explicitly "
        "to validate components, test Docker, or contact a model service.",
    )
    inputs = doctor.add_mutually_exclusive_group()
    inputs.add_argument("--config", type=Path, help=config_help)
    inputs.add_argument("--recipe", type=Path, help="Alias for --config on Workspace configurations.")
    inputs.add_argument("--experiment", type=Path, help="Alias for --config on Agent configurations.")
    inputs.add_argument(
        "--example",
        help="Catalog example name to run read-only readiness preflight probes against.",
    )
    doctor.add_argument(
        "--mode",
        help="Execution mode to preflight with --example (e.g. os_light or container).",
    )
    doctor.add_argument("--active", action="store_true", help="Run a local process supervision self-check.")
    doctor.add_argument(
        "--components",
        action="store_true",
        help="Run the local self-check and validate components selected by the input configuration.",
    )
    doctor.add_argument(
        "--deep",
        action="store_true",
        help="Run a Docker probe using the local image named by --image.",
    )
    doctor.add_argument(
        "--probe-model",
        action="store_true",
        help="Send one small request to a configured OpenAI-compatible Chat Completions model. May incur charges.",
    )
    doctor.add_argument("--strict", action="store_true", help="Treat warnings as a failing exit status.")
    doctor.add_argument(
        "--offline",
        action="store_true",
        help="Require Experiment dataset files to be available locally. Does not disable --probe-model.",
    )
    doctor.add_argument("--image", help="Existing local image required by --deep. The probe does not pull images.")
    doctor.add_argument(
        "--model-ref",
        help="Configuration path of the model to probe. Requires --probe-model. "
        "Required when multiple configured models are available.",
    )
    doctor.add_argument("--run-dir", type=Path, help="Output directory to check for readiness.")
    doctor.add_argument("--dataset-cache", type=Path, help=cache_help)
    doctor.add_argument("--format", choices=("text", "json"), default="text", help=format_help)
    agent = commands.add_parser(
        "agent",
        help="Check a backend, inspect an experiment plan, or set up an environment.",
        description="Inspect Experiment plans and manage local Harness environments.",
        epilog="Use corsi agent ACTION --help for options and examples.",
    )
    actions = agent.add_subparsers(dest="agent_action", required=True, title="actions")
    agent_summaries = {
        "check": "Check local backend resources and environment.",
        "plan": "Expand an Experiment configuration for inspection.",
        "setup": "Prepare a managed environment for a supported backend.",
    }
    agent_descriptions = {
        "check": "Check the framework and selected backend. ready: true means local checks passed. No model is called.",
        "plan": "Print the resolved Experiment configuration"
        " and source digests. No data is downloaded "
        "and no model is called.",
        "setup": "Prepare or verify the selected backend's managed runtime or build environment.",
    }
    for name, summary in agent_summaries.items():
        action = actions.add_parser(name, help=summary, description=agent_descriptions.get(name))
        action.add_argument("--format", choices=("text", "json"), default="text", help=format_help)
        if name == "plan":
            action.add_argument("--config", required=True, type=Path, help=config_help)
            continue
        backends = tuple(key for key, value in HARNESSES.items() if name != "setup" or value.environment_setup)
        backend_default = backends[0] if name == "setup" and backends else "liteagent"
        action.add_argument(
            "--backend",
            choices=backends + (CLOSED_SOURCE_HARNESSES if name == "setup" else ()),
            default=backend_default,
            help="Harness backend to check or set up (default: %(default)s).",
        )
        if name == "check":
            action.add_argument(
                "--environment",
                type=Path,
                help="Managed environment directory for an external backend.",
            )
        if name == "setup":
            action.add_argument(
                "--directory",
                required=True,
                type=Path,
                help="Destination for the backend environment. An existing matching setup is verified.",
            )
            action.add_argument(
                "--source-cache",
                type=Path,
                help="Directory containing cached backend source checkouts.",
            )
            action.add_argument("--offline", action="store_true", help="Use cached sources and dependencies only.")
    example = commands.add_parser(
        "example",
        help="List, inspect, or fetch official examples.",
        description="Inspect official examples and fetch them via Git sparse checkout or a local source.",
        epilog="Use corsi example ACTION --help for options and examples.",
    )
    example_actions = example.add_subparsers(dest="example_action", required=True, title="actions")
    ex_list = example_actions.add_parser("list", help="List official examples in the catalog.")
    ex_list.add_argument("--distribution", choices=("fetch", "local"), help="Filter by distribution mode.")
    ex_list.add_argument("--maturity", choices=("GA", "Experimental"), help="Filter by support maturity.")
    ex_list.add_argument(
        "--tier",
        choices=("zero_container", "local_venv", "container_image", "specialized_hw"),
        help="Filter by readiness tier.",
    )
    ex_list.add_argument("--format", choices=("text", "json"), default="text", help=format_help)

    ex_show = example_actions.add_parser("show", help="Show details for one official example.")
    ex_show.add_argument("name", help="Example name from catalog.yaml.")
    ex_show.add_argument("--format", choices=("text", "json"), default="text", help=format_help)

    ex_fetch = example_actions.add_parser(
        "fetch",
        help="Fetch an official example via Git sparse checkout or a local source.",
    )
    ex_fetch.add_argument("name", help="Example name to fetch.")
    ex_fetch.add_argument("--dest", type=Path, help="Destination directory (default: ./<name>).")
    ex_fetch.add_argument(
        "--version",
        help="Release version tag without leading 'v' (default: current version, or default branch for .dev).",
    )
    ex_fetch.add_argument("--ref", help="Git branch, tag, or commit SHA to fetch (mutually exclusive with --version).")
    ex_fetch.add_argument(
        "--source",
        help="Git URL, mirror alias (e.g. github), local Git repo, or local directory.",
    )
    ex_fetch.add_argument("--force", action="store_true", help="Overwrite an existing non-empty destination.")
    ex_fetch.add_argument("--format", choices=("text", "json"), default="text", help=format_help)

    harness_cmd = commands.add_parser(
        "harness",
        help="List supported Harness backends or prepare a backend environment.",
        description="Inspect registered Harness capabilities and prepare optional managed environments.",
        epilog="Use corsi harness ACTION --help for options.",
    )
    harness_actions = harness_cmd.add_subparsers(dest="harness_action", required=True, title="actions")
    hr_list = harness_actions.add_parser("list", help="List available Harness backends and support maturity.")
    hr_list.add_argument("--maturity", choices=("GA", "Experimental"), help="Filter by support maturity.")
    hr_list.add_argument("--format", choices=("text", "json"), default="text", help=format_help)

    hr_setup = harness_actions.add_parser("setup", help="Prepare a managed environment for an optional backend.")
    setup_backends = tuple(key for key, value in HARNESSES.items() if value.environment_setup)
    hr_setup.add_argument(
        "--backend",
        choices=setup_backends + CLOSED_SOURCE_HARNESSES,
        default=setup_backends[0] if setup_backends else "jiuwenswarm",
        help="Harness backend to set up (default: %(default)s).",
    )
    hr_setup.add_argument("--directory", required=True, type=Path, help="Destination environment directory.")
    hr_setup.add_argument("--source-cache", type=Path, help="Directory with cached backend sources.")
    hr_setup.add_argument("--offline", action="store_true", help="Use cached sources and dependencies only.")
    hr_setup.add_argument("--format", choices=("text", "json"), default="text", help=format_help)

    mcp_cmd = commands.add_parser(
        "mcp",
        help="Run the CO-RSI MCP server for external or built-in ACP agents.",
    )
    mcp_actions = mcp_cmd.add_subparsers(dest="mcp_action", required=True)
    mcp_serve = mcp_actions.add_parser("serve", help="Start the CO-RSI MCP stdio server.")
    mcp_serve.add_argument("--workspace-root", type=Path, help="Optional root for resolving relative paths.")
    mcp_serve.add_argument(
        "--smoke-max-attempts",
        type=int,
        default=1,
        help="Loop count warning threshold for previews only. All runs require human approval.",
    )

    lite_acp = commands.add_parser(
        "liteagent-acp",
        help="Run the built-in lightweight LiteAgent as an ACP stdio server.",
    )
    lite_acp.add_argument("--model", help="Model name override (default: MODEL_NAME env var).")
    lite_acp.add_argument("--base-url", help="OpenAI-compatible base URL override.")
    lite_acp.add_argument("--api-key", help="API key override.")
    lite_acp.add_argument("--system-prompt", help="System prompt override.")
    lite_acp.add_argument("--max-turns", type=int, default=10, help="Maximum ReAct iterations per prompt.")
    lite_acp.add_argument(
        "--ask-permission-for-writes",
        action="store_true",
        help="Request ACP permission before non-read-only MCP tools.",
    )

    chat_cmd = commands.add_parser(
        "chat",
        help="Start an interactive ACP assistant session backed by LiteAgent or an external CLI.",
    )
    chat_cmd.add_argument("--recipe", type=Path, help="Optional unfrozen recipe.yaml to attach.")
    chat_cmd.add_argument("--cwd", type=Path, default=Path("."), help="Workspace directory (default: current).")
    chat_cmd.add_argument("--acp-command", nargs="+", help="External ACP server command argv.")
    chat_cmd.add_argument("--once", help="Send a single prompt and exit after printing the reply.")
    chat_cmd.add_argument("--no-mcp", action="store_true", help="Do not inject corsi-mcp into the session.")
    return parser


@contextmanager
def _cancellation():
    import threading

    state = [False]

    def interrupt(signum, frame):
        state[0] = True

    previous = {}
    try:
        if threading.current_thread() is threading.main_thread():
            for sig in (signal.SIGINT, signal.SIGTERM):
                previous[sig] = signal.signal(sig, interrupt)
        yield lambda: state[0]
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


@contextmanager
def _model_environment(command):
    if command not in {"doctor", "evaluate", "prepare", "run", "chat", "liteagent-acp"}:
        yield
        return
    from dotenv import dotenv_values

    path = os.environ.get("CORSI_MODEL_ENV_FILE")
    values = dotenv_values(path or ".env", interpolate=False) if path or Path(".env").is_file() else {}
    added = {}
    for key, value in values.items():
        if value is None or key in os.environ:
            continue
        if key == "MODEL_NAME" or key.endswith(("_API_KEY", "_BASE_URL", "_MODEL_NAME")):
            added[key] = value
    os.environ.update(added)
    try:
        yield
    finally:
        for key in added:
            os.environ.pop(key, None)


def _write_line(text, *, stream=None):
    output = sys.stdout if stream is None else stream
    output.write(f"{text}\n")


def _print_plan(result):
    config = result["config"]
    _write_line(f"Experiment: {config.get('name', 'unnamed')}")
    benchmark = (config.get("evaluation") or {}).get("benchmark") or config.get("benchmark") or {}
    if isinstance(benchmark, dict) and benchmark.get("name"):
        _write_line(
            "Benchmark: " + " / ".join(str(benchmark[key]) for key in ("name", "source", "scoring") if key in benchmark)
        )
    for role, options in result["roles"].items():
        _write_line(f"{role.title()} Harness: {options['backend']} ({options['execution']})")
        if options["image"]:
            _write_line(f"{role.title()} image: {options['image']}")
        budgets = options.get("operations", {"per task": options.get("budget", {})})
        for operation, budget in budgets.items():
            turns = budget.get("max_turns")
            seconds = budget.get("timeout")
            calls = budget.get("max_calls")
            budget_labels = (
                (turns, f"{turns} turn" if turns == 1 else f"{turns} turns"),
                (seconds, f"{seconds} seconds"),
                (calls, f"{calls} call" if calls == 1 else f"{calls} calls"),
            )
            limits = [label for value, label in budget_labels if value is not None]
            if limits:
                _write_line(f"  {operation}: " + ", ".join(limits))
    effective = result["effective"]
    orch_info = result.get("orchestrator") or {}
    orch_label = effective.get("orchestrator_use") or orch_info.get("display_name")
    if orch_label:
        suffix = " [custom]" if orch_info.get("custom") else ""
        _write_line(f"Orchestrator: {orch_label}{suffix}")
    if result.get("pythonpath"):
        _write_line(f"PYTHONPATH: {result['pythonpath']}")
    for stage, operator in effective.get("operators", {}).items():
        label = (operator.get("use") or operator.get("name")) if isinstance(operator, dict) else operator
        _write_line(f"  {stage}: {label}")
    _write_line("Model calls: 0")
    _write_line("Use --format json for the resolved configuration and source digests.")


def _format_example_text(action: str, result: dict) -> str:
    if action == "list":
        lines = []
        for item in result.get("examples") or []:
            tag = f"[{item.get('maturity')}, {item.get('distribution')}, {item.get('target_kind')}]"
            lines.append(f"{item['name']:20} {tag:34} {item.get('summary', '')}")
        return "\n".join(lines) or "No matching examples."
    if action == "show":
        fields = [
            ("Name", result.get("name")),
            ("Title", result.get("title")),
            ("Maturity", result.get("maturity")),
            ("Distribution", result.get("distribution")),
            ("Target Kind", result.get("target_kind")),
            ("Dependencies", result.get("dependencies")),
            ("Path", result.get("path")),
            ("Recipe", result.get("recipe")),
            ("Summary", result.get("summary")),
        ]
        return "\n".join(f"{label}: {val}" for label, val in fields if val)
    lines = [
        f"Fetched {result['name']} (version={result['version']}, maturity={result.get('maturity')})",
        f"  destination: {result['destination']}",
    ]
    if result.get("ref"):
        lines.append(f"  ref: {result['ref']}")
    if result.get("commit"):
        lines.append(f"  commit: {result['commit']}")
    lines.append(f"  source: {result['source']}")
    return "\n".join(lines)


def _format_init_text(result: dict) -> str:
    if result.get("template") == "custom":
        lines = [
            f"Initialized custom CO-RSI project in {result['directory']}",
            f"  recipe: {result['recipe']}",
            f"  package={result.get('package')}  orchestrator={result.get('orchestrator')}",
            "Next steps:",
            *(f"  {step}" for step in (result.get("next_steps") or [])),
        ]
        return "\n".join(lines)
    lines = [
        f"Initialized CO-RSI project in {result['directory']}",
        f"  recipe: {result['recipe']}",
        f"  backend={result.get('backend')}  preset={result.get('preset') or 'default'}",
        "Next steps:",
        *(f"  {step}" for step in (result.get("next_steps") or [])),
    ]
    return "\n".join(lines)


def _format_harness_text(action: str, result: dict) -> str:
    if action == "list":
        lines = []
        for item in result.get("harnesses") or []:
            flags = [key.removeprefix("supports_") for key, enabled in item["capabilities"].items() if enabled]
            lines.append(
                f"{item['name']:22} [{item['maturity']:12}] roles={','.join(flags) or 'target'} "
                f"setup={'yes' if item['has_setup'] else 'no'}"
            )
        return "\n".join(lines) or "No matching harnesses."
    return json.dumps(result, ensure_ascii=False, indent=2)


def _format_image_text(action: str, result: dict) -> str:
    if action == "list":
        lines = []
        for item in result.get("images") or []:
            cached = len(item.get("installed") or [])
            lines.append(
                f"{item['target']:14} [{item['maturity']:12}] cached={cached} "
                f"aliases={','.join(item.get('aliases') or [])}"
            )
        return "\n".join(lines) or "No managed image targets."
    if action == "build":
        mode = "cached" if result.get("cached") else "built"
        return (
            f"Image {mode}: {result['ref']}\n"
            f"  target={result['target']}  platform={result['platform']}\n"
            f"  image_id={result['image_id']}"
        )
    verb = "Would remove" if result.get("dry_run") else "Removed"
    return f"{verb} {len(result.get('candidates') or [])} image(s)"


def _redact(text):
    from corsi.substrate.telemetry.log_redaction import redact_text, secrets_from

    return redact_text(text, secrets_from()).replace("[REDACTED]", "[redacted]")


def _clean(value):
    if isinstance(value, str):
        return _redact(value)
    if isinstance(value, dict):
        return {_redact(key) if isinstance(key, str) else key: _clean(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_clean(item) for item in value]
    return value


def doctor_exit_code(result, *, strict=False):
    checks = result["checks"]
    if any(c["status"] == "fail" and c.get("kind") == "configuration" for c in checks):
        return 2
    if any(c["status"] == "fail" or (c["required"] and c["status"] == "blocked") for c in checks):
        return 1
    if strict and any(c["status"] == "warn" for c in checks):
        return 1
    return 130 if result.get("cancelled") else 0


def _execute(args, cancelled):
    if args.command == "meta-agent":
        import time

        import yaml

        from corsi.application.meta_agent.controller import Monitor
        from corsi.substrate.yaml_config import load_configuration

        try:
            config = load_configuration(args.config.read_bytes())
            monitor = Monitor(args.output, args.workspace, config)
            if args.action == "status":
                return monitor.status(), 0
            while not cancelled():
                result = monitor.tick()
                if args.action == "tick" or result["status"] == "terminal":
                    return result, 0
                deadline = time.monotonic() + monitor.config["interval"]
                while not cancelled() and time.monotonic() < deadline:
                    time.sleep(min(0.5, max(0, deadline - time.monotonic())))
            return dict(status="monitor_stopped"), 130
        except (ValueError, OSError, yaml.YAMLError) as exc:
            raise CliConfigurationError(str(exc)) from exc
    if args.command == "hotfix":
        import yaml

        from corsi.application.hotfix import inspect, submit
        from corsi.substrate.yaml_config import load_configuration

        try:
            if args.patch is None:
                return inspect(args.output), 0
            patch = load_configuration(args.patch.read_bytes())
            submit_kwargs = dict(reason=args.reason, expected_revision=args.expected_revision)
            if args.pythonpath is not None:
                submit_kwargs["pythonpath_override"] = args.pythonpath
            return submit(args.output, patch, **submit_kwargs), 0
        except (ValueError, OSError, yaml.YAMLError) as exc:
            raise CliConfigurationError(str(exc)) from exc
    if args.command == "checkpoint":
        import yaml

        from corsi.kernel.checkpoint import branch, catalog
        from corsi.substrate.yaml_config import ConfigurationLoader

        try:
            if args.checkpoint_action == "list":
                return catalog.history(args.source), 0
            selection = dict(
                source_run_id=args.source_run_id,
                node_id=args.node_id,
                checkpoint_id=args.checkpoint_id,
                snapshot_id=args.snapshot_id,
            )
            overrides = None
            if args.override:
                loader = ConfigurationLoader(args.override.read_text())
                try:
                    overrides = loader.get_single_data()
                finally:
                    loader.dispose()
            operation = getattr(branch, args.checkpoint_action)
            options = dict(
                output=args.output,
                selection=selection,
                overrides=overrides,
                base_dir=args.override.parent if args.override else None,
            )
            if args.checkpoint_action == "create":
                options["cancelled"] = cancelled
            if args.pythonpath is not None:
                options["pythonpath_override"] = args.pythonpath
            return operation(args.source, **options), 0
        except (ValueError, OSError, yaml.YAMLError) as exc:
            raise CliConfigurationError(str(exc)) from exc
    if args.command == "doctor":
        if args.example:
            from corsi.application.doctor import preflight_example

            try:
                result = preflight_example(args.example, execution_mode=args.mode)
            except ValueError as exc:
                raise CliConfigurationError(str(exc)) from exc
            code = doctor_exit_code(result, strict=args.strict)
            result["exit_code"] = code
            return result, code
        from corsi.application.doctor import diagnose

        result = diagnose(
            config=args.config,
            recipe=args.recipe,
            experiment=args.experiment,
            active=args.active,
            components=args.components,
            deep=args.deep,
            probe_model=args.probe_model,
            image=args.image,
            model_ref=args.model_ref,
            run_dir=args.run_dir,
            offline=args.offline,
            dataset_cache=args.dataset_cache,
            cancelled=cancelled,
        )
        code = doctor_exit_code(result, strict=args.strict)
        result["exit_code"] = code
        return result, code
    if args.command == "plan":
        from corsi.application.plan import build_plan
        from corsi.kernel.recipe import RecipeError

        try:
            return build_plan(args.config), 0
        except (RecipeError, ValueError, OSError) as exc:
            raise CliConfigurationError(str(exc)) from exc
    if args.command == "init":
        from corsi.application.init import init_project
        from corsi.kernel.recipe import RecipeError

        if args.directory is not None and args.dir is not None:
            raise CliConfigurationError("Pass either positional directory or --dir, not both.")
        try:
            target_dir = args.dir if args.dir is not None else (args.directory or Path("corsi-project"))
            return (
                init_project(
                    directory=target_dir,
                    backend=args.backend,
                    preset=args.preset,
                    template=args.template,
                    force=args.force,
                ),
                0,
            )
        except (RecipeError, ValueError, OSError) as exc:
            raise CliConfigurationError(str(exc)) from exc
    if args.command == "harness":
        from corsi.harness.registry import HARNESSES, harness, resolve

        if args.harness_action == "list":
            rows = []
            for key, spec in sorted(HARNESSES.items()):
                maturity = "GA" if key in ("liteagent", "jiuwenswarm") else "Experimental"
                if args.maturity and args.maturity != maturity:
                    continue
                rows.append(
                    {
                        "name": key,
                        "maturity": maturity,
                        "has_setup": bool(spec.environment_setup),
                        "capabilities": asdict(spec.capabilities),
                    }
                )
            return {"harnesses": rows, "count": len(rows)}, 0
        try:
            selected = harness(args.backend)
        except ValueError as exc:
            raise CliConfigurationError(str(exc)) from exc
        if selected.environment_setup is None:
            raise CliConfigurationError(f"Harness {args.backend!r} does not define an environment setup command")
        return resolve(selected.environment_setup)(
            args.directory,
            source_cache=args.source_cache,
            offline=args.offline,
            cancelled=cancelled,
        ), 0
    if args.command == "agent":
        if args.agent_action == "plan":
            from corsi.application.experiment import load_experiment

            try:
                resolved = load_experiment(args.config)
            except ValueError as exc:
                raise CliConfigurationError(str(exc)) from exc
            from corsi.application.recipe.scope import query_experiment_scope
            from corsi.substrate.process.pythonpath import WorkspaceImportScope, active_pythonpath_override

            try:
                with WorkspaceImportScope(active_pythonpath_override() or resolved["config"].get("pythonpath") or ()):
                    effective = query_experiment_scope(resolved["config"], {})["selection"]
            except ValueError as exc:
                raise CliConfigurationError(str(exc)) from exc
            worker = resolved["roles"].get("worker")
            roles = {}
            if worker:
                roles["worker_backend"] = worker["backend"]
                if worker["image"]:
                    roles["worker_image"] = worker["image"]
            return dict(resolved, effective=effective, model_calls=0, status="planned", **roles), 0
        from corsi.harness.environment import check

        if args.agent_action == "check":
            result = check(args.backend, environment=args.environment, cancelled=cancelled)
            return result, 0 if result["ready"] else 1
        if args.agent_action == "setup":
            from corsi.harness.registry import harness, resolve

            try:
                selected = harness(args.backend)
            except ValueError as exc:
                raise CliConfigurationError(str(exc)) from exc
            return resolve(selected.environment_setup)(
                args.directory,
                source_cache=args.source_cache,
                offline=args.offline,
                cancelled=cancelled,
            ), 0
    if args.command == "example":
        from corsi.application.catalog.catalog import get_example, list_examples_with_tiers
        from corsi.application.catalog.fetch import fetch_example

        try:
            if args.example_action == "list":
                items = list_examples_with_tiers(
                    readiness_tier=args.tier,
                    distribution=args.distribution,
                    maturity=args.maturity,
                )
                return {"examples": items, "count": len(items)}, 0
            if args.example_action == "show":
                return get_example(args.name), 0
            if args.example_action == "fetch":
                dest = args.dest if args.dest is not None else Path(args.name)
                return (
                    fetch_example(
                        args.name,
                        dest=dest,
                        version=args.version,
                        ref=args.ref,
                        source=args.source,
                        force=args.force,
                    ),
                    0,
                )
        except (FileExistsError, FileNotFoundError, RuntimeError, ValueError) as exc:
            raise CliConfigurationError(str(exc)) from exc
    if args.command == "report":
        from corsi.report import command

        return command(args)
    from corsi.application.command import RunInputError, execute
    from corsi.cli.progress import TerminalProgress
    from corsi.kernel.dispatch.worker import ExecutionUncertain
    from corsi.kernel.recipe import RecipeError
    from corsi.substrate.sandbox.options import TaskCallBudgetError

    try:
        return execute(args, cancelled, progress_factory=TerminalProgress)
    except (RecipeError, RunInputError, TaskCallBudgetError) as exc:
        raise CliConfigurationError(str(exc)) from exc
    except ExecutionUncertain as exc:
        raise CliTerminationUncertain(str(exc)) from exc


def _validate_args(parser, args):
    if args.command == "prepare" and args.recipe_base_dir is not None:
        if not args.recipe or args.resume or not args.recipe_base_dir.is_dir():
            parser.error("--recipe-base-dir requires a directory and a new Workspace --recipe")
    if args.command == "doctor":
        if args.image and not args.deep:
            parser.error("--image requires --deep")
        if args.model_ref and not args.probe_model:
            parser.error("--model-ref requires --probe-model")
    if args.command == "evaluate":
        explicit = (args.snapshot, args.split, args.evaluation_id)
        if any(option is not None for option in explicit):
            if not all(option and option.strip() for option in explicit):
                parser.error("explicit evaluation requires --snapshot, --split and --evaluation-id")
            if args.config or args.resume:
                parser.error("explicit evaluation uses the existing output without --config or --resume")
            if args.from_run is not None:
                parser.error("--from-run cannot be combined with --snapshot")
        elif not (args.config or args.resume):
            parser.error("baseline evaluation requires --config or --resume")
        if args.pythonpath and args.config is not None:
            parser.error(
                "--pythonpath cannot be combined with --config; set pythonpath in recipe.yaml, "
                "or use --pythonpath with --resume or --snapshot for an existing run"
            )
    if args.command in ("evaluate", "prepare"):
        if args.resources is not None and args.from_run is None:
            parser.error("--resources requires --from-run")
        if args.from_run is not None:
            if args.config is None:
                parser.error("--from-run requires --config")
            if args.resume:
                parser.error("--from-run and --resume cannot be combined")
            if getattr(args, "recipe", None) is not None:
                parser.error("--from-run requires an Experiment --config, not --recipe")
            if args.resources is not None:
                from corsi.application.command import parse_transfer_resources

                if not parse_transfer_resources(args.resources):
                    parser.error("--resources requires at least one category")
    if args.command in ("prepare", "run"):
        if args.command == "run" and args.pythonpath:
            if args.config is not None or args.recipe is not None or not args.resume:
                parser.error(
                    "--pythonpath requires --resume and cannot be combined with --config or --recipe; "
                    "set pythonpath in recipe.yaml for new runs"
                )
        if not (args.recipe or args.config or args.resume):
            parser.error(f"{args.command} requires --recipe, --config or --resume")
        if args.config and args.resume:
            parser.error("--config and --resume cannot be combined")


def main(argv=None):
    parser = _parser()
    diagnostics = io.StringIO()
    try:
        with redirect_stderr(diagnostics):
            args = parser.parse_args(argv)
            _validate_args(parser, args)
    except _ArgumentExit as exc:
        detail = _redact(diagnostics.getvalue() + exc.message)
        if detail:
            from corsi.substrate.telemetry.runtime_logging import progress_logger

            progress_logger(__name__, sys.stderr, terminator="").error("%s", detail)
        arguments = list(sys.argv[1:] if argv is None else argv)
        json_requested = "--format=json" in arguments or any(
            current == "--format" and following == "json"
            for current, following in zip(arguments, arguments[1:], strict=False)
        )
        doctor_requested = arguments and arguments[0] == "doctor"
        if exc.code and doctor_requested and json_requested:
            from corsi.application.doctor import check

            _write_line(
                json.dumps(
                    dict(
                        schema_version=1,
                        operation="doctor",
                        exit_code=2,
                        checks=[
                            check(
                                "config.data",
                                "fail",
                                "Invalid command arguments",
                                kind="configuration",
                                remediation="Check doctor --help for supported arguments",
                            )
                        ],
                    ),
                    ensure_ascii=False,
                )
            )
        return int(exc.code)
    if args.command == "mcp":
        import importlib

        mcp_args: list[str] = []
        if args.workspace_root is not None:
            mcp_args.extend(["--workspace-root", str(args.workspace_root)])
        mcp_args.extend(["--smoke-max-attempts", str(args.smoke_max_attempts)])
        try:
            return int(importlib.import_module("corsi.mcp").main(mcp_args))
        except KeyboardInterrupt:
            return 130
        except Exception as exc:
            _write_line("corsi: " + _redact(str(exc)), stream=sys.stderr)
            return 1
    if args.command == "liteagent-acp":
        from corsi.harness.liteagent.acp_server import main as liteagent_acp_main

        acp_args: list[str] = ["--max-turns", str(args.max_turns)]
        for flag, val in (
            ("--model", args.model),
            ("--base-url", args.base_url),
            ("--api-key", args.api_key),
            ("--system-prompt", args.system_prompt),
        ):
            if val is not None:
                acp_args.extend([flag, val])
        if args.ask_permission_for_writes:
            acp_args.append("--ask-permission-for-writes")
        with _model_environment(args.command):
            try:
                return int(liteagent_acp_main(acp_args))
            except KeyboardInterrupt:
                return 130
            except Exception as exc:
                _write_line("corsi: " + _redact(str(exc)), stream=sys.stderr)
                return 1
    if args.command == "chat":
        import asyncio

        from corsi.application.interactive_host import InteractiveHost, default_liteagent_spawn_spec
        from corsi.contracts.acp import PermissionDecision, SpawnSpec

        async def _run_chat() -> int:
            async def _confirm(card) -> PermissionDecision:
                _write_line(card.summary_text, stream=sys.stderr)
                if args.once:
                    return PermissionDecision(outcome="cancelled", reason="Non-interactive --once mode")
                try:
                    answer = (await asyncio.to_thread(input, "Approve execution? [y/N]: ")).strip().lower()
                except EOFError:
                    return PermissionDecision(outcome="cancelled", reason="Input closed (EOF)")
                if answer in ("y", "yes"):
                    return PermissionDecision(outcome="selected", option_id="allow_once")
                return PermissionDecision(outcome="cancelled", reason="Rejected by user")

            host = InteractiveHost(on_confirm=_confirm)
            if args.recipe is not None:
                host.attach_recipe(args.recipe)
            spec = (
                SpawnSpec(command=tuple(args.acp_command))
                if args.acp_command
                else default_liteagent_spawn_spec(ask_permission_for_writes=True)
            )
            await host.start(spec, cwd=args.cwd, inject_corsi_mcp=not args.no_mcp)
            try:
                if args.once:
                    turn, _changed, _snap = await host.send_message(args.once)
                    _write_line(turn.output_text)
                    return 0
                while True:
                    try:
                        line = (await asyncio.to_thread(input, "> ")).strip()
                    except EOFError:
                        break
                    if not line:
                        continue
                    if line in ("exit", "quit"):
                        break
                    turn, changed, snap = await host.send_message(line)
                    _write_line(turn.output_text)
                    if changed and snap is not None:
                        _write_line(f"[recipe updated: {snap.path.name} sha256={snap.sha256[:12]}]", stream=sys.stderr)
                return 0
            finally:
                await host.close()

        with _model_environment(args.command):
            try:
                return int(asyncio.run(_run_chat()))
            except KeyboardInterrupt:
                return 130
            except Exception as exc:
                _write_line("corsi: " + _redact(str(exc)), stream=sys.stderr)
                return 1
    with _cancellation() as cancelled, _model_environment(args.command):
        try:
            from corsi.substrate.configuration import ConfigurationError
            from corsi.substrate.process.pythonpath import override_pythonpath

            try:
                with (
                    redirect_stdout(sys.stderr),
                    override_pythonpath(getattr(args, "pythonpath", None), base_dir=Path.cwd()),
                ):
                    result, code = _execute(args, cancelled)
            except ConfigurationError as exc:
                raise CliConfigurationError(str(exc)) from exc
        except CliConfigurationError as exc:
            _write_line("corsi: " + _redact(str(exc)), stream=sys.stderr)
            if args.format == "json":
                from corsi.application.doctor import check, host_checks

                _write_line(
                    json.dumps(
                        dict(
                            schema_version=1,
                            operation=args.command,
                            exit_code=2,
                            checks=host_checks()
                            + [check("config.data", "fail", _redact(str(exc)), kind="configuration")],
                        ),
                        ensure_ascii=False,
                    )
                )
            return 2
        except CliTerminationUncertain as exc:
            _write_line("corsi: termination unconfirmed: " + _redact(str(exc)), stream=sys.stderr)
            return 1
        except Exception as exc:
            from corsi.application.doctor import PreflightError

            if isinstance(exc, PreflightError):
                result = dict(
                    schema_version=1,
                    operation=args.command,
                    checks=exc.checks,
                    cancelled=cancelled(),
                )
                code = doctor_exit_code(result)
                result["exit_code"] = code
                _write_line("corsi: " + _redact(str(exc)), stream=sys.stderr)
                if args.format == "json":
                    _write_line(json.dumps(_clean(result), ensure_ascii=False))
                return code
            reason = None
            if (
                args.command in ("run", "evaluate")
                and isinstance(exc, RuntimeError)
                and str(exc).startswith("Shared evaluation facility failed: ")
            ):
                from corsi.report.progress import failure_reason

                reason = failure_reason(args.output, evaluation_ids={str(exc).split(": ", 1)[1]})
            _write_line("corsi: " + (reason or _redact(str(exc))), stream=sys.stderr)
            if reason:
                _write_line("报告：" + str(args.output / "README.md"), stream=sys.stderr)
            return 130 if cancelled() and isinstance(exc, InterruptedError) else 1
        if cancelled() and args.command != "doctor":
            _write_line("corsi: interrupted; committed results retained", stream=sys.stderr)
            code = 130
    result = _clean(result)
    if args.command == "doctor" and args.format == "text":
        for item in result["checks"]:
            _write_line(f"{item['status'].upper():7} {item['id']} [{item.get('mode', 'static')}]: {item['reason']}")
            if item.get("remediation") and item["status"] in ("fail", "warn", "blocked"):
                _write_line("        " + item["remediation"])
        for notice in result.get("notices") or ():
            _write_line(f"NOTICE  {notice}")
        return code
    if args.format == "json":
        _write_line(json.dumps(result, ensure_ascii=False, allow_nan=False))
    elif args.command == "plan":
        from corsi.application.plan import format_plan_text

        _write_line(format_plan_text(result))
    elif args.command == "agent" and args.agent_action == "plan":
        _print_plan(result)
    elif args.command == "example":
        _write_line(_format_example_text(args.example_action, result))
    elif args.command == "init":
        _write_line(_format_init_text(result))
    elif args.command == "harness":
        _write_line(_format_harness_text(args.harness_action, result))
    elif args.command == "image":
        _write_line(_format_image_text(args.image_action, result))
    elif "report_error" in result and not getattr(args, "index", False):
        from corsi.report.reading import console

        _write_line(console(result))
    else:
        for key, value in result.items():
            _write_line(f"{key}: {json.dumps(value, ensure_ascii=False, indent=2)}")
    return code
