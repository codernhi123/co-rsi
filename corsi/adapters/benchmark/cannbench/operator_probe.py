# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Restricted CLI mailbox, serviced by the Agent's platform supervisor."""

import hashlib
import json
import os
import time
from pathlib import Path

from corsi.adapters.benchmark.cannbench.measurements.branch_source import delivery_source_digest
from corsi.adapters.benchmark.cannbench.measurements.profile_summary import GROUPS
from corsi.adapters.benchmark.cannbench.measurements.profiling import public_case_ids, validate_request
from corsi.adapters.shared.project_bundle import pack
from corsi.adapters.worker.agentic.workspace import scan
from corsi.contracts.benchmark import AdapterError


class OperatorProbeService:
    def __init__(self, workspace, state, candidate, ctx, config, *, timeout, uid, max_bytes, require_ablation=True):
        from corsi.adapters.benchmark.cannbench.benchmark import CannBench

        self.storage_failure = None
        self.workspace, self.ctx, self.candidate = workspace, ctx, candidate
        self.original = {p: candidate.read_bytes(p) for p in candidate.list_paths()}
        self.require_delivery_validation = False
        self.limits = config["profiling"]
        self.max_bytes = max_bytes
        self.uid = uid
        self.require_ablation = require_ablation
        self.deadline = time.time() + timeout
        self.calls = 0
        self.remote_uncertain = False
        self.charged = {"case": 0, "experiment": 0, "public_correctness": 0}
        self.spent = {"case": 0.0, "experiment": 0.0, "public_correctness": 0.0}
        self.cache = {}
        self.root = state.parent / "profile-api"
        self.root.mkdir(mode=0o700)
        self.experiments = state.parent / "probe-experiments"
        self.experiments.mkdir(mode=0o700)
        (self.root / "probe.py").write_bytes(Path(__file__).with_name("operator_probe_client.py").read_bytes())
        (self.root / "deadline").write_text(str(self.deadline))
        if uid is not None:
            for path in (self.root, self.experiments, *self.root.iterdir()):
                os.chown(path, uid, uid)
        private = state.parent / "private-profiling"
        private.mkdir(mode=0o700)
        self.benchmark = CannBench(private, ctx.call_id, config, "probe", "probe", "probe")
        self.cases = public_case_ids(config)

    @staticmethod
    def native_instructions():
        from corsi.adapters.benchmark.cannbench.measurements.native_profile import METRICS

        return (
            "\nNATIVE PROFILING: case requests also accept --tool msprof|msopprof. "
            "For msopprof supply --kernel <exact runtime symbol> from a timing receipt; "
            "--warm-up 3 --launch-count 1 --replay-mode kernel are defaults. "
            "Supported groups: "
            + json.dumps({k: sorted(v) for k, v in METRICS.items()})
            + ". Native results are in native_profile: target-bound numeric tables, timeline, "
            "raw inventory, protocol and explicit failures/gaps/truncation. Native diagnostic "
            "launches are not formal timing or final correctness. Unsupported hardware/tool "
            "data remains unavailable. Never launch tools directly.\n"
        )

    def instructions(self):
        if not self.require_ablation:
            return (
                "\nPLATFORM PROFILING API — final source verification:\n"
                f"python {self.root}/probe.py --case <public_numeric_id>\n"
                f"Public case IDs: {json.dumps(sorted(self.cases))}. "
                "The platform freezes the current local project and checks build and correctness. "
                "Use a case that exercises the changed path. A passing receipt includes "
                "build_status, correctness_status and delivery_source_sha256. "
                "On failure inspect compile_log, failure_log (stage, filtered text, truncation "
                "and process status), compiler_diagnostics, case_accuracy and runtime_diagnostics. "
                "This API verifies delivery; exploratory SSH tests follow the assigned remote workspace rules.\n"
                "Optional: use the A/B experiment below when a controlled comparison would "
                "clarify a suspected bottleneck. "
                "A/B submission and PASS are optional for delivery.\n"
                + self.experiment_instructions()
                + self.native_instructions()
            )
        return (
            "\nPLATFORM PROFILING API:\n"
            f"Only measurement entry: python {self.root}/probe.py --case <public_numeric_id> "
            '[--metric <group>] [--steps \'{"stage":["exact_kernel_name"]}\']\n'
            f"Public case IDs: {json.dumps(sorted(self.cases))}\n"
            f"Groups: {', '.join(GROUPS)}. Default timing; one group and one case per call. "
            f"No call-count limit; {self.limits['timeout']}s per call, "
            f"{self.limits['total_timeout']}s total; build/setup are included. warmup=1, repeat=3.\n"
            "The script blocks and prints JSON with build_status (passed/failed/unknown), "
            "compiler_diagnostics (file, line, column, message when available), compile_log "
            "(redacted build log tail when compilation fails), failure_log (filtered "
            "runtime/accuracy failure and traceback lines, at most 16 KiB; "
            "unavailable/truncated is explicit), correctness_status, "
            "case_accuracy (aggregate error and mismatch counts), runtime_diagnostics "
            "(fault kernel, runtime/core codes and device error summary when available), available/reason, "
            "case_id, kernels[].name/median_us, "
            "steps[].summed_kernel_us, counters[].kernel/metric/median, pipeline_times[].busy_time_us "
            "when exported, source digest and measurement cost. "
            "Repeated identical source and requests may reuse this session measurement. "
            "Exact names for --steps come from the timing response. Steps are sums of per-kernel medians, "
            "not non-overlapping wall time. Same-name repeated launches are aggregated per iteration. "
            "For internal phases or ablations, use the independent experiment entry below. "
            "Counters use their exported column units; busy ratios overlap and are not stage time. Unsupported "
            "SDK/device metrics or timeout return unavailable, never an estimated zero.\n"
            "Diagnosis measures the read-only parent. Implementation measures a frozen copy of its current "
            "project edits. Use measurements to resolve the selected plan's "
            "implementation questions. Results are diagnostic evidence, not full correctness or formal scores. "
            "No shell command, remote path, task override, server credential or SSH is accepted. "
            "Use this API only; all other direct profiling/build/test/server access remains prohibited.\n"
            + self.experiment_instructions()
            + self.native_instructions()
        )

    def experiment_instructions(self):
        return (
            f"PROBE EXPERIMENTS: {self.experiments}\n"
            "Stage two complete copies of the parent project at PROBE EXPERIMENTS/<id>-A and <id>-B. "
            "Only existing Ascend C op_kernel source files may differ from the parent. "
            "Keep build scripts, Python and host wrappers unchanged. Do not write an experiment runner. "
            f"Submit: python {self.root}/probe.py --experiment <id> "
            '--a-description "actual control mechanism" --b-description "actual variant mechanism". '
            "Use a simple ID and at most 160 characters per arm. Describe the frozen sources and their "
            "actual mechanism, parameters and scope, so later diagnosis can interpret the score delta. "
            "The platform freezes both sources and runs the same official public suite, sequentially on "
            "one device in separate subdirectories of the same evaluation job. It returns both arms' "
            "build/correctness status, diagnostics, compile_log on build failure, scores, case "
            "timings and B-minus-A score delta. "
            "PASS means both arms completed the suite correctly with valid scores. "
            "Only change one mechanism and use score/case differences to judge its effect. "
            "Case probes and experiments have separate call/time budgets. The pair may use its remaining "
            "experiment time, with each arm capped by the official grader timeout. Compile and "
            "correctness failures do not use a call, "
            "but elapsed time still counts. Experiments do not count as final candidate validation.\n"
        )

    def query(self, request):
        journal = getattr(self, "attempt_journal", None)
        purpose = request.get("purpose", "") if isinstance(request, dict) else ""
        if isinstance(request, dict):
            request = {k: v for k, v in request.items() if k != "purpose"}
        if request == {"kind": "checkpoint"} and journal is not None:
            from corsi.adapters.worker.agentic.workspace import scan_live

            entry = journal.begin(
                self.prepare_delivery(scan_live(self.workspace, self.max_bytes)), "checkpoint", purpose
            )
            journal.finish(entry, {})
            return dict(source_id=entry["source_id"], submitted=False)
        if getattr(self, "storage_failure", None):
            return dict(
                available=False,
                reason="profiler_storage_exhausted",
                correctness_status="unknown",
                profiler_diagnostics=self.storage_failure,
            )
        if self.remote_uncertain:
            return dict(available=False, reason="remote_execution_uncertain")
        self.calls += 1
        kind = "experiment" if isinstance(request, dict) and request.get("kind") == "experiment" else "case"
        if isinstance(request, dict) and request.get("kind") == "public_correctness":
            kind = "public_correctness"
        admitted = False
        started = time.monotonic()
        entry = None
        try:
            call_timeout = self.limits["total_timeout"] if kind != "case" else self.limits["timeout"]
            remaining = min(call_timeout, self.limits["total_timeout"] - self.spent[kind], self.deadline - time.time())
            if remaining <= 0:
                raise _Budget("probe_time_budget_exhausted")
            admitted = True
            request = validate_operator_request(request, self.cases)
            files = scan(self.workspace, self.max_bytes)
            if journal is not None:
                files = self.prepare_delivery(files)
            for path in self.original.keys() | files.keys():
                if path.startswith(".diagnosis/"):
                    continue
                if self.candidate.access(path) != "editable" and self.original.get(path) != files.get(path):
                    raise ValueError("Non-editable source changed")
                if (
                    path != "delivery.json"
                    and not path.startswith("project/")
                    and self.original.get(path) != files.get(path)
                ):
                    raise ValueError("Non-project source changed")
            if kind == "experiment":
                value = self._experiment(request, remaining)
                value["descriptions"] = request["descriptions"]
                if (
                    value.get("available") is True
                    and value.get("verdict") == "PASS"
                    and value.get("build_status") == "passed"
                ):
                    (self.benchmark.directory / "ablation-passed").touch()
                return value
            if "project/sitecustomize.py" in files:
                raise ValueError("Project conflicts with trusted profiler bootstrap")
            # Snapshot exactly what is measured, outside the Agent-writable tree.
            import tempfile

            with tempfile.TemporaryDirectory(dir=self.benchmark.directory) as temporary:
                project = Path(temporary)
                for path, data in files.items():
                    if path.startswith("project/"):
                        target = project / path.removeprefix("project/")
                        target.parent.mkdir(parents=True, exist_ok=True)
                        target.write_bytes(data)
                bundle = pack(project)
                from corsi.adapters.shared.project_bundle import tree_digest

                source_id = tree_digest(project)
            key = hashlib.sha256((source_id + json.dumps(request, sort_keys=True)).encode()).hexdigest()
            if journal is not None:
                entry = journal.begin(files, kind, purpose)
            if key in self.cache and self.benchmark.config.get("reuse_measurements", True):
                value = dict(self.cache[key], measurement_reuse=dict(hit=True, scope="session"))
            else:
                if kind == "public_correctness":
                    from corsi.adapters.benchmark.cannbench.measurements.public_validation import validate_suite

                    value = validate_suite(self.benchmark, bundle, timeout=remaining)
                else:
                    value = self.benchmark.measure_probe(bundle, request, timeout=remaining)
                value = dict(value, measurement_reuse=dict(hit=False, scope="session"))
                if value.get("available") and value.get("correctness_status") != "failed":
                    self.cache[key] = value
            correct = value.get("build_status") == "passed" and value.get("correctness_status") == "passed"
            if correct and (not self.require_ablation or (self.benchmark.directory / "ablation-passed").is_file()):
                source_digest = delivery_source_digest(files)
                prefix = "public-correct" if kind == "public_correctness" else "correct"
                (self.benchmark.directory / f"{prefix}-{source_digest}").touch()
                value = dict(value, delivery_source_sha256=source_digest)
        except _Budget as exc:
            value = dict(available=False, reason=str(exc))
        except TimeoutError as exc:
            value = dict(
                available=False,
                reason="probe_timeout",
                build_status="unknown",
                failure_log=self._failure_log(exc, "timeout"),
            )
        except AdapterError as exc:
            value = dict(
                available=False,
                reason="probe_platform_unavailable",
                build_status="unknown",
                failure_log=self._failure_log(exc, "platform"),
            )
            if kind == "public_correctness":
                feedback = (exc.facts or {}).get("public_feedback", {})
                value.update(
                    public_feedback=feedback, build_status=feedback.get("evaluation", {}).get("build_status", "unknown")
                )
                if feedback.get("failure_log"):
                    value["failure_log"] = feedback["failure_log"]
        except (ValueError, OSError, RuntimeError, KeyError, TypeError) as exc:
            value = dict(
                available=False,
                reason="invalid_request_or_measurement_unavailable",
                failure_log=self._failure_log(exc, "platform"),
            )
        finally:
            if entry is not None:
                journal.finish(entry, locals().get("value", dict(reason="probe_interrupted")))
            if admitted:
                self.spent[kind] += time.monotonic() - started
                if "value" in locals() and not (
                    value.get("build_status") == "failed"
                    or value.get("correctness_status") == "failed"
                    or value.get("reason") == "probe_device_initialization_failed"
                ):
                    self.charged[kind] += 1
            if "value" in locals():
                from corsi.adapters.benchmark.cannbench.measurements.native_profile import preserve_raw_archive

                preserve_raw_archive(self, value)
                if value.get("reason") == "profiler_storage_exhausted":
                    self.storage_failure = value["profiler_diagnostics"]
                self.ctx.record(
                    f"profiling-probe-{self.calls}",
                    dict(
                        request=request,
                        result=value,
                        call=self.calls,
                        spent_seconds=round(sum(self.spent.values()), 3),
                        budget_kind=kind,
                        budget_calls_used=self.charged[kind],
                        budget_seconds_used=round(self.spent[kind], 3),
                    ),
                )
        return value

    def prepare_delivery(self, files):
        files = {
            p: b
            for p, b in files.items()
            if not (p.startswith("project/") and ("__pycache__" in Path(p).parts or Path(p).suffix in {".pyc", ".pyo"}))
        }
        for path in ("delivery.json", "project/DELIVERY.md"):
            if path in self.original:
                files[path] = self.original[path]
            else:
                files.pop(path, None)
        return files

    def finalize_delivery(self, files):
        notes = {}
        for path in ("delivery.json", "project/DELIVERY.md"):
            if files.get(path) != self.original.get(path):
                notes[path] = files.get(path, b"")[:4096].decode("utf8", "replace")
        if notes:
            self.ctx.record("optional-delivery-notes", dict(files=notes, candidate_source=False))
        return self.prepare_delivery(files)

    def _failure_log(self, exc, stage):
        if isinstance(exc, AdapterError) and (exc.facts or {}).get("remote_execution"):
            self.remote_uncertain = True
            from corsi.adapters.target.cannbench.client import uncertain_session_evidence

            remote = exc.facts["remote_execution"]
            self.ctx.record("cannbot-remote-execution-uncertain", uncertain_session_evidence(self.benchmark, remote))
        from corsi.adapters.benchmark.cannbench.measurements.profile_summary import failure_log
        from corsi.substrate.telemetry.log_redaction import redact_text, secrets_from

        text = redact_text(type(exc).__name__ + ": " + str(exc), secrets_from(self.benchmark.config["eval"]))
        # Operator validation exceptions do not necessarily end in Error.
        # Keep their sanitized diagnostic through the public error-line filter.
        return dict(failure_log("PlatformError: " + text, stage), error_type=type(exc).__name__)

    def _experiment(self, request, remaining):
        from corsi.adapters.benchmark.cannbench.measurements.branch_source import read_branch
        from corsi.adapters.benchmark.cannbench.measurements.paired_comparison import measure_pair

        parent = {
            path.removeprefix("project/"): data
            for path, data in self.original.items()
            if path.startswith("project/") and path != "project/DELIVERY.md"
        }
        sources, entries = {}, {}
        for label in ("A", "B"):
            try:
                files = read_branch(self.experiments, f"{request['experiment']}-{label}", self.max_bytes)
            except (OSError, ValueError):
                return dict(available=False, verdict="NO_VERDICT", reason="ablation_invalid_source", arm=label)
            files.pop("DELIVERY.md", None)
            if files.keys() != parent.keys():
                return dict(available=False, verdict="NO_VERDICT", reason="ablation_file_set_differs", arm=label)
            for name, data in files.items():
                path = Path(name)
                if data != parent.get(name) and (
                    "op_kernel" not in path.parts
                    or path.suffix not in {".cpp", ".cc", ".c", ".h", ".hpp", ".asc", ".cce"}
                ):
                    return dict(
                        available=False, verdict="NO_VERDICT", reason="ablation_protected_source_changed", arm=label
                    )
            sources[label] = files
            journal = getattr(self, "attempt_journal", None)
            if journal is not None:
                entries[label] = journal.begin(
                    {f"project/{p}": b for p, b in files.items()},
                    "ablation-" + label,
                    request["descriptions"][label],
                    recoverable=False,
                )
        if sources["A"] == sources["B"]:
            for entry in entries.values():
                journal.finish(entry, dict(reason="ablation_arms_identical"))
            return dict(available=False, verdict="NO_VERDICT", reason="ablation_arms_identical")
        try:
            result = measure_pair(self.benchmark, sources, set(self.cases.values()), timeout=remaining)
            return result
        finally:
            for label, entry in entries.items():
                journal.finish(
                    entry,
                    locals()
                    .get("result", {})
                    .get("arms", {})
                    .get(label, dict(reason="paired_measurement_interrupted")),
                )

    def __call__(self, directory):
        # Poll only a fixed, regular-file mailbox; never resolve caller-supplied paths.
        for path in sorted(self.root.glob("*.request.json"))[:16]:
            response = path.with_name(path.name.replace(".request.json", ".response.json"))
            if response.exists() or path.is_symlink() or not path.is_file():
                continue
            if path.stat().st_size > 8192:
                value = dict(available=False, reason="request_too_large")
            else:
                try:
                    value = self.query(json.loads(path.read_text()))
                except (ValueError, OSError):
                    value = dict(available=False, reason="invalid_request")
            # Publish complete JSON atomically, readable by the isolated Agent
            # even when the platform's production umask is 077.
            import tempfile

            temporary = None
            try:
                with tempfile.NamedTemporaryFile(
                    mode="w", encoding="utf-8", dir=self.root, prefix=".response-", delete=False
                ) as stream:
                    temporary = Path(stream.name)
                    stream.write(json.dumps(value, ensure_ascii=False, allow_nan=False))
                    stream.flush()
                    os.fchmod(stream.fileno(), 0o400)
                    if self.uid is not None:
                        os.fchown(stream.fileno(), self.uid, self.uid)
                os.replace(temporary, response)
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)


