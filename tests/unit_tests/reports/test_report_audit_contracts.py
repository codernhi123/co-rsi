# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Consolidated report completion publication, fixed usage metering, and pair audit contracts."""

from copy import deepcopy
from types import SimpleNamespace

import pytest

from corsi.contracts.models import FileState
from corsi.report import comparison as comparison
from corsi.report import usage
from tests.unit_tests.reports.pair_conditions import (
    config,
    finished,
    prepared,
    transfer_fixture,
)


def test_method_publication_uses_selected_test_report():
    reason = "epoch_limit"
    from corsi.report.publication import _final, _state

    report = dict(reason=reason, selected_version="selected", complete_read=True)
    cfg = dict(orchestrator=dict(use="population"))
    report.update(
        evaluations=[
            dict(
                split="test",
                snapshot_id="selected",
                complete=True,
                coverage=1,
                metrics=dict(correct=1),
            )
        ]
    )
    assert _final(report, cfg)["metrics"]["correct"] == 1
    assert "提前" not in _state(report, None, cfg)


@pytest.mark.unit
def test_explanation_uses_declaration_and_actual_grading_metering():
    policy, ledger_mode, explained = dict(mode="none", no_model=True), "none", 1
    grade = dict(
        context=dict(purpose="grading_usage"), metering=ledger_mode, usage=dict(complete=False), call_count=None
    )
    target = dict(grade, context=dict(purpose="target_usage"), metering="external")
    pairwise = dict(grade, context=dict(purpose="pairwise_usage"))
    raw = dict(incomplete_usage=3, unknown_call_counts=3, incomplete_cost=3, unmetered=1)
    facts = [grade, target, pairwise]
    before = deepcopy((facts, raw))
    assert usage.explain(raw, facts, policy) == dict(
        deterministic_grading_records=explained,
        incomplete_usage=3 - explained,
        unknown_call_counts=3 - explained,
        incomplete_cost=3 - explained,
    )
    assert (facts, raw) == before


@pytest.mark.unit
def test_shadowed_grading_aggregate_does_not_hide_unknown_target_usage():
    grade = dict(
        context=dict(purpose="grading_usage", task_id="one"),
        metering="none",
        usage=dict(complete=False),
        call_count=None,
        scope_id="judge",
    )
    target = dict(grade, context=dict(purpose="target_usage"), metering="external")
    facts = [dict(grade, granularity="detail"), dict(grade, granularity="aggregate"), target]
    raw = dict(incomplete_usage=2, unknown_call_counts=2, incomplete_cost=2)
    assert usage.explain(raw, facts, dict(mode="none", no_model=True)) == dict(
        deterministic_grading_records=1,
        incomplete_usage=1,
        unknown_call_counts=1,
        incomplete_cost=1,
    )


def report_fixture(reports):
    def final_report(root, required):
        report = reports.get(root)
        assert report is not None, f"No report fixture for {root}"
        return report

    return final_report


@pytest.mark.unit
@pytest.mark.parametrize("identity", ["same", "different_model"])
def test_complete_pair_checks_recorded_actual_model_identity(tmp_path, monkeypatch, identity):
    from corsi.application import verify_experiment_pair as tool

    left, right = config(), config(attempts=1)
    baseline, candidate = (
        prepared(tmp_path / "baseline", left),
        prepared(tmp_path / "candidate", right),
    )
    reports = {baseline: finished(frozen=True), candidate: finished(0.75)}
    monkeypatch.setattr(tool, "final_report", report_fixture(reports))

    def models(root, report):
        if root == candidate:
            return {
                "same": {("provider", "same")},
                "different_model": {("provider", "other")},
                "different_provider": {("other", "same")},
                "missing": set(),
                "multiple": {("provider", "same"), ("provider", "other")},
            }[identity]
        return {("provider", "same")}

    monkeypatch.setattr(comparison, "actual_target_models", models)

    def archived(root, _):
        files = comparison.tree(root.parent / "input/source")
        return SimpleNamespace(
            files={path: FileState(content, executable) for path, (content, executable) in files.items()}
        )

    monkeypatch.setattr(tool, "snapshot", archived)
    if identity == "same":
        proof = tool.verify(baseline, candidate, require_complete=True)
        assert proof["actual_model_verified"] and proof["comparison_ready"]
        assert proof["target_model"] == dict(provider="provider", model="same")
    else:
        reason = "missing or nonunique" if identity == "missing" else "provider/model differs"
        with pytest.raises(ValueError, match=reason):
            tool.verify(baseline, candidate, require_complete=True)


@pytest.mark.unit
def test_frozen_pair_checks_source_actual_model_too(tmp_path, monkeypatch):
    from corsi.application import verify_experiment_pair as tool

    baseline, candidate, _, right, source_report, _ = transfer_fixture(tmp_path, monkeypatch)
    source_report["model"] = "other source model"
    reports = {baseline: finished(frozen=True), candidate: finished(0.75, frozen=True)}
    monkeypatch.setattr(tool, "final_report", report_fixture(reports))
    monkeypatch.setattr(tool, "read_report", lambda _: source_report)
    monkeypatch.setattr(comparison, "actual_target_models", lambda root, report: {("provider", report["model"])})
    with pytest.raises(ValueError, match="provider/model"):
        tool.verify(baseline, candidate, source_run=tmp_path / "source/run", require_complete=True)
