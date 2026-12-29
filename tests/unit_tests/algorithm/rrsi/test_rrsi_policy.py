# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""RRSI decisions use measured costs, accepted trajectories and explicit units."""

import json
from unittest.mock import Mock

import pytest

from corsi.algorithm.rrsi import orchestrator
from corsi.algorithm.rrsi.config import normalize_search
from corsi.algorithm.rrsi.operators._rrsi import directives, edit_budget, validate_edits
from corsi.algorithm.rrsi.operators.gate.rrsi_gate import RRSIGate
from corsi.contracts.models import OperatorContext
from corsi.contracts.validation import InvalidEvaluationResult
from tests.unit_tests.algorithm.rrsi.policy_cases import config, report


@pytest.mark.parametrize("mode", ["measured", "condition-change"])
def test_calibration_uses_frozen_conditions_before_dispatching_candidates(mode):
    runtime = Mock()
    runtime.config = {"primary_metric": "score"}
    runtime.max_attempts = 2
    runtime.import_round.return_value = (0, None)
    runtime.rounds.return_value = (0,)
    runtime.load_record.return_value = None
    runtime.stop_reason.return_value = "budget_exhausted"
    settings = config()
    settings.update(noise_band=0.125 if mode == "declared" else None, calibration_repeats=3, calibration_z=2)
    baseline = report(metrics=dict(score=0.5, tokens=100))
    baseline["conditions"]["metrics"]["score"] = {"direction": "maximize"}
    first, second = (dict(baseline, metrics=dict(score=score, tokens=100)) for score in (0.25, 0.75))
    if mode == "condition-change":
        second["conditions"] = dict(baseline["conditions"], grader="different")
    runtime.evaluate.side_effect = [first, second]
    if mode in {"measured", "condition-change"}:
        runtime.stop_reason.side_effect = [None, None, "budget_exhausted", "budget_exhausted"]
    elif mode == "budget":
        runtime.stop_reason.side_effect = [None, "budget_exhausted", "budget_exhausted"]

    if mode == "condition-change":
        with pytest.raises(InvalidEvaluationResult, match="Noise calibration conditions changed"):
            orchestrator.run_rrsi(runtime, "fixed-root", baseline, settings)
        runtime.finish_selected.assert_not_called()
        runtime.record.assert_not_called()
    else:
        orchestrator.run_rrsi(runtime, "fixed-root", baseline, settings)
        assert runtime.finish_selected.call_args.args == (
            "budget_exhausted",
            ["fixed-root"],
            "fixed-root",
        )
        calibration = runtime.finish_selected.call_args.kwargs["search"]["calibration"]
        if mode == "budget":
            assert calibration is None
            runtime.record.assert_not_called()
        elif mode == "declared":
            assert calibration == dict(
                method="declared",
                delta=0.125,
                note=settings["noise_note"],
                evaluation_ids=["baseline"],
            )
            runtime.record.assert_called_once_with("rrsi:calibration", calibration)
        else:
            assert calibration == dict(
                method="repeated_base_evaluations",
                delta=pytest.approx(2**0.5 / 2),
                scores=[0.5, 0.25, 0.75],
                z=2,
                evaluation_ids=["baseline", "rrsi:calibration-1", "rrsi:calibration-2"],
            )
            runtime.record.assert_called_once_with("rrsi:calibration", calibration)

    repeats = {"declared": 0, "budget": 1}.get(mode, 2)
    assert [call.args for call in runtime.evaluate.call_args_list] == [
        (f"rrsi:calibration-{index}", "fixed-root", "val") for index in range(1, repeats + 1)
    ]
    runtime.start.assert_not_called()
    runtime.call.assert_not_called()


def test_official_round_schedule_and_independent_edit_validation():
    assert [edit_budget(t, 4, 1, 4) for t in range(4)] == [4, 4, 3, 2]
    assert edit_budget(0, 1, 1, 4) == 4
    feedback = dict(edit_budget=1, components={"prompt": ["prompts/**"]}, untried=["prompt"])
    e = dict(
        component="prompt",
        hypothesis="a single general instruction",
        operation=dict(op="replace", path="prompts/system.md", old_text="a", new_text="b"),
    )
    assert validate_edits([e], feedback) == [e]
    with pytest.raises(ValueError, match="budget"):
        validate_edits([e, e], feedback)
    with pytest.raises(ValueError, match="Unknown"):
        validate_edits([dict(e, component="skill")], feedback)


@pytest.mark.parametrize(
    "override",
    [
        {"noise_band": float("nan")},
        {"components": {"prompt": ["../secret"]}},
    ],
)
def test_bad_policy_configuration_fails_before_calls(override):
    raw = dict(algorithm="rrsi", feedback_scope="val_aggregates")
    raw.update(override)
    with pytest.raises(ValueError):
        normalize_search(raw, 8)


def test_exploration_and_pruning_use_measured_evidence_only():
    c = config(stall_window=1, components={"prompt": ["prompts/**"], "skill": ["skills/**"]})
    edits = [
        dict(round=0, component="prompt", delta_score=0, won=False),
        dict(round=0, component="skill", delta_score=None, won=False),
    ]
    d = directives(1, 4, [0.8, 0.8], edits, 0.02, c)
    assert d["stalled"] and d["untried"] == ["skill"] and d["prune"] == ["prompt"]
    assert d["winning_components"] == []


