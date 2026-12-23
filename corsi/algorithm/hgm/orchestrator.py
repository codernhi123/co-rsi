# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Completion-driven HGM search over managed Optimize calls and Train evaluations."""

import random

from corsi.algorithm.hgm.config import normalize_config, prepare
from corsi.algorithm.hgm.policy import evaluation_pair, evidence, expansion_parent, final_rank
from corsi.contracts.validation import InvalidEvaluationResult

__all__ = ["Orchestrator", "normalize_config", "prepare"]
configurable_operators = ("diagnose", "optimize", "filter")
required_training_splits = frozenset({"train"})


def _node(snapshot, parent=None):
    return dict(snapshot=snapshot, parent=parent, observations={}, evaluations=[])


def _evaluation(key, node, task_id):
    return dict(kind="evaluation", key=key, snapshot_id=node["snapshot"], split="train", task_ids=(task_id,))


def _call(stage, attempt, **stage_input):
    return dict(kind="call", key=f"{attempt}:{stage}", operator=stage, stage_input=dict(attempt=attempt, **stage_input))


def _score(report, metric):
    if report["conditions"]["metrics"][metric]["direction"] != "maximize":
        raise InvalidEvaluationResult("HGM requires a maximized binary primary metric")
    item, = report["items"]
    if item["status"] != "graded" or not report["complete"]:
        return None
    score = item["scores"][metric]
    if score not in (0, 1):
        raise InvalidEvaluationResult("HGM requires graded primary metric values of 0 or 1")
    return int(score)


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
        search = runtime.search("hgm", [_evaluation("eval-1", node, first)])
        state = search.state or dict(
            nodes={"root": node}, work={"eval-1": dict(node="root", task=first)},
            attempts=0, submitted=1, completed=0, stop=None,
        )

        while search.pending:
            results = search.wait_completed()
            successors = []
            state["stop"] = state["stop"] or runtime.stop_reason()
            for result in results:
                self._consume(runtime, search, state, result, metric, successors)
            if state["stop"] is None:
                seed = f'{runtime.config["run_seed"]}:{search.index}'
                self._fill(runtime, config, state, tasks, random.Random(seed), successors)
            search.commit(state=state, successors=successors)
            state = search.state

        return self._finish(runtime, search, state, root, config["max_task_evals"])

    @staticmethod
    def _consume(runtime, search, state, result, metric, successors):
        job = state["work"].pop(result.key)
        nodes = state["nodes"]
        if "task" in job:
            node = nodes[job["node"]]
            score = _score(result.value, metric)
            node["observations"][job["task"]] = score
            state["completed"] += 1
            if score is not None:
                node["evaluations"].append(search.managed_key(result.key))
            return

        attempt, parent_key = job["attempt"], job["parent"]
        parent = nodes[parent_key]["snapshot"]
        stage = result.key.rsplit(":", 1)[1]
        if result.failed or state["stop"]:
            runtime.finish_attempt(attempt, "failed", f"HGM {stage}: {state['stop'] or type(result.error).__name__}",
                                   candidate=job.get("candidate"))
            return

        report = runtime.evaluation_report(job["reference"])
        ctx = runtime.context(attempt, baseline=report)
        if stage == "diagnose":
            request = _call("optimize", attempt, parent=parent, ctx=ctx, diagnosis=result.value, history=())
        elif stage == "optimize":
            mutation = result.value
            candidate = mutation["snapshot_id"]
            if candidate is None:
                runtime.finish_attempt(attempt, "no_change", "HGM Optimize produced no change")
                return
            runtime.record_candidate(attempt, parent, mutation, report, reference_evaluations=[job["reference"]])
            job["candidate"] = candidate
            request = _call("filter", attempt, parent=parent, ctx=ctx, mutation=mutation, report=report, history=())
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
                ctx = runtime.context(attempt, baseline=report)
                request = _call("diagnose", attempt, parent=parent, ctx=ctx, report=report)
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
    def _finish(runtime, search, state, root, budget):
        nodes = state["nodes"]
        retained = []
        for attempt, node in nodes.items():
            if attempt == "root":
                continue
            if not evidence(node):
                runtime.finish_attempt(attempt, "failed", "HGM candidate has no graded Train observation",
                                       candidate=node["snapshot"])
                continue
            runtime.commit_candidate_decision(
                attempt, candidate_id=node["snapshot"], status="evaluated", reason="HGM binary Train evidence",
                candidate_evaluations=node["evaluations"], optimize_key=search.managed_key(f"{attempt}:optimize"),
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
            reason, retained_attempts=retained, selected_attempt=selected,
            evaluation_id=nodes[selected]["evaluations"][-1],
        )
