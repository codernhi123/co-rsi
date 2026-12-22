# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Run the selected LiteAgent candidate over the subprocess protocol."""

import asyncio
import json
import os
import sys
from importlib import import_module, util
from pathlib import Path


def _load_package(name, directory):
    spec = util.spec_from_file_location(name, directory / "__init__.py", submodule_search_locations=[str(directory)])
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load {name} from {directory}")
    package = util.module_from_spec(spec)
    sys.modules[name] = package
    spec.loader.exec_module(package)


async def _run_isolated():
    request = json.load(sys.stdin)
    with os.fdopen(os.dup(sys.stdout.fileno()), "w", encoding="utf-8") as output:
        os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
        from openjiuwen.core.common.logging.log_config import configure_log_config

        configure_log_config(
            {
                "backend": "default",
                "level": "CRITICAL",
                "output": ["console"],
                "interface_output": ["console"],
                "performance_output": ["console"],
            }
        )
        # Load trusted helpers before executing the candidate package.
        if "corsi" not in sys.modules:
            package_dir = Path(__file__).resolve().parents[3]
            _load_package("corsi", package_dir)
        import_module("corsi.substrate.process.supervision")
        import_module("corsi.contracts.environment")
        import_module("corsi.agents.liteagent.runtime.env_tools")
        import_module("corsi.adapters.shared.request_options")
        import_module("corsi.agents.components")
        import_module("corsi.substrate.telemetry.log_redaction")
        from corsi.agents.liteagent.runtime.interactive_sandbox import sandbox_endpoints

        root = Path(request["workspace_dir"])
        layout = root / "runtime-layout.txt"
        if layout.is_file() and layout.read_text(encoding="utf-8").strip() != "package-v1":
            raise ValueError("Unsupported LiteAgent runtime layout")
        _load_package("runtime", root / "runtime")
        from runtime.agent import run

        def send(frame):
            try:
                encoded = json.dumps(frame, ensure_ascii=False, allow_nan=False)
            except ValueError as exc:
                raise ValueError("Non-finite JSON in LiteAgent protocol") from exc
            output.write(encoded + "\n")
            output.flush()

        async with sandbox_endpoints(request):
            result = await run(**request, emit=lambda event: send({"event": event}))
        send({"result": result})


if __name__ == "__main__":
    asyncio.run(_run_isolated())