class _Budget(Exception):
    pass


def validate_operator_request(request, cases):
    if isinstance(request, dict) and request == {"kind": "public_correctness"}:
        return request
    if isinstance(request, dict) and request.get("kind") == "experiment":
        import re

        if (
            set(request) != {"kind", "experiment", "descriptions"}
            or not isinstance(request["experiment"], str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", request["experiment"])
        ):
            raise ValueError("Expected a simple A/B experiment ID")
        descriptions = request["descriptions"]
        if (
            not isinstance(descriptions, dict)
            or set(descriptions) != {"A", "B"}
            or any(
                not isinstance(v, str) or not 1 <= len(v.strip()) <= 160 or not v.isprintable()
                for v in descriptions.values()
            )
        ):
            raise ValueError("Expected short A/B mechanism descriptions")
        return request
    return validate_request(request, cases)


class CANNProbeSession(OperatorProbeService):
    """Trusted task service for generic Agents; no Operator strategy is defined here."""

    def __init__(self, workspace, state, candidate, ctx, config, *, timeout, uid, max_bytes):
        from corsi.substrate.configuration import fields

        options = fields(config, dict(require_delivery_validation=False, probe_timeout=600, probe_total_timeout=600))
        if not isinstance(options["require_delivery_validation"], bool):
            raise ValueError("require_delivery_validation must be boolean")
        binding = json.loads(ctx.config["benchmark"])
        if binding.get("use") == "cannbench":
            binding = dict(
                module="corsi.adapters.benchmark.cannbench.benchmark",
                name="CannBench",
                config=dict(binding["config"], variant=binding["variant"]),
            )
        if (binding["module"], binding["name"]) != ("corsi.adapters.benchmark.cannbench.benchmark", "CannBench"):
            raise ValueError("CANN probe service requires its frozen product Benchmark")
        import copy

        from corsi.substrate.configuration import number

        for key in ("probe_timeout", "probe_total_timeout"):
            number(options[key], key)
        benchmark = copy.deepcopy(binding["config"])
        if benchmark.get("variant") != "fixed-operator":
            raise ValueError("CANN probe service requires fixed-operator")
        # Interactive verification has its own allowance; automatic Train profiling is unchanged.
        benchmark["profiling"].update(timeout=options["probe_timeout"], total_timeout=options["probe_total_timeout"])
        super().__init__(workspace, state, candidate, ctx, benchmark, timeout=timeout, uid=uid, max_bytes=max_bytes)
        self.require_delivery_validation = options["require_delivery_validation"]

    @staticmethod
    def implementation_files():
        from corsi.adapters.benchmark.cannbench.measurements import measurement_sources

        return (
            *measurement_sources(),
            Path(__file__),
            Path(__file__).with_name("analysis_probe.py"),
            Path(__file__).with_name("operator_probe_client.py"),
        )

    def trusted_directories(self):
        # Trust only the two public sidecars, never their private-receipt sibling.
        return (self.root, self.experiments)

    def validate_delivery(self, files):
        if not self.require_delivery_validation:
            return
        changed = {p for p in self.original.keys() | files.keys() if self.original.get(p) != files.get(p)}
        if not changed - {"project/DELIVERY.md", "delivery.json"}:
            return
        from corsi.contracts.validation import InvalidOperatorOutput

        private = self.benchmark.directory
        if not (private / "ablation-passed").is_file():
            self.ctx.record("implementation-ablation-unverified", {})
            raise InvalidOperatorOutput("Implementation requires a successful independent A/B ablation probe")
        digest = delivery_source_digest(files)
        if not (private / ("correct-" + digest)).is_file():
            self.ctx.record("implementation-correctness-unverified", dict(delivery_source_sha256=digest))
            raise InvalidOperatorOutput(
                "Implementation requires a passing build and public-case correctness receipt for its final source"
            )
        self.ctx.record("implementation-public-validation", dict(delivery_source_sha256=digest, passed=True))


class CANNPublicValidationSession(CANNProbeSession):
    """Final-byte delivery requires the complete public suite; A/B is optional."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.require_ablation = False

    @staticmethod
    def implementation_files():
        return (*CANNProbeSession.implementation_files(), Path(__file__).parent / "measurements/public_validation.py")

    def instructions(self):
        if not self.require_delivery_validation:
            return (
                "\nOPTIONAL PLATFORM PROBES: "
                f"python {self.root}/probe.py --case <public_numeric_id> [--purpose 'question']\n"
                f"Optional complete public debugging check: python {self.root}/probe.py --public-suite\n"
                f"Optional source checkpoint without measurement: python {self.root}/probe.py "
                f"--checkpoint [--purpose 'idea']\n"
                "The platform retains source identities and results. No pre-delivery PASS, report, A/B or "
                "manual digest bookkeeping is required. Leave one intended implementation in the workspace; "
                "the platform freezes one submission and independently validates correctness and performance. "
                "Probes consume the stage time budget; unavailable is not a correctness verdict.\n"
                + self.native_instructions()
            )
        return (
            "\nFINAL PUBLIC VALIDATION: "
            f"python {self.root}/probe.py --public-suite\n"
            "This freezes current project bytes, compiles them and runs ALL public correctness cases "
            "through the official grader with --no-perf. Inspect correctness_status, complete, "
            "operator_matches and public_feedback (compile/runtime/accuracy logs). Fix failures and repeat. "
            "You may deliver only after a passing receipt for the final source digest. "
            "No A/B comparison is required. Performance is evaluated by the platform after all branches finish.\n"
            f"Optional single-case diagnostic: python {self.root}/probe.py --case <public_numeric_id>. "
            f"Available IDs: {json.dumps(sorted(self.cases))}. Single-case and A/B receipts do "
            f"not satisfy complete delivery validation.\n"
        )

    def validate_delivery(self, files):
        if not self.require_delivery_validation:
            return
        # A successful CLI exit or unchanged bytes do not prove task execution.
        # Even a deliberate no-change delivery needs the final-source suite receipt.
        from corsi.contracts.validation import InvalidOperatorOutput

        digest = delivery_source_digest(files)
        if not (self.benchmark.directory / ("public-correct-" + digest)).is_file():
            raise InvalidOperatorOutput("Final source requires a passing complete public correctness receipt")
        self.ctx.record(
            "implementation-public-validation",
            dict(delivery_source_sha256=digest, passed=True, coverage="complete-public-suite"),
        )
