# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Read-only historical evidence queries, served by the scheduler on demand."""

import difflib
import hashlib
import json
import math
import random
import time
from pathlib import Path

from corsi.contracts.models import FileAccess, validate_relative_path
from corsi.kernel.evaluation.evaluator import operator_feedback
from corsi.substrate.storage._archive_storage import artifact_digest, read_regular
from corsi.substrate.telemetry.log_redaction import redact_text, secrets_from


class HistoryService:
    def __init__(
        self,
        kernel,
        *,
        parent_id=None,
        experiences=(),
        config=None,
        proposal_paths=None,
        train_feedback_only=False,
        through_sequence=None,
        snapshot_scope=None,
    ):
        self.kernel = kernel
        self.parent_id = parent_id
        self.proposal_paths = proposal_paths
        self.train_feedback_only = train_feedback_only
        self.snapshot_scope = snapshot_scope
        config = kernel.operators["diagnose"]["config"] if config is None else config
        self.max_queries = config.get("history_max_queries", 8)
        self.max_chars = config.get("history_max_chars", 12000)
        # Freeze the catalogue for this stage; queries cannot observe later events.
        self.events = []
        self.snapshots = set()
        self.evaluations = {}
        purposes = ("train",) if train_feedback_only else ("train", "val")
        for row in kernel.archive.history():
            event = row["event"]
            if event.get("metadata", {}).get("invocation") == "manual":
                continue
            if through_sequence is not None and row["sequence"] > through_sequence:
                continue
            self.events.append(event)
            if event["kind"] == "snapshot_recorded":
                self.snapshots.add(event["snapshot"]["snapshot_id"])
            elif event["kind"] == "evaluation_recorded" and event["purpose"] in purposes:
                self.evaluations[event["evaluation_id"]] = event
        self.train_snapshots = set()
        if train_feedback_only:
            from corsi.kernel.evaluation.evaluation_records import manual_evaluation_key

            runtime_keys = {
                event.get("metadata", {}).get("key") for event in self.events if event["kind"] == "runtime_recorded"
            }
            run_id = kernel.archive.run_id
            local_evaluations = {}
            for key, event in self.evaluations.items():
                if event.get("metadata", {}).get("invocation") is not None:
                    continue
                if event["snapshot"].get("run_id", run_id) == run_id and manual_evaluation_key(key) not in runtime_keys:
                    local_evaluations[key] = event
            self.evaluations = local_evaluations
            recorded_here = {
                event["snapshot"]["snapshot_id"]
                for event in self.events
                if event["kind"] == "snapshot_recorded" and event["snapshot"].get("run_id") == run_id
            }
            self.train_snapshots = recorded_here & {
                event["snapshot"]["snapshot_id"]
                for event in self.evaluations.values()
                if event["snapshot"].get("run_id") == run_id
            }
        visible_attempts = {e["attempt_id"] for e in self.events if e["kind"] == "experience_recorded"}
        inherited = kernel.journal.get("branch:state")
        if inherited:
            visible_attempts.update(row["attempt_id"] for row in inherited["experiences"])
        self.experiences = {row["attempt_id"]: row for row in experiences if row["attempt_id"] in visible_attempts}
        self.calls = 0

    def _candidates(self, request):
        from corsi.kernel.state.candidates import CandidateTree

        status = request.get("status")
        nodes = CandidateTree(self.kernel.archive, events=self.events).query(
            scope=request.get("scope", "all"),
            anchor=request.get("anchor", self.parent_id),
            status=None if self.train_feedback_only else status,
        )
        # The model gets public search facts, never raw stage artifacts or Gate reasons.
        fields = (
            "node_id",
            "attempt_id",
            "parent_node_id",
            "parent_snapshot_id",
            "snapshot_id",
            "status",
            "batch_id",
            "slot",
            "source_attempt",
            "promoted",
        )
        candidates = []
        for node in nodes:
            decision = node.get("search_decision", {})
            if status is not None and node["status"] != status:
                if not self.train_feedback_only or decision.get("status") != status:
                    continue
            candidate = {key: node[key] for key in fields if key in node}
            if self.train_feedback_only and "search_decision" in node:
                candidate["search_status"] = decision["status"]
            candidate["evaluations"] = self._candidate_evaluations(node)
            candidates.append(candidate)
        return candidates

    def _candidate_evaluations(self, node):
        fields = ("evaluation_id", "snapshot_id", "purpose", "complete", "metrics")
        evaluations = []
        for evaluation in node["evaluations"]:
            if self.train_feedback_only:
                if evaluation["purpose"] != "train":
                    continue
                event = self.evaluations.get(evaluation["evaluation_id"])
                if event is None or event["snapshot"]["snapshot_id"] != evaluation["snapshot_id"]:
                    continue
            evaluations.append({key: evaluation[key] for key in fields})
        return evaluations

    def _proposals(self, request):
        current = self._report(self.evaluations[request["compare_to"]])
        if current["split"] != "train":
            raise ValueError("Proposals require public Train comparison conditions")
        metric = self.kernel.config["primary_metric"]
        direction = current["conditions"]["metrics"][metric]["direction"]
        paths = request["paths"]
        if not isinstance(paths, list) or not paths or any(not isinstance(p, str) for p in paths):
            raise ValueError("Expected optimization object paths")
        count = request.get("count", 20)
        if type(count) is not int or count < 1:
            raise ValueError("Expected positive proposal count")
        for bound in ("min_score", "max_score"):
            if bound in request and (type(request[bound]) not in (int, float) or not math.isfinite(request[bound])):
                raise ValueError("Expected a finite score threshold")
        order = request.get("display_order", "best_first")
        if order not in ("best_first", "ascending"):
            raise ValueError("Unknown proposal display order")
        rows = []
        reports = {}
        for node in self._candidates(request):
            snapshot = node["snapshot_id"]
            if snapshot is None or snapshot not in self.snapshots:
                continue
            files = self._view(snapshot)
            if any(path not in files for path in paths):
                continue
            matches = []
            for event in self.evaluations.values():
                if event["purpose"] != "train" or event["snapshot"]["snapshot_id"] != snapshot:
                    continue
                report = self._report(event)
                if report["complete"] and report["conditions"] == current["conditions"]:
                    matches.append(report)
            if not matches:
                continue
            measured = matches[-1]
            reports[snapshot] = measured
            rows.append(
                dict(
                    node_id=node["node_id"],
                    snapshot_id=snapshot,
                    status=node["status"],
                    evaluation_id=measured["evaluation_id"],
                    score=measured["metrics"][metric],
                    files={p: files[p].decode("utf-8") for p in paths},
                )
            )
        rows.sort(key=lambda r: r["score"], reverse=direction == "maximize")
        leader = current
        if rows:
            leading_snapshot = rows[0]["snapshot_id"]
            leader = reports.get(leading_snapshot)
            if leader is None:
                raise KeyError(leading_snapshot)
        if "min_score" in request:
            rows = [row for row in rows if row["score"] >= request["min_score"]]
        if "max_score" in request:
            rows = [row for row in rows if row["score"] <= request["max_score"]]
        shown = rows[:count]
        if order == "ascending":
            shown.sort(key=lambda r: r["score"])
        result = dict(
            metric=metric,
            direction=direction,
            compare_to=request["compare_to"],
            conditions=current["conditions"],
            total=len(rows),
            proposals=shown,
        )
        if "few_shot_size" in request:
            size, cap, seed = (
                request["few_shot_size"],
                request.get("max_evidence_chars", 24000),
                request.get("seed", 42),
            )
            invalid = "Invalid evidence sampling configuration"
            if any(type(value) is not int for value in (size, cap, seed)):
                raise ValueError(invalid)
            if size < 1 or cap < 1:
                raise ValueError(invalid)
            tasks = {t.task_id: t.public_input for t in self.kernel.tasks if t.split == "train"}
            sample = random.Random(seed).sample(leader["items"], min(size, len(leader["items"])))
            examples = []
            for item in sample:
                output = None
                for call in reversed(item["calls"]):
                    if call["stage"] != "execute" or call.get("error"):
                        continue
                    if call.get("result") is not None:
                        output = call["result"]
                        break
                if isinstance(output, dict):
                    output = output.get("output")
                examples.append(
                    dict(
                        task_id=item["task_id"],
                        task=tasks.get(item["task_id"], {}),
                        output=output,
                        metrics=item["scores"],
                    )
                )
            text = json.dumps(examples, ensure_ascii=False)
            result.update(
                evidence=text[:cap],
                evidence_total_chars=len(text),
                evidence_truncated=len(text) > cap,
                evidence_snapshot_id=leader["snapshot_id"],
                evidence_evaluation_id=leader["evaluation_id"],
                evidence_seed=seed,
            )
        return result

    def _view(self, snapshot_id):
        if snapshot_id not in self.snapshots:
            raise ValueError("Unknown run snapshot")
        return self.kernel.snapshots.view(self.kernel.snapshots.load(snapshot_id), self.kernel.scope).files

    def _read_report(self, event):
        # Read only committed report artifacts; EvaluationRecorder.load can repair
        # unfinished persistence, which is deliberately not a query capability.
        token = hashlib.sha256(repr((self.kernel.archive.run_id, event["evaluation_id"])).encode()).hexdigest()
        prefix = f"evaluations/{token}/"
        refs = [
            r
            for r in event["artifacts"]
            if r["path"].replace("\\", "/").startswith(prefix) and Path(r["path"]).stem.isdigit()
        ]
        ref = max(refs, key=lambda r: int(Path(r["path"]).stem))
        if artifact_digest(self.kernel.archive.directory, ref["path"]) != ref["sha256"]:
            raise ValueError("Historical report integrity mismatch")
        fact = json.loads(read_regular(self.kernel.archive.directory, ref["path"]))
        report = fact["report"]
        mismatch = "Historical report identity mismatch"
        if fact["kind"] != "report" or report["evaluation_id"] != event["evaluation_id"]:
            raise ValueError(mismatch)
        if report["run_id"] != self.kernel.archive.run_id:
            raise ValueError(mismatch)
        if report["snapshot_id"] != event["snapshot"]["snapshot_id"] or report["split"] != event["purpose"]:
            raise ValueError(mismatch)
        return report

    def _report(self, event):
        report = self._read_report(event)
        if self.train_feedback_only:
            visible = {key: report[key] for key in ("evaluation_id", "snapshot_id", "split", "complete", "metrics")}
            visible["items"] = [
                {
                    key: item[key]
                    for key in ("task_id", "repetition", "status", "scores", "public_feedback")
                    if key in item
                }
                for item in report["items"]
            ]
            for item in visible["items"]:
                feedback = item.get("public_feedback")
                if isinstance(feedback, dict):
                    item["public_feedback"] = {
                        key: value for key, value in feedback.items() if key != "execution_artifacts"
                    }
            return visible
        return operator_feedback(report)

    def _snapshot_view(self, request):
        snapshot = request["snapshot_id"]
        if snapshot not in self.train_snapshots:
            raise ValueError("Snapshot is outside the recorded Train sources")
        scope = self.kernel.scope
        edit_scope = scope if self.snapshot_scope is None else self.snapshot_scope
        if "path" in request:
            path = request["path"]
            validate_relative_path(path)
            readable = (FileAccess.EDITABLE, FileAccess.READONLY)
            if any(guard.resolve(path) not in readable for guard in (scope, edit_scope)):
                raise ValueError("Path is outside the readable Optimize Scope")
            return redact_text(self._view(snapshot)[path].decode("utf-8", "replace"), secrets_from())
        return sorted(edit_scope.visible_paths(self._view(snapshot), warn=False))

    def _execution_artifacts(self, request):
        event = self.evaluations[request["evaluation_id"]]
        outside_train_sources = (
            event["purpose"] != "train"
            or event["snapshot"]["snapshot_id"] not in self.train_snapshots
            or event["snapshot"].get("run_id") != self.kernel.archive.run_id
        )
        if outside_train_sources or event.get("metadata", {}).get("invocation") is not None:
            raise ValueError("Execution evidence requires a recorded Train source")
        report = self._read_report(event)
        task_id, repetition = request["task_id"], request["repetition"]
        if type(repetition) is not int or repetition < 0:
            raise ValueError("Invalid execution evidence repetition")
        for item in report["items"]:
            if item["task_id"] == task_id and item["repetition"] == repetition:
                break
        else:
            raise ValueError("Unknown execution evidence item")
        if item["status"] != "graded":
            raise ValueError("Execution evidence requires a completed grading result")
        feedback = item.get("public_feedback")
        publications = feedback.get("execution_artifacts", {}) if isinstance(feedback, dict) else {}
        if not isinstance(publications, dict):
            raise ValueError("Invalid public execution evidence")
        secrets = secrets_from()
        if "name" in request:
            name = request["name"]
            if not isinstance(name, str) or not isinstance(publications.get(name), str):
                raise ValueError("Unknown public execution artifact")
            if redact_text(name, secrets) != name:
                raise ValueError("Invalid public execution artifact name")
            return redact_text(publications[name], secrets)
        return sorted(
            name
            for name, content in publications.items()
            if isinstance(content, str) and redact_text(name, secrets) == name
        )

    def _public_experience(self, attempt_id):
        row = self.experiences[attempt_id]
        fields = (
            "schema_version",
            "run_id",
            "attempt_id",
            "parent_id",
            "candidate_id",
            "status",
            "tasks",
            "summary",
            "summary_source",
            "failure_kind",
        )
        value = {key: row[key] for key in fields if key in row}
        evaluations = []
        for entry in row.get("evaluations", ()):
            if entry.get("split") not in ("train", "val"):
                continue
            event = self.evaluations.get(entry["evaluation_id"])
            detail = dict(entry)
            if event is not None and event["purpose"] == entry["split"]:
                report = self._report(event)
                detail.update({key: report[key] for key in ("items", "public_feedback") if key in report})
            evaluations.append(detail)
        value["evaluations"] = evaluations
        return value

    def query(self, request):
        if self.proposal_paths is not None:
            if not isinstance(request, dict) or request.get("kind") != "proposals":
                return dict(error="Only comparable Train proposals are available")
            if request.get("paths") != self.proposal_paths:
                return dict(error="History paths are outside the instruction resource")
        self.calls += 1
        if self.calls > self.max_queries:
            return dict(error="History query budget exhausted")
        try:
            if not isinstance(request, dict):
                raise ValueError("Expected a query object")
            kind = request.get("kind")
            edit_queries = ("snapshot_view", "execution_artifacts")
            if self.train_feedback_only:
                if kind not in ("candidates", "evaluation", *edit_queries):
                    raise ValueError("Only published Train history is available during editing")
            elif kind in edit_queries:
                raise ValueError("This history query requires Optimize")
            keys = {
                "list": set(),
                "files": {"snapshot_id"},
                "artifact": {"snapshot_id", "path"},
                "diff": {"before", "after", "path"},
                "evaluation": {"evaluation_id"},
                "experience": {"attempt_id"},
                "experience_list": set(),
                "experience_detail": {"attempt_id"},
                "candidates": set(),
                "proposals": {"paths", "compare_to"},
                "snapshot_view": {"snapshot_id"},
                "execution_artifacts": {"evaluation_id", "task_id", "repetition"},
            }
            options = {"scope", "anchor", "status"} if kind in ("candidates", "proposals") else set()
            if kind == "snapshot_view":
                options.add("path")
            if kind == "execution_artifacts":
                options.add("name")
            if kind == "experience_list":
                options.add("status")
            if kind == "proposals":
                options.update(
                    (
                        "count",
                        "min_score",
                        "max_score",
                        "display_order",
                        "few_shot_size",
                        "max_evidence_chars",
                        "seed",
                    )
                )
            if kind not in keys or set(request) - {"kind", "offset", "limit"} - options != keys[kind]:
                raise ValueError("Invalid history query fields")
            # Public experience pagination has its own budget, independent of
            # the Diagnose operator's initial history summary.
            is_experience = kind in ("experience_list", "experience_detail")
            max_chars = 12000 if is_experience else self.max_chars
            default_chars = 6000 if is_experience else max_chars
            offset, limit = request.get("offset", 0), request.get("limit", default_chars)
            invalid = "Invalid history offset or limit"
            if type(offset) is not int or type(limit) is not int:
                raise ValueError(invalid)
            if offset < 0 or not 1 <= limit <= max_chars:
                raise ValueError(invalid)
            if any(not isinstance(request[k], str) or not request[k] for k in keys[kind] - {"paths", "repetition"}):
                raise ValueError("Expected nonempty query identifiers")
            if kind == "candidates":
                value = self._candidates(request)
            elif kind == "snapshot_view":
                value = self._snapshot_view(request)
            elif kind == "execution_artifacts":
                value = self._execution_artifacts(request)
            elif kind == "proposals":
                value = self._proposals(request)
            elif kind == "list":
                value = dict(
                    snapshots=sorted(self.snapshots),
                    evaluations=[
                        {k: e[k] for k in ("evaluation_id", "snapshot", "purpose")} for e in self.evaluations.values()
                    ],
                    attempts=[
                        {k: e[k] for k in ("attempt_id", "status", "parent", "candidate") if k in e}
                        for e in self.events
                        if e["kind"] == "attempt_finished"
                    ],
                    experiences=[e["attempt_id"] for e in self.events if e["kind"] == "experience_recorded"],
                )
            elif kind == "files":
                value = sorted(self._view(request["snapshot_id"]))
            elif kind == "artifact":
                files = self._view(request["snapshot_id"])
                # No path is resolved against the host filesystem.
                value = files[request["path"]].decode("utf-8", "replace")
            elif kind == "diff":
                a, b = self._view(request["before"]), self._view(request["after"])
                path = request["path"]
                if path not in a and path not in b:
                    raise ValueError("Unknown visible path")
                value = "".join(
                    difflib.unified_diff(
                        a.get(path, b"").decode("utf-8", "replace").splitlines(True),
                        b.get(path, b"").decode("utf-8", "replace").splitlines(True),
                        fromfile=f"{request['before']}/{path}",
                        tofile=f"{request['after']}/{path}",
                    )
                )
            elif kind == "experience_list":
                status = request.get("status")
                if status is not None and (not isinstance(status, str) or not status):
                    raise ValueError("Expected a nonempty status")
                value = [
                    dict(attempt_id=row["attempt_id"], status=row.get("status"))
                    for row in reversed(tuple(self.experiences.values()))
                    if status is None or row.get("status") == status
                ]
            elif kind == "experience_detail":
                value = self._public_experience(request["attempt_id"])
            elif kind == "evaluation":
                value = self._report(self.evaluations[request["evaluation_id"]])
            else:
                fields = ("attempt_id", "summary", "summary_source")
                value = []
                for event in self.events:
                    if event["kind"] != "experience_recorded" or event["attempt_id"] != request["attempt_id"]:
                        continue
                    experience = event["experience"]
                    value.append({key: experience[key] for key in fields if key in experience})
            text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
            end = offset + limit
            return dict(
                kind=kind,
                content=text[offset:end],
                total_chars=len(text),
                next_offset=end if end < len(text) else None,
            )
        except (ValueError, KeyError, TypeError, OSError) as exc:
            return dict(error=f"History query unavailable: {type(exc).__name__}")

    def __call__(self, directory):
        from corsi.kernel.dispatch.worker import publish, read

        for path in sorted((directory / "history").glob("*.request.json")):
            response = path.with_name(path.name.replace(".request.json", ".response.json"))
            if not response.exists():
                publish(response, self.query(read(path)))


class WorkerHistory:
    def __init__(self, directory, deadline, *, ready_marker=False):
        self.directory = Path(directory) / "history"
        self.directory.mkdir(exist_ok=True)
        self.deadline = deadline
        self.sequence = 0
        self.ready_marker = ready_marker

    def query(self, request):
        from corsi.kernel.dispatch.worker import publish, read

        self.sequence += 1
        path = self.directory / f"{self.sequence:04d}.request.json"
        response = self.directory / f"{self.sequence:04d}.response.json"
        ready = response.with_suffix(".ready") if self.ready_marker else response
        publish(path, request)
        while not ready.exists():
            if time.time() >= self.deadline:
                raise TimeoutError("History query stage deadline expired")
            time.sleep(0.02)
        return read(response)
