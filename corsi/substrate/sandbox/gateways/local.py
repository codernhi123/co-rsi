# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Framework-owned loopback model service for managed local tasks."""

import asyncio
import secrets
from http.server import ThreadingHTTPServer
from threading import Thread

from corsi.substrate.sandbox.gateways.chat import Gateway, handler

TASK_MODEL_ADDRESS = "http://model-egress:8080/v1"
TASK_MODEL_TOKEN = "task-local-placeholder"


async def run_chat_task(execute, source, prompt, working, config, *, broker_owned=False, **options):
    """Assign the model endpoint and settle metering before the task returns."""
    llm = config.get("llm", {})
    if broker_owned:
        if (llm.get("base_url"), llm.get("api_key")) != (TASK_MODEL_ADDRESS, TASK_MODEL_TOKEN):
            raise ValueError("Task requires its assigned model gateway")
        return await execute(
            source,
            prompt,
            working,
            config,
            model_address=TASK_MODEL_ADDRESS,
            task_token=TASK_MODEL_TOKEN,
            **options,
        )

    max_calls = config.get("max_calls")
    if max_calls is None:
        max_calls = config.get("max_turns", 10)
    if type(max_calls) is not int or max_calls <= 0:
        raise ValueError("max_calls must be a positive integer")
    upstream = dict(
        llm,
        model_name=llm.get("model_name", "").removeprefix("openai/"),
        base_url=llm.get("base_url") or "https://api.openai.com/v1",
        api_key=llm.get("api_key") or "",
    )
    upstream.setdefault("max_tokens", 4096)
    # Retry only the rejected inference inside the gateway. Replaying an
    # interactive task could otherwise repeat a tool action already applied.
    interactive = config.get("runtime_tools") is not None
    gateway = Gateway(
        dict(
            llm=upstream,
            max_calls=max_calls,
            timeout=config.get("timeout", 300),
            role="primary",
            request_path="/v1/chat/completions",
            debug_llm_io=config.get("debug_llm_io", False),
            upstream_stream=config.get("upstream_stream", False),
            retry_upstream_timeout=True,
            allow_rate_limit_retry=interactive,
            rate_limit_backoff=(2, 4, 8, 16) if interactive else (),
        ),
        audit_path=None,
    )
    token = secrets.token_urlsafe(32)
    with ThreadingHTTPServer(("127.0.0.1", 0), handler(gateway, token)) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        cleanup = None

        def close():
            try:
                return gateway.settle(1)
            finally:
                server.shutdown()
                thread.join()

        async def settle():
            nonlocal cleanup
            if cleanup is None:
                cleanup = asyncio.create_task(asyncio.to_thread(close))
            cancelled = None
            while not cleanup.done():
                try:
                    await asyncio.shield(cleanup)
                except asyncio.CancelledError as exc:
                    cancelled = exc
            return cleanup.result(), cancelled

        try:
            return await execute(
                source,
                prompt,
                working,
                config,
                model_address=f"http://127.0.0.1:{server.server_port}/v1",
                task_token=token,
                settle_model=settle,
                **options,
            )
        finally:
            if cleanup is None:
                _, cancelled = await settle()
                if cancelled is not None:
                    raise cancelled
