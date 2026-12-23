"""Rank and survival scoring for the Tetris legacy league."""

from corsi.adapters.benchmark.games.tasks import GameBenchmark
from corsi.contracts.benchmark import AdapterError, metric
from corsi.substrate.configuration import fields

from .rules import LANES, RULES

METRIC_SPECS = (
    ("rank", "rank", "Final standing in the league.", "minimize", 7),
    ("survival_ticks", "survival", "Simulation ticks survived.", "maximize", 0),
)


def _metrics():
    metrics = {}
    for lane in LANES:
        for key, label, description, direction, failure_score in METRIC_SPECS:
            metrics[f"{lane}.{key}"] = metric(
                f"{lane} {label}",
                description,
                unit=key,
                direction=direction,
                format="number",
                failure_score=failure_score,
            )
    return metrics


METRICS = _metrics()


class Benchmark(GameBenchmark):
    test_players = tuple(LANES)
    validation_seeds = (101, 211, 307)
    test_seeds = (1009, 2017, 3011)
    grader_id = "legacy-tetris-rank-survival-v1"
    runtime_id = "legacy-tetris-18000ticks-100ms-v1"
    metrics = METRICS

    @staticmethod
    def stage_tools(config):
        from corsi.adapters.target.games.practice import PracticeTool

        return {"practice": PracticeTool()}

    @classmethod
    def resolve_config(cls, config, *, base_dir):
        return cls.normalize_game_config(config, lambda value: fields(value, {}))

    @classmethod
    def prepare(cls, config, context):
        return cls.prepare_game("tetris", "tetris-legacy-v1", RULES, seed_sets=config.get("seed_sets"))

    @staticmethod
    def grade(task, result, *, timeout):
        payload = result["payload"]
        standings = payload.get("standings") if isinstance(payload, dict) else None
        if result["status"] != "completed" or not isinstance(standings, dict):
            raise AdapterError("Tetris execution has no standings", facts={"status": result["status"]})
        scores = {
            f"{lane}.{key}": float(row[key]) for lane, row in standings.items() for key in ("rank", "survival_ticks")
        }
        return dict(scores=scores, artifacts=[])
