# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Execute the selected Skill with a real, task-local simulator."""

import json
import time
from pathlib import Path

from corsi.agents.alfworld import SKILL
from corsi.agents.alfworld.process import session
from corsi.agents.liteagent.runner import LiteAgentAdapter
from corsi.substrate.metering.external_usage import UsageStats
from corsi.substrate.process.supervision import ExecutionUncertain


class ALFWorldAdapter(LiteAgentAdapter):
    name = "alfworld"

    async def run_host(self, materialized_dir, task_prompt, working_dir, ctx):
        trace, usage = [], UsageStats()
        deadline = min(time.time() + self.timeout, ctx.get("deadline", float("inf")))
        world = ctx["alfworld"]
        try:
            skill = (Path(materialized_dir) / SKILL).read_text(encoding="utf-8")
            remaining = deadline - time.time()
            if remaining <= 0:
                raise TimeoutError("ALFWorld deadline expired")
            async with session(world["python"], world["game"], Path(working_dir), remaining) as info:
                prompt = (
                    f"{task_prompt}\n\nCurrent Skill:\n{skill}\n\nInitial observation:\n{json.dumps(info['initial'])}"
                )
                _, trace, usage, error = await super().run_host(
                    materialized_dir, prompt, working_dir, dict(ctx, deadline=deadline)
                )
            if error and error != "llm_error: model returned no final answer text":
                return "", trace, usage, error
            receipt = dict(identity=world["identity"], actions=info["actions"])
            return json.dumps(receipt), trace, usage, None
        except ExecutionUncertain:
            raise
        except Exception as exc:
            return "", trace, usage, f"ALFWorldInfrastructureError: {type(exc).__name__}"
