# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Command-line entry points for Recipe runs and committed reports."""

import argparse
import io
import json
import os
import signal
import sys
from contextlib import contextmanager, redirect_stderr, redirect_stdout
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
    def exit(self, status=0, message=None):
        raise _ArgumentExit(status, message)


def _parser():
    from corsi.agents.registry import CLOSED_SOURCE_HARNESSES, HARNESSES

    parser = _ArgumentParser(
        prog="corsi",
        description="Prepare, run, and inspect CO-RSI experiments.",
        epilog="Use corsi COMMAND --help for options and examples.",
    )
    commands = parser.add_subparsers(dest="command", required=True, title="commands")
    meta = commands.add_parser("meta-agent", help="Monitor and narrowly repair a running experiment.")
    meta.add_argument("action", choices=("monitor", "tick", "status"))
    meta.add_argument("--output", required=True, type=Path)
    meta.add_argument("--workspace", required=True, type=Path)
    meta.add_argument("--config", required=True, type=Path)
    meta.add_argument("--format", choices=("text", "json"), default="json")
    hotfix = commands.add_parser("hotfix", help="Queue a component patch for the next evolution round.")
    hotfix.add_argument("--output", required=True, type=Path)
    hotfix.add_argument("--patch", type=Path, help="Recipe-shaped component/resource YAML patch; omit to inspect.")
    hotfix.add_argument("--reason", default="")
    hotfix.add_argument("--expected-revision", type=int)
    hotfix.add_argument("--format", choices=("text", "json"), default="json")
    checkpoint = commands.add_parser("checkpoint", help="List or branch from recorded history.")
    actions = checkpoint.add_subparsers(dest="checkpoint_action", required=True)
    for action in ("list", "preview", "create"):
        sub = actions.add_parser(action)
        sub.add_argument("--source", type=Path, required=True)
        sub.add_argument("--format", choices=("text", "json"), default="json")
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
            "  corsi prepare --config builtin:searchqa/searchqa.yaml --output run-dir\n"
            "  corsi prepare --resume --output run-dir\n"
            "  corsi prepare --resume --recipe recipe.yaml --output run-dir\n\n"
            "For a direct Recipe, pass the original --recipe if preparation stopped\n"
            "before saving the run identity. Experiments resume from saved configuration.\n"
            "If none was saved, rerun the original --config command in a new directory."
        ),
        "run": (
            "Examples:\n"
            "  corsi run --config builtin:searchqa/searchqa.yaml --output run-dir --audit-final\n"
            "  corsi run --recipe recipe.yaml --output recipe-run\n"
            "  corsi run --resume --output run-dir --audit-final\n\n"
            "A completed audit is shown as final_complete for an Experiment or\n"
            "final_audit.complete for a direct Recipe. Cumulative usage includes the audit."
        ),
        "evaluate": (
            "Examples:\n"
            "  corsi evaluate --config builtin:searchqa/searchqa.yaml --output baseline-dir\n"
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
    config_help = "Configuration YAML path (Agent or Workspace) or builtin:<case>/<config>.yaml."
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
            resume = command if name == "prepare" else inputs
            resume.add_argument("--resume", action="store_true", help=resume_help.get(name))
            command.add_argument("--dataset-cache", type=Path, help=cache_help)
            command.add_argument(
                "--offline",
                action="store_true",
                help="Use cached Experiment data only. Model access follows the configuration.",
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
    return parser


@contextmanager
def _cancellation():
    state = [False]

    def interrupt(signum, frame):
        state[0] = True

    old = signal.signal(signal.SIGINT, interrupt)
    try:
        yield lambda: state[0]
    finally:
        signal.signal(signal.SIGINT, old)


@contextmanager
def _model_environment(command):
    if command not in {"doctor", "evaluate", "prepare", "run"}:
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
    if effective.get("orchestrator_use"):
        _write_line("Orchestrator: " + effective["orchestrator_use"])
    for stage, operator in effective.get("operators", {}).items():
        label = (operator.get("use") or operator.get("name")) if isinstance(operator, dict) else operator
        _write_line(f"  {stage}: {label}")
    _write_line("Model calls: 0")
    _write_line("Use --format json for the resolved configuration and source digests.")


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

        from corsi.run.meta_agent.controller import Monitor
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

        from corsi.run.hotfix import inspect, submit
        from corsi.substrate.yaml_config import load_configuration

        try:
            if args.patch is None:
                return inspect(args.output), 0
            patch = load_configuration(args.patch.read_bytes())
            return submit(args.output, patch, reason=args.reason, expected_revision=args.expected_revision), 0
        except (ValueError, OSError, yaml.YAMLError) as exc:
            raise CliConfigurationError(str(exc)) from exc
    if args.command == "checkpoint":
        import yaml

        from corsi.checkpoint import branch, catalog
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
            return operation(args.source, **options), 0
        except (ValueError, OSError, yaml.YAMLError) as exc:
            raise CliConfigurationError(str(exc)) from exc
    if args.command == "doctor":
        from corsi.doctor import diagnose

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
    if args.command == "agent":
        if args.agent_action == "plan":
            from corsi.run.experiment import load_experiment

            try:
                resolved = load_experiment(args.config)
            except ValueError as exc:
                raise CliConfigurationError(str(exc)) from exc
            from corsi.run.experiment_scope import query_experiment_scope

            try:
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
        from corsi.agents.environment import check

        if args.agent_action == "check":
            result = check(args.backend, environment=args.environment, cancelled=cancelled)
            return result, 0 if result["ready"] else 1
        if args.agent_action == "setup":
            from corsi.agents.registry import harness, resolve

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
    if args.command == "report":
        from corsi.views import command

        return command(args)
    from corsi.kernel.execution.supervisor import ExecutionUncertain
    from corsi.kernel.recipe import RecipeError
    from corsi.run.command import RunInputError, execute
    from corsi.substrate.sandbox.options import TaskCallBudgetError

    try:
        return execute(args, cancelled)
    except (RecipeError, RunInputError, TaskCallBudgetError) as exc:
        raise CliConfigurationError(str(exc)) from exc
    except ExecutionUncertain as exc:
        raise CliTerminationUncertain(str(exc)) from exc


def _validate_args(parser, args):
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
                from corsi.run.command import parse_transfer_resources

                if not parse_transfer_resources(args.resources):
                    parser.error("--resources requires at least one category")
    if args.command in ("prepare", "run"):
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
            from corsi.doctor import check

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
    with _cancellation() as cancelled, _model_environment(args.command):
        try:
            with redirect_stdout(sys.stderr):
                result, code = _execute(args, cancelled)
        except CliConfigurationError as exc:
            _write_line("corsi: " + _redact(str(exc)), stream=sys.stderr)
            if args.format == "json":
                from corsi.doctor import check, host_checks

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
            from corsi.doctor import PreflightError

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
                from corsi.views.progress import failure_reason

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
        return code
    if args.format == "json":
        _write_line(json.dumps(result, ensure_ascii=False, allow_nan=False))
    elif args.command == "agent" and args.agent_action == "plan":
        _print_plan(result)
    elif "report_error" in result and not getattr(args, "index", False):
        from corsi.views.reading import console

        _write_line(console(result))
    else:
        for key, value in result.items():
            _write_line(f"{key}: {json.dumps(value, ensure_ascii=False, indent=2)}")
    return code
