# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Bounded generation/evaluation pipeline with durable completion decisions."""

from corsi.contracts.models import (
    AttemptStatus,
    AttemptSummary,
    DiagnoseInput,
    FilterInput,
    GateInput,
    RolloutInput,
    SelectInput,
    Stage,
)
from corsi.contracts.validation import InvalidEvaluationResult, InvalidOperatorOutput
from corsi.kernel.dispatch.worker import ExecutionFailed, decode, encode
from corsi.substrate.configuration import fields, integer
from corsi.substrate.metering.llm_meter import BudgetExhausted
from corsi.substrate.storage.snapshot_store import ScopeViolation


class IndependentExecution:
    """Platform scheduling for independent six-stage optimization tasks."""

    namespace = "execution"

    def __init__(self):
        self.receipt_directory = None
        self.summary_path = None
        self.workspace_policy = None

    @staticmethod
    def recover(ctx):
        for index in range(ctx.runtime.max_attempts):
            attempt = f"attempt-{index}"
            if ctx.runtime.terminal(attempt) is not None:
                ctx.runtime.publish_attempt_receipt(attempt, directory=ctx.config["receipt_directory"])

    def run(self, ctx):
        rt = ctx.runtime
        if ctx.config["max_deliveries"] is not None and ctx.config["max_deliveries"] > rt.max_attempts:
            raise ValueError("max_attempts must cover max_deliveries")
        self.receipt_directory = ctx.config["receipt_directory"]
        self.summary_path = None
        sharing = ctx.config.get("workspace")
        self.workspace_policy = sharing if sharing and (sharing["references"] or sharing["contributions"]) else None
        # A pipeline has no global round barrier. Pin one configuration for its
        # lifetime so late phases cannot acquire a different component revision.
        rt.begin_round(self.namespace, 0)
        baseline = rt.evaluate("baseline", ctx.root, "val")
        if not baseline["complete"]:
            return rt.finish(rt.stop_reason() or "baseline_failed", [])
        sequence = 0
        state = dict(next=0, versions=[ctx.root], history=[], jobs={}, stop=None, delivered=0, nodes={})
        while True:
            saved = rt.load_state(f"{self.namespace}:state:{sequence}")
            if saved is None:
                break
            state = saved
            sequence += 1
        handles = {}
        while True:
            state = decode(encode(state))
            # Replay a delivered event before admitting anything new. This also
            # replays idempotent candidate/Gate/receipt writes after interruption.
            delivered = rt.load_state(f"{self.namespace}:delivery:{sequence}")
            admission = rt.load_state(f"{self.namespace}:admission:{sequence}")
            if admission is not None:
                state = admission
            else:
                if not state["stop"]:
                    state["stop"] = rt.stop_reason()
                if not state["jobs"]:
                    state["batch_open"] = False
                while self._can_admit(state, rt.max_attempts, ctx.config):
                    self._admit(rt, state)
                if ctx.config.get("advancement") == "barrier" and state["jobs"]:
                    state["batch_open"] = True
                # Freeze admission and every stage input BEFORE dispatch.
                state = rt.save_state(key=f"{self.namespace}:admission:{sequence}", value=state)
            if ctx.config["evolution_summary"]:
                self.summary_path = rt.publish_evolution_summary(self._summary(state, sequence))
            self._dispatch(rt, state, handles, ctx.config["evaluation_workers"])
            if not state["jobs"]:
                limit = ctx.config["max_deliveries"]
                reached = limit is not None and state["delivered"] >= limit
                return rt.finish(state["stop"] or ("delivery_limit" if reached else "attempt_limit"), state["versions"])
            if delivered is None:
                handle = rt.wait_any(handles.values())
                attempt = next(a for a, h in handles.items() if h is handle)
                delivered = rt.save_state(key=f"{self.namespace}:delivery:{sequence}", value=attempt)
            attempt = delivered
            failed_stage = state["jobs"][attempt]["phase"]
            if failed_stage == "evaluation":
                failed_stage = "gate"
            elif failed_stage == "rollout_eval":
                failed_stage = "rollout"
            try:
                handle = handles.pop(attempt)
                if not handle.done():
                    rt.wait_any((handle,))
                outcome = handle.result()
                if outcome.failed:
                    rt.fail(attempt, str(outcome.error), stage=failed_stage)
                    self._settle(rt, state, attempt)
                else:
                    self._advance(rt, state, attempt, outcome.value)
            except BudgetExhausted as exc:
                state["stop"] = str(exc)
                rt.fail(attempt, str(exc), stage=failed_stage)
                self._settle(rt, state, attempt)
            except (ExecutionFailed, InvalidEvaluationResult, InvalidOperatorOutput, ScopeViolation) as exc:
                rt.fail(attempt, str(exc), stage=failed_stage)
                self._settle(rt, state, attempt)
            state = rt.save_state(key=f"{self.namespace}:state:{sequence}", value=state)
            rt.checkpoint(f"{self.namespace}:decision-committed")
            sequence += 1

    @staticmethod
    def _can_admit(state, max_attempts, config):
        generating = sum(
            j["phase"] in ("select", "rollout", "rollout_eval", "diagnose", "optimize")
            for j in state["jobs"].values()
        )
        pending = config["max_pending_candidates"]
        limit = config["max_deliveries"]
        occupied = len(state["jobs"]) if config.get("replenish_after", "delivery") == "terminal" else generating
        barrier = config.get("advancement") == "barrier" and state.get("batch_open", False)
        return (
            not barrier
            and not state["stop"]
            and state["next"] < max_attempts
            and occupied < config["generation_workers"]
            and (pending is None or len(state["jobs"]) < pending)
            and (limit is None or state["delivered"] + generating < limit)
        )

    @staticmethod
    def _summary(state, sequence):
        visible = {
            "attempt_id",
            "parent",
            "candidate",
            "direction",
            "plan",
            "implementation",
            "implementation_summary",
            "changed_file_count",
            "delivery_number",
            "phase",
            "status",
            "result_available",
        }
        nodes = {k: {f: value for f, value in v.items() if f in visible} for k, v in state["nodes"].items()}
        for attempt, job in state["jobs"].items():
            nodes.setdefault(attempt, dict(attempt_id=attempt)).update(
                phase=job["phase"],
                parent=job.get("parent"),
                candidate=job.get("candidate"),
                result_available=False,
            )
        return dict(
            schema_version=1,
            revision=sequence,
            delivered=state["delivered"],
            validated_parents=list(state["versions"]),
            attempts=list(nodes.values()),
            note="Public coordination index; no source code or private evaluation feedback. "
            "Read again before choosing a direction. Concurrent unknown directions may still overlap.",
        )

    @staticmethod
    def _admit(rt, state):
        index = state["next"]
        attempt = f"attempt-{index}"
        rt.start(attempt, round_number=index + 1)
        state["nodes"][attempt] = dict(attempt_id=attempt, direction=None, implementation=[], result_available=False)
        state["jobs"][attempt] = dict(
            phase="select",
            history=tuple(state["history"]),
            eligible=tuple(state["versions"]),
            versions=rt.versions(state["versions"]),
        )
        state["next"] += 1

    @staticmethod
    def _dispatch(rt, state, handles, evaluation_workers):
        evaluating = sum(state["jobs"][a]["phase"] == "evaluation" for a in handles)
        for attempt, job in state["jobs"].items():
            if attempt in handles:
                continue
            phase = job["phase"]
            extra = dict(job.get("extra") or {})
            shared = extra.get("workspace")
            if shared is not None:
                rt.ensure_shared_workspace(shared)
            if phase == "evaluation":
                if evaluating >= evaluation_workers:
                    continue
                handles[attempt] = rt.submit_evaluation(
                    f"{attempt}:candidate-val",
                    job["candidate"],
                    "val",
                    attempt=attempt,
                )
                evaluating += 1
            elif phase == "rollout_eval":
                plan = job["rollout_plan"]
                eval_kwargs = {}
                if plan.repetitions != 1:
                    eval_kwargs["repetitions"] = plan.repetitions
                if plan.seed is not None:
                    eval_kwargs["seed"] = plan.seed
                if plan.temperature is not None:
                    eval_kwargs["temperature"] = plan.temperature
                if not plan.grade:
                    eval_kwargs["grade"] = plan.grade
                if plan.capture_rl_tokens:
                    eval_kwargs["capture_rl_tokens"] = plan.capture_rl_tokens
                handles[attempt] = rt.submit_evaluation(
                    f"{attempt}:train",
                    job["parent"],
                    "train",
                    attempt=attempt,
                    task_ids=list(plan.task_ids) if plan.task_ids else None,
                    **eval_kwargs,
                )
            elif phase == "select":
                handles[attempt] = rt.submit_compute(
                    f"{attempt}:select",
                    rt.operator_spec("select"),
                    request=SelectInput(
                        versions=tuple(job["versions"]),
                        history=tuple(job["history"]),
                    ),
                    slot="select",
                    role="select",
                )
            elif phase == "rollout":
                rollout_in = rt.rollout_input(attempt, job["parent"], rt.context(attempt))
                handles[attempt] = rt.submit_compute(
                    f"{attempt}:rollout",
                    rt.operator_spec("rollout"),
                    request=RolloutInput(
                        parent_id=job["parent"],
                        tasks=rollout_in["tasks"],
                        cached_results=rollout_in["cached"],
                    ),
                    slot="rollout",
                    role="rollout",
                )
            elif phase == "diagnose":
                handles[attempt] = rt.submit_compute(
                    f"{attempt}:diagnose",
                    rt.operator_spec("diagnose"),
                    request=DiagnoseInput(
                        parent=rt.view(job["parent"]),
                        rollout=job["report"],
                        shared_workspace=extra.get("workspace"),
                        evolution_tree=extra.get("evolution_tree"),
                    ),
                    slot="diagnose",
                    role="diagnose",
                )
            elif phase == "optimize":
                from corsi.contracts.models import EditTask

                diag = job["diagnosis"]
                opt_request = (
                    EditTask(
                        instruction=diag.summary,
                        shared_workspace=extra.get("workspace"),
                        evolution_tree=extra.get("evolution_tree"),
                    )
                    if (extra.get("workspace") is not None or extra.get("evolution_tree") is not None)
                    and hasattr(diag, "summary")
                    else diag
                )
                handles[attempt] = rt.submit_edit(
                    f"{attempt}:optimize",
                    job["parent"],
                    rt.operator_spec("optimize"),
                    request=opt_request,
                    origin_parent_id=job["parent"],
                    slot="optimize",
                )
            elif phase == "filter":
                cand_id = job["candidate"]
                parent_view = rt.view(job["parent"])
                if cand_id is not None:
                    cand_view = rt.view(cand_id)
                    filter_diff = rt.state.diff(cand_id, against=job["parent"])
                else:
                    cand_view = parent_view
                    filter_diff = ()
                tool_artifacts = tuple(job.get("tool_artifacts") or ())
                handles[attempt] = rt.submit_compute(
                    f"{attempt}:filter",
                    rt.operator_spec("filter"),
                    request=FilterInput(
                        parent=parent_view,
                        candidate=cand_view,
                        diff=filter_diff,
                        rollout=job["report"],
                        tool_artifacts=tool_artifacts,
                    ),
                    target_snapshot_id=cand_id,
                    slot="filter",
                    role="filter",
                )
            elif phase == "gate":
                parent_report, child_report = job["reports"]
                handles[attempt] = rt.submit_compute(
                    f"{attempt}:gate",
                    rt.operator_spec("gate"),
                    request=GateInput(
                        candidate_val=child_report,
                        parent_val=parent_report,
                    ),
                    target_snapshot_id=job["candidate"],
                    slot="gate",
                    role="gate",
                )

    def _coordination_extra(self, rt, state, attempt, next_phase):
        extra = {}
        if getattr(self, "workspace_policy", None):
            extra["workspace"] = rt.prepare_shared_workspace(
                self.workspace_policy,
                attempt,
                next_phase,
                state.get("shared", {}),
            )
        if getattr(self, "summary_path", None):
            extra["evolution_tree"] = dict(
                path=self.summary_path,
                instruction="Read before choosing a direction, implementing, and delivering. Reload for "
                "pending/completed attempts; avoid repeating their mechanisms. Unknown directions are still "
                "being diagnosed. This index grants no parent eligibility.",
            )
        return extra

    def _advance(self, rt, state, attempt, value):
        job = state["jobs"][attempt]
        phase = job["phase"]
        if phase == "select":
            parent = value.parent_id
            if parent not in job["eligible"]:
                rt.fail(attempt, "Select returned a parent outside the frozen validated pool", stage="select")
                self._settle(rt, state, attempt)
                return
            rt.register_parent(attempt, parent)
            job["parent"] = parent
            job.pop("versions", None)
            job["phase"] = "rollout"
            return
        if phase in ("diagnose", "optimize") and getattr(self, "workspace_policy", None):
            files = rt.publish_workspace_contribution(self.workspace_policy, attempt, phase)
            if files:
                state.setdefault("shared", {})[attempt + "/" + phase] = files
        if phase == "rollout":
            if value.reuse_result_id or value.task_pool:
                report = rt.rollout(f"{attempt}:train", job["parent"], plan=value, attempt=attempt).report
                job["report"] = report
                job["extra"] = self._coordination_extra(rt, state, attempt, "diagnose")
                job["phase"] = "diagnose"
            else:
                job["rollout_plan"] = value
                job["phase"] = "rollout_eval"
        elif phase == "rollout_eval":
            plan = job.pop("rollout_plan", None)
            batch = rt.rollout(f"{attempt}:train", job["parent"], plan=plan, attempt=attempt)
            job["report"] = batch.report
            job["extra"] = self._coordination_extra(rt, state, attempt, "diagnose")
            job["phase"] = "diagnose"
        elif phase == "diagnose":
            state["nodes"][attempt]["direction"] = self._brief(value.summary)
            state["nodes"][attempt]["plan"] = self._brief(value.plan or "")
            job["diagnosis"] = value
            job["extra"] = self._coordination_extra(rt, state, attempt, "optimize")
            job["phase"] = "optimize"
        elif phase == "optimize":
            cand_snap, receipt = value
            candidate = cand_snap.snapshot_id if cand_snap.snapshot_id != job["parent"] else None
            tool_artifacts = tuple(getattr(receipt, "tool_artifacts", ()) or ())
            if candidate is None and not tool_artifacts:
                rt.finish_attempt(attempt, "no_change", "No actual diff", parent=job["parent"])
                self._settle(rt, state, attempt)
                return
            job["candidate"] = candidate
            job["tool_artifacts"] = list(tool_artifacts)
            job.pop("diagnosis", None)
            if candidate is not None:
                state["delivered"] += 1
                changes = rt.state.diff(candidate, against=job["parent"]).files
                mutation = {"snapshot_id": candidate, "diff": encode(changes)}
                state["nodes"][attempt]["delivery_number"] = state["delivered"]
                state["nodes"][attempt]["changed_file_count"] = len(changes)
                state["nodes"][attempt]["implementation"] = [dict(path=c.path, kind=str(c.kind)) for c in changes[:12]]
                note = rt.artifact(f"{attempt}:optimize", "agentic-coordination", max_bytes=4096)
                if isinstance(note, dict) and isinstance(note.get("implementation"), str):
                    state["nodes"][attempt]["implementation_summary"] = self._brief(note["implementation"])
                rt.record_candidate(attempt, job["parent"], mutation, job["report"])
            job["phase"] = "filter"
        elif phase == "filter":
            if not value.accepted or job["candidate"] is None:
                rt.finish_attempt(
                    attempt,
                    "no_change" if value.accepted else "rejected_filter",
                    value.reason,
                    parent=job["parent"],
                    candidate=job["candidate"],
                )
                self._settle(rt, state, attempt)
                return
            job["phase"] = "evaluation"
            # Queued candidates need only identities. Keep the large Train
            # feedback and frozen generation inputs in their existing call records.
            for field in ("report", "history", "eligible", "extra", "tool_artifacts"):
                job.pop(field, None)
        elif phase == "evaluation":
            # Reuse the already committed candidate evaluation and the actual
            # parent's full Validation; gate_reports performs normal validation.
            child, parent = rt.gate_reports(
                attempt, job["parent"], job["candidate"], parent_report=rt.validation_report(job["parent"])
            )
            job["reports"] = (parent, child)
            job["phase"] = "gate"
        elif phase == "gate":
            rt.conclude_gate(attempt, job["parent"], job["candidate"], value, job["reports"], accept=value.accepted)
            self._settle(rt, state, attempt)

    def _settle(self, rt, state, attempt):
        event = rt.terminal(attempt)
        if "nodes" in state:
            state["nodes"].setdefault(attempt, dict(attempt_id=attempt)).update(
                phase="finished",
                status=event["status"],
                parent=event.get("parent", {}).get("snapshot_id"),
                candidate=event.get("candidate", {}).get("snapshot_id"),
                result_available=bool(event.get("evaluation_refs")),
            )
        rt.record_experience(event)
        if event["status"] == "promoted":
            candidate = event["candidate"]["snapshot_id"]
            if candidate not in state["versions"]:
                state["versions"].append(candidate)
        state["history"].append(
            AttemptSummary(
                attempt,
                event.get("parent", {}).get("snapshot_id"),
                event.get("candidate", {}).get("snapshot_id"),
                AttemptStatus(event["status"]),
                event["status"],
                Stage(event["stage"]) if "stage" in event else None,
            )
        )
        rt.publish_attempt_receipt(attempt, directory=self.receipt_directory)
        del state["jobs"][attempt]

    @staticmethod
    def _brief(text):
        # Prefer the task's explicit short coordination heading over a long report.
        for line in text.splitlines():
            if line.strip().lower().startswith(("direction:", "方向：", "方向:")):
                return line.strip()[:320]
        return " ".join(text.split())[:320]


