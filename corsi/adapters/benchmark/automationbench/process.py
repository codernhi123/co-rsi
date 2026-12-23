"""Run the pinned AutomationBench package in its Python 3.13 environment."""

from pathlib import Path

from corsi.adapters.benchmark.pinned_data import encode
from corsi.substrate.json_io import load_json_strict
from corsi.substrate.process.supervision import ProcessRun, minimal_environment

VERSION = "1.0.6"
REVISION = "4a8e1061254004d9dac807054eed33fad7d1ff14"
ARTIFACT = "automationbench_state"
PROVIDER = "corsi.adapters.benchmark.automationbench.environment:AutomationBenchEnvironment"


async def run_sidecar(python, operation, payload, *, timeout, cwd, on_stdout=None):
    process = ProcessRun()
    stdout, _ = await process.execute(
        [python, "-I", "-B", str(Path(__file__).with_name("sidecar.py").resolve())],
        encode(dict(operation=operation, version=VERSION, revision=REVISION, **payload)),
        cwd=cwd,
        env=dict(minimal_environment(), HF_HUB_OFFLINE="1", HF_HUB_DISABLE_TELEMETRY="1"),
        timeout=timeout,
        output_limit=128 * 1024 * 1024 if operation == "prepare" else 32 * 1024 * 1024,
        fail_on_output_limit=True,
        on_stdout=on_stdout,
    )
    if process.process.returncode or not stdout.strip():
        raise RuntimeError(f"AutomationBench {operation} failed in the pinned interpreter")
    response = load_json_strict(stdout.splitlines()[-1])
    if not isinstance(response, dict):
        raise ValueError("Invalid AutomationBench sidecar response")
    return response
