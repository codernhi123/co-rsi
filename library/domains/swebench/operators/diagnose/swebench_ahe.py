# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Project scored SWE-bench patches and traces into AHE diagnosis evidence."""

import json
import keyword
from collections import defaultdict
from dataclasses import asdict

from corsi.agents.jiuwenswarm.task_policy import WORKSPACE_MODE, WORKSPACE_TOOLS
from corsi.contracts.models import DiagnosisReport, FileAccess, ScopeSpec, validate_relative_path
from corsi.substrate.configuration import ConfigurationError, fields, integer
from corsi.substrate.storage.scope_guard import ScopeGuard
from library.algorithms.ahe.operators.diagnose.ahe_debugger import AHEDebugger
from library.algorithms.ahe.operators.optimize.workspace_protocol import WORKSPACE_ACTIONS
from library.common.operators._shared.evidence import bounded_evidence
from library.domains.swebench.operators.diagnose.prompt_templates import (
    AHE_TASK_INSTRUCTIONS,
    BASH_SOURCE_CHECK,
    FULL_READ_SCOPE_LIMIT,
    FULL_READ_SOURCE_CHECK,
    PATCH_SCORING_INSTRUCTIONS,
)
from library.domains.swebench.operators.diagnose.trace_comparison import TraceComparisonDiagnose
from library.domains.swebench.operators.diagnose.trace_evidence import (
    TRACE_SIDES,
    excerpt_events,
    trace_event_count,
    trace_excerpt,
)
from library.domains.swebench.trace import (
    FULL_FILE_READ_REQUIRED,
    git_patch_reference,
    scored_execution,
    tool_actions,
    trace_observations,
)

_TRACE_FACTS = ("behavior", "model_gateway", "call_counts", "call_counts_exact", "event_count")


def _evidence_options(value):
    keys = ("patch_excerpt_chars", "patch_preview_chars", "trace_preview_chars")
    evidence = fields(value, {}, required=keys)
    for key in keys:
        integer(evidence[key], "evidence." + key, 1)
    if evidence["patch_preview_chars"] > evidence["patch_excerpt_chars"]:
        raise ConfigurationError("evidence.patch_preview_chars", "Must fit within the diagnostic patch excerpt")
    return evidence


def _source_options(value):
    hints = fields(value, {"dsh_bash": None, "read_coverage": []})
    if hints["dsh_bash"] is not None:
        bash = fields(hints["dsh_bash"], {}, required=("workspace_root", "paths"))
        validate_relative_path(bash["workspace_root"])
        if not isinstance(bash["paths"], list) or not bash["paths"]:
            raise ConfigurationError("source_hints.dsh_bash.paths", "Expected a nonempty path list")
        for path in bash["paths"]:
            validate_relative_path(path)
        if len(set(bash["paths"])) != len(bash["paths"]):
            raise ConfigurationError("source_hints.dsh_bash.paths", "Expected distinct paths")
        hints["dsh_bash"] = bash
    if not isinstance(hints["read_coverage"], list):
        raise ConfigurationError("source_hints.read_coverage", "Expected a list of source entries")
    entries = []
    for entry in hints["read_coverage"]:
        source = fields(entry, {"symbol": None}, required=("path",))
        validate_relative_path(source["path"])
        symbol = source["symbol"]
        if symbol is not None:
            if not isinstance(symbol, str) or not symbol.isidentifier() or keyword.iskeyword(symbol):
                raise ConfigurationError("source_hints.read_coverage.symbol", "Expected a Python identifier")
        if source in entries:
            raise ConfigurationError("source_hints.read_coverage", "Expected distinct entries")
        entries.append(source)
    hints["read_coverage"] = entries
    return hints


def _patch_evidence(items, limit):
    patches = []
    for item in items:
        execution, _ = scored_execution(item)
        if execution is None:
            continue
        patch = execution["output"].get("model_patch")
        reference = git_patch_reference(execution)
        if isinstance(patch, str) and reference is not None:
            behavior = trace_observations(execution["output"].get("trace"), "jiuwenswarm").get("behavior")
            patches.append(
                dict(
                    repetition=item["repetition"],
                    patch_empty=not patch.strip(),
                    patch_sha256=reference["sha256"],
                    patch_excerpt=patch[:limit],
                    patch_excerpt_incomplete=len(patch) > limit,
                    resolved=item["scores"].get("resolved"),
                    **({"behavior": behavior} if behavior is not None else {}),
                )
            )
    return dict(scored_patches=patches)


