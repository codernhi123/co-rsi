# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Fixed JiuwenSwarm execution contract for artifact-producing sandboxes."""

from corsi.substrate.configuration import fields, integer, number


def target_options(runtime):
    options = fields(
        runtime,
        dict(timeout=600, agent_argv=["/opt/jiuwenswarm/run-sandbox"], allowed_domains=[]),
        required=("max_calls",),
    )
    integer(options["max_calls"], "max_calls", 1)
    number(options["timeout"], "timeout", 0.001)
    # Empty proxy allowlist still permits the lease's fixed model endpoint.
    return dict(
        options,
        transport="command",
        required_files=["prompts/system.md"],
        required_files_only=True,
        handoff_mode="snapshot",
        candidate_network_mode="egress-gateway",
        base_url_env="OPENAI_BASE_URL",
        api_key_env="OPENAI_API_KEY",
        model_env="MODEL_NAME",
    )
