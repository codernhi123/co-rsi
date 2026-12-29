"""Metric names stay stable as a role's baseline becomes a retained-score curve."""

import pytest

from corsi.application.meta_agent import observation


@pytest.mark.parametrize("metric", ["agent.score"])
def test_short_and_qualified_metric_survive_curve_initialization(metric, monkeypatch):
    monkeypatch.setattr(observation, "candidates", lambda *args, **kwargs: {})
    config = dict(orchestrator=dict(use="default"))
    view = dict(evaluations=[dict(evaluation_id="baseline", metrics={"agent.score": 1})])
    baseline = observation.project_scores(view, None, config, metric, [])
    assert baseline == [dict(round=0, score=1)]
    view["group_series"] = [dict(id="agent", metric="score", points=[dict(round=0, score=1), dict(round=1, score=2)])]
    assert observation.project_scores(view, None, config, metric, []) == [
        dict(round=0, score=1),
        dict(round=1, score=2),
    ]


def test_shared_metric_requires_explicit_role():
    curves = [
        dict(id=role, metric="score", points=[dict(round=0, score=value)])
        for role, value in (("agent", 1), ("critic", 2))
    ]
    with pytest.raises(ValueError, match="Ambiguous"):
        observation.curve_scores(curves, "score")
    assert observation.curve_scores(curves, "critic.score") == [dict(round=0, score=2)]
    with pytest.raises(ValueError, match="Ambiguous"):
        observation.metric_key({"agent.score": 1, "critic.score": 2}, "score")


@pytest.mark.parametrize("curves", [[dict(id="agent", metric="score", points=[])]])
def test_unknown_metric_is_rejected_after_baseline(curves, monkeypatch):
    monkeypatch.setattr(observation, "candidates", lambda *args, **kwargs: {})
    view = dict(evaluations=[dict(evaluation_id="baseline", metrics=dict(score=1))], group_series=curves)
    with pytest.raises(ValueError, match="Unknown"):
        observation.project_scores(view, None, dict(orchestrator=dict(use="default")), "misspelled", [])
