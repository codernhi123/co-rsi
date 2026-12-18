# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Durable evaluation facts and final S_04 references.

A failed write retains the exact pending fact. retry_pending only persists that
fact; resuming scheduling after a failed write belongs to the kernel.
"""

import copy
import hashlib
import json
from datetime import UTC, datetime

from corsi.contracts.evaluation import scored_task_execution_failure, validate_report
from corsi.substrate.storage._archive_storage import read_regular
from corsi.substrate.storage.archive import Archive, EventValidationError


def _evaluation_token(run_id, evaluation_id):
    return hashlib.sha256(repr((run_id, evaluation_id)).encode()).hexdigest()


def _event_conditions(plan):
    conditions = plan["conditions"]
    return dict(
        split=plan["split"],
        task_ids=[task[0] for task in conditions["tasks"]],
        task_set_id=plan["conditions_id"],
        grader_id=conditions["grader"],
        runtime_id=conditions["runtime"],
    )


def manual_evaluation_key(evaluation_id):
    return "manual-evaluation:" + hashlib.sha256(evaluation_id.encode()).hexdigest()


class EvaluationRecorder:
    def __init__(self, archive: Archive, *, invocation=None, imported_from=None):
        self.invocation = invocation
        self.imported_from = imported_from
        self.archive = archive
        self.pending = None
        self.sequence = 0
        self.artifacts = []
        self.identity = None
        self.facts = []

    def load(self, evaluation_id):
        identity = (self.archive.run_id, evaluation_id)
        if self.identity is not None and identity != self.identity:
            raise ValueError("A recorder belongs to one evaluation")
        self.identity = identity
        directory = self.archive.directory / "evaluations" / _evaluation_token(*identity)
        self.facts, self.artifacts = [], []
        if directory.exists():
            paths = sorted(directory.glob("*.json"), key=lambda p: int(p.stem))
            for index, path in enumerate(paths):
                if path.stem != str(index):
                    raise ValueError("Gap in evaluation fact sequence")
                relative = path.relative_to(self.archive.directory).as_posix()
                data = read_regular(self.archive.directory, relative)
                fact = json.loads(data)
                plan = fact["report"] if fact["kind"] == "report" else fact
                if (plan["run_id"], plan["evaluation_id"]) != identity:
                    raise ValueError("Wrong evaluation artifact association")
                self.facts.append(fact)
                self.artifacts.append(dict(path=relative, sha256=hashlib.sha256(data).hexdigest()))
        self.sequence = len(self.facts)
        # A terminal report may exist before its index event was committed.
        if self.facts and self.facts[-1]["kind"] == "report" and self.archive.evaluation(evaluation_id) is None:
            validate_report(self.facts[-1]["report"])
            if (
                self.invocation is None
                and self.archive.get(f"runtime:{manual_evaluation_key(evaluation_id)}") is not None
            ):
                self.invocation = "manual"
            final = self.facts.pop()
            self.artifacts.pop()
            self.sequence -= 1
            self(final)
        return copy.deepcopy(self.facts)

    def recovery_items(self, plan):
        """Read graded items from an indexed incomplete evaluation without publishing source facts."""
        run_id, source = plan["run_id"], plan["recovered_from"]
        split = plan["split"]
        if split not in ("train", "val", "test"):
            raise ValueError("Recovery requires a Train, Validation, or Test evaluation")
        kind = "Validation" if split == "val" else split.title()
        source_label = f"{kind} recovery source"
        indexed = self.archive.evaluation(source)
        if indexed is None:
            raise ValueError(f"{source_label} has no committed report")
        event = indexed["event"]
        metadata = event.get("metadata", {})
        snapshot = dict(run_id=run_id, snapshot_id=plan["snapshot_id"])
        wrong_evaluation = (
            event["run_id"] != run_id or event["evaluation_id"] != source or event["snapshot"] != snapshot
        )
        source_mismatch = f"{source_label} is not a matching incomplete {kind}"
        if wrong_evaluation or event["purpose"] != split or event["conditions"] != _event_conditions(plan):
            raise ValueError(source_mismatch)
        if metadata.get("complete") is not False:
            raise ValueError(source_mismatch)
        if split == "train":
            attempt = plan.get("attempt_id")
            wrong_attempt = not isinstance(attempt, str) or not attempt.strip() or event.get("attempt_id") != attempt
            if wrong_attempt or not self._managed_recovery(metadata):
                raise ValueError("Train recovery requires source and destination from the same managed attempt")
        if split == "val":
            tied_to_attempt = (
                plan.get("attempt_id") is not None
                or event.get("attempt_id") is not None
                or event.get("call_id") is not None
            )
            if tied_to_attempt or not self._managed_recovery(metadata):
                raise ValueError("Validation recovery requires a managed selection evaluation")

        prefix = f"evaluations/{_evaluation_token(run_id, source)}/"
        facts, references = [], []
        for ref in event["artifacts"]:
            if not ref["path"].startswith(prefix):
                references.append(ref)
                continue
            if ref["path"] != f"{prefix}{len(facts)}.json":
                raise ValueError(f"{source_label} has a gap in its committed facts")
            data = read_regular(self.archive.directory, ref["path"])
            if hashlib.sha256(data).hexdigest() != ref["sha256"]:
                raise ValueError(f"{source_label} artifact content changed: {ref['path']}")
            facts.append(json.loads(data))
        if len(facts) < 2 or facts[0]["kind"] != "plan" or facts[-1]["kind"] != "report":
            raise ValueError(f"{source_label} requires a committed plan and terminal report")
        report_path = metadata.get("report_path")
        if report_path is not None and report_path != f"{prefix}{len(facts) - 1}.json":
            raise ValueError(f"{source_label} does not identify its committed terminal report")
        report = facts[-1]["report"]
        validate_report(report)
        expected = dict(
            run_id=run_id,
            evaluation_id=source,
            snapshot_id=plan["snapshot_id"],
            split=split,
            conditions=plan["conditions"],
            conditions_id=plan["conditions_id"],
        )
        if split in ("train", "val"):
            expected["attempt_id"] = plan.get("attempt_id")
            ordered_tasks = [
                (task_id, repetition)
                for task_id, _ in plan["conditions"]["tasks"]
                for repetition in range(plan["conditions"]["repetitions"])
            ]
            if [(item["task_id"], item["repetition"]) for item in report["items"]] != ordered_tasks:
                raise ValueError(f"{source_label} item order differs from the planned {kind}")
        fact_mismatch = f"{source_label} report or facts differ from the requested {kind}"
        if (
            report["complete"]
            or report["metrics"] != event["metrics"]
            or report["coverage"] != metadata.get("coverage")
        ):
            raise ValueError(fact_mismatch)
        if any(any(fact.get(key) != value for key, value in expected.items()) for fact in [*facts[:-1], report]):
            raise ValueError(fact_mismatch)

        items = {(item["task_id"], item["repetition"]): item for item in report["items"]}
        committed_items = set()
        for fact in facts[1:-1]:
            if fact["kind"] != "item":
                continue
            item = fact["item"]
            key = (item["task_id"], item["repetition"])
            if key in committed_items or item != items.get(key):
                raise ValueError(f"{source_label} item differs from its terminal report")
            committed_items.add(key)
        if committed_items != items.keys():
            raise ValueError(f"{source_label} is missing committed items")

        recovered = {
            key: item
            for key, item in items.items()
            if item["status"] == "graded" or scored_task_execution_failure(report["conditions"], item)
        }
        committed_references = tuple(references)
        for item in recovered.values():
            grade = item["calls"][-1] if item["calls"] else {}
            valid_grade = (
                grade.get("stage") == "grade" and not grade.get("error") and isinstance(grade.get("result"), dict)
            )
            if item["status"] == "graded" and not valid_grade:
                raise ValueError(f"{source_label} has no successful grading call for a graded item")
            for call in item["calls"]:
                for ref in (call.get("result") or {}).get("artifacts", []):
                    if call["stage"] == "grade" and ref not in committed_references:
                        raise ValueError(f"{source_label} grading artifact was not committed")
                    if ref not in references:
                        references.append(ref)
                for ref in (call.get("failure_facts") or {}).get("artifacts", []):
                    if ref not in references:
                        references.append(ref)
        try:
            self.archive.validate_artifacts(references)
        except EventValidationError as exc:
            raise ValueError(f"{source_label} has invalid artifacts: {exc}") from exc
        return recovered

    def _managed_recovery(self, metadata):
        source_is_managed = metadata.get("invocation") is None and metadata.get("imported_from") is None
        return source_is_managed and self.invocation is None and self.imported_from is None

    def __call__(self, fact: dict) -> None:
        if self.pending is not None:
            raise RuntimeError("Resolve pending persistence before advancing")
        plan = fact["report"] if fact["kind"] == "report" else fact
        identity = (plan["run_id"], plan["evaluation_id"])
        if self.identity is not None and identity != self.identity:
            raise ValueError("A recorder belongs to one evaluation")
        self.identity = identity
        token = _evaluation_token(*identity)
        event = None
        if fact["kind"] == "report":
            event = dict(
                record_id=f"evaluation:{token}",
                run_id=plan["run_id"],
                occurred_at=datetime.fromtimestamp(plan.get("started_at", 0), UTC).isoformat(),
                kind="evaluation_recorded",
                evaluation_id=plan["evaluation_id"],
                snapshot=dict(run_id=plan["run_id"], snapshot_id=plan["snapshot_id"]),
                purpose=plan["split"],
                conditions=_event_conditions(plan),
                metrics=plan["metrics"],
                metadata=dict(complete=plan["complete"], coverage=plan["coverage"]),
            )
            from corsi.substrate.storage.run_events import event_context

            for field in ("call_id", "trace_id", "span_id", "parent_span_id"):
                if event_context.get().get(field):
                    event[field] = event_context.get()[field]
            if self.imported_from is not None:
                event["metadata"]["imported_from"] = self.imported_from
            if self.invocation is not None:
                event["metadata"]["invocation"] = self.invocation
            if "recovered_from" in plan:
                event["metadata"]["recovered_from"] = plan["recovered_from"]
            if plan["attempt_id"] is not None:
                event["attempt_id"] = plan["attempt_id"]
        self.pending = (f"evaluations/{token}/{self.sequence}.json", copy.deepcopy(fact), event)
        self.retry_pending()

    def retry_pending(self) -> None:
        if self.pending is None:
            return
        path, fact, event = self.pending
        artifact = self.archive.write_json_artifact(path, fact)
        if event is not None:
            event["metadata"]["report_path"] = artifact["path"]
            event["artifacts"] = [*self.artifacts, artifact]
            for item in fact["report"]["items"]:
                for call in item["calls"]:
                    receipt = call.get("result") or call.get("failure_facts", {})
                    for reference in receipt.get("artifacts", []):
                        if reference not in event["artifacts"]:
                            event["artifacts"].append(reference)
            from corsi.substrate.storage.run_events import for_archive

            for_archive(self.archive).append_fact(event)
        self.artifacts.append(artifact)
        self.facts.append(copy.deepcopy(fact))
        self.sequence += 1
        self.pending = None


def verified_managed_report(archive, event):
    """Check an indexed report against its committed managed plan and terminal items."""
    from pathlib import PurePosixPath

    from corsi.contracts.validation import InvalidEvaluationResult, validate_formal_evaluation

    report_path = event.get("metadata", {}).get("report_path")
    directory = PurePosixPath(report_path).parent if report_path else None
    facts = []
    for index, ref in enumerate(event["artifacts"]):
        path = ref["path"]
        if directory is None or PurePosixPath(path) != directory / f"{index}.json":
            break
        data = read_regular(archive.directory, path)
        if hashlib.sha256(data).hexdigest() != ref["sha256"]:
            raise InvalidEvaluationResult("Decision evidence digest differs from its committed artifact")
        facts.append(json.loads(data))
        if path == report_path:
            break
    missing_plan_or_report = len(facts) < 2 or facts[0]["kind"] != "plan" or facts[-1]["kind"] != "report"
    if missing_plan_or_report or path != report_path:
        raise InvalidEvaluationResult("Decision evidence requires committed evaluation facts and plan")
    plan, report = facts[0], facts[-1]["report"]
    fields = ("run_id", "evaluation_id", "snapshot_id", "split", "attempt_id", "conditions_id")
    if any(plan[field] != report[field] for field in fields):
        raise InvalidEvaluationResult("Evaluation report differs from its plan")
    if (
        report["run_id"] != event["run_id"]
        or report["evaluation_id"] != event["evaluation_id"]
        or report["attempt_id"] != event.get("attempt_id")
    ):
        raise InvalidEvaluationResult("Evaluation report differs from its plan")
    items = {}
    for fact in facts[1:-1]:
        if fact["kind"] == "item":
            item = fact["item"]
            items[item["task_id"], item["repetition"]] = item
    if items != {(item["task_id"], item["repetition"]): item for item in report["items"]}:
        raise InvalidEvaluationResult("Evaluation report differs from its committed items")
    return validate_formal_evaluation(
        report,
        snapshot_id=event["snapshot"]["snapshot_id"],
        split=event["purpose"],
        conditions=plan["conditions"],
    )
