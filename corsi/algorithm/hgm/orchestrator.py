# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Completion-driven HGM search over orthogonal WorkStream compute/edit/evaluate ops."""

import copy
import random

from corsi.algorithm.hgm.config import normalize_config, prepare
from corsi.algorithm.hgm.policy import evaluation_pair, evidence, expansion_parent, final_rank
from corsi.contracts.models import DiagnoseInput, EditTask, FilterInput
from corsi.contracts.validation import InvalidEvaluationResult
from corsi.kernel.dispatch.worker import encode
from corsi.substrate.metering.llm_meter import BudgetExhausted

__all__ = ["Orchestrator", "normalize_config", "prepare"]
configurable_operators = ("diagnose", "optimize", "filter")
required_training_splits = frozenset({"train"})


def _node(snapshot, parent=None):
    return dict(snapshot=snapshot, parent=parent, observations={}, evaluations=[])


def _evaluation(key, node, task_id):
    return dict(kind="evaluate", key=key, snapshot_id=node["snapshot"], split="train", task_ids=(task_id,))


def _score(report, metric):
    if report["conditions"]["metrics"][metric]["direction"] != "maximize":
        raise InvalidEvaluationResult("HGM requires a maximized binary primary metric")
    (item,) = report["items"]
    if item["status"] != "graded" or not report["complete"]:
        return None
    score = item["scores"][metric]
    if score not in (0, 1):
        raise InvalidEvaluationResult("HGM requires graded primary metric values of 0 or 1")
    return int(score)


def _frontier_key(index):
    return f"hgm:frontier:{index}"


