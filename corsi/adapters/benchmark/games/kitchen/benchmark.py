"""Formal kitchen team and shared-policy evaluation."""

import math

from corsi.adapters.benchmark.games.tasks import GameBenchmark
from corsi.contracts.benchmark import metric

from .rules import ROLES, SHIFT_TICKS, VERSION, configuration

METRIC_SPECS = (
    ("score", "maximize"),
    ("completion", "maximize"),
    ("faults", "minimize"),
)


def _metrics():
    metrics = {}
    for role in (*ROLES, "team"):
        for key, direction in METRIC_SPECS:
            metrics[f"{role}.{key}"] = metric(
                f"{role} {key}",
                f"Kitchen shift {key} for {role}.",
                unit=key,
                format="number",
                direction=direction,
                failure_score=4.0 if key == "faults" else 0.0,
            )
    return metrics


METRICS = _metrics()


class Benchmark(GameBenchmark):
    variant = "team"
    test_players = ROLES
    retry_safe = True
    grading_timeout = 10
    grader_id, runtime_id = VERSION + "-team-completion", VERSION + "-node-permission-fixed-seeds"
    metrics = METRICS

    @staticmethod
    def stage_tools(config):
        from .tools import KitchenPracticeTool

        return {"practice": KitchenPracticeTool()}

    @classmethod
    def resolve_config(cls, config, *, base_dir):
        return cls.normalize_game_config(config, configuration)

    @classmethod
    def prepare(cls, config, context):
        prepared = cls.prepare_configured("kitchen", VERSION, config, configuration)
        for task in prepared["tasks"]:
            task["public_input"]["lineup"] = cls.variant
        return prepared

    def grade(self, task, output, *, timeout):
        result = output["payload"]
        if result.get("complete") is not True or result["rules_version"] != VERSION:
            raise ValueError("Cannot grade incomplete or incompatible match")
        if result.get("reason") != "shift_complete" or result.get("duration_ticks") != SHIFT_TICKS:
            raise ValueError("Practice fragments cannot be formally scored")
        if task is None or "lineup" not in task.public_input:
            raise ValueError("Formal Kitchen tasks require an explicit lineup")
        if "lineup" not in result:
            raise ValueError("Formal Kitchen results require an explicit lineup")
        if task.public_input["lineup"] != self.variant or result["lineup"] != self.variant:
            raise ValueError("Cannot grade a different Kitchen lineup")
        scores = {
            role + "." + key: float(result["standings"][role][key])
            for role in ROLES
            for key in ("score", "completion", "faults")
        }
        scores.update(
            {
                "team.score": scores.get(f"{ROLES[0]}.score"),
                "team.completion": scores.get(f"{ROLES[0]}.completion"),
                "team.faults": sum(scores.get(f"{r}.faults", 0.0) for r in ROLES),
            }
        )
        if any(not math.isfinite(v) or v < 0 for v in scores.values()):
            raise ValueError("Invalid team scores")
        return dict(scores=scores, artifacts=[])


class SelfPlayBenchmark(Benchmark):
    variant = "self-play"
    test_players = ()  # Four identical policies already cover every seat in the same game.
    grader_id = "local-kitchen-v2-selfplay-zero-fault-score"
    runtime_id = "local-kitchen-v2-selfplay-four-identical-policies"

    @classmethod
    def prepare(cls, config, context):
        value = super().prepare(config, context)
        for task in value["tasks"]:
            task["task_id"] = task["task_id"].replace("kitchen-", "kitchen-selfplay-", 1)
            task["content_id"] = f"{cls.runtime_id}-{task['split']}-{task['public_input']['seed']}"
        return value

    def grade(self, task, output, *, timeout):
        scores = super().grade(task, output, timeout=timeout)["scores"]
        # A crashed chef cannot buy a promotion with a partial team score.
        if scores["team.faults"]:
            scores = {key: (value if key.endswith(".faults") else 0.0) for key, value in scores.items()}
        return dict(scores=scores, artifacts=[])
