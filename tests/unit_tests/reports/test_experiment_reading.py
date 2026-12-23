# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Readable projections preserve facts and refuse misleading comparisons."""

import hashlib
from pathlib import Path

import pytest

from corsi.contracts.benchmark import f1, metric
from corsi.contracts.models import FileState
from corsi.report import catalog as catalog
from corsi.report.reading import changes, overview, score
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore, build_snapshot
from tests.unit_tests.reports.pair_archive import pair as pair_fixture
from tests.unit_tests.reports.pair_conditions import commit_preparation, score_conditions

__all__ = ["pair_fixture"]


def tree(root):
    return {
        p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in root.rglob("*")
        if p.is_file()
    }


def test_changes_use_archived_snapshots_include_rejected_candidates_and_redact(tmp_path, monkeypatch):
    secret = "readable-artifact-test-secret"
    monkeypatch.setenv("READING_API_KEY", secret)
    store = SnapshotStore(tmp_path / "run", FileRules(lambda _: True, "test"))
    initial = store.save(build_snapshot({"skills/main.md": FileState(b"initial\n")}))
    accepted = store.save(build_snapshot({"skills/main.md": FileState(b"accepted\n")}, parent=initial))
    rejected = store.save(
        build_snapshot(
            {"skills/main.md": FileState(("rejected " + secret + "\n```\n").encode())},
            parent=accepted,
        )
    )
    attempts = [
        dict(
            attempt_id="one",
            status="promoted",
            reason="improved",
            parent=initial.snapshot_id,
            candidate=accepted.snapshot_id,
        ),
        dict(
            attempt_id="two",
            status="rejected_gate",
            reason="no gain",
            parent=accepted.snapshot_id,
            candidate=rejected.snapshot_id,
        ),
    ]
    report = dict(run_id="test", root_id=initial.snapshot_id, selected_version=accepted.snapshot_id)
    before = tree(tmp_path / "run")
    text = changes(tmp_path, report, attempts)
    assert "+accepted" in text and "+rejected" in text and "拒绝，未通过验证" in text
    assert secret not in text and "````diff" in text
    assert text.index("最终选中版本") < text.index("候选 two")
    assert tree(tmp_path / "run") == before
    report["selected_version"] = initial.snapshot_id
    assert "最终仍使用初始版本" in changes(tmp_path, report, attempts)


def finished(final_score):
    return dict(
        run_id="unit",
        complete_read=True,
        reason="attempt_limit",
        status="stopped",
        root_id="root",
        selected_version="v",
        evaluations=[
            dict(
                split="test",
                complete=True,
                coverage=0.75,
                conditions=dict(score_conditions(), require_all_attempted=True),
                snapshot_id="v",
                metrics=dict(correct=final_score),
                valid=3,
                planned=4,
                failure_scored=1,
                denominator=4,
            )
        ],
    )


def test_unknown_usage_terminal_is_not_overridden_by_current_render_stage(pair):
    root, _ = pair
    config = catalog.metadata(root)["experiment"]["config"]
    facts = dict(
        status="stopped",
        reason="budget_exhausted",
        evaluations=[],
        usage=dict(known_tokens=0, known_calls=1, incomplete_usage=1),
    )
    text = overview(config, facts, None, "stopped", [], None, dict(stage="run", outcome="started"))
    assert "用量记录不完整，保护停止" in text
    assert "· 运行中**" not in text


def test_report_uses_metric_label_and_visibility_from_archive():
    label = "Custom score"
    definitions = dict(
        correct=metric(label, "Summary", failure_score=0),
        f1=f1(),
        debug=metric(
            "Debug",
            "Details only",
            failure_score=0,
            format="integer",
            unit="count",
            visibility="detail",
        ),
    )
    final = dict(
        metrics=dict(correct=0.5, f1=0.75, debug=2),
        conditions=dict(primary_metric="correct", metrics=definitions),
    )
    assert score(final) == f"{label}=50.00% / F1=75.00%"
    assert score(final, details=True).endswith(" / Debug=2 count / F1=75.00%")
    assert score(None) == "暂无完整成绩"


def test_finished_count_is_not_answer_accuracy():
    config = dict(
        name="example",
        benchmark=dict(name="musique", scoring="musique_answer_em_f1", counts=dict(train=2, val=2, test=4)),
        loop=dict(max_attempts=0),
    )
    final = dict(
        metrics=dict(correct=0.5, f1=0.75),
        valid=4,
        planned=4,
        failure_scored=0,
        denominator=4,
        conditions=dict(
            primary_metric="correct",
            metrics=dict(
                correct=metric("EM", "context 答案评分，不含支持事实", failure_score=0),
                f1=f1(),
            ),
        ),
    )
    text = overview(config, dict(root_id="v", selected_version="v"), final, "completed", [], None, None)
    assert "正常完成 4/4" in text and "不代表答对" in text and "EM=50.00%" in text
    assert "主指标为 EM" in text and "不含支持事实" in text


