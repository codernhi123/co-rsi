# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Run lifecycle, attempt archival, evaluation and artifact helpers for OrchestrationRuntime."""

import json
import math
from collections.abc import Mapping

from corsi.contracts.validation import InvalidEvaluationResult, InvalidOperatorOutput
from corsi.kernel.dispatch.worker import decode, encode
from corsi.substrate.storage.run_events import event_operation


def _identity(value):
    """Normalize mapping order without erasing tuple or model type identity."""
    encoded = encode(value)

    def normalize(item):
        if isinstance(item, list):
            return [normalize(v) for v in item]
        if isinstance(item, dict):
            if "$map" in item:
                return {
                    "$map": sorted(
                        [[k, normalize(v)] for k, v in item["$map"]],
                        key=lambda pair: json.dumps(pair[0], sort_keys=True),
                    )
                }
            return {k: normalize(v) for k, v in item.items()}
        return item

    return normalize(encoded)


def _check_search_split(split):
    if split not in ("train", "val"):
        raise InvalidEvaluationResult("Test is sealed during orchestration")


class RuntimeLifecycleMixin:
    """Durable run-lifecycle, attempt-archival, evaluation and artifact methods."""

    def load_state(self, key):
        saved = self._kernel.journal.get(f"orchestration:{key}")
        return None if saved is None else decode(saved["value"])

    def save_state(self, *, key, value):
        saved = self._kernel.journal.put(f"orchestration:{key}", dict(value=encode(value)))
        return decode(saved["value"])

    @property
    def max_attempts(self):
        return self._kernel.config["max_attempts"]

    @property
    def run_seed(self) -> int:
        return int(self._kernel.config.get("run_seed", 0))

    def begin_round(self, method, index):
        """Fix this entire round's component revisions before stop checks or dispatch."""
        self._kernel.round_configuration.begin(method, index)

    def rounds(self, method, start=0, *, divisor=1, limit="run"):
        """Read limits at each boundary so a queued extension can add rounds."""
        index = start
        while True:
            if not self._kernel.round_configuration.begin(
                method, index, limit=limit, divisor=divisor, check_limit=True
            ):
                return
            yield index
            index += 1

    def terminal(self, attempt):
        record = self._kernel.archive.get(f"{attempt}:terminal")
        return None if record is None else record["event"]

    def started(self, attempt):
        return self._kernel.archive.get(f"{attempt}:start") is not None

    def start(self, attempt, *, parent=None, evolution_round=None, control=False, round_number=None):
        fields = {}
        if evolution_round is not None or control:
            fields["metadata"] = dict(evolution_round=evolution_round, control=control)
        if round_number is not None:
            saved = self._kernel.archive.get(f"{attempt}:start")
            if saved is None or "round" in saved["event"].get("metadata", {}):
                fields.setdefault("metadata", {})["round"] = round_number
        if parent is not None:
            self.snapshot(parent)
            fields["parent"] = self._kernel.snapshot_reference(parent)
        self._kernel.journal.event(f"{attempt}:start", "attempt_started", attempt_id=attempt, **fields)

    def parent(self, attempt):
        started = self._kernel.archive.get(f"{attempt}:start")
        if started is not None and "parent" in started["event"]:
            return started["event"]["parent"]["snapshot_id"]
        selected = self._kernel.journal.get(f"{attempt}:parent")
        if selected is not None:
            return selected["snapshot_id"]
        legacy = self._kernel.journal.get(f"{attempt}:select")
        return None if legacy is None else getattr(decode(legacy["value"]), "parent_id", None)

    def register_parent(self, attempt, parent):
        if not self.started(attempt):
            raise ValueError("Attempt must start before recording its parent")
        if self.parent(attempt) not in (None, parent):
            raise ValueError("Attempt parent differs from its recorded parent")
        self.snapshot(parent)
        self._kernel.journal.put(f"{attempt}:parent", dict(snapshot_id=parent))

    def stop_reason(self):
        return self._kernel.stop_reason()

    def context(self, attempt, *, baseline=None):
        import hashlib

        from corsi.contracts.models import OperatorContext
        from corsi.kernel.evaluation.evaluation_records import EvaluationRecorder

        kernel = self._kernel
        metric = kernel.config["primary_metric"]
        config = {}
        if metric is not None:
            if baseline is None:
                baseline = EvaluationRecorder(kernel.archive).load("baseline")[-1]["report"]
            if metric not in baseline["conditions"]["metrics"]:
                raise ValueError("Primary metric is not declared by Benchmark")
            config = dict(
                primary_metric=metric,
                direction=baseline["conditions"]["metrics"][metric]["direction"],
            )
        seed = int.from_bytes(
            hashlib.sha256(json.dumps([kernel.config["run_seed"], attempt]).encode()).digest()[:8],
            "big",
        )
        holdouts = set()
        for task in kernel.tasks:
            task_seed = task.public_input.get("seed")
            if task.split in ("val", "test") and type(task_seed) is int:
                holdouts.add(task_seed)
        heldout_seeds = sorted(holdouts)
        if heldout_seeds:
            config["forbidden_practice_seeds"] = json.dumps(heldout_seeds)
        return OperatorContext(
            call_id=attempt,
            config=dict(config, run_id=kernel.archive.run_id, seed=seed, step=int(attempt.split("-")[1])),
        )

    def versions(self, ids):
        return self._kernel.version_summaries(ids)

    def selection_versions(self, attempt, ids):
        """Reuse the summaries visible when Select originally received these versions."""
        saved = self._kernel.journal.get(f"call:{attempt}:select:identity")
        if saved is None:
            return self.versions(ids)
        versions = decode(saved["input"])["versions"]
        if tuple(version.snapshot_id for version in versions) != tuple(ids):
            raise ValueError("Select replay differs from the original eligible versions")
        return versions

    def rollout_input(self, attempt, parent, ctx, *, key=None):
        from corsi.contracts.models import TrainTask
        from corsi.kernel.evaluation.evaluation_records import EvaluationRecorder

        kernel = self._kernel
        baseline = EvaluationRecorder(kernel.archive).load("baseline")[-1]["report"]
        cache_key = f"{attempt}:rollout-cache" if key is None else f"{key}:rollout-cache"
        saved = kernel.journal.get(cache_key)
        if saved is None:
            cached = kernel.cached_rollouts(parent, baseline)
            saved = kernel.journal.put(cache_key, dict(value=encode(cached)))
        return dict(
            attempt=attempt,
            parent=parent,
            ctx=ctx,
            cached=decode(saved["value"]),
            tasks=tuple(TrainTask(t.task_id, json.dumps(t.public_input)) for t in kernel.tasks if t.split == "train"),
        )

    def record_candidate(
        self,
        attempt,
        parent,
        mutation,
        report,
        *,
        additional_sources=(),
        reference_evaluations=(),
    ):
        """Record one candidate generation and its declared provenance."""
        from corsi.substrate.storage.change_summary import summarize_change

        kernel = self._kernel
        candidate = mutation["snapshot_id"]
        self._record_generation(
            f"{attempt}:candidate",
            attempt,
            parent,
            candidate,
            additional_sources,
            reference_evaluations,
        )
        summary = summarize_change(
            kernel.snapshots.view(kernel.snapshots.load(parent), kernel.scope),
            kernel.snapshots.view(kernel.snapshots.load(candidate), kernel.scope),
            decode(mutation["diff"]),
            report["conditions"],
        )
        kernel.journal.put(f"{attempt}:change-summary", dict(value=encode(summary)))

    def _record_generation(self, key, attempt, parent, candidate, additional_sources, reference_evaluations=()):
        kernel = self._kernel
        if not self.started(attempt):
            raise InvalidOperatorOutput("Attempt must start before recording a generation")
        if self.parent(attempt) not in (None, parent) or self.snapshot(candidate).parent_id != parent:
            raise InvalidOperatorOutput("Generation edit base differs from the recorded parent")
        sources = [self._generation_source(source) for source in additional_sources]
        evidence = [dict(run_id=self.run_id, evaluation_id=key) for key in reference_evaluations]
        saved = kernel.archive.get(key)
        previous = saved["event"] if saved is not None else kernel.journal.get(f"event:{key}")
        fields = {}
        include_generation = previous is None or "generation" in previous
        if include_generation or sources or evidence:
            fields["generation"] = dict(
                edit_base=kernel.snapshot_reference(parent),
                additional_sources=sources,
                reference_evaluations=evidence,
            )
        snapshot = kernel.snapshot_reference(candidate)
        if previous is not None and (
            previous["snapshot"] != snapshot or previous.get("generation") != fields.get("generation")
        ):
            raise InvalidOperatorOutput("Candidate generation differs from its frozen record")
        if "generation" in fields:
            kernel.archive.validate_generation(attempt_id=attempt, snapshot=snapshot, **fields)
        kernel.journal.event(
            key,
            "snapshot_recorded",
            attempt_id=attempt,
            snapshot=snapshot,
            **fields,
        )

    def _generation_source(self, attempt):
        records = self._kernel.archive.query(kind="snapshot_recorded", attempt_id=attempt)
        if len(records) != 1:
            raise InvalidOperatorOutput("Source requires one recorded generation")
        return dict(attempt_id=attempt, snapshot=records[0]["event"]["snapshot"])

    def commit_candidate_decision(
        self,
        attempt,
        *,
        candidate_id,
        status,
        reason,
        candidate_evaluations,
        reference_evaluations=(),
        attachments=None,
        optimize_key=None,
    ):
        """Commit an algorithm verdict and its managed search evidence for one generation."""
        kernel = self._kernel
        key = f"{attempt}:optimize" if optimize_key is None else optimize_key
        terminal = kernel.journal.get(f"call:{key}:terminal")
        if terminal is not None:
            if terminal["status"] != "completed" or (decode(terminal["value"]).get("snapshot_id") != candidate_id):
                raise InvalidOperatorOutput("Search candidate differs from its committed Optimize")
        else:
            saved_edit = kernel.journal.get(key)
            if saved_edit is None:
                raise InvalidOperatorOutput("Search candidate differs from its committed Optimize")
            val = decode(saved_edit["value"])
            snap_id = val["snapshot_id"] if isinstance(val, Mapping) else val[0]
            if snap_id != candidate_id:
                raise InvalidOperatorOutput("Search candidate differs from its committed Optimize")
            if kernel.archive.get(f"{key}:call-result") is None:
                kernel.journal.event(
                    f"{key}:call-result",
                    "call_result",
                    call_id=key,
                    attempt_id=attempt,
                    status="completed",
                    artifacts=[],
                    metadata={"stage": "optimize", "op_kind": "edit", "snapshot_id": candidate_id},
                )
        parent = self.snapshot(candidate_id).parent_id
        if parent is None or self.parent(attempt) not in (None, parent):
            raise InvalidOperatorOutput("Search candidate differs from its edit base")
        if not isinstance(reason, str) or not reason.strip():
            raise InvalidOperatorOutput("Search decision requires a reason")
        decision = dict(
            status=status,
            optimize_call=key,
            attachments={name: self._generation_source(source) for name, source in (attachments or {}).items()},
            candidate_evaluations=[dict(run_id=self.run_id, evaluation_id=ref) for ref in candidate_evaluations],
            reference_evaluations=[dict(run_id=self.run_id, evaluation_id=ref) for ref in reference_evaluations],
        )
        references = dict(parent=kernel.snapshot_reference(parent), candidate=kernel.snapshot_reference(candidate_id))
        frozen = self.terminal(attempt) or kernel.journal.get(f"event:{attempt}:terminal")
        if frozen is not None:
            expected = dict(**references, status="search_decided", reason=reason, search_decision=decision)
            if any(frozen.get(field) != value for field, value in expected.items()):
                raise InvalidOperatorOutput("Search decision differs from its frozen record")
        reports = kernel.archive.validate_search_decision(
            attempt_id=attempt,
            **references,
            search_decision=decision,
        )
        from corsi.contracts.validation import validate_formal_evaluation

        for report in reports:
            split = report["split"]
            tasks = [task[0] for task in report["conditions"]["tasks"]] if split == "train" else None
            try:
                conditions = kernel.formal_evaluation_conditions(split, task_ids=tasks)
            except ValueError as exc:
                raise InvalidEvaluationResult("Search evidence is outside the frozen task suite") from exc
            validate_formal_evaluation(report, snapshot_id=report["snapshot_id"], split=split, conditions=conditions)
        kernel.record_terminal(
            attempt,
            "search_decided",
            reason,
            parent=parent,
            candidate=candidate_id,
            search_decision=decision,
        )
        return self.terminal(attempt)

    def finish_candidate_search(
        self,
        reason,
        *,
        retained_attempts,
        selected_attempt,
        evaluation_id,
        selected_evaluation=None,
    ):
        """Publish an explicit search selection with candidate-side evidence."""
        retained_attempts = tuple(retained_attempts)
        selected = self.terminal(selected_attempt)
        versions = []
        for attempt in retained_attempts:
            terminal = self.terminal(attempt)
            if terminal is None or terminal["status"] != "search_decided":
                raise InvalidOperatorOutput("Search output requires committed candidate decisions")
            versions.append(terminal["candidate"]["snapshot_id"])
        if selected is None or selected["status"] != "search_decided":
            raise InvalidOperatorOutput("Selected attempt requires a committed search decision")
        snapshot = selected["candidate"]["snapshot_id"]
        if selected_attempt not in retained_attempts:
            raise InvalidOperatorOutput("Selected attempt must belong to the search output")
        reference = dict(run_id=self.run_id, evaluation_id=evaluation_id)
        if reference not in selected["search_decision"]["candidate_evaluations"]:
            val_report = self.evaluation_report(evaluation_id) if evaluation_id is not None else None
            if not isinstance(val_report, dict) or val_report.get("attempt_id") != selected_attempt:
                raise InvalidEvaluationResult("Search selection requires evidence for the selected attempt")
            reference = _selection_evidence(self, self._kernel, snapshot, evaluation_id)
        extra = dict(selected_search=dict(attempt_id=selected_attempt, evaluation=reference))
        if selected_evaluation is not None:
            extra["selected_evaluation"] = _selection_evidence(self, self._kernel, snapshot, selected_evaluation)
        self._kernel.archive.validate_search_decision(
            attempt_id=selected_attempt,
            parent=selected["parent"],
            candidate=selected["candidate"],
            search_decision=selected["search_decision"],
        )
        return self._kernel.finish_selected(
            reason,
            list(dict.fromkeys(versions)),
            snapshot,
            **extra,
        )

    def gate_reports(self, attempt, parent, candidate, *, parent_report=None, score_train=True):
        from corsi.contracts.validation import validate_gate_inputs
        from corsi.kernel.evaluation.evaluation_records import EvaluationRecorder

        kernel = self._kernel
        kernel.active_stage = "gate"
        if score_train and kernel.config.get("candidate_train", False):
            kernel.evaluate(f"{attempt}:candidate-train", candidate, "train", attempt)
        if parent_report is None:
            parent_report = kernel.evaluate(f"{attempt}:parent-val", parent, "val", attempt)
        child_report = kernel.evaluate(f"{attempt}:candidate-val", candidate, "val", attempt)
        baseline = EvaluationRecorder(kernel.archive).load("baseline")[-1]["report"]
        if parent_report["conditions"] != baseline["conditions"]:
            raise ValueError("Validation configuration differs from the fixed baseline")
        return validate_gate_inputs(
            child_report,
            parent_report,
            candidate_id=candidate,
            parent_id=parent,
            conditions=parent_report["conditions"],
        )

    def finish_attempt(
        self,
        attempt,
        status,
        reason,
        *,
        parent_train_evaluation=None,
        require_parent_evaluation=True,
        group_tasks=None,
        **fields,
    ):
        """Record a terminal attempt with optional Train/Validation evidence for an unchanged parent."""
        if status not in ("no_change", "rejected_filter", "rejected_gate", "failed"):
            raise ValueError("Retained versions require a dedicated evidence check")
        registered = self.parent(attempt)
        if registered is not None:
            if fields.get("parent") not in (None, registered):
                raise ValueError("Attempt result differs from the recorded parent")
            fields["parent"] = registered
        parent = fields.get("parent")
        if parent_train_evaluation is not None and (status != "no_change" or not parent):
            raise ValueError("Train evidence for an unchanged attempt requires its parent")
        if status == "no_change" and parent:
            if parent_train_evaluation is not None:
                report = self.evaluation_report(parent_train_evaluation)
                conditions = self._kernel.formal_evaluation_conditions("train")
                _require_formal_report(self, report, parent, "train", conditions)
                fields["evaluation_refs"] = self.evaluation_refs([report])
            elif require_parent_evaluation:
                report = self.validation_report(parent, group_tasks=group_tasks)
                fields["evaluation_refs"] = self.evaluation_refs([report])
        return self._kernel.record_terminal(attempt, status, reason, **fields)

    def file_access(self, path):
        return self._kernel.scope.resolve(path)

    def _train_score(self, report, snapshot_id, baseline):
        conditions = self._kernel.formal_evaluation_conditions("train")
        if baseline["split"] != "train" or baseline["conditions"] != conditions:
            raise InvalidEvaluationResult("Train baseline differs from the formal conditions")
        _require_formal_report(self, report, snapshot_id, "train", conditions)
        metric = self.config["primary_metric"]
        score = report["metrics"].get(metric)
        if not report["complete"] or type(score) not in (int, float) or not math.isfinite(score):
            raise InvalidEvaluationResult("Train selection requires a complete finite primary metric")
        return score

    def record_train_candidate(self, attempt, parent, candidate, report, baseline):
        """Publish a screened candidate's complete comparable Train evidence."""
        self._train_score(report, candidate, baseline)
        guard = self._kernel.journal.get(f"{attempt}:filter")
        identity = self._kernel.journal.get(f"call:{attempt}:filter:identity")
        if guard is None or not decode(guard["value"]).accepted:
            raise InvalidOperatorOutput("Train candidate requires a recorded passing Filter")
        if identity is not None:
            checked = decode(identity["input"])
            if checked["mutation"]["snapshot_id"] != candidate or checked["parent"] != parent:
                raise InvalidEvaluationResult("Train evaluation differs from the screened candidate")
        if (
            self.parent(attempt) != parent
            or self.snapshot(candidate).parent_id != parent
            or report["attempt_id"] != attempt
        ):
            raise InvalidEvaluationResult("Train evaluation differs from the screened candidate")
        self._kernel.record_terminal(
            attempt,
            "evaluated",
            "Complete comparable Train evaluation",
            parent=parent,
            candidate=candidate,
            evaluation_refs=self.evaluation_refs([report]),
        )

    def retain_update(self, attempt, parent, candidate, reason, *, reports=(), decision=None):
        mutation = self._kernel.journal.get(f"{attempt}:optimize")
        guard = self._kernel.journal.get(f"{attempt}:filter")
        retention_error = "Learning update requires the recorded mutation and passing Filter"
        if mutation is None:
            raise ValueError(retention_error)
        opt_val = decode(mutation["value"])
        opt_snap = opt_val["snapshot_id"] if isinstance(opt_val, Mapping) else opt_val[0]
        if opt_snap != candidate or self.snapshot(candidate).parent_id != parent:
            raise ValueError(retention_error)
        if guard is None or not decode(guard["value"]).accepted:
            raise ValueError(retention_error)
        guard_identity = self._kernel.journal.get(f"call:{attempt}:filter:identity")
        if guard_identity is None:
            raise ValueError(retention_error)
        guard_input = decode(guard_identity["input"])
        if guard_input["parent"] != parent or guard_input["mutation"]["snapshot_id"] != candidate:
            raise ValueError("Learning update differs from the checked candidate")
        if decision is not None:
            saved = self._kernel.journal.get(f"{attempt}:gate")
            identity = self._kernel.journal.get(f"call:{attempt}:gate:identity")
            invalid_gate = (
                saved is None
                or identity is None
                or decode(saved["value"]) != decision
                or not decision.accepted
                or not _is_formal_gate_identity(identity)
            )
            if invalid_gate or len(reports) != 2:
                raise ValueError("Learning update requires its recorded evaluation decision")
            original = decode(identity["input"])
            conditions = self._kernel.formal_evaluation_conditions("train")
            _require_formal_report(self, reports[0], parent, "train", conditions)
            _require_formal_report(self, reports[1], candidate, "train", conditions)
            if _identity(original["parent_report"]) != _identity(reports[0]) or _identity(
                original["child_report"]
            ) != _identity(reports[1]):
                raise ValueError("Learning update evidence differs from the recorded Train decision")
        elif reports:
            raise ValueError("Evaluation evidence requires a recorded decision")
        fields = dict(parent=parent, candidate=candidate)
        if reports:
            fields["evaluation_refs"] = self.evaluation_refs(reports)
        return self._kernel.record_terminal(attempt, "updated", reason, **fields)

    def conclude_gate(
        self,
        attempt,
        parent,
        candidate,
        decision,
        reports,
        *,
        accept,
        admission=False,
        publish=True,
        evolution_round=None,
    ):
        return self._conclude_gate(
            attempt,
            parent,
            candidate,
            decision,
            reports,
            accept=accept,
            admission=admission,
            publish=publish,
            evolution_round=evolution_round,
        )

    def conclude_group_gate(self, attempt, parent, candidate, decision, reports, *, accept, group_tasks):
        """Record a role Gate decision against the group's frozen seating tasks."""
        return self._conclude_gate(
            attempt, parent, candidate, decision, reports, accept=accept, group_tasks=group_tasks
        )

    def _retain_in_run_state(self, attempt, parent, candidate, child_report, *, admission, reason):
        run_state = getattr(self._kernel, "run_state", None)
        if run_state is None or not hasattr(run_state, "retain"):
            return
        journal = getattr(self._kernel, "journal", None)
        retain_key = f"conclude:{attempt}:retain"
        already_retained = False
        try:
            run_state.record(parent)
        except KeyError:
            run_state.register_root(parent)
        try:
            existing = run_state.record(candidate)
            already_retained = getattr(existing, "tier", None) == "retained"
        except KeyError:
            run_state.record_scratch(
                f"conclude:{attempt}",
                candidate,
                base_snapshot_id=parent,
                origin_parent_id=parent,
                step_key=attempt,
            )
        if not already_retained and (journal is None or journal.get(f"runstate:retain:{retain_key}") is None):
            ev_id = child_report.get("evaluation_id") if isinstance(child_report, dict) else None
            run_state.retain(
                retain_key,
                candidate,
                parents=(parent,),
                kind="admitted" if admission else "promoted",
                evidence_ids=(ev_id,) if ev_id else (),
                reason=str(reason),
            )

    def _conclude_gate(
        self,
        attempt,
        parent,
        candidate,
        decision,
        reports,
        *,
        accept,
        admission=False,
        publish=True,
        evolution_round=None,
        group_tasks=None,
    ):
        saved = self._kernel.journal.get(f"{attempt}:gate")
        identity = self._kernel.journal.get(f"call:{attempt}:gate:identity")
        if saved is None or identity is None or not _is_formal_gate_identity(identity):
            raise ValueError("Version decision requires formal Gate evidence")
        if decode(saved["value"]) != decision:
            raise ValueError("Version decision requires recorded Gate evidence")
        if accept and not decision.accepted:
            raise ValueError("Acceptance requires a passing Gate decision")
        parent_report, child_report = reports
        conditions = self._kernel.formal_evaluation_conditions("val", tasks_override=group_tasks)
        _require_formal_report(self, parent_report, parent, "val", conditions)
        _require_formal_report(self, child_report, candidate, "val", conditions)
        recorded = decode(identity["input"])
        if _identity(recorded["parent_report"]) != _identity(parent_report) or _identity(
            recorded["child_report"]
        ) != _identity(child_report):
            raise ValueError("Version decision evidence differs from formal Gate input")
        if evolution_round is not None and (
            self.snapshot(candidate).parent_id != parent or self.parent(attempt) != parent
        ):
            raise ValueError("Gate candidate ancestry differs from the recorded parent")
        fields = dict(
            parent=parent,
            candidate=candidate,
            evaluation_refs=[
                dict(run_id=self._kernel.archive.run_id, evaluation_id=r["evaluation_id"]) for r in reports
            ],
        )
        if evolution_round is not None:
            fields["metadata"] = dict(evolution_round=evolution_round)
        status = ("admitted" if admission else "promoted") if accept else "rejected_gate"
        if not publish:
            return dict(attempt=attempt, status=status, reason=decision.reason, fields=fields)
        self._kernel.record_terminal(attempt, status, decision.reason, **fields)
        if accept:
            self._retain_in_run_state(
                attempt,
                parent,
                candidate,
                child_report,
                admission=admission,
                reason=decision.reason,
            )
        self._kernel.checkpoint("promotion:committed")
        return None

    def evolution_tree(self, *, committed_only=True):
        """Read public archive-derived ancestry for either serial or branching runs."""
        from corsi.kernel.state.candidates import CandidateTree

        final = self.load_record("run:finished") or {}
        evidence = final.get("selected_evaluation")
        selected_report = self.evaluation_report(evidence["evaluation_id"]) if evidence else None
        train_search = (
            selected_report["split"] == "train" if selected_report else self.load_record("opro:plan") is not None
        )
        return CandidateTree(self._kernel.archive).summary(
            primary_metric=self.config["primary_metric"],
            eligible_ids=final["versions"]
            if "selected_search" in final or (train_search and "selected_evaluation" in final)
            else self.version_state()["population"],
            committed_only=committed_only,
            score_split="train" if train_search else "val",
            score_conditions=selected_report.get("conditions_id") if selected_report else None,
            selected_evaluation=evidence["evaluation_id"] if evidence else None,
        )

    def commit_evolution_round(self, round_id, entries, *, attempts, selected):
        """Validate all branch decisions before atomically publishing their frontier.

        Intermediate terminals are durable but provisional. Only the final journal
        marker changes version_state; recovery can safely finish an interrupted commit.
        """
        key = f"evolution-round:{round_id}:commit"
        prepared, retained = [], []
        if len(set(attempts)) != len(attempts):
            raise ValueError("Duplicate round attempts")
        for row in entries:
            attempt = row["attempt"]
            if attempt not in attempts or any(p["attempt"] == attempt for p in prepared):
                raise ValueError("Decision does not belong to this round")
            mutation = self._kernel.journal.get(f"{attempt}:optimize")
            guard = self._kernel.journal.get(f"{attempt}:filter")
            identity = self._kernel.journal.get(f"call:{attempt}:filter:identity")
            retention_error = "Round retention requires its recorded mutation and passing Filter"
            if mutation is None:
                raise ValueError(retention_error)
            opt_val = decode(mutation["value"])
            opt_snap = opt_val["snapshot_id"] if isinstance(opt_val, Mapping) else opt_val[0]
            if opt_snap != row["candidate"]:
                raise ValueError(retention_error)
            if guard is None or not decode(guard["value"]).accepted or identity is None:
                raise ValueError(retention_error)
            checked = decode(identity["input"])
            if checked["parent"] != row["parent"] or checked["mutation"]["snapshot_id"] != row["candidate"]:
                raise ValueError("Round candidate differs from its Filter input")
            prepared.append(
                self.conclude_gate(
                    attempt,
                    row["parent"],
                    row["candidate"],
                    row["decision"],
                    row["reports"],
                    accept=row["decision"].accepted,
                    admission=True,
                    publish=False,
                    evolution_round=round_id,
                )
            )
            if row["decision"].accepted:
                retained.append(row["candidate"])
        for attempt in attempts:
            start = self._kernel.archive.get(f"{attempt}:start")
            if start is None or start["event"].get("metadata", {}).get("evolution_round") != round_id:
                raise ValueError("Attempt has no matching round identity")
            if attempt not in {p["attempt"] for p in prepared}:
                terminal = self.terminal(attempt)
                terminal_statuses = ("failed", "no_change", "rejected_filter", "rejected_gate")
                if terminal is None or terminal["status"] not in terminal_statuses:
                    raise ValueError("Round contains an unfinished or unverified branch")
        if selected not in set(self.version_state()["population"]) | set(retained):
            raise ValueError("Selected version must belong to the retained frontier")
        for row in prepared:
            self._kernel.record_terminal(row["attempt"], row["status"], row["reason"], **row["fields"])
            if row["status"] in ("admitted", "promoted"):
                src = next((entry for entry in entries if entry["attempt"] == row["attempt"]), None)
                if src is not None:
                    child_rep = src["reports"][1] if len(src.get("reports", ())) > 1 else None
                    self._retain_in_run_state(
                        row["attempt"],
                        src["parent"],
                        src["candidate"],
                        child_rep,
                        admission=True,
                        reason=row["reason"],
                    )
        result = self.record(
            key,
            dict(
                schema_version=1,
                round_id=round_id,
                attempts=list(attempts),
                retained=list(dict.fromkeys(retained)),
                selected=selected,
            ),
        )
        self.checkpoint("evolution:round-committed")
        return result

    def fail(self, attempt, reason, *, stage=None):
        from corsi.contracts.models import Stage

        fields = {} if stage is None else dict(stage=Stage(stage).value)
        optimized = self._kernel.journal.get(f"{attempt}:optimize")
        cand = None
        if optimized is not None:
            opt_val = decode(optimized["value"])
            cand_id = opt_val["snapshot_id"] if isinstance(opt_val, Mapping) else opt_val[0]
            cand = cand_id if cand_id != self.parent(attempt) else None
        self._kernel.record_terminal(
            attempt,
            "failed",
            reason,
            parent=self.parent(attempt),
            candidate=cand,
            **fields,
        )

    def record_experience(self, event, *, parent_val_evaluation=None, respect_run_stop=False):
        if self._kernel.experience is not None:
            from corsi.kernel.state.experience import project, record_terminal

            record_terminal(
                self._kernel,
                event,
                parent_val_evaluation=parent_val_evaluation,
                respect_run_stop=respect_run_stop,
            )
            project(self._kernel)

    def finish(self, reason, versions):
        metric = self.config["primary_metric"]
        if not versions or metric is None:
            return self.finish_selected(reason, versions, None)
        conditions = self._kernel.formal_evaluation_conditions("val")
        sign = -1 if conditions["metrics"][metric]["direction"] == "maximize" else 1
        selected = min(
            self.versions(versions),
            key=lambda v: (sign * v.val_score, -v.accepted_order, v.snapshot_id),
        ).snapshot_id
        report = self.validation_report(selected)
        return self.finish_selected(reason, versions, selected, selected_evaluation=report["evaluation_id"])

    @property
    def config(self):
        return self._kernel.config

    @property
    def tasks(self):
        return tuple(task for task in self._kernel.tasks if task.split != "test")

    def metric_calls(self):
        from corsi.kernel.evaluation.facts import metric_calls

        return metric_calls(self._kernel)

    def validation_report(self, snapshot_id, *, group_tasks=None):
        from corsi.kernel.evaluation.facts import validation_report

        conditions = (
            None
            if group_tasks is None
            else self._kernel.formal_evaluation_conditions("val", tasks_override=group_tasks)
        )
        return validation_report(self._kernel, snapshot_id, conditions=conditions)

    def snapshot(self, snapshot_id):
        return self._kernel.snapshots.load(snapshot_id)

    def record(self, key, value):
        return self._kernel.journal.put(key, value)

    def _require_retained(self, snapshot_id):
        initialized = self._kernel.journal.get("run")
        root = None if initialized is None else initialized["root_id"]
        retained = set(self.version_state()["population"])
        if snapshot_id != root and snapshot_id not in retained:
            raise ValueError("Version must have a recorded retention decision")

    def promote(self, snapshot_id, *, key):
        from corsi.kernel.state.versions import promote

        self._require_retained(snapshot_id)
        promote(self._kernel, snapshot_id, key)

    def load_record(self, key):
        return self._kernel.journal.get(key)

    def experiences(self):
        """Return committed experience records for this run (including inherited)."""
        return self._kernel.experiences()

    def prepare_shared_workspace(self, policy, attempt, stage, contributions=None):
        from .workspaces import materialize

        sources = contributions or {}
        descriptor = materialize(self.run_id, attempt, stage, policy, sources)
        self.record(
            "workspace:view:" + descriptor["view_id"],
            dict(attempt=attempt, stage=stage, policy=policy, contributions=sources, contribution_order=list(sources)),
        )
        return descriptor

    def ensure_shared_workspace(self, descriptor):
        from .workspaces import frozen_contributions, materialize

        saved = self.load_record("workspace:view:" + descriptor["view_id"])
        if saved is None:
            raise InvalidOperatorOutput("Missing frozen shared workspace manifest")
        sources = frozen_contributions(self.run_id, descriptor["view_id"], saved)
        actual = materialize(self.run_id, saved["attempt"], saved["stage"], saved["policy"], sources)
        if actual != descriptor:
            raise InvalidOperatorOutput("Shared workspace view differs from its frozen input")

    def publish_workspace_contribution(self, policy, attempt, stage):
        if not policy["contributions"]:
            return {}
        from .workspaces import validate_files

        value = self.artifact(
            f"{attempt}:{stage}", "workspace-contribution", max_bytes=policy["max_bytes"] * 2 + 131072
        )
        if value is None:
            return {}
        if not isinstance(value, dict) or set(value) != {"files"}:
            raise InvalidOperatorOutput("Invalid shared workspace publication")
        try:
            return validate_files(value["files"], max_bytes=policy["max_bytes"], max_files=policy["max_files"])
        except (ValueError, TypeError) as exc:
            raise InvalidOperatorOutput(str(exc)) from None

    def publish_evolution_summary(self, summary):
        """Publish a live, public coordination index outside the private run tree."""
        import hashlib
        import os
        import re
        import stat
        import tempfile
        import uuid
        from pathlib import Path

        if not re.fullmatch(r"[A-Za-z0-9_-]+", self.run_id):
            raise ValueError("Invalid public evolution index identity")
        public = Path(tempfile.gettempdir()) / ("corsi-tree-" + hashlib.sha256(self.run_id.encode()).hexdigest()[:16])
        public.mkdir(mode=0o755, exist_ok=True)
        info = public.lstat()
        writable = os.name == "posix" and info.st_mode & 0o022
        wrong_owner = hasattr(os, "getuid") and info.st_uid != os.getuid()
        if not stat.S_ISDIR(info.st_mode) or writable or wrong_owner:
            raise ValueError("Unsafe public evolution index directory")
        public.chmod(0o755)
        payload = dict(summary, run_id=self.run_id)
        data = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        local = self._kernel.archive.directory / "evolution-summary.json"
        target = public / "evolution-summary.json"
        for path in (local, target):
            temporary = path.with_name(f".{uuid.uuid4().hex[:16]}")
            try:
                with temporary.open("xb") as stream:
                    stream.write(data)
                if os.name == "posix":
                    temporary.chmod(0o444)
                temporary.replace(path)
            finally:
                temporary.unlink(missing_ok=True)
        return str(target)

    def publish_attempt_receipt(self, attempt, *, directory=None):
        """Project an immutable terminal receipt; the ready file is its notification."""
        import os
        from pathlib import Path

        event = self.terminal(attempt)
        if event is None:
            raise ValueError("Receipt requires a committed attempt terminal")
        # Attempt identifiers are framework keys, never filesystem paths.
        allowed = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_"
        if not isinstance(attempt, str) or not attempt or any(c not in allowed for c in attempt):
            raise ValueError("Invalid receipt attempt ID")
        payload = dict(
            schema_version=1,
            run_id=self.run_id,
            submission_id=attempt,
            status=event["status"],
            reason=event["status"],
            parent=event.get("parent"),
            candidate=event.get("candidate"),
            evaluation_refs=event.get("evaluation_refs", []),
        )
        delivery = None
        if self._kernel.journal.get(f"{attempt}:optimize") is not None:
            delivery = self.artifact(f"{attempt}:optimize", "platform-delivery", max_bytes=16384)
        if isinstance(delivery, dict):
            payload["delivery"] = delivery
        receipt = self.record(f"{attempt}:receipt", payload)
        roots = [Path(self._kernel.archive.directory) / "receipts"]
        if directory is not None:
            if not Path(directory).is_absolute():
                raise ValueError("Receipt directory must be absolute")
            roots.append(Path(directory) / self.run_id)
        for root in roots:
            root.mkdir(parents=True, exist_ok=True)
            path = root / f"{attempt}.json"
            pending = path.with_suffix(".tmp")
            pending.write_text(json.dumps(receipt, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(pending, path)
            # Consumers watch *.ready and read the matching JSON. Reprojection
            # preserves identity and never reruns evaluation.
            path.with_suffix(".ready").touch()
        return str(path)

    def result(self, key):
        saved = self._kernel.journal.get(key)
        return decode(saved["value"])

    def inherit(self, attempt, source, stages):
        for stage in stages:
            saved = self._kernel.journal.get(f"{source}:{stage}")
            self._kernel.journal.put(f"{attempt}:{stage}", saved)
            self._kernel.record_stage(attempt, stage, decode(saved["value"]))

    def view(self, snapshot_id):
        return self._kernel.snapshots.view(self.snapshot(snapshot_id), self._kernel.scope)

    @property
    def planning_run_id(self):
        saved = self._kernel.journal.get("branch:state")
        return saved["planning_run_id"] if saved else self.run_id

    def commit_round(self, method, index, state, snapshots, *, baseline="baseline"):
        from corsi.kernel.checkpoint.publish import publish

        return publish(self._kernel, method, index, state, snapshots, baseline=baseline)

    def import_round(self, method, *, rescore=None):
        from pathlib import Path

        from corsi.kernel.checkpoint.restore import imported

        start, state = imported(self._kernel, method)
        if state:
            plan = self._kernel.journal.get("branch:import") or {}
            pending = list(plan.get("reevaluate") or [])
            saved = self._kernel.journal.get("branch:state") or {}
            allowed = {Path(ref["path"]).stem for ref in saved.get("snapshots") or []}
            for snapshot_id in pending:
                if snapshot_id not in allowed:
                    raise ValueError(f"Import plan references a snapshot that was not imported: {snapshot_id}")
            baseline = self.evaluation_report("baseline")["snapshot_id"] if pending else None
            for snapshot_id in pending:
                if snapshot_id == baseline:
                    continue
                report = self.evaluate(f"branch:val:{snapshot_id}", snapshot_id, "val")
                if not report["complete"]:
                    raise InvalidEvaluationResult("Inherited version requires complete Validation")
            run_state = getattr(self._kernel, "run_state", None)
            if run_state is not None:
                from corsi.kernel.evaluation.facts import validation_report

                ordered_ids: list[str] = []
                state_versions = state.get("versions") if isinstance(state, Mapping) else None
                if isinstance(state_versions, (list, tuple)):
                    for sid in state_versions:
                        if isinstance(sid, str) and sid in allowed and sid not in ordered_ids:
                            ordered_ids.append(sid)
                for ref in saved.get("snapshots") or ():
                    sid = Path(ref["path"]).stem
                    if sid in allowed and sid not in ordered_ids:
                        ordered_ids.append(sid)
                has_metric = self._kernel.config.get("primary_metric") is not None
                for snapshot_id in ordered_ids:
                    run_state.register_root(snapshot_id, step_key=f"branch:import:{snapshot_id}")
                    if has_metric and run_state.val_score(snapshot_id) is None:
                        try:
                            report = validation_report(self._kernel, snapshot_id)
                        except InvalidEvaluationResult:
                            continue
                        self._kernel.record_val_score(report)
        return start, state

    def inherited_metric_calls(self):
        saved = self._kernel.journal.get("branch:state")
        return saved["metric_calls"] if saved else 0

    def checkpoint(self, label):
        self._kernel.checkpoint(label)

    @event_operation
    def execute_showcase(self, key, snapshot_id, task):
        from corsi.kernel.evaluation.showcase import execute_managed

        return execute_managed(self._kernel, key, snapshot_id, task)

    @event_operation
    def evaluate(
        self,
        key,
        snapshot_id,
        split,
        attempt=None,
        task_ids=None,
        *,
        repetitions=None,
        seed=None,
        label=None,
        raise_on_stop=None,
        **options,
    ):
        _check_search_split(split)
        if repetitions is not None:
            options.setdefault("repetitions", repetitions)
        if seed is not None:
            options.setdefault("seed", seed)
        if raise_on_stop is not None:
            options["raise_on_stop"] = raise_on_stop
        hooks = getattr(self._kernel, "hooks", None)
        if hooks is not None:
            timeout_s = hooks.resolve_timeout("evaluate", split)
            report = self._kernel.evaluate(key, snapshot_id, split, attempt, task_ids, **options)
            extra = {**hooks.attribution("evaluate", split), "timeout_s": timeout_s}
            if label:
                extra["label"] = label
            hooks.emit_event(
                getattr(self._kernel, "events", None),
                op_kind="evaluate",
                slot=split,
                key=key,
                status="ok",
                duration_ms=0.0,
                extra=extra,
            )
            return report
        del label
        return self._kernel.evaluate(key, snapshot_id, split, attempt, task_ids, **options)

    @event_operation
    def evaluate_many(self, requests, *, parallelism):
        """Evaluate independent snapshots under one shared rollout capacity.

        Each request uses evaluate's identity fields (evaluation_id, snapshot_id,
        split, optional attempt/tasks_override). Existing reports/items are reused.
        """
        requests = tuple(requests)
        for request in requests:
            _check_search_split(request["split"])
        return self._kernel.evaluate_many(requests, parallelism=parallelism)

    @event_operation
    def run_sandbox_hook(self, key, snapshot_id, entrypoint, payload, *, function_name="run", timeout=10.0):
        """Execute a snapshot pure-function hook inside an isolated sandbox."""
        return self._kernel.run_sandbox_hook(
            key,
            snapshot_id,
            entrypoint,
            payload,
            function_name=function_name,
            timeout=timeout,
        )

    @event_operation
    def evaluate_ensemble(
        self,
        evaluation_id,
        aggregator_snapshot_id,
        member_eval_ids,
        split,
        *,
        attempt=None,
        task_ids=None,
        entrypoint="ensemble.py",
        function_name="ensemble",
        timeout=10.0,
    ):
        """Run second-order multi-snapshot ensemble evaluation on Train or Validation."""
        _check_search_split(split)
        return self._kernel.evaluate_ensemble(
            evaluation_id,
            aggregator_snapshot_id,
            member_eval_ids,
            split,
            attempt=attempt,
            task_ids=task_ids,
            entrypoint=entrypoint,
            function_name=function_name,
            timeout=timeout,
        )

    def accepted_versions(self):
        return [ref["snapshot_id"] for ref in self._kernel.archive.accepted_versions()]

    def require_recorded_report(self, report):
        from corsi.kernel.evaluation.evaluation_records import (
            EvaluationRecorder,
            manual_evaluation_key,
            verified_managed_report,
        )

        key = manual_evaluation_key(report["evaluation_id"])
        if self._kernel.archive.get(f"runtime:{key}") is not None:
            raise InvalidEvaluationResult("Manual evaluation is not evolution decision evidence")
        recorder = EvaluationRecorder(self._kernel.archive)
        records = recorder.load(report["evaluation_id"])
        event = self._kernel.archive.evaluation(report["evaluation_id"])
        if event is not None and event["event"].get("metadata", {}).get("invocation") == "manual":
            raise InvalidEvaluationResult("Manual evaluation is not evolution decision evidence")
        if not records or records[-1].get("kind") != "report" or _identity(records[-1]["report"]) != _identity(report):
            raise InvalidEvaluationResult("Decision evidence must match a recorded evaluation")
        if (
            event is None
            or recorder.artifacts[-1] not in event["event"]["artifacts"]
            or recorder.artifacts[-1]["path"] != event["event"].get("metadata", {}).get("report_path")
        ):
            raise InvalidEvaluationResult("Decision evidence must match a recorded evaluation")
        indexed = event["event"]
        if not indexed.get("metadata", {}).get("imported_from"):
            verified_managed_report(self._kernel.archive, indexed)

    def evaluation_report(self, evaluation_id):
        from corsi.kernel.evaluation.evaluation_records import EvaluationRecorder

        records = EvaluationRecorder(self._kernel.archive).load(evaluation_id)
        if not records or records[-1]["kind"] != "report":
            raise InvalidEvaluationResult(f"No completed evaluation report: {evaluation_id}")
        report = records[-1]["report"]
        _check_search_split(report["split"])
        return report

    def _artifact_record(self, call_key):
        kernel = self._kernel
        for ordinal in reversed(range(kernel.config["max_retries"] + 1)):
            found = kernel.archive.get(f"{call_key}:artifacts:{ordinal}")
            if found is not None:
                return found
        return None

    def _checkpoint_artifact(self, call_key, name):
        inherited = self._kernel.journal.get("branch:state")
        if inherited:
            payload = inherited["state"]
            if isinstance(payload, dict) and any(key in payload for key in ("$map", "$type", "$wire_buffers")):
                payload = decode(payload)
            evidence = payload.get("evidence", {}) if isinstance(payload, dict) else {}
            return evidence.get(f"{call_key}/{name}")
        return None

    def checkpoint_artifact(self, call_key, name):
        inherited = self._checkpoint_artifact(call_key, name)
        if inherited is not None:
            return inherited
        source = self._kernel.journal.get(f"call:{call_key}:identity")
        terminal = self._kernel.journal.get(f"call:{call_key}:terminal")
        if source is not None and terminal is not None and terminal["status"] == "completed":
            inputs = decode(source["input"])
            return dict(
                stage=source["stage"],
                train_feedback=bool(inputs.get("full_feedback") and inputs["child_report"]["split"] == "train"),
                value=self.artifact(call_key, name, required=True),
            )
        raise InvalidOperatorOutput(f"Artifact source {call_key} is not a committed successful call")

    def artifact(self, call_key, name, *, max_bytes=None, required=False, allow_rejected=False):
        import hashlib
        from pathlib import Path

        from corsi.substrate.storage._archive_storage import read_regular

        kernel = self._kernel
        inherited = self._checkpoint_artifact(call_key, name)
        if inherited is not None:
            artifact = inherited["value"]
            if max_bytes is not None and len(json.dumps(artifact, ensure_ascii=False).encode("utf-8")) > max_bytes:
                raise InvalidOperatorOutput(f"Artifact exceeds size limit: {call_key}/{name}")
            return artifact
        is_committed = kernel.journal.get(call_key) is not None
        if not is_committed:
            identity = kernel.journal.get(f"call:{call_key}:identity")
            terminal = kernel.journal.get(f"call:{call_key}:terminal")
            rejected_diagnose = (
                identity is not None
                and identity["stage"] == "diagnose"
                and terminal is not None
                and terminal["status"] == "failed"
                and terminal["error"]["category"] == "InvalidOperatorOutput"
            )
            if not (allow_rejected and rejected_diagnose):
                raise InvalidOperatorOutput(f"Artifact source {call_key} has not been committed")
        record = self._artifact_record(call_key)
        for ref in record["event"]["artifacts"] if record is not None else ():
            if Path(ref["path"]).name != name + ".json":
                continue
            try:
                content = read_regular(kernel.archive.directory, ref["path"])
            except (OSError, ValueError) as exc:
                raise InvalidOperatorOutput(f"Artifact cannot be read: {call_key}/{name}") from exc
            if hashlib.sha256(content).hexdigest() != ref["sha256"]:
                raise InvalidOperatorOutput(f"Artifact integrity mismatch: {call_key}/{name}")
            if max_bytes is not None and len(content) > max_bytes:
                raise InvalidOperatorOutput(f"Artifact exceeds size limit: {call_key}/{name}")
            return json.loads(content)
        if required:
            raise InvalidOperatorOutput(f"Required artifact missing: {call_key}/{name}")
        return None

    def activate(self, snapshot_id, *, key):
        from corsi.kernel.state.versions import activate

        self._require_retained(snapshot_id)
        activate(self._kernel, snapshot_id, key)

    def version_state(self):
        from corsi.kernel.state.versions import version_state

        return version_state(self._kernel.archive)

    def finish_selected(self, reason, versions, selected, *, selected_evaluation=None, **fields):
        """Publish a retained selection with optional full Validation evidence."""
        if "selected_search" in fields:
            raise ValueError("Search selection requires finish_candidate_search")
        if selected is not None and selected not in versions:
            raise ValueError("Final selection must belong to the retained output versions")
        for snapshot_id in versions:
            self._require_retained(snapshot_id)
        if selected_evaluation is not None:
            fields["selected_evaluation"] = _selection_evidence(self, self._kernel, selected, selected_evaluation)
        return self._kernel.finish_selected(reason, versions, selected, **fields)

    def finish_train_search(self, reason, evaluation_ids):
        "Select a version using the baseline and screened Train evaluations in submission order."
        baseline = self.evaluation_report(evaluation_ids[0])
        root = self._kernel.journal.get("run")["root_id"]
        metric = self.config["primary_metric"]
        direction = baseline["conditions"]["metrics"][metric]["direction"]
        sign = 1 if direction == "maximize" else -1
        versions = [root]
        best_score = self._train_score(baseline, root, baseline)
        selected, evidence = root, baseline
        for evaluation_id in evaluation_ids[1:]:
            report = self.evaluation_report(evaluation_id)
            candidate = report["snapshot_id"]
            score = self._train_score(report, candidate, baseline)
            attempt = report["attempt_id"]
            event = self.terminal(attempt)
            if event is None or self.evaluation_refs([report]) != event.get("evaluation_refs"):
                # Imported checkpoints preserve evaluations and the validated source round state.
                branch = self.load_record("branch:state")
                row = self._kernel.archive.evaluation(evaluation_id)
                imported = row["event"].get("metadata", {}).get("imported_from")
                if branch is None or not imported:
                    raise InvalidEvaluationResult("Final Train candidate requires recorded screening")
            elif event["status"] != "evaluated" or event["candidate"]["snapshot_id"] != candidate:
                raise InvalidEvaluationResult("Final Train evidence differs from screened candidate")
            versions.append(candidate)
            if sign * score > sign * best_score:
                best_score, selected, evidence = score, candidate, report
        return self._kernel.finish_selected(
            reason, versions, selected, selected_evaluation=self.evaluation_refs([evidence])[0]
        )

    def evaluation_refs(self, reports):
        return [dict(run_id=self._kernel.archive.run_id, evaluation_id=r["evaluation_id"]) for r in reports]

    def record_result(self, attempt, stage, result):
        self._kernel.journal.put(f"{attempt}:{stage}", dict(value=encode(result)))
        self._kernel.record_stage(attempt, stage, result)

    def validate_group_candidate(self, parent, candidate, role):
        from corsi.contracts.models import FileAccess, ScopeSpec
        from corsi.substrate.storage.scope_guard import ScopeGuard

        guard = ScopeGuard(ScopeSpec(editable_globs=tuple(role["editable"])))
        before, after = self.view(parent).files, self.view(candidate).files
        changed = [p for p in before.keys() | after.keys() if before.get(p) != after.get(p)]
        if any(guard.resolve(p) != FileAccess.EDITABLE for p in changed):
            raise InvalidOperatorOutput("Group candidate edited another role or task context")

    def commit_group(self, key, parent, roles, attempts):
        """Compose only formally retained role proposals, using the normal snapshot store."""
        kernel = self._kernel
        identity = dict(parent=parent, roles=roles, attempts=attempts)
        self.record(key + ":composition-input", identity)
        saved = self.load_record(key + ":composition")
        if saved is not None:
            return saved["snapshot_id"]
        chosen, sources, owners = [], [], {}
        before = self.view(parent).files
        for role, attempt in zip(roles, attempts, strict=True):
            event = self.terminal(attempt)
            if event is None:
                raise ValueError("Cannot commit an unfinished group round")
            if event["status"] != "promoted":
                continue
            if event["parent"]["snapshot_id"] != parent:
                raise ValueError("Group role decision has a different frozen parent")
            candidate = event["candidate"]["snapshot_id"]
            self._require_retained(candidate)
            self.validate_group_candidate(parent, candidate, role)
            after = self.view(candidate).files
            for path in before.keys() | after.keys():
                if before.get(path) == after.get(path):
                    continue
                if path in owners:
                    raise InvalidOperatorOutput("Accepted group roles have conflicting writes")
                owners[path] = role["id"]
            chosen.append(candidate)
            sources.append(attempt)
        snapshot = self.snapshot(parent)
        with kernel.snapshots.edit(snapshot, kernel.scope) as workspace:
            for candidate in chosen:
                after = self.view(candidate).files
                for path in before.keys() | after.keys():
                    if before.get(path) == after.get(path):
                        continue
                    if path in after:
                        workspace.write_bytes(path, after[path])
                    else:
                        workspace.delete(path)
            result = kernel.snapshots.create_candidate(
                snapshot,
                workspace,
                validate=kernel.validate_candidate_resources if kernel.validate_candidate else None,
            )
        composed = parent if result.snapshot is None else result.snapshot.snapshot_id
        if composed != parent:
            attempt = key + "-commit"
            self.start(attempt)
            snapshot_key = f"{attempt}:snapshot"
            saved_event = kernel.archive.get(snapshot_key)
            previous = saved_event["event"] if saved_event else kernel.journal.get(f"event:{snapshot_key}")
            if previous is not None and "generation" not in previous:
                sources = []
            self._record_generation(snapshot_key, attempt, parent, composed, sources)
            # A retained composition is not a newly scored global winner.
            kernel.record_terminal(
                attempt,
                "updated",
                "Composed independently accepted group roles",
                parent=parent,
                candidate=composed,
            )
        self.record(key + ":composition", dict(snapshot_id=composed, accepted=chosen, owners=owners))
        self.checkpoint("group:lineup-committed")
        return composed


def _require_formal_report(runtime, report, snapshot_id, split, conditions):
    from corsi.contracts.validation import validate_formal_evaluation

    validate_formal_evaluation(report, snapshot_id=snapshot_id, split=split, conditions=conditions)
    runtime.require_recorded_report(report)


def _selection_evidence(runtime, kernel, selected, evaluation_id):
    if selected is None:
        raise InvalidEvaluationResult("Selection evidence requires a selected candidate")
    report = runtime.evaluation_report(evaluation_id)
    conditions = kernel.formal_evaluation_conditions("val")
    _require_formal_report(runtime, report, selected, "val", conditions)
    return runtime.evaluation_refs([report])[0]


def _is_formal_gate_identity(identity: dict | None) -> bool:
    if identity is None or identity.get("stage") != "gate":
        return False
    role = identity.get("role")
    return role == "gate" or (isinstance(role, str) and role.startswith("stage.") and role.endswith(".gate"))
