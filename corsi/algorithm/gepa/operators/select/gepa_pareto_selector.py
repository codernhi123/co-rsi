# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Per-task specialist selection, using the GEPA task frontier."""

import json
import random

from corsi.contracts.interfaces import SelectOperator
from corsi.contracts.models import Selection
from corsi.contracts.validation import InvalidOperatorOutput
from corsi.substrate.configuration import fields


class GEPAParetoSelector(SelectOperator):
    retry_safe = True

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        return fields(config, {})

    @staticmethod
    def select(versions, history, ctx):
        if not versions or any(not v.per_task for v in versions):
            raise InvalidOperatorOutput("GEPA requires per-task validation scores")
        if len({v.conditions_id for v in versions}) != 1:
            raise InvalidOperatorOutput("GEPA requires comparable validation conditions")
        sign = 1 if ctx.config["direction"] == "maximize" else -1
        best = max(range(len(versions)), key=lambda i: sign * versions[i].val_score)
        if json.loads(ctx.config["population"])["candidate_selection_strategy"] == "current_best":
            return Selection(versions[best].snapshot_id)
        front = {}
        for task in versions[0].per_task:
            value = max(sign * v.per_task[task] for v in versions)
            front[task] = {i for i, v in enumerate(versions) if sign * v.per_task[task] == value}
        active = set().union(*front.values())
        order = sorted(active, key=lambda i: (sign * versions[i].val_score, i))
        while True:
            remaining = (i for i in order if i in active)
            removable = next(
                (i for i in remaining if all((owners & active) - {i} for owners in front.values() if i in owners)),
                None,
            )
            if removable is None:
                break
            active.remove(removable)
        weighted = [i for owners in front.values() for i in sorted(owners & active)]
        selected = random.Random(ctx.config["seed"]).choice(weighted) if weighted else best
        return Selection(versions[selected].snapshot_id)
