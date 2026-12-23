# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Dispatch Harness tasks through the host runner or the Broker."""

import asyncio

from corsi.adapters.shared.task_workspace import WORKSPACE_CONTEXT


class HarnessTaskRunner:
    def run_task(self, materialized_dir, task_prompt, working_dir, ctx=None):
        return asyncio.run(self.arun_task(materialized_dir, task_prompt, working_dir, ctx))

    async def arun_task(self, materialized_dir, task_prompt, working_dir, ctx=None):
        return await dispatch_task(self, materialized_dir, task_prompt, working_dir, ctx)

    async def run_host(self, materialized_dir, task_prompt, working_dir, ctx):
        raise ValueError(f"{self.name} requires a Broker Task image")


async def dispatch_task(adapter, materialized_dir, task_prompt, working_dir, ctx, *, host=None):
    if adapter.container_image:
        from corsi.adapters.shared.broker_task import run_task

        return await run_task(adapter, materialized_dir, task_prompt, ctx)
    if (ctx or {}).get(WORKSPACE_CONTEXT) is not None:
        raise ValueError("Repository patch execution requires a Broker Task image")
    runner = adapter.run_host if host is None else host
    return await runner(materialized_dir, task_prompt, working_dir, ctx)
