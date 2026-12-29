# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Search complete texts on one fixed Train plan, then deliver its best version."""

from corsi.algorithm.opro.config import normalize_config
from corsi.contracts.models import DiagnoseInput, EditTask, FilterInput
from corsi.contracts.validation import InvalidEvaluationResult, InvalidOperatorOutput
from corsi.kernel.batching import FAILURES
from corsi.substrate.metering.llm_meter import BudgetExhausted

configurable_operators = ("diagnose", "optimize", "filter")
required_training_splits = frozenset({"train"})
INITIAL_EVALUATION = "opro:initial-train"


def prepare(config, **requirements):
    return normalize_config(config), {}, False


def _texts(view, paths):
    try:
        result = {path: view.files[path].decode("utf-8") for path in paths}
        if any("\0" in value for value in result.values()):
            raise ValueError("NUL byte in editable text")
    except (ValueError, KeyError) as exc:
        raise InvalidOperatorOutput("OPRO requires each scoped text to exist as UTF-8") from exc
    return result


def _comparison_values(view, paths):
    return {path: view.files.get(path) for path in paths}


class OPROOrchestrator:
    def run(self, ctx):
        runtime, root = ctx.runtime, ctx.root
        view = runtime.view(root)
        paths = tuple(path for path in sorted(view.files) if runtime.file_access(path) == "editable")
        if not paths:
            raise InvalidOperatorOutput("OPRO Scope must resolve to at least one editable UTF-8 file")
        baseline_texts = _texts(view, paths)
        public_inputs = {task.task_id: task.public_input for task in runtime.tasks if task.split == "train"}
        if not public_inputs:
            raise InvalidEvaluationResult("OPRO requires a nonempty Train split")
        plan = runtime.record("opro:plan", dict(root=root, texts=baseline_texts, task_ids=list(public_inputs)))
        try:
            baseline_batch = runtime.rollout(INITIAL_EVALUATION, root, task_ids=tuple(plan["task_ids"]))
        except BudgetExhausted as exc:
            return runtime.finish_selected(str(exc), [], None)
        baseline = baseline_batch.report
        if not baseline["complete"]:
            return runtime.finish_selected(runtime.stop_reason() or "baseline_failed", [], None)
        metric = runtime.config["primary_metric"]
        if metric not in baseline["conditions"]["metrics"]:
            raise InvalidEvaluationResult("OPRO primary metric must be declared by the Benchmark")
        direction = baseline["conditions"]["metrics"][metric].get("direction", "maximize")
        if direction not in ("maximize", "minimize"):
            direction = "maximize"

        start, imported = runtime.import_round("opro")
        evaluations = list(imported["evaluations"]) if imported else [INITIAL_EVALUATION]
        for index in runtime.rounds("opro", start):
            first = f"attempt-{index}-candidate-0"
            if runtime.stop_reason() and not runtime.started(first):
                break
            eval_map = {}
            references = []
            for evaluation_id in evaluations:
                snap_id = runtime.evaluation_report(evaluation_id)["snapshot_id"]
                eval_map[snap_id] = evaluation_id
                references.append(snap_id)
            runtime.start(first, parent=root, round_number=index + 1)
            scored_history = [self.scored_texts(runtime, eid, paths, metric) for eid in evaluations]
            try:
                diagnosis = runtime.compute(
                    f"{first}:diagnose",
                    runtime.operator_spec("diagnose"),
                    request=DiagnoseInput(
                        parent=runtime.view(root),
                        rollout=baseline_batch,
                        focus_paths=paths,
                        train_inputs=public_inputs,
                        stage_notes=dict(
                            baseline_texts=plan["texts"],
                            evaluation_ids=eval_map,
                            scored_history=scored_history,
                        ),
                    ),
                    slot="diagnose",
                    role="diagnose",
                    config_override={"direction": direction},
                )
            except BudgetExhausted as exc:
                return runtime.finish_train_search(str(exc), evaluations)
            except (*FAILURES, TimeoutError) as exc:
                runtime.fail(first, str(exc))
                continue
            try:
                for slot in range(ctx.config["candidate_count"]):
                    attempt = f"attempt-{index}-candidate-{slot}"
                    if runtime.stop_reason() and not runtime.started(attempt):
                        break
                    runtime.start(attempt, parent=root, round_number=index + 1)
                    if slot:
                        runtime.inherit(attempt, first, ("diagnose",))
                    candidate, evaluation_id = self.candidate(
                        runtime,
                        attempt,
                        root,
                        baseline,
                        baseline_batch,
                        diagnosis,
                        references,
                        paths,
                        metric,
                        direction,
                    )
                    if candidate is not None:
                        references.append(candidate)
                    if evaluation_id is not None:
                        evaluations.append(evaluation_id)
            except BudgetExhausted as exc:
                return runtime.finish_train_search(str(exc), evaluations)
            runtime.commit_round(
                "opro",
                index,
                dict(evaluations=evaluations, versions=[root]),
                references,
                baseline=INITIAL_EVALUATION,
            )
        return runtime.finish_train_search(runtime.stop_reason() or "attempt_limit", evaluations)

    @staticmethod
    def scored_texts(runtime, evaluation_id, paths, metric):
        report = runtime.evaluation_report(evaluation_id)
        candidate = report["snapshot_id"]
        return dict(
            snapshot_id=candidate,
            evaluation_id=evaluation_id,
            texts=_texts(runtime.view(candidate), paths),
            score=report["metrics"][metric],
        )

    @staticmethod
    def candidate(
        runtime,
        attempt,
        root,
        baseline,
        baseline_batch,
        diagnosis,
        references,
        paths,
        metric,
        direction="maximize",
    ):
        evaluation_id = f"{attempt}:candidate-train"
        terminal = runtime.terminal(attempt)
        if terminal is not None:
            if terminal["status"] == "evaluated":
                return terminal["candidate"]["snapshot_id"], evaluation_id
            saved = runtime.load_record(f"opro:{attempt}:screened")
            return (saved["snapshot_id"] if saved else None), None
        candidate = None
        try:
            task = diagnosis if isinstance(diagnosis, EditTask) else EditTask(
                focus_paths=paths,
                instruction=str(getattr(diagnosis, "summary", diagnosis)),
            )
            new_snap, _receipt = runtime.edit(
                f"{attempt}:optimize",
                root,
                runtime.operator_spec("optimize"),
                request=task,
                origin_parent_id=root,
                slot="optimize",
            )
            snapshot_id = new_snap.snapshot_id
            if snapshot_id == root:
                runtime.finish_attempt(attempt, "no_change", "No actual diff", parent=root)
                return None, None
            runtime.checkpoint("optimize:committed")
            diff_obj = runtime.state.diff(snapshot_id, against=root)
            from corsi.kernel.dispatch.worker import encode

            mutation = dict(snapshot_id=snapshot_id, diff=encode(diff_obj.files))
            runtime.record_candidate(attempt, root, mutation, baseline)
            view = runtime.view(snapshot_id)
            editable = {path for path in view.files if runtime.file_access(path) == "editable"}
            if editable != set(paths):
                raise InvalidOperatorOutput("OPRO candidate changed its scoped text paths")
            _texts(view, paths)
            ref_ids = tuple(dict.fromkeys(references))
            check = runtime.compute(
                f"{attempt}:filter",
                runtime.operator_spec("filter"),
                request=FilterInput(
                    parent=runtime.view(root),
                    candidate=view,
                    diff=diff_obj,
                    rollout=baseline_batch,
                    candidate_values=_comparison_values(view, paths),
                    reference_values=tuple(_comparison_values(runtime.view(ref), paths) for ref in ref_ids),
                ),
                target_snapshot_id=snapshot_id,
                slot="filter",
                role="filter",
                config_override={"direction": direction},
            )
            if not check.accepted:
                runtime.finish_attempt(attempt, "rejected_filter", check.reason, parent=root, candidate=snapshot_id)
                return None, None
            candidate = snapshot_id
            runtime.record(f"opro:{attempt}:screened", dict(snapshot_id=candidate))
            runtime.checkpoint("opro:filtered")
            batch = runtime.rollout(
                evaluation_id,
                candidate,
                attempt=attempt,
                task_ids=tuple(task_id for task_id, _ in baseline["conditions"]["tasks"]),
            )
            report = batch.report
            runtime.record_train_candidate(attempt, root, candidate, report, baseline)
            runtime.checkpoint("opro:scored")
            return candidate, evaluation_id
        except (*FAILURES, TimeoutError) as exc:
            runtime.fail(attempt, str(exc))
            return candidate, None


Orchestrator = OPROOrchestrator