def _editor_actions(events, omitted=0, *, trace_chars):
    event_count = trace_event_count(events) + omitted
    events = [event for event in events if "trace_index" in event or "omitted_events" not in event]
    compact = json.loads(trace_excerpt(events, trace_chars, event_count=event_count, compact_json=False))
    retained = excerpt_events(compact)
    return dict(events=retained, omitted_events=event_count - len(retained))


def _has_bash_call(side):
    counts = side.get("call_counts", {})
    if side.get("call_counts_exact"):
        return counts.get("bash", 0) > 0
    return counts.get("bash", 0) > 0 or any(
        event.get("tool") == "bash" and event.get("phase") == "call"
        for event in excerpt_events(json.loads(side["events"]))
    )


def _has_read_refusal(side):
    behavior = side.get("behavior") or {}
    if "full_read_write_rejections" in behavior:
        return behavior["full_read_write_rejections"] > 0
    return any(
        event.get("tool") == "write_file" and event.get("failure_reason") == FULL_FILE_READ_REQUIRED
        for event in excerpt_events(json.loads(side["events"]))
    )


def _editor_trace(side, trace_chars):
    excerpt = json.loads(side["events"])
    events = excerpt_events(excerpt)
    if isinstance(excerpt, dict):
        omitted = excerpt["omitted_events"]
    else:
        omitted = side.get("omitted_events", 0) if not events else 0
    return dict(
        resolved=side["resolved"],
        patch_empty=side["patch_empty"],
        patch_sha256=side["patch_sha256"],
        termination=side.get("termination"),
        **{key: side[key] for key in _TRACE_FACTS if key in side},
        **_editor_actions(events, omitted, trace_chars=trace_chars),
    )