class Orchestrator:
    def run(self, ctx):
        runtime, root, config = ctx.runtime, ctx.root, ctx.config
        metric = runtime.config["primary_metric"]
        if metric is None or runtime.config["evaluation_options"].get("repetitions", 1) != 1:
            raise InvalidEvaluationResult("HGM requires a binary primary metric and one repetition")
        tasks = tuple(task.task_id for task in runtime.tasks if task.split == "train")
        rng = random.Random(runtime.config["run_seed"])
        first = rng.choice(tasks)
        node = _node(root)
        node["observations"][first] = None
        stream = runtime.work_stream("hgm", [_evaluation("eval-1", node, first)])
        if stream.index == 0:
            state = dict(
                nodes={"root": node},
                work={"eval-1": dict(node="root", task=first)},
                attempts=0,
                submitted=1,
                completed=0,
                stop=None,
            )
        else:
            saved = runtime.load_record(_frontier_key(stream.index - 1))
            if saved is None:
                raise RuntimeError(f"Missing HGM frontier record for decision {stream.index - 1}")
            state = copy.deepcopy(saved)

        while stream.pending:
            try:
                results = stream.wait_completed()
            except BudgetExhausted as exc:
                state["stop"] = state["stop"] or str(exc)
                break
            frontier_key = _frontier_key(stream.index)
            existing = runtime.load_record(frontier_key)
            if existing is not None:
                prev_state = copy.deepcopy(state)
                prev_state["stop"] = prev_state["stop"] or existing.get("stop")
                state = copy.deepcopy(existing)
                successors = []
                for result in results:
                    self._consume(runtime, stream, prev_state, result, metric, successors)
                if prev_state["stop"] is None:
                    seed = f'{runtime.config["run_seed"]}:{stream.index}'
                    self._fill(runtime, config, prev_state, tasks, random.Random(seed), successors)
                stream.commit(successors=successors)
                continue
            successors = []
            state["stop"] = state["stop"] or runtime.stop_reason()
            for result in results:
                self._consume(runtime, stream, state, result, metric, successors)
            if state["stop"] is None:
                seed = f'{runtime.config["run_seed"]}:{stream.index}'
                self._fill(runtime, config, state, tasks, random.Random(seed), successors)
            runtime.record(frontier_key, state)
            stream.commit(successors=successors)

        return self._finish(runtime, stream, state, root, config["max_task_evals"])

    @staticmethod
    def _consume(runtime, stream, state, result, metric, successors):
        job = state["work"].pop(result.key)
        nodes = state["nodes"]
        if "task" in job:
            node = nodes[job["node"]]
            if result.failed or result.value is None:
                node["observations"][job["task"]] = None
                state["completed"] += 1
                return
            score = _score(result.value, metric)
            node["observations"][job["task"]] = score
            state["completed"] += 1
            if score is not None:
                node["evaluations"].append(stream.managed_key(result.key))
            return

        attempt, parent_key = job["attempt"], job["parent"]
        parent = nodes[parent_key]["snapshot"]
        stage = result.key.rsplit(":", 1)[1]
        if result.failed or state["stop"]:
            runtime.finish_attempt(
                attempt,
                "failed",
                f"HGM {stage}: {state['stop'] or type(result.error).__name__}",
                candidate=job.get("candidate"),
            )
            return

        report = runtime.evaluation_report(job["reference"])
        if stage == "diagnose":
            from corsi.contracts.models import DiagnosisReport

            diagnosis = result.value
            request = dict(
                kind="edit",
                key=f"{attempt}:optimize",
                slot="optimize",
                parent_id=parent,
                origin_parent_id=parent,
                task=(
                    diagnosis
                    if isinstance(diagnosis, (EditTask, DiagnosisReport))
                    else EditTask(
                        instruction=str(
                            getattr(diagnosis, "summary", None) or getattr(diagnosis, "instruction", diagnosis)
                        )
                    )
                ),
            )
        elif stage == "optimize":
            new_snap, _receipt = result.value
            candidate = new_snap.snapshot_id if new_snap.snapshot_id != parent else None
            if candidate is None:
                runtime.finish_attempt(attempt, "no_change", "HGM Optimize produced no change")
                return
            diff = runtime.state.diff(candidate, against=parent)
            mutation = dict(snapshot_id=candidate, diff=encode(diff.files))
            runtime.record_candidate(attempt, parent, mutation, report, reference_evaluations=[job["reference"]])
            job["candidate"] = candidate
            request = dict(
                kind="compute",
                key=f"{attempt}:filter",
                slot="filter",
                role="filter",
                target_snapshot_id=candidate,
                request=FilterInput(
                    parent=runtime.view(parent),
                    candidate=runtime.view(candidate),
                    diff=diff,
                    rollout=report,
                ),
            )
        else:
            candidate = job["candidate"]
            if not result.value.accepted:
                runtime.finish_attempt(attempt, "rejected_filter", result.value.reason, candidate=candidate)
            elif any(node["snapshot"] == candidate for node in nodes.values()):
                # Filter calls can overlap, so check the committed search tree at admission.
                runtime.finish_attempt(attempt, "rejected_filter", "duplicate_snapshot", candidate=candidate)
            else:
                nodes[attempt] = _node(candidate, parent_key)
            return
        state["work"][request["key"]] = job
        successors.append(request)

    @staticmethod
    def _fill(runtime, config, state, tasks, rng, successors):
        work, nodes = state["work"], state["nodes"]
        while len(work) < config["max_pending"] and state["submitted"] < config["max_task_evals"]:
            expanding = sum("attempt" in job for job in work.values())
            remaining = config["max_task_evals"] - state["submitted"]
            unreserved = {key: node for key, node in nodes.items() if not node["observations"]}
            # Leave enough submissions to give each new node an initial observation.
            can_expand = (
                state["attempts"] < runtime.max_attempts
                and remaining > expanding + len(unreserved)
                and len(nodes) - 1 + expanding <= state["submitted"] ** config["alpha"]
            )
            parent_key = expansion_parent(nodes, rng, config["n_pseudo_descendant_evals"]) if can_expand else None
            if parent_key is not None:
                state["attempts"] += 1
                attempt = f"attempt-{state['attempts']:08d}"
                node = nodes[parent_key]
                parent = node["snapshot"]
                reference = node["evaluations"][-1]
                report = runtime.evaluation_report(reference)
                runtime.start(attempt, parent=parent)
                request = dict(
                    kind="compute",
                    key=f"{attempt}:diagnose",
                    slot="diagnose",
                    role="diagnose",
                    target_snapshot_id=parent,
                    request=DiagnoseInput(parent=runtime.view(parent), rollout=report),
                )
                job = dict(attempt=attempt, parent=parent_key, reference=reference)
            else:
                if remaining <= expanding:
                    break
                eligible = unreserved if remaining <= expanding + len(unreserved) else nodes
                pair = evaluation_pair(eligible, tasks, rng, config["eval_random_level"])
                if pair is None:
                    break
                key, task = pair
                node = nodes[key]
                node["observations"][task] = None
                state["submitted"] += 1
                request = _evaluation(f"eval-{state['submitted']}", node, task)
                if key != "root":
                    request["attempt"] = key
                job = dict(node=key, task=task)
            work[request["key"]] = job
            successors.append(request)

    @staticmethod
    def _finish(runtime, stream, state, root, budget):
        nodes = state["nodes"]
        retained = []
        for attempt, node in nodes.items():
            if attempt == "root":
                continue
            if not evidence(node):
                runtime.finish_attempt(
                    attempt,
                    "failed",
                    "HGM candidate has no graded Train observation",
                    candidate=node["snapshot"],
                )
                continue
            runtime.commit_candidate_decision(
                attempt,
                candidate_id=node["snapshot"],
                status="evaluated",
                reason="HGM binary Train evidence",
                candidate_evaluations=node["evaluations"],
                optimize_key=stream.managed_key(f"{attempt}:optimize"),
            )
            retained.append(attempt)
        eligible = [key for key in ("root", *retained) if evidence(nodes[key])]
        if not eligible:
            return runtime.finish_selected(state["stop"] or "hgm_no_valid_train_scores", [], None)
        selected = max(eligible, key=lambda key: final_rank(nodes[key]))
        reason = state["stop"] or (
            "hgm_evaluation_budget" if state["submitted"] >= budget else "hgm_frontier_exhausted"
        )
        if selected == "root":
            return runtime.finish_selected(reason, [root], root)
        return runtime.finish_candidate_search(
            reason,
            retained_attempts=retained,
            selected_attempt=selected,
            evaluation_id=nodes[selected]["evaluations"][-1],
        )
