# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Execute the LiteAgent Target from a Broker task package."""

from dataclasses import asdict

from corsi.adapters.shared.task_entry import run_event_task
from corsi.substrate.sandbox.service_network import task_service_config
from corsi.substrate.sandbox.service_network import web_options as web_options


def run_target(options, question, source, working, on_event):
    from corsi.harness.liteagent.runner import LiteAgentAdapter

    services = task_service_config()
    jev = services.pop("jev", None)
    context = dict(jev_endpoint=jev["endpoint"], jev_model_id=jev["model_id"], jev_token=jev["token"]) if jev else None
    output, steps, usage, error = LiteAgentAdapter(
        options["config"],
        max_turns=options["max_turns"],
        timeout=options["timeout"],
        enable_file_tools=options.get("enable_file_tools", False),
        broker_owned=True,
        on_event=on_event,
        web=services,
    ).run_task(source, question, working, **({"ctx": context} if context else {}))
    return dict(output=output, steps=steps, usage=asdict(usage), error=error)


def main():
    run_event_task(run_target)