Orchestrator = IndependentExecution


def normalize_config(config):
    from pathlib import Path

    config = fields(
        config,
        dict(
            max_pending_candidates=2,
            evaluation_workers=1,
            receipt_directory=None,
            generation_workers=1,
            max_deliveries=None,
            evolution_summary=True,
        ),
    )
    if config["max_pending_candidates"] is not None:
        integer(config["max_pending_candidates"], "max_pending_candidates", 1)
    integer(config["generation_workers"], "generation_workers", 1)
    if config["max_deliveries"] is not None:
        integer(config["max_deliveries"], "max_deliveries", 1)
    if not isinstance(config["evolution_summary"], bool):
        raise ValueError("evolution_summary must be boolean")
    if config["max_pending_candidates"] is not None and config["max_pending_candidates"] < config["generation_workers"]:
        raise ValueError("max_pending_candidates must cover generation_workers, or be null")
    integer(config["evaluation_workers"], "evaluation_workers", 1)
    directory = config["receipt_directory"]
    if directory is not None and (not isinstance(directory, str) or not Path(directory).is_absolute()):
        raise ValueError("receipt_directory must be an absolute platform-writable directory")
    return config


def prepare(config, **requirements):
    return normalize_config(config), {}, False


def normalize_execution(config, *, base_dir=None, frozen=False):
    """Normalize platform policy without changing the configured stage bindings."""
    from corsi.substrate.configuration import ConfigurationError

    from .workspaces import normalize_workspace

    value = fields(
        config,
        dict(
            parallelism=1,
            advancement="barrier",
            replenish_after="terminal",
            limits={},
            max_deliveries=None,
            evolution_summary=True,
            workspace={},
            receipt_directory=None,
        ),
    )
    integer(value["parallelism"], "execution.parallelism", 1)
    if value["advancement"] not in ("barrier", "independent"):
        raise ConfigurationError("execution.advancement", "Expected barrier or independent")
    if value["replenish_after"] not in ("delivery", "terminal"):
        raise ConfigurationError("execution.replenish_after", "Expected delivery or terminal")
    if value["advancement"] == "barrier" and value["replenish_after"] != "terminal":
        raise ConfigurationError("execution.replenish_after", "Barrier mode requires terminal replenishment")
    limits = fields(value["limits"], dict(evaluation_workers=1, pending_candidates=None))
    value["limits"] = limits
    # Reuse the same quota, capacity and boolean validation for legacy Recipes.
    normalize_config(
        dict(
            generation_workers=value["parallelism"],
            evaluation_workers=limits["evaluation_workers"],
            max_pending_candidates=limits["pending_candidates"],
            max_deliveries=value["max_deliveries"],
            evolution_summary=value["evolution_summary"],
            receipt_directory=value["receipt_directory"],
        )
    )
    value["workspace"] = normalize_workspace(value["workspace"], base_dir=base_dir, frozen=frozen)
    return value


def execution_options(value):
    return dict(
        generation_workers=value["parallelism"],
        advancement=value["advancement"],
        replenish_after=value["replenish_after"],
        evaluation_workers=value["limits"]["evaluation_workers"],
        max_pending_candidates=value["limits"]["pending_candidates"],
        max_deliveries=value["max_deliveries"],
        evolution_summary=value["evolution_summary"],
        workspace=value["workspace"],
        receipt_directory=value["receipt_directory"],
    )


def validate_execution(value, loop):
    from corsi.substrate.configuration import ConfigurationError

    if value["max_deliveries"] is not None and loop["max_attempts"] < value["max_deliveries"]:
        raise ConfigurationError("max_deliveries", "max_attempts must cover the delivery quota")
    from corsi.substrate.execution.config_mapping import resolve_scheduling_config

    capacity = resolve_scheduling_config(loop.get("scheduling"))
    if capacity.search_frontier < value["parallelism"]:
        raise ConfigurationError("parallelism", "loop.scheduling search frontier must cover the requested parallelism")
