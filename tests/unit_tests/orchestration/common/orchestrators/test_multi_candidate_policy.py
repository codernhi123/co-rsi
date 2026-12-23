# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""The multi-candidate orchestrator screens a full round before requesting Gate reports."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from corsi.contracts.models import OperatorContext
from corsi.contracts.validation import InvalidOperatorOutput
from corsi.kernel.recipe import RecipeError, normalize_recipe
from corsi.orchestration.orchestrator.multi_candidate import MultiCandidateOrchestrator


def test_multi_candidate_screens_each_generated_slot_before_gate():
    candidate_count, failed = 3, "attempt-0-candidate-1"
    rt = Mock()
    rt.operators = SimpleNamespace(
        compares_candidate_values=lambda: False,
        **{name: name for name in ("select", "rollout", "diagnose", "optimize", "filter", "gate")},
    )
    rt.context.return_value = OperatorContext(call_id="batch")
    rt.load_record.return_value = None
    rt.load_state.return_value = None
    rt.save_state.side_effect = lambda *, key, value: value
    failures = {}
    rt.terminal.side_effect = failures.get
    rt.fail.side_effect = failures.__setitem__
    rt.record.side_effect = lambda key, value: value
    rt.gate_reports.return_value = ({}, {})
    rt.result.side_effect = lambda key: {"snapshot_id": key.removesuffix(":optimize")}
    order = []

    def call(operator, *, key, stage_input):
        order.append(operator)
        if operator == "optimize" and stage_input["attempt"] == failed:
            raise InvalidOperatorOutput("invalid candidate delivery")
        return {
            "select": SimpleNamespace(parent_id="root"),
            "filter": SimpleNamespace(accepted=True),
            "gate": SimpleNamespace(accepted=True),
        }.get(operator)

    def checkpoint(label):
        order.append(label)

    rt.call.side_effect = call
    rt.checkpoint.side_effect = checkpoint
    attempts = MultiCandidateOrchestrator.round(
        rt,
        0,
        ["root"],
        [],
        {"candidate_count": candidate_count},
    )
    assert attempts == [f"attempt-0-candidate-{slot}" for slot in range(candidate_count)]
    accepted = [attempt for attempt in attempts if attempt != failed]
    assert failures == ({failed: "invalid candidate delivery"} if failed is not None else {})
    assert order == [
        "select",
        "rollout",
        "diagnose",
        *(["optimize"] * candidate_count),
        "multi_candidate:generated",
        *(["filter"] * len(accepted)),
        *(["gate"] * len(accepted)),
    ]
    assert [call.args[0] for call in rt.gate_reports.call_args_list] == accepted
    rt.evaluate.assert_not_called()


def test_candidate_train_is_opt_in(recipe_config, tmp_path):
    config = recipe_config
    config["orchestrator"].update(use="multi_candidate", config={"candidate_count": 2})
    recipe = normalize_recipe(config, base_dir=tmp_path, components=False)
    assert "candidate_train" not in recipe.config["loop"]

    config["loop"]["candidate_train"] = False
    assert normalize_recipe(config, base_dir=tmp_path, components=False).config == recipe.config

    config["loop"]["candidate_train"] = True
    assert normalize_recipe(config, base_dir=tmp_path, components=False).config["loop"]["candidate_train"] is True

    config["loop"]["candidate_train"] = 1
    with pytest.raises(RecipeError, match="candidate_train.*Expected a boolean"):
        normalize_recipe(config, base_dir=tmp_path, components=False)


def test_resumed_filter_receives_only_siblings_with_saved_acceptance():
    accepted = True
    first, second = "attempt-0-candidate-0", "attempt-0-candidate-1"
    first_snapshot, second_snapshot = "first-snapshot", "second-snapshot"
    runtime = Mock()
    runtime.operators = SimpleNamespace(
        compares_candidate_values=lambda: True,
        **{stage: stage for stage in ("select", "rollout", "diagnose", "optimize", "filter", "gate")},
    )
    runtime.context.return_value = OperatorContext(call_id="attempt-0")
    runtime.load_state.return_value = None
    runtime.save_state.side_effect = lambda *, key, value: value
    runtime.record.side_effect = lambda key, value: value
    runtime.terminal.side_effect = {first: {"status": "rejected_gate" if accepted else "rejected_filter"}}.get
    runtime.load_record.side_effect = {f"{first}:filter": {"status": "completed"}}.get
    runtime.result.side_effect = {
        f"{first}:optimize": {"snapshot_id": first_snapshot},
        f"{first}:filter": SimpleNamespace(accepted=accepted),
        f"{second}:optimize": {"snapshot_id": second_snapshot},
    }.__getitem__

    def call(operator, *, key, stage_input):
        if operator == "select":
            return SimpleNamespace(parent_id="root")
        if operator == "filter":
            assert key == f"{second}:filter"
            assert stage_input["mutation"]["snapshot_id"] == second_snapshot
            assert stage_input["screened_siblings"] == ((first_snapshot,) if accepted else ())
            return SimpleNamespace(accepted=False, reason="fixture rejection")
        assert operator in {"rollout", "diagnose"} or key == f"{second}:optimize"

    runtime.call.side_effect = call
    MultiCandidateOrchestrator.round(runtime, 0, ["root"], [], {"candidate_count": 2})
    assert [call.kwargs["key"] for call in runtime.call.call_args_list if call.args == ("filter",)] == [
        f"{second}:filter",
    ]
    runtime.finish_attempt.assert_called_once_with(
        second,
        "rejected_filter",
        "fixture rejection",
        parent="root",
        candidate=second_snapshot,
    )
    runtime.gate_reports.assert_not_called()
