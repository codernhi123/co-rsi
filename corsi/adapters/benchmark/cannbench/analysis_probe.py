"""Diagnostic-only measurements of frozen parents or isolated source variants."""

import hashlib
import json
import re
import tempfile
import time
from pathlib import Path

from corsi.adapters.benchmark.cannbench.measurements.profiling import validate_request
from corsi.adapters.benchmark.cannbench.operator_probe import CANNProbeSession
from corsi.adapters.shared.project_bundle import pack
from corsi.adapters.worker.agentic.workspace import scan
from corsi.contracts.benchmark import AdapterError


class CANNAnalysisProbeSession(CANNProbeSession):
    """Read-only diagnosis; the only executable changes live in its probe sidecar.

    Results are diagnostic receipts, never final-source validation or Gate scores.
    Parent slots are resolved from the platform-owned joint manifest, not paths
    supplied by the Agent. No parent workspace is ever written back.
    """

    @staticmethod
    def implementation_files():
        return (*CANNProbeSession.implementation_files(), Path(__file__))

    def instructions(self):
        return (
            "\nPLATFORM ANALYSIS PROBES: reuse supplied rollout evidence first. "
            f"python {self.root}/probe.py --parent-slot <assigned_slot> --case <public_numeric_id> "
            "[--tool torch|msprof|msopprof] [--metric <supported_group>] [--kernel "
            "<measured_symbol>] [--source <simple_id>] "
            '[--steps \'{"stage":["exact_kernel_name"]}\']\n'
            "Without --source, measure the frozen assigned parent. For a minimal variant, "
            f"copy only its complete project contents into {self.experiments}/<simple_id>/ "
            "and change existing C/C++ files under csrc/ only; keep build/Python interfaces fixed. "
            "Never edit WORKSPACE parents. Compare control and variant on the SAME public case, "
            "metric group and measurement protocol. Results include source/parent identity, "
            "correctness, counters and sanitized failures; unavailable is not zero. "
            "These are optional diagnostic probes, not final delivery validation. "
            "Do not invoke SSH, external checkers or builds directly. "
            f"Cases: {json.dumps(sorted(self.cases))}; no call-count limit, "
            f"{self.limits['timeout']}s each, {self.limits['total_timeout']}s total.\n" + self.native_instructions()
        )

    def query(self, request):
        journal = getattr(self, "attempt_journal", None)
        purpose = request.get("purpose", "") if isinstance(request, dict) else ""
        if isinstance(request, dict):
            request = {k: v for k, v in request.items() if k != "purpose"}
        if request == {"kind": "checkpoint"} and journal is not None:
            return super().query(dict(kind="checkpoint", purpose=purpose))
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
        started = time.monotonic()
        admitted = False
        reused = False
        entry = None
        try:
            if (
                not isinstance(request, dict)
                or set(request)
                - {
                    "kind",
                    "parent_slot",
                    "source",
                    "case_id",
                    "metric_group",
                    "steps",
                    "tool",
                    "kernel",
                    "launch_count",
                    "warm_up",
                    "replay_mode",
                    "instr_pipe",
                }
                or request.get("kind") != "analysis_case"
            ):
                raise ValueError("Expected a case-scoped analysis request")
            slot = request.get("parent_slot")
            if type(slot) is not int or slot < 0:
                raise ValueError("Invalid parent slot")
            manifest = self.original.get("joint-context/manifest.json")
            if manifest:
                branch = next((b for b in json.loads(manifest)["branches"] if b["branch_slot"] == slot), None)
                if branch is None:
                    raise ValueError("Parent slot was not assigned")
                prefix = f"joint-context/parents/{slot}/project/"
                parent_id = branch["parent"]
            elif slot == 0:
                prefix, parent_id = "project/", getattr(self.candidate, "snapshot_id", None)
            else:
                raise ValueError("Parent slot was not assigned")
            probe = validate_request(
                {k: v for k, v in request.items() if k not in {"kind", "parent_slot", "source"}}, self.cases
            )
            current = scan(self.workspace, self.max_bytes)
            if any(
                self.original.get(p) != current.get(p)
                for p in self.original.keys() | current.keys()
                if p != ".diagnosis/REPORT.md"
            ):
                raise ValueError("Diagnosis changed a frozen parent or context")
            files = {
                p.removeprefix(prefix): raw
                for p, raw in self.original.items()
                if p.startswith(prefix) and p != prefix + "DELIVERY.md"
            }
            if not files:
                raise ValueError("Assigned parent project is missing")
            source = request.get("source")
            if source is not None:
                if not isinstance(source, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", source):
                    raise ValueError("Probe source must be a simple ID")
                from corsi.adapters.benchmark.cannbench.measurements.branch_source import read_branch

                variant = read_branch(self.experiments, source, self.max_bytes)
                variant.pop("DELIVERY.md", None)
                if variant.keys() != files.keys():
                    raise ValueError("Probe must preserve the parent project file set")
                for name, raw in variant.items():
                    path = Path(name)
                    if raw != files[name] and (
                        path.parts[0] != "csrc"
                        or path.suffix not in {".cpp", ".cc", ".c", ".h", ".hpp", ".asc", ".cce"}
                    ):
                        raise ValueError("Probe changed protected build or interface files")
                files = variant
            if "sitecustomize.py" in files or "usercustomize.py" in files:
                raise ValueError("Probe conflicts with trusted profiler bootstrap")
            identity = hashlib.sha256(
                json.dumps(
                    {p: hashlib.sha256(b).hexdigest() for p, b in sorted(files.items())}, sort_keys=True
                ).encode()
            ).hexdigest()
            if journal is not None:
                entry = journal.begin(
                    {f"project/{p}": b for p, b in files.items()}, "analysis-case", purpose, recoverable=False
                )
            key = identity + json.dumps(probe, sort_keys=True)
            if key in self.cache:
                value = dict(self.cache[key])
                reused = True
            else:
                remaining = min(
                    self.limits["timeout"],
                    self.limits["total_timeout"] - self.spent["case"],
                    self.deadline - time.time(),
                )
                if remaining <= 0:
                    raise ValueError("Analysis probe budget exhausted")
                admitted = True
                with tempfile.TemporaryDirectory(dir=self.benchmark.directory) as temporary:
                    project = Path(temporary)
                    for name, raw in files.items():
                        path = project / name
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_bytes(raw)
                    bundle = pack(project)
                value = self.benchmark.measure_probe(bundle, probe, timeout=remaining)
                if value.get("available") and value.get("correctness_status") == "passed":
                    self.cache[key] = dict(value)
            value = dict(
                value,
                parent_slot=slot,
                parent_snapshot_id=parent_id,
                probe_source_sha256=identity,
                diagnostic_only=True,
                measurement_reuse=dict(hit=reused, scope="analysis-session"),
            )
        except (ValueError, OSError, RuntimeError, KeyError, TypeError, AdapterError) as exc:
            value = dict(
                available=False,
                diagnostic_only=True,
                reason="analysis_probe_unavailable",
                failure_log=self._failure_log(exc, "analysis"),
            )
        finally:
            if entry is not None:
                journal.finish(entry, locals().get("value", dict(reason="probe_interrupted")))
            if admitted:
                self.spent["case"] += time.monotonic() - started
                if value.get("build_status") != "failed" and value.get("correctness_status") != "failed":
                    self.charged["case"] += 1
        from corsi.adapters.benchmark.cannbench.measurements.native_profile import preserve_raw_archive

        preserve_raw_archive(self, value)
        if value.get("reason") == "profiler_storage_exhausted":
            self.storage_failure = value["profiler_diagnostics"]
        self.ctx.record(
            f"analysis-probe-{self.calls}",
            dict(
                request=request, result=value, budget_calls_used=self.charged["case"], spent_seconds=self.spent["case"]
            ),
        )
        return value

    @staticmethod
    def validate_delivery(files):
        return  # Diagnosis report validation belongs to the report-only Operator.
