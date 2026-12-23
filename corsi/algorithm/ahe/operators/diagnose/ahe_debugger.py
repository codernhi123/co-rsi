# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""AHE layered public evidence and optional per-task debugger."""

import json
from collections import defaultdict

from corsi.algorithm.ahe.operators.diagnose.prompt_templates import (
    ANSWER_SCORING_INSTRUCTIONS,
    DEBUGGER_OVERVIEW,
    TASK_DEBUGGER,
)
from corsi.contracts.interfaces import DiagnoseOperator
from corsi.contracts.models import DiagnosisReport
from corsi.kernel.evaluation.facts import task_scores
from corsi.orchestration.operator.shared.evidence import bounded_evidence
from corsi.orchestration.operator.shared.structured_prompt import invoke
from corsi.substrate.configuration import fields


def _answer_evidence(items):
    answers, events = [], {}
    for item in items:
        for call in item.get("calls", ()):
            if call.get("stage") != "execute":
                continue
            result = call.get("result") or {}
            output = result.get("output") or {}
            if not isinstance(output, dict):
                continue
            if item.get("status") == "graded" and result.get("status") == "completed":
                answer = output.get("answer")
                if isinstance(answer, str):
                    answers.append(dict(repetition=item.get("repetition"), answer=answer))
            for step in output.get("trace") or ():
                if not isinstance(step, dict) or step.get("type") != "upstream_record":
                    continue
                record = step.get("record") or {}
                kind = record.get("event_type")
                if kind in ("chat.delta", "chat.final"):
                    payload = record.get("payload") or {}
                    events.setdefault(kind, set()).update(
                        key
                        for key in ("content", "delta", "text", "message", "answer")
                        if isinstance(payload.get(key), str) and payload[key]
                    )
    return dict(
        scored_answers=answers,
        observed_answer_event_fields={kind: sorted(fields) for kind, fields in sorted(events.items())},
    )


class AHEDebugger(DiagnoseOperator):
    retry_safe = True
    implementation_dependencies = (bounded_evidence, _answer_evidence)
    train_only_context = True

    required_capabilities = ()
    scoring_evidence = staticmethod(_answer_evidence)
    scoring_examples_key = "answer_path_examples"
    scoring_instructions = ANSWER_SCORING_INSTRUCTIONS
    task_instructions = ""

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        return fields(config, {})

    @staticmethod
    def task_evidence(parent, rollout, ctx):
        """Return optional task-keyed evidence supplied by a domain diagnoser."""
        return {}

    @staticmethod
    def debugger_tasks(rows, limit):
        """Choose tasks for individual debugger requests."""
        return list(rows)[:limit]

    @staticmethod
    def execution_constraints(parent):
        return {}

    @staticmethod
    def debugger_input(row, constraints, limit):
        return bounded_evidence(row, limit)

    @staticmethod
    def editor_summary(evidence, limit, *, parent_snapshot_id):
        """Budget the diagnosis delivered to Optimize."""
        return bounded_evidence(evidence, limit)

    def diagnose(self, parent, rollout, ctx):
        config = json.loads(ctx.config["ahe"])
        metric = ctx.config["primary_metric"]
        limit = config["max_evidence_chars"]
        scores = task_scores(rollout, metric)
        inputs = ctx.inputs["train_inputs"]
        previous = ctx.inputs.get("previous_attribution")
        if previous is not None:
            previous = dict(
                previous,
                manifest=ctx.inputs["previous_manifest"],
                rollback_sources=ctx.inputs["rollback_sources"],
            )
        supplemental = self.task_evidence(parent, rollout, ctx)
        items_by_task = defaultdict(list)
        for item in rollout["items"]:
            items_by_task[item["task_id"]].append(item)
        rows, examples = {}, {}
        for task in sorted(set(scores) | set(supplemental), key=lambda task: (scores.get(task, 0) > 0, task)):
            items = items_by_task[task]
            scoring = self.scoring_evidence(items)
            if len(rows) < 4 and any(scoring.values()):
                examples[task] = scoring
            rows[task] = dict(
                task_id=task,
                score=scores.get(task),
                input=inputs.get(task),
                **scoring,
                **({"trace_pairs": supplemental[task]} if task in supplemental else {}),
                items=items,
            )
        evidence = dict(
            failures=sorted(t for t, score in scores.items() if score <= 0),
            successes=sorted(t for t, score in scores.items() if score > 0),
            previous_change_evaluation=previous,
            declined_edits=ctx.inputs["declined_edits"],
            rollouts=rows,
        )
        evidence = {self.scoring_examples_key: examples, **evidence}
        constraints = self.execution_constraints(parent)
        if constraints:
            evidence["execution_constraints"] = constraints
        if config["use_debugger"]:
            reports = {}
            for index, task in enumerate(self.debugger_tasks(rows, config["debugger_max_tasks"])):
                reports[task] = invoke(
                    ctx,
                    f"ahe-task-{index}",
                    TASK_DEBUGGER.format(
                        scoring_instructions=self.scoring_instructions,
                        task_instructions=self.task_instructions,
                    ),
                    dict(evidence=self.debugger_input(rows[task], constraints, limit)),
                )
            evidence["agent_debugger_reports"] = reports
            if reports:
                evidence["agent_debugger_overview"] = invoke(
                    ctx,
                    "ahe-overview",
                    DEBUGGER_OVERVIEW,
                    dict(evidence=bounded_evidence(reports, limit)),
                )
        ctx.record("ahe-evidence", evidence)
        priority = (
            "execution_constraints",
            self.scoring_examples_key,
            "agent_debugger_overview",
            "previous_change_evaluation",
            "agent_debugger_reports",
            "failures",
            "successes",
            "declined_edits",
            "rollouts",
        )
        ordered = {key: evidence.get(key) for key in priority if key in evidence}
        return DiagnosisReport(
            parent.snapshot_id,
            self.editor_summary(
                ordered,
                limit,
                parent_snapshot_id=parent.snapshot_id,
            ),
        )