class SwebenchPatchDebugger(AHEDebugger):
    """Explain official repository patch scores using the public Train observations."""

    implementation_dependencies = (
        AHEDebugger,
        _patch_evidence,
        _editor_actions,
        scored_execution,
        git_patch_reference,
        tool_actions,
        trace_observations,
        trace_excerpt,
        bounded_evidence,
    )
    scoring_examples_key = "patch_path_examples"
    scoring_instructions = PATCH_SCORING_INSTRUCTIONS

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        value = fields(config, {}, required=("evidence",))
        return dict(evidence=_evidence_options(value["evidence"]))

    def __init__(self, evidence):
        self.evidence_options = _evidence_options(evidence)

    def scoring_evidence(self, items):
        return _patch_evidence(items, self.evidence_options["patch_excerpt_chars"])

    def execution_constraints(self, parent):
        return dict(
            target_mode=WORKSPACE_MODE,
            target_tools=list(WORKSPACE_TOOLS),
            out_of_scope={
                "shell, grep, test_execution, anchor_edit": "Unavailable on the frozen Target",
                "file_read_coverage, write_guard": "Owned by the frozen agent-core dependency",
            },
            editor_available_separately=list(WORKSPACE_ACTIONS),
        )

    def debugger_input(self, row, constraints, limit):
        public = {key: value for key, value in row.items() if key != "items"}
        pairs = row.get("trace_pairs", ())
        side_count = sum(name in pair for pair in pairs for name in TRACE_SIDES)
        observations = side_count or len(row["items"])
        # Reserve room for the task, scored patch and other evidence in this request.
        side_budget = max(1, limit // (2 * max(1, observations)))
        public.update(self.editor_execution_evidence(row, trace_chars=side_budget))
        if constraints:
            public["execution_constraints"] = constraints
        exact = json.dumps(public, ensure_ascii=False)
        return exact if len(exact) <= limit else self._bounded_object(public, limit)

    @staticmethod
    def _bounded_object(value, limit):
        # Structured consumers can still inspect a tiny request as a JSON object.
        return bounded_evidence(value, max(2, limit))

    def editor_execution_evidence(self, row, *, trace_chars):
        actions = []
        for item in row["items"]:
            execution, _ = scored_execution(item)
            if execution is not None:
                events = tool_actions(execution["output"].get("trace") or (), "jiuwenswarm")
                actions.append(dict(repetition=item["repetition"], **_editor_actions(events, trace_chars=trace_chars)))
        return dict(scored_actions=actions)

    def editor_rollout(self, row, *, patch_chars, trace_chars):
        patches = []
        for patch in row["scored_patches"]:
            excerpt = patch["patch_excerpt"]
            incomplete = patch["patch_excerpt_incomplete"] or len(excerpt) > patch_chars
            patches.append(
                dict(
                    patch,
                    patch_excerpt=excerpt[:patch_chars],
                    patch_excerpt_incomplete=incomplete,
                )
            )
        return dict(
            score=row["score"], scored_patches=patches, **self.editor_execution_evidence(row, trace_chars=trace_chars)
        )

    def editor_rollouts(self, evidence, limit):
        rows = evidence["rollouts"]
        per_task = max(0, limit) // max(1, len(rows))
        return {
            task: self.editor_rollout(
                row,
                patch_chars=min(self.evidence_options["patch_preview_chars"], per_task),
                trace_chars=min(self.evidence_options["trace_preview_chars"], per_task),
            )
            for task, row in rows.items()
        }

    def editor_summary(self, evidence, limit, *, parent_snapshot_id):
        evidence = dict(evidence)
        report = asdict(DiagnosisReport(parent_snapshot_id, ""))
        # Optimize embeds the parsed summary in the diagnosis envelope.
        limit = max(2, limit - len(json.dumps(report, ensure_ascii=False)) + 2)
        constraints = evidence.pop("execution_constraints", None)
        required = {} if constraints is None else {"execution_constraints": constraints}
        rollouts = self.editor_rollouts(evidence, limit - len(json.dumps(required, ensure_ascii=False)))
        del evidence["rollouts"]
        required["rollouts"] = rollouts
        reports = evidence.pop("agent_debugger_reports", {})
        if reports:
            empty = {task: "" for task in reports}
            reserved = len(json.dumps(dict(required, agent_debugger_reports=empty), ensure_ascii=False))
            note_budget = max(2, 2 * (limit - reserved) // (3 * len(reports)))
            required["agent_debugger_reports"] = {
                task: json.loads(bounded_evidence(note, note_budget)) for task, note in reports.items()
            }
        reserved = json.dumps(required, ensure_ascii=False)
        available = limit - len(reserved) - 2  # Comma and space joining the objects' fields.
        if available < 0:
            return self._bounded_object(dict(required, **evidence), limit)
        if available < 2:
            return reserved
        summary = json.loads(self._bounded_object(evidence, available))
        summary.update(required)
        return json.dumps(summary, ensure_ascii=False)


class SwebenchAHEDebugger(SwebenchPatchDebugger):
    """Feed scored SWE-bench trace pairs into the native AHE diagnosis loop."""

    evolution_bindings = ("policy", "declarations")
    allowed_strategies = ("component_rca", "ahe")
    implementation_dependencies = (SwebenchPatchDebugger, TraceComparisonDiagnose, _editor_trace)
    task_instructions = AHE_TASK_INSTRUCTIONS

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        options = dict(config)
        sources = _source_options(options.pop("source_hints", {}))
        evidence = super().normalize_config({"evidence": options.pop("evidence", None)}, base_dir=base_dir)
        comparison = TraceComparisonDiagnose.normalize_config(
            options, base_dir=base_dir, allowed_strategies=cls.allowed_strategies
        )
        return dict(comparison, **evidence, source_hints=sources)

    def __init__(self, evidence, source_hints=None, **config):
        super().__init__(evidence)
        self.source_hints = _source_options({} if source_hints is None else source_hints)
        self.comparison = TraceComparisonDiagnose(**config, _allowed_strategies=self.allowed_strategies)

    def task_evidence(self, parent, rollout, ctx):
        rows = defaultdict(list)
        budget = json.loads(ctx.config["ahe"])["max_evidence_chars"] // 2
        for pair in self.comparison.paired_evidence(parent, rollout, ctx, task_budget=budget):
            rows[pair["task_id"]].append(pair)
        return rows

    def execution_constraints(self, parent):
        constraints = super().execution_constraints(parent)
        policy = self.comparison.policy
        constraints["editable_components"] = {
            component: list(self.comparison.declarations[component]) for component in policy["editable_components"]
        }
        constraints["readonly_components"] = list(policy["readonly_components"])
        editable = [path for paths in constraints["editable_components"].values() for path in paths]
        if self.source_hints["dsh_bash"] is not None:
            bash = self.source_hints["dsh_bash"]
            constraints["dsh_bash_source_candidates"] = [f"{bash['workspace_root']}/{path}" for path in bash["paths"]]
        if editable and self.source_hints["read_coverage"]:
            readonly = [path for name in policy["readonly_components"] for path in self.comparison.declarations[name]]
            component_scope = ScopeGuard(ScopeSpec(editable, readonly))
            source_entries = []
            for source in self.source_hints["read_coverage"]:
                path, symbol = source["path"], source["symbol"]
                if path in parent.files and component_scope.resolve(path) == FileAccess.EDITABLE:
                    source_entries.append(f"{path}:{symbol}" if symbol else path)
            if source_entries:
                constraints["read_coverage_source_candidates"] = source_entries
        return constraints

    @staticmethod
    def source_hypotheses(row, constraints):
        pairs = row.get("trace_pairs", ())
        if not pairs:
            return []
        hypotheses = []
        bash_sources = constraints.get("dsh_bash_source_candidates")
        if bash_sources and any(_has_bash_call(pair["dsh"]) for pair in pairs):
            hypotheses.append(
                dict(
                    status="verify_reference_if_available",
                    source_entries=bash_sources,
                    check=BASH_SOURCE_CHECK,
                )
            )
        source_entries = constraints.get("read_coverage_source_candidates", ())
        for pair in pairs:
            if source_entries and _has_read_refusal(pair["jiuwenswarm"]):
                hypotheses.append(
                    dict(
                        status="verify_scope",
                        source_entries=source_entries,
                        check=FULL_READ_SOURCE_CHECK,
                        out_of_scope=FULL_READ_SCOPE_LIMIT,
                        repetition=pair["repetition"],
                    )
                )
        return hypotheses

    def debugger_input(self, row, constraints, limit):
        return super().debugger_input(
            dict(row, source_hypotheses=self.source_hypotheses(row, constraints)),
            constraints,
            limit,
        )

    def editor_execution_evidence(self, row, *, trace_chars):
        return dict(
            trace_pairs=[
                dict(
                    repetition=pair["repetition"],
                    **{name: _editor_trace(pair[name], trace_chars) for name in TRACE_SIDES if name in pair},
                )
                for pair in row.get("trace_pairs", ())
            ]
        )

    def editor_rollout(self, row, *, patch_chars, trace_chars):
        rollout = super().editor_rollout(row, patch_chars=patch_chars, trace_chars=trace_chars)
        paired = {pair["repetition"] for pair in rollout["trace_pairs"]}
        for patch in rollout["scored_patches"]:
            if patch["repetition"] in paired:
                # The paired side already carries the same score and behavior.
                patch.pop("resolved", None)
                patch.pop("behavior", None)
        return rollout

    def editor_rollouts(self, evidence, limit):
        rollouts = super().editor_rollouts(evidence, limit)
        reports = evidence.get("agent_debugger_reports", {})
        focused = []
        for task, row in evidence["rollouts"].items():
            if task in reports:
                hypotheses = self.source_hypotheses(row, evidence.get("execution_constraints", {}))
                if hypotheses:
                    rollouts[task]["source_hypotheses"] = hypotheses
                count = sum(name in pair for pair in row.get("trace_pairs", ()) for name in TRACE_SIDES)
                if count:
                    focused.append((task, row, count))
        sides = sum(count for _, _, count in focused)
        if not sides:
            return rollouts
        available = limit - len(json.dumps({"rollouts": rollouts}, ensure_ascii=False))
        # Preserve room for the actual diagnosis and extend focused action excerpts.
        budget = max(0, available // 2)
        preview_chars = self.evidence_options["trace_preview_chars"]
        for task, row, count in focused:
            allowance = budget * count // sides
            sides -= count
            base = {"trace_pairs": rollouts[task]["trace_pairs"]}
            base_length = len(json.dumps(base, ensure_ascii=False))
            trace_chars = preview_chars + allowance // count
            while trace_chars > preview_chars:
                detail = self.editor_execution_evidence(row, trace_chars=trace_chars)
                growth = len(json.dumps(detail, ensure_ascii=False)) - base_length
                if growth <= allowance:
                    rollouts[task].update(detail)
                    budget -= growth
                    break
                # The editor parses compact excerpts before sending its JSON envelope.
                overflow_per_side = (growth - allowance + count - 1) // count
                trace_chars -= overflow_per_side
        return rollouts

    def debugger_tasks(self, rows, limit):
        def reference_win(task):
            return any(
                pair["jiuwenswarm"]["resolved"] == 0 and pair["dsh"]["resolved"] == 1
                for pair in rows[task].get("trace_pairs", ())
            )

        ordered = sorted(rows, key=lambda task: not reference_win(task))
        selected = ordered[:limit]
        # Reserve one successful JiuwenSwarm example to check for regressions.
        if limit > 1 and selected and all(not rows[task]["score"] for task in selected):
            counterexample = next((task for task in ordered[limit:] if rows[task]["score"]), None)
            if counterexample is not None:
                selected[-1] = counterexample
        return selected
