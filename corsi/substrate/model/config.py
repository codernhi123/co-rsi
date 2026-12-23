# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Read execution model options from an explicit environment file."""

import math
import os


def model_from_env(env_file, *, timeout=None, max_tokens=None):
    """Resolve the explicit local model configuration without persisting its key."""
    from dotenv import dotenv_values

    values = dict(os.environ)
    values.update({key: value for key, value in dotenv_values(env_file).items() if key.startswith("CORSI_MODEL_")})
    required = ("API_KEY", "API_BASE", "NAME", "CLIENT_PROVIDER")
    if any(not values.get(f"CORSI_MODEL_{name}") for name in required):
        raise ValueError("Missing CORSI_MODEL_API_KEY, API_BASE, NAME or CLIENT_PROVIDER")
    timeout = float(timeout if timeout is not None else values.get("CORSI_MODEL_TIMEOUT") or 30)
    max_tokens = int(max_tokens if max_tokens is not None else values.get("CORSI_MODEL_MAX_TOKENS") or 4096)
    if not math.isfinite(timeout) or timeout <= 0 or max_tokens < 1:
        raise ValueError("Model timeout and max tokens must be positive")
    os.environ["CORSI_MODEL_API_KEY"] = values["CORSI_MODEL_API_KEY"]
    return dict(
        client=dict(
            module="corsi.substrate.metering.model_client",
            name="AgentCoreClient",
            config=dict(
                model=values["CORSI_MODEL_NAME"],
                client_provider=values["CORSI_MODEL_CLIENT_PROVIDER"],
                api_base=values["CORSI_MODEL_API_BASE"],
                api_key_env="CORSI_MODEL_API_KEY",
                timeout=timeout,
                max_tokens=max_tokens,
            ),
        ),
        provider=values.get("CORSI_MODEL_PROVIDER") or "custom",
        model_name=values["CORSI_MODEL_NAME"],
    )
