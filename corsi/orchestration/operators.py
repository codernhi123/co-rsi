# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Stage bindings: business input adaptation and substrate-owned validation."""

import contextlib
import dataclasses
import json
from functools import partial

from corsi.contracts.interfaces import DiagnoseContext, FilterContext, GateContext, OptimizeContext
from corsi.contracts.models import ScopeSpec, ScopeView, VersionSummary, screened_versions
from corsi.contracts.validation import (
    InvalidEvaluationResult,
    validate_decision,
    validate_diagnosis,
    validate_joint_diagnosis,
    validate_optimize_result,
    validate_rollout_plan,
    validate_selection,
    validate_train_feedback,
)
from corsi.kernel.dispatch.worker import decode
from corsi.kernel.evaluation.evaluation_records import EvaluationRecorder
from corsi.kernel.evaluation.evaluator import operator_feedback, validation_feedback
from corsi.kernel.runtime import operator_class
from corsi.substrate.storage.scope_guard import ScopeGuard

from .runtime import BoundOperator


class OperatorBindings:
    def __init__(
        self,
        kernel,
        *,
        role_map: dict[str, str] | None = None,
        scope_spec: ScopeSpec | None = None,
    ):
        self.kernel = kernel
        self._roles = dict(role_map or {})
        self._scope_spec = scope_spec
        self._stage_scope_guard = ScopeGuard(scope_spec) if scope_spec is not None else None
        raw_scope_override = dataclasses.asdict(scope_spec) if scope_spec is not None else None
        bind = partial(BoundOperator, managed_inputs=True, scope_spec=raw_scope_override)
        self.select = bind("select", self._select, self._validate_select, role=self._roles.get("select"))
        self.rollout = bind(
            "rollout",
            self._rollout,
            self._validate_rollout,
            self._complete_rollout,
            role=self._roles.get("rollout"),
            complete_steps=self._complete_rollout_steps,
        )
        self.diagnose = bind("diagnose", self._diagnose, self._validate_diagnose, role=self._roles.get("diagnose"))
        self.optimize = bind(
            "optimize",
            self._optimize,
            lambda v, i: validate_optimize_result(v),
            role=self._roles.get("optimize"),
        )
        self.filter = bind(
            "filter",
            self._filter,
            lambda v, i: validate_decision(v),
            role=self._roles.get("filter"),
        )
        self.mutate = self.optimize
        self.guardrail = self.filter
        self.gate = bind("gate", self._gate, lambda v, i: validate_decision(v), role=self._roles.get("gate"))

    @property
    def scope_guard(self):
        return self._stage_scope_guard or self.kernel.scope

    def _role(self, stage: str) -> str:
        return self._roles.get(stage, stage)

    def _select(self, item):
        ctx = item["ctx"]
        if getattr(operator_class(self.kernel.operators[self._role("select")]), "multiple_parents", False):
            ctx = OptimizeContext(call_id=ctx.call_id, config=ctx.config, inputs=ctx.inputs)
        return item["attempt"], [item["versions"], item["history"], ctx], None

    @staticmethod
    def _validate_select(value, item):
        return validate_selection(value, item["versions"], count=item.get("parent_count"))

    @staticmethod
    def _rollout(item):
        return item["attempt"], [VersionSummary(item["parent"]), item["tasks"], item["cached"], item["ctx"]], None

    @staticmethod
    def _validate_rollout(value, item):
        return validate_rollout_plan(
            value,
            parent_id=item["parent"],
            train_task_ids=tuple(t.task_id for t in item["tasks"]),
            cached_results=item["cached"],
        )

    def _complete_rollout(self, plan, item, key):
        with contextlib.closing(self._complete_rollout_steps(plan, item, key, cooperative=False)) as steps:
            try:
                next(steps)
            except StopIteration as completed:
                return completed.value
        raise RuntimeError("Synchronous rollout completion yielded a scheduling request")

    def _complete_rollout_steps(self, plan, item, key, *, cooperative=True):
        kernel = self.kernel
        if item.get("defer_evaluation"):
            return plan
        if item.get("report") is not None:
            report = item["report"]
            if set(plan.task_ids) != {task[0] for task in report["conditions"]["tasks"]}:
                raise ValueError("Rollout plan differs from supplied evaluation coverage")
        elif plan.reuse_result_id is not None:
            report = EvaluationRecorder(kernel.archive).load(plan.reuse_result_id)[-1]["report"]
            kernel.journal.put(
                f"{key}:reference", dict(run_id=kernel.archive.run_id, evaluation_id=plan.reuse_result_id)
            )
            # Preserve the established reference consumed by history queries.
            if key == f"{item['attempt']}:rollout":
                kernel.journal.put(
                    f"{item['attempt']}:rollout-reference",
                    dict(run_id=kernel.archive.run_id, evaluation_id=plan.reuse_result_id),
                )
        else:
            evaluation_id = f"{item['attempt']}:train" if key == f"{item['attempt']}:rollout" else f"{key}:train"
            request = (
                item.get("evaluation_id", evaluation_id),
                item["parent"],
                "train",
                item.get("evaluation_attempt", item["attempt"]),
                plan.task_ids,
            )
            report = (
                (yield from kernel.submitted_evaluation_steps(*request)) if cooperative else kernel.evaluate(*request)
            )
        validate_train_feedback(report, parent_id=item["parent"], conditions=report["conditions"])
        return report

    def _operator_config(self, item, stage):
        config = item["ctx"].config
        role = self._role(stage)
        options = self.kernel.operators[role]["config"]
        if options.get("benchmark_measurement", False) or options.get("benchmark_tools"):
            return dict(config, benchmark=json.dumps(self.kernel.benchmark))
        return config

    def _diagnose(self, item):
        parent = self.kernel.snapshots.load(item["parent"])
        view = self.kernel.snapshots.view(parent, self.scope_guard)
        report = item["report"]
        validate_train_feedback(report, parent_id=parent.snapshot_id, conditions=report["conditions"])
        limited = getattr(
            operator_class(self.kernel.operators[self._role("diagnose")]),
            "train_only_context",
            False,
        )
        inputs = dict(item["ctx"].inputs)
        if "joint_branches" in item:
            branches, views, indices = [], [], {}
            for row in item["joint_branches"]:
                source = self.kernel.snapshots.load(row["parent"])
                validate_train_feedback(row["report"], parent_id=source.snapshot_id, conditions=report["conditions"])
                if source.snapshot_id not in indices:
                    indices[source.snapshot_id] = len(views)
                    views.append(self.kernel.snapshots.view(source, self.scope_guard))
                branches.append(
                    dict(
                        branch_slot=row["branch_slot"],
                        parent=row["parent"],
                        view_index=indices[source.snapshot_id],
                        selection_reason=row["selection_reason"],
                        feedback=operator_feedback(row["report"]),
                    )
                )
            shared = set()
            for path, content in view.files.items():
                if not path.startswith("context/"):
                    continue
                if all(branch_view.files.get(path) == content for branch_view in views):
                    shared.add(path)
            compact = tuple(
                ScopeView(
                    branch_view.snapshot_id,
                    {path: content for path, content in branch_view.files.items() if path not in shared},
                )
                for branch_view in views
            )
            inputs.update(joint_branches=branches, joint_parent_views=compact, joint_shared_context=True)
        ctx = DiagnoseContext(
            call_id=item["attempt"],
            config=self._operator_config(item, "diagnose"),
            experiences=() if limited else self.kernel.experiences(),
            inputs=inputs,
        )
        return item["attempt"], [view, operator_feedback(item["report"]), ctx], parent

    def _validate_diagnose(self, value, item):
        parent = self.kernel.snapshots.load(item["parent"])
        result = validate_diagnosis(
            value,
            parent_id=item["parent"],
            task_ids=tuple(t[0] for t in item["report"]["conditions"]["tasks"]),
            paths=tuple(self.kernel.snapshots.view(parent, self.scope_guard).files),
        )
        if "joint_branches" in item:
            validate_joint_diagnosis(result, item["joint_branches"])
        return result

    def _optimize(self, item):
        limited = getattr(
            operator_class(self.kernel.operators[self._role("optimize")]),
            "train_only_context",
            False,
        )
        ctx = OptimizeContext(
            call_id=item["attempt"],
            config=dict(
                self._operator_config(item, "optimize"),
                scope=json.dumps(
                    dataclasses.asdict(self._scope_spec)
                    if self._scope_spec is not None
                    else self.kernel.config["scope"]
                ),
            ),
            history=() if limited else item["history"],
            experiences=() if limited else self.kernel.experiences(),
            inputs=item["ctx"].inputs,
        )
        return (
            item["attempt"],
            [None, item["diagnosis"], ctx],
            self.kernel.snapshots.load(item["parent"]),
        )

    def _filter(self, item):
        kernel = self.kernel
        parent = kernel.snapshots.load(item["parent"])
        candidate = kernel.snapshots.load(item["mutation"]["snapshot_id"] or item["parent"])
        parent_view = kernel.snapshots.view(parent, self.scope_guard)
        candidate_view = kernel.snapshots.view(candidate, self.scope_guard)
        inputs = dict(item["ctx"].inputs)
        if self.compares_candidate_values():
            inputs.update(self._comparison_inputs(item, candidate_view))
        if "benchmark_tool_artifacts" in item["mutation"]:
            from corsi.substrate.storage._archive_storage import artifact_digest, read_regular

            receipts = []
            for ref in item["mutation"]["benchmark_tool_artifacts"]:
                if artifact_digest(kernel.archive.directory, ref["path"]) != ref["sha256"]:
                    raise ValueError("Benchmark tool receipt changed after Optimize")
                receipts.append(json.loads(read_regular(kernel.archive.directory, ref["path"])))
            inputs["benchmark_tool_receipts"] = receipts
        diff = decode(item["mutation"]["diff"])
        feedback = validation_feedback if item.get("group_validation") else operator_feedback
        report = feedback(item["report"])
        context = FilterContext(
            call_id=item["attempt"],
            config=item["ctx"].config,
            inputs=inputs,
            scope=kernel.scope.spec,
            history=kernel.change_history(item["history"]),
        )
        return item["attempt"], [parent_view, candidate_view, diff, report, context], parent

    def compares_candidate_values(self):
        binding = self.kernel.operators[self._role("filter")]
        return getattr(operator_class(binding), "comparison_inputs", False)

    def _comparison_inputs(self, item, candidate):
        kernel = self.kernel
        # Preserve explicit method reference sets. Generic flows compare against
        # the parent and prior candidates that reached formal evaluation.
        refs = item.get("comparison_versions")
        if refs is None:
            refs = (
                kernel.journal.get("run")["root_id"],
                item["parent"],
                *screened_versions(item["history"]),
            )
        refs = tuple(dict.fromkeys((*refs, *item.get("screened_siblings", ()))))
        views = [kernel.snapshots.view(kernel.snapshots.load(ref), self.scope_guard) for ref in refs]
        paths = item.get("comparison_paths")
        obj = (
            kernel.operators[self._role("optimize")].get("config", {}).get("optimization_object", {})
            if paths is None
            else {}
        )
        paths = obj.get("paths", paths)
        if paths is None:
            paths = set().union(candidate.files, *(view.files for view in views))
        paths = sorted(path for path in paths if self.scope_guard.resolve(path) == "editable")

        def values(view):
            result = {}
            for path in paths:
                content = view.files.get(path)
                if content is not None and obj.get("kind") == "instruction":
                    content = content.decode("utf-8").replace("\r\n", "\n").rstrip("\n")
                result[path] = content
            return result

        return dict(candidate_values=values(candidate), reference_values=[values(view) for view in views])

    def _gate(self, item):
        child, parent = item["child_report"], item["parent_report"]
        feedback = validation_feedback
        if item.get("full_feedback", False):
            validate_train_feedback(parent, parent_id=item["parent"], conditions=parent["conditions"])
            validate_train_feedback(child, parent_id=child["snapshot_id"], conditions=parent["conditions"])
            if not parent["complete"] or not child["complete"]:
                raise InvalidEvaluationResult("Train Gate requires complete comparable feedback")
            feedback = operator_feedback
        context = item["ctx"]
        gate_context = GateContext(call_id=context.call_id, config=context.config, inputs=context.inputs)
        args = [feedback(child), feedback(parent), gate_context]
        paired = self.kernel.config.get("pairwise")
        if paired is not None:
            # Optional pairwise port: one journaled comparison per attempt before the formal Gate.
            report = self.kernel.pairwise(
                item["attempt"],
                item["parent"],
                child["snapshot_id"],
                gates=dict(candidate_gate=args[0], parent_gate=args[1]),
            )
            if paired["gate_method"] == "decide_paired":
                args = [args[0], args[1], report, args[2]]
        return item["attempt"], args, None
