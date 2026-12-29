"""Validate both published recipes via the offline planner."""

import pytest

from corsi.application.experiment import plan_experiment
from tests.support.paths import PROJECT


@pytest.mark.parametrize(
    ("name", "sizes", "attempts", "full"),
    [
        ("mbpp", (371, 90, 500), 47, False),
        ("mbpp", (371, 90, 500), 47, True),
        ("gpqa", (199, 50, 198), 25, False),
        ("gpqa", (199, 50, 198), 25, True),
    ],
)
def test_skill_profiles(name, sizes, attempts, full, tmp_path):
    cfg = PROJECT / f"examples/{name}/liteagent{'-full' if full else ''}.yaml"
    plan = plan_experiment(cfg, tmp_path / "run", operation="run")
    baseline = plan_experiment(cfg, tmp_path / "baseline", operation="evaluate")
    recipe = plan["recipe"]
    data = plan["profile"]["dataset_plan"]
    assert data == baseline["profile"]["dataset_plan"] and data["data"]["files"]
    assert baseline["recipe"]["worker"] is None
    assert recipe["scope"]["editable"] == ["skills/main/SKILL.md"]
    assert recipe["loop"]["max_attempts"] == (attempts if full else 1)
    if full:
        assert recipe["loop"].get("total_timeout") is None
        assert plan["resolved"]["config"].get("audit_initial_version") is not False
    expected = sizes if full else (8, 4, 4)
    assert data["options"]["counts"] == dict(zip(("train", "val", "test"), expected, strict=True))
    assert recipe["loop"]["stage_timeout"] >= recipe["evaluation"]["total_timeout"] >= max(expected) * 420