def test_round_context_and_final_incumbent_use_only_completed_round_results(monkeypatch):
    reject_all = False
    runtime = Mock()
    runtime.config = {"primary_metric": "score"}
    runtime.max_attempts = 2
    runtime.import_round.return_value = (0, None)
    runtime.rounds.return_value = (0, 1)
    runtime.stop_reason.return_value = None
    records, terminals, feedback = {}, {}, {}
    runtime.record.side_effect = lambda key, value: records.setdefault(key, value)
    runtime.load_record.side_effect = records.get
    runtime.terminal.side_effect = terminals.get

    def terminal(attempt, status, reason, parent, candidate):
        terminals[attempt] = dict(
            status=status,
            reason=reason,
            parent={"snapshot_id": parent},
            candidate={"snapshot_id": candidate},
        )

    runtime.finish_attempt.side_effect = terminal

    def promote(attempt, parent, candidate, decision, reports, *, accept):
        assert accept
        terminal(attempt, "promoted", "selected", parent, candidate)

    runtime.conclude_gate.side_effect = promote
    edit = dict(
        component="prompt",
        hypothesis="reuse a check",
        operation=dict(op="replace", path="prompts/system.md", old_text="a", new_text="b"),
    )
    scores = ((0.7, 0), (0.6, 100), (0.795, 70), (0.79, 110))

    def reported(score, tokens):
        measured = report(metrics=dict(score=score, tokens=tokens))
        measured["conditions"]["metrics"]["score"] = {"direction": "maximize"}
        return measured

    baseline = reported(0.5, 100)
    evaluations = {
        "baseline": baseline,
        **{f"attempt-{index}:candidate-val": reported(*score) for index, score in enumerate(scores)},
    }
    runtime.evaluation_report.side_effect = evaluations.__getitem__

    def artifact(key, name, **kwargs):
        attempt = key.split(":")[0]
        parent = terminals[attempt]["parent"]["snapshot_id"] if reject_all else "unused"
        if name == "mutation-metadata":
            return dict(schema="corsi.rrsi.proposal.v1", parent_id=parent, edits=[edit])
        assert name == "filter-metadata"
        return dict(
            schema="corsi.rrsi.screen.v1",
            parent_id=parent,
            candidate_id=f"child-{attempt}",
            accepted=not reject_all,
            components=[] if reject_all else ["prompt"],
            reason="critic rejected",
            reason_truncated=False,
        )

    runtime.artifact.side_effect = artifact

    def attempt(_runtime, key, parent, history, context, parent_evaluation):
        feedback[key] = json.loads(context["rrsi_feedback"])
        candidate = f"child-{key}"
        if reject_all:
            runtime.finish_attempt(key, "rejected_filter", "critic rejected", parent, candidate)
            return None
        return dict(status="promoted", reason="eligible", parent=parent, candidate=candidate)

    # The real pipeline covers Worker artifacts and scoring. Supply inputs to the round policy.
    monkeypatch.setattr(orchestrator, "_attempt", attempt)
    orchestrator.run_rrsi(runtime, "root", baseline, config(w_s=0, w_c=1, stall_window=1))

    reason, versions, selected = runtime.finish_selected.call_args.args
    search = runtime.finish_selected.call_args.kwargs["search"]
    runtime.rounds.assert_called_once_with("rrsi", 0)
    assert reason == "attempt_limit" and search["completed_rounds"] == 2
    if reject_all:
        assert list(terminals) == [f"attempt-{index}" for index in range(4)]
        assert [event["status"] for event in terminals.values()] == ["rejected_filter"] * 4
        assert versions == ["root"] and selected == "root"
        assert search["trajectory"] == [0.5, 0.5, 0.5]
        first, second = (feedback[f"attempt-{index}"] for index in (2, 3))
        assert (first["candidate_slot"], second["candidate_slot"]) == (0, 1)
        assert first["recent_edits"] == second["recent_edits"]
        assert [row["attempt_id"] for row in second["recent_edits"]] == ["attempt-0", "attempt-1"]
        assert all(row["rejection"]["reason"] == "critic rejected" for row in second["recent_edits"])
    else:
        assert selected == "child-attempt-2"
        assert versions == ["root", "child-attempt-1", selected]
        assert search["trajectory"] == [0.5, 0.6, 0.795]
        assert search["incumbent_measurement"]["cost"] == 70
        assert [event["status"] for event in terminals.values()] == [
            "rejected_gate",
            "promoted",
            "promoted",
            "rejected_gate",
        ]


