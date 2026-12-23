"""Balanced faction win-rate scoring for the native Werewolf arena."""

from corsi.adapters.benchmark.games.tasks import GameBenchmark
from corsi.contracts.benchmark import AdapterError, metric
from corsi.substrate.configuration import fields, integer

from .context.game.game import LANES

METRICS = {
    f"{lane['id']}.balanced_win_rate": metric(
        f"{lane['id']} win rate",
        "Balanced win rate across the two factions.",
        failure_score=0,
        unit="rate",
    )
    for lane in LANES
}


class Benchmark(GameBenchmark):
    test_players = tuple(lane["id"] for lane in LANES)
    grader_id = "werewolf-balanced-v2"
    runtime_id = "werewolf-six-guard-official-codex-v3"
    metrics = METRICS

    @classmethod
    def resolve_config(cls, config, *, base_dir):
        config = dict(config)
        overrides = config.pop("seed_sets", None)
        value = fields(config, dict(cohorts=4))
        integer(value["cohorts"], "cohorts", 1)
        if overrides is not None:
            value["seed_sets"] = cls.cohort_seeds(value["cohorts"], overrides)
        return value

    @classmethod
    def cohort_seeds(cls, cohorts, overrides=None):
        defaults = dict(train=[17], val=list(range(101, 101 + cohorts)), test=list(range(1009, 1009 + cohorts)))
        if overrides is not None:
            if not isinstance(overrides, dict):
                raise ValueError("seed_sets supports only train, val and test")
            defaults.update(overrides)
        return cls.seed_sets(defaults)

    @classmethod
    def prepare(cls, config, context):
        cohorts = config.get("cohorts", 4)
        seeds = config.get("seed_sets") or cls.cohort_seeds(cohorts)
        prepared = cls.prepare_game("werewolf", "werewolf-v2", {}, seed_sets=seeds, shuffle_test_players=False)
        for task in prepared["tasks"]:
            task["public_input"]["cohort"] = 0
        prepared["conditions"]["execution"] = dict(cohorts=cohorts)
        return prepared

    @staticmethod
    def grade(task, result, *, timeout):
        payload = result["payload"]
        if payload.get("evaluation_kind") == "development":
            raise AdapterError("Formal Benchmark requires a complete formal game")
        return dict(scores=payload["metrics"], artifacts=[])


class DevelopmentBenchmark(Benchmark):
    """Score the bounded development proxy."""

    grader_id = "werewolf-development-proxy-v1"
    metrics = {
        f"{lane['id']}.development_score": metric(
            f"{lane['id']} development score",
            "Early faction survival proxy.",
            unit="score",
            format="number",
            failure_score=0,
        )
        for lane in LANES
    }

    @staticmethod
    def grade(task, result, *, timeout):
        payload = result["payload"]
        if (
            task.public_input.get("evaluation_purpose") != "development"
            or payload.get("evaluation_kind") != "development"
        ):
            raise AdapterError("Development Benchmark accepts only bounded self-tests")
        return dict(scores=payload["development_metrics"], artifacts=[])
