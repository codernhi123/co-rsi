# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Translate the configured default model into the platform's metered client."""

import os
import sys
from pathlib import Path

import yaml

WORKER_MODEL_CONFIG = Path("/home/corsi-agent/.jiuwenswarm/config/config.yaml")


def configure_worker_output(path: Path) -> None:
    """Set CANN worker model parameters in its private runtime copy."""
    if not path.is_file():
        return
    from dotenv import dotenv_values

    config = yaml.safe_load(path.read_text(encoding="utf-8"))
    values = dotenv_values(path.with_name(".env"))
    for model in config["models"]["defaults"]:
        client = model["model_client_config"]
        # Worker launchers clear ambient environment. Resolve references from
        # this private model profile, never from the platform's verifier env.
        for field in ("api_key", "api_base", "model_name", "client_provider"):
            value = client.get(field)
            if isinstance(value, str) and value.startswith("${") and value.endswith("}"):
                variable = value[2:-1]
                if values.get(variable) is not None:
                    client[field] = values[variable]
        # WS reads generation options beside model_client_config, not inside it.
        client.pop("model_config_obj", None)
        model.setdefault("model_config_obj", {})["max_tokens"] = 65536
        if client.get("model_name", "").casefold() == "glm-5.4":
            client["stream_idle_timeout"] = 300
            client["timeout"] = max(client.get("timeout", 360), 360)
    # The entrypoint already assigned the worker ownership and mode 0600.
    # Write in place to preserve both, and leave the mounted host config alone.
    path.write_text(yaml.safe_dump(config, allow_unicode=True, sort_keys=False), encoding="utf-8")


def main():
    configure_worker_output(WORKER_MODEL_CONFIG)
    args = [sys.executable, "-m", "examples.cannbench.optimize_operator", *sys.argv[1:]]
    if os.environ.get("CORSI_EXPERIENCE_ENABLED", "0") == "1" and "--experience-config" not in args:
        config = yaml.safe_load(Path("/run/corsi-private/model-config/config.yaml").read_text())
        models = config["models"]["defaults"]
        selected = next((m for m in models if m.get("is_default")), models[0])["model_client_config"]
        from dotenv import dotenv_values

        values = {**dotenv_values("/run/corsi-private/model-config/.env"), **os.environ}
        key = selected["api_key"]
        if key.startswith("${") and key.endswith("}"):
            variable = key[2:-1]
            if variable not in values:
                raise KeyError(variable)
            key = values.get(variable)
        os.environ["CORSI_EXPERIENCE_API_KEY"] = key
        client = dict(
            module="corsi.substrate.metering.model_client",
            name="AgentCoreClient",
            config=dict(
                model=selected["model_name"],
                client_provider=selected["client_provider"],
                api_base=selected["api_base"],
                api_key_env="CORSI_EXPERIENCE_API_KEY",
                timeout=45,
                max_tokens=1024,
            ),
        )
        experience = dict(
            operator=dict(use="model_summary"),
            timeout=60,
            model=dict(
                client=client,
                provider=selected["client_provider"],
                model_name=selected["model_name"],
                normalization=dict(absent_cache_is_zero=True),
            ),
        )
        path = Path("/run/corsi-private/experience.yaml")
        path.write_text(yaml.safe_dump(experience))
        path.chmod(0o600)
        args += ["--experience-config", str(path)]
    os.execv(sys.executable, args)


if __name__ == "__main__":
    main()
