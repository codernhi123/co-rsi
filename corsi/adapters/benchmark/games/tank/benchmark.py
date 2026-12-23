"""Rank, score and fault metrics for the tank arena."""

import math

from corsi.adapters.benchmark.games.tasks import GameBenchmark
from corsi.contracts.benchmark import AdapterError, metric

from .rules import ROLES, VERSION, configuration

METRIC_SPECS = (
    ("rank", "Final standing in the arena.", "minimize", 5),
    ("score", "Points earned during the match.", "maximize", 0),
    ("faults", "Policy faults during the match.", "minimize", 1),
)


def _metrics():
    metrics = {}
    for role in ROLES:
        for key, description, direction, failure_score in METRIC_SPECS:
            metrics[f"{role}.{key}"] = metric(
                f"{role} {key}",
                description,
                unit=key,
                direction=direction,
                format="number",
                failure_score=failure_score,
            )
    return metrics


METRICS = _metrics()


class Benchmark(GameBenchmark):
    test_players = ROLES
    validation_seeds = (101, 211, 307)
    test_seeds = (1009, 2017, 3011)
    grader_id = VERSION + "-rank-score"
    runtime_id = VERSION + "-node-permission"
    metrics = METRICS

    @staticmethod
    def stage_tools(config):
        from corsi.adapters.target.games.practice import PracticeTool

        return {"practice": PracticeTool()}

    @classmethod
    def resolve_config(cls, config, *, base_dir):
        return cls.normalize_game_config(config, configuration)

    @classmethod
    def prepare(cls, config, context):
        return cls.prepare_configured("tank", VERSION, config, configuration)

    @staticmethod
    def grade(task, result, *, timeout):
        payload = result["payload"]
        if payload.get("complete") is not True or payload.get("rules_version") != VERSION:
            raise AdapterError("Cannot grade incomplete or incompatible match")
        scores = {
            f"{role}.{key}": float(payload["standings"][role][key])
            for role in ROLES
            for key in ("rank", "score", "faults")
        }
        if any(not math.isfinite(value) or value < 0 for value in scores.values()) or any(
            not 1 <= scores.get(f"{role}.rank", -1) <= 4 for role in ROLES
        ):
            raise AdapterError("Invalid tank scores")
        return dict(scores=scores, artifacts=[])
