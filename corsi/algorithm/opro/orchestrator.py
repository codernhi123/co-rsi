# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Search complete texts on one fixed Train plan, then deliver its best version."""

from dataclasses import replace

from corsi.algorithm.opro.config import normalize_config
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
        baseline = runtime.evaluate(INITIAL_EVALUATION, root, "train", task_ids=tuple(plan["task_ids"]))
        if not baseline["complete"]:
            return runtime.finish_selected(runtime.stop_reason() or "baseline_failed", [], None)
        metric = runtime.config["primary_metric"]
        if metric not in baseline["conditions"]["metrics"]:
            raise InvalidEvaluationResult("OPRO primary metric must be declared by the Benchmark")

        start, imported = runtime.import_round("opro")
        evaluations = list(imported["evaluations"]) if imported else [INITIAL_EVALUATION]
        for index in runtime.rounds("opro", start):
            first = f"attempt-{index}-candidate-0"
            if runtime.stop_reason() and not runtime.started(first):
                break
            scored = [self.scored_texts(runtime, evaluation_id, paths, metric) for evaluation_id in evaluations]
            context = replace(
                runtime.context(first, baseline=baseline),
                inputs=dict(
                    scored_texts=scored,
                    baseline_texts=plan["texts"],
                    public_train_inputs=public_inputs,
                ),
            )
            runtime.start(first, parent=root, round_number=index + 1)
            try:
                diagnosis = runtime.call(
                    runtime.operators.diagnose,
                    key=f"{first}:diagnose",
                    stage_input=dict(attempt=first, parent=root, report=baseline, ctx=context),
                )
            except BudgetExhausted as exc:
                return runtime.finish_train_search(str(exc), evaluations)
            except FAILURES as exc:
                runtime.fail(first, str(exc))
                continue
            references = [row["snapshot_id"] for row in scored]
            try:
                for slot in range(ctx.config["candidate_count"]):
                    attempt = f"attempt-{index}-candidate-{slot}"
                    if runtime.stop_reason() and not runtime.started(attempt):
                        break
                    runtime.start(attempt, parent=root, round_number=index + 1)
                    if slot:
                        runtime.inherit(attempt, first, ("diagnose",))
                    candidate, evaluation_id = self.candidate(
                        runtime, attempt, root, baseline, diagnosis, references, paths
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
    def candidate(runtime, attempt, root, baseline, diagnosis, references, paths):
        ops = runtime.operators
        common = dict(attempt=attempt, parent=root, ctx=runtime.context(attempt, baseline=baseline))
        evaluation_id = f"{attempt}:candidate-train"
        terminal = runtime.terminal(attempt)
        if terminal is not None:
            if terminal["status"] == "evaluated":
                return terminal["candidate"]["snapshot_id"], evaluation_id
            saved = runtime.load_record(f"opro:{attempt}:screened")
            return (saved["snapshot_id"] if saved else None), None
        candidate = None
        try:
            mutation = runtime.call(
                ops.optimize,
                key=f"{attempt}:optimize",
                stage_input=dict(common, diagnosis=diagnosis, history=()),
            )
            snapshot_id = mutation["snapshot_id"]
            if snapshot_id is None:
                runtime.finish_attempt(attempt, "no_change", "No actual diff", parent=root)
                return None, None
            runtime.record_candidate(attempt, root, mutation, baseline)
            view = runtime.view(snapshot_id)
            editable = {path for path in view.files if runtime.file_access(path) == "editable"}
            if editable != set(paths):
                raise InvalidOperatorOutput("OPRO candidate changed its scoped text paths")
            _texts(view, paths)
            check = runtime.call(
                ops.filter,
                key=f"{attempt}:filter",
                stage_input=dict(
                    common,
                    mutation=mutation,
                    report=baseline,
                    history=(),
                    comparison_versions=tuple(references),
                    comparison_paths=paths,
                ),
            )
            if not check.accepted:
                runtime.finish_attempt(attempt, "rejected_filter", check.reason, parent=root, candidate=snapshot_id)
                return None, None
            candidate = snapshot_id
            runtime.record(f"opro:{attempt}:screened", dict(snapshot_id=candidate))
            runtime.checkpoint("opro:filtered")
            report = runtime.evaluate(
                evaluation_id,
                candidate,
                "train",
                attempt,
                tuple(task_id for task_id, _ in baseline["conditions"]["tasks"]),
                accept_completed_on_stop=True,
            )
            runtime.record_train_candidate(attempt, root, candidate, report, baseline)
            runtime.checkpoint("opro:scored")
            return candidate, evaluation_id
        except FAILURES as exc:
            runtime.fail(attempt, str(exc))
            return candidate, None


Orchestrator = OPROOrchestrator