@pytest.mark.parametrize(
    "mutation",
    ["none", "model"],
)
def test_pair_uses_real_inputs_and_rejects_unconfirmed_conditions(pair, monkeypatch, mutation):
    baseline, candidate = pair
    reports = {baseline: finished(0.5), candidate: finished(0.75)}
    monkeypatch.setattr(catalog, "target_models", lambda path, _: {("test", "same")})
    monkeypatch.setattr(catalog, "check_archived_root", lambda *_: None)
    if mutation == "shared_baseline":
        reports[baseline].update(mode="frozen_evaluation", reason="evaluation_only")
        reports[candidate]["mode"] = "evolution"
    elif mutation == "model":
        monkeypatch.setattr(catalog, "target_models", lambda path, _: {("test", path.name)})
    elif mutation == "unknown_model":
        monkeypatch.setattr(catalog, "target_models", lambda *_: set())
    elif mutation == "members":
        (candidate / "run").rename(candidate / "prior-run")
        counts = catalog.metadata(candidate)["experiment"]["config"]["benchmark"]["config"]["counts"]
        commit_preparation(candidate, counts, change="members")
    elif mutation == "resources":
        (candidate / "input/source/skills/main/SKILL.md").write_text("different")
    elif mutation == "mode":
        reports[candidate]["mode"] = "frozen_evaluation"
    elif mutation == "incomplete":
        reports[candidate]["reason"] = "budget_exhausted"
    elif mutation == "extra_test":
        reports[candidate]["evaluations"] *= 2
    result = catalog.compare(baseline, candidate, reports)
    assert result["passed"] == (mutation in ("none", "shared_baseline")), result
    if mutation in ("none", "shared_baseline"):
        assert result["delta_percentage_points"] == 25
        assert result["primary_metric"] == "correct" and result["primary_label"] == "Hard"
        assert "单次观察" in result["message"]
    else:
        assert "delta_percentage_points" not in result


def test_catalog_discovers_nested_and_direct_experiments_without_mutating_inputs(pair, tmp_path):
    baseline, candidate = pair
    archive = tmp_path / "history"
    archive.mkdir()
    (archive / "README.md").write_text("legacy notes")
    (tmp_path / "checks.xml").write_text("<testsuites/>")
    before = {p.name: tree(p / "input") for p in pair}
    result = catalog.catalog_index(tmp_path)
    assert result["experiments"] == 2 and result["model_calls"] == 0
    text = (tmp_path / "README.md").read_text()
    assert "JUnit自动测试报告" in text and "legacy" not in text  # links, never infer legacy results
    assert "history/README.md" in text and "未确认可比" in text
    assert (archive / "README.md").read_text() == "legacy notes"
    assert {p.name: tree(p / "input") for p in pair} == before
    (tmp_path / "README.md").write_text("manual overview")
    assert Path(catalog.catalog_index(tmp_path)["readme"]).name == "EXPERIMENTS.md"
    assert (tmp_path / "README.md").read_text() == "manual overview"
    (tmp_path / "EXPERIMENTS.md").write_text("manual second page")
    with pytest.raises(ValueError, match="manually maintained"):
        catalog.catalog_index(tmp_path)


def test_catalog_does_not_follow_symlinks_or_walk_run_data(tmp_path):
    private = tmp_path / "outside"
    private.mkdir()
    root = tmp_path / "catalog"
    root.mkdir()
    (root / "linked").symlink_to(private, target_is_directory=True)
    (root / "run").mkdir()
    (root / "run/private").mkdir()
    paths, unknown = catalog.discover(root)
    assert not paths and not unknown


def test_manual_experiment_homepage_is_preserved(pair):
    from corsi.report.publication import summarize

    baseline, _ = pair
    (baseline / "README.md").write_text("my experiment notes")
    result = summarize(baseline)
    assert Path(result["readme"]).name == "EXPERIMENT.md"
    assert (baseline / "README.md").read_text() == "my experiment notes"
    assert "最终成绩" in (baseline / "EXPERIMENT.md").read_text()
    assert "../EXPERIMENT.md" in (baseline / "reports/summary.md").read_text()
    assert catalog.catalog_index(baseline)["experiments"] == 1
    assert not (baseline.parent / "README.md").exists()