def test_novelty_is_unique_and_never_awarded_again_after_a_winner():
    c = config(w_s=0, w_c=1, w_n=1, components={"skill": ["skills/**"]}, structural_components=["skill"])
    parent = report(snapshot_id="parent")
    candidate = report(snapshot_id="candidate")
    screen = dict(
        schema="corsi.rrsi.screen.v1",
        parent_id="parent",
        candidate_id="candidate",
        components=["skill"],
    )
    state = dict(config=c, incumbent_id="parent", best_score=0.8, delta=0.02, winning_components=[])

    def decide():
        ctx = OperatorContext(
            call_id="test",
            config=dict(
                primary_metric="score",
                direction="maximize",
                rrsi_state=json.dumps(state),
                filter_metadata=json.dumps(screen),
            ),
        )
        return RRSIGate().decide(candidate, parent, ctx)

    assert decide().accepted
    state["winning_components"] = ["skill"]
    assert not decide().accepted


def test_two_failed_diagnoses_stop_at_attempt_limit():
    from types import SimpleNamespace

    from corsi.adapters.worker.response import checked_response
    from corsi.algorithm.rrsi.orchestrator import RRSIOrchestrator

    class RecordingRuntime:
        max_attempts = 1
        config = {"primary_metric": "score"}
        _operators = {
            "select": "select",
            "rollout": "rollout",
            "diagnose": "diagnose",
            "optimize": "optimize",
            "filter": "filter",
            "gate": "gate",
        }

        def __init__(self):
            self.calls = []
            self.started = []
            self.terminals = {}
            self.records = {}

        def evaluate(self, key, snapshot, split):
            assert (key, snapshot, split) == ("baseline", "root", "val")
            measurement = report()
            measurement["conditions"]["metrics"]["score"] = {"direction": "maximize"}
            return measurement

        def import_round(self, method):
            assert method == "rrsi"
            return 0, None

        def rounds(self, method, start):
            assert (method, start) == ("rrsi", 0)
            return (0,)

        def load_record(self, key):
            return self.records.get(key)

        def record(self, key, value):
            self.records[key] = value
            return value

        def stop_reason(self):
            return None

        def start(self, attempt, *, round_number):
            self.started.append((attempt, round_number))

        def context(self, attempt):
            return OperatorContext(call_id=attempt)

        def versions(self, versions):
            return versions

        def operator_spec(self, slot):
            return self._operators[slot]

        def view(self, snapshot_id):
            return SimpleNamespace(snapshot_id=snapshot_id, files={})

        def compute(self, key, operator, *, request, target_snapshot_id=None, slot=None, role=None, config_override=None):
            del target_snapshot_id, slot, role, config_override
            self.calls.append((operator, key))
            if operator == "select":
                return SimpleNamespace(parent_id=request.versions[0])
            if operator == "rollout":
                return SimpleNamespace(parent_id=request.parent_id)
            assert operator == "diagnose"
            assert request.rollout == {"split": "train", "snapshot_id": "root"}
            return checked_response(dict(output="{}", agent_usage={"complete": False}))

        def rollout(self, key, snapshot_id, *, plan=None, attempt=None):
            del plan, attempt
            self.calls.append(("rollout", key))
            return SimpleNamespace(report={"split": "train", "snapshot_id": snapshot_id})

        def fail(self, attempt, reason):
            self.terminals[attempt] = dict(status="failed", reason=reason)

        def terminal(self, attempt):
            return self.terminals.get(attempt)

        def checkpoint(self, _):
            pass

        def commit_round(self, method, index, state, versions):
            assert (method, index, state["next_attempt"], versions) == ("rrsi", 0, 2, ["root"])

        def finish_selected(self, reason, versions, selected, **details):
            return reason, versions, selected

    runtime = RecordingRuntime()
    result = RRSIOrchestrator().run(SimpleNamespace(runtime=runtime, root="root", config=config()))
    assert result == ("attempt_limit", ["root"], "root")
    assert runtime.started == [("attempt-0", 1), ("attempt-1", 1)]
    assert runtime.calls == [
        (stage, key)
        for index in range(2)
        for stage, key in (
            ("select", f"attempt-{index}:select"),
            ("rollout", f"attempt-{index}:rollout:plan"),
            ("rollout", f"attempt-{index}:train"),
            ("diagnose", f"attempt-{index}:diagnose"),
        )
    ]
    assert list(runtime.terminals) == ["attempt-0", "attempt-1"]
    assert all(
        event["status"] == "failed" and "usage incomplete" in event["reason"] for event in runtime.terminals.values()
    )


def test_prepare_rejects_operators_without_rrsi_evidence_protocol(tmp_path):
    stage = "optimize"
    binding = dict(
        use="targeted_component_mutator",
        config=dict(objective="fixture", components={"prompt": ["prompts/system.md"]}),
    )
    protocol = "proposal"
    from corsi.algorithm.rrsi.orchestrator import prepare
    from corsi.kernel.recipe import normalize_recipe
    from tests.unit_tests.algorithm.rrsi.rrsi_recipe import recipe

    value = recipe(tmp_path)
    value["orchestrator"]["operators"][stage] = binding
    flow = normalize_recipe(value, base_dir=tmp_path, components=False).config["orchestrator"]
    with pytest.raises(ValueError, match="declaring corsi.rrsi." + protocol):
        prepare(flow["config"], operators=flow["operators"])
    assert not (tmp_path / "worker.jsonl").exists()
