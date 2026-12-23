# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Shared test components for experience operator fixtures."""

import json
from pathlib import Path


class HistoryMutator:
    def __init__(self, log):
        self.log = log

    def optimize(self, candidate, diagnosis, ctx):
        with Path(self.log).open("a") as stream:
            stream.write(json.dumps(list(ctx.experiences)) + "\n")
        candidate.write_bytes("new.py", f"# {ctx.call_id}\n".encode())


class RejectGate:
    def decide(self, child, parent, ctx):
        from corsi.contracts.models import Decision

        return Decision(False, "Controlled rejection; private diagnostics must not be exposed")


def make(
    tmp_path,
    mode="facts",
    response="本轮调整新增文件，但评分未提升，下一轮需选择更有效的机制。",
    *,
    max_attempts=2,
):
    from tests.support.operator_pipeline import make_kernel, spec

    kernel, root = make_kernel(tmp_path, max_attempts=max_attempts)
    kernel.operators["optimize"] = spec(__name__, "HistoryMutator", log=str(tmp_path / "history-input.jsonl"))
    kernel.operators["gate"] = spec(__name__, "RejectGate")
    operator = spec(
        "corsi.orchestration.experience.summary",
        "FactsOnlyExperience" if mode == "facts" else "ModelExperience",
    )
    model = (
        None
        if mode == "facts"
        else dict(
            client=spec(
                "tests.support.operator_pipeline",
                "OfflineModel",
                log=str(tmp_path / "summary-model.jsonl"),
                response=response,
                failures=0,
            ),
            provider="offline",
            model_name="offline",
        )
    )
    kernel.experience = dict(operator=operator, model=model, timeout=20)
    kernel.config["experience"] = kernel.experience
    return kernel, root
