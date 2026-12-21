# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""One trusted Sierra process per trial. No candidate code is imported."""

import importlib.util
import json
import os
import sys
from pathlib import Path

# The parent reports only these fixed labels, never provider exceptions or task content.
ERRORS = {
    10: "source fingerprint mismatch", 11: "task catalog mismatch", 12: "missing SDK dependency",
    13: "SDK setup failed", 14: "simulation failed", 15: "missing or mismatched evaluation",
    16: "invalid trial output", 17: "provider authentication failed", 18: "provider rate limited",
    19: "provider timeout", 20: "provider unavailable",
}


def load_module(name, path):
    """Load trusted sources directly without changing import precedence."""
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None or name in sys.modules:
        raise ImportError(name)
    module = importlib.util.module_from_spec(spec)
    # Sierra imports its own subpackages while executing tau2/__init__.py.
    sys.modules[name] = module
    paths = sys.path.copy()
    try:
        spec.loader.exec_module(module)
    finally:
        # LiteLLM proxy imports append the trial directory to the search path.
        sys.path[:] = paths
    return module


def build(request):
    from tau2.data_model.simulation import AudioNativeConfig, TextRunConfig, VoiceRunConfig
    from tau2.runner.build import build_orchestrator
    from tau2.runner.helpers import get_tasks

    domain = request.get("domain")
    task, = get_tasks(domain, task_split_name="base", task_ids=[request.get("native")])
    common = dict(domain=domain, llm_user=request.get("user_model"), seed=request.get("seed"))
    if domain == "banking_knowledge":
        common["retrieval_config"] = "bm25"
    if request.get("mode") == "voice":
        audio = AudioNativeConfig(provider=request.get("provider"), model=request.get("agent_model"))
        config = VoiceRunConfig(**common, audio_native_config=audio)
    else:
        config = TextRunConfig(**common, llm_agent=request.get("agent_model"))
    runner = build_orchestrator(config, task, seed=request.get("seed"))
    return config, runner


def main():
    here = Path(__file__).resolve().parent
    sierra = load_module("corsi_tau_sierra", here / "sierra.py")
    catalog = load_module("corsi_tau_catalog", here / "catalog.py")

    request = json.loads(sys.stdin.buffer.read())
    root = Path(request.get("root"))
    sdk = root / "src/tau2"
    stage = 10
    try:
        fingerprint, pins = catalog.fingerprint, catalog.PINS
        if fingerprint(sdk) != pins.get("sdk") or fingerprint(root / "data/tau2/user_simulator") != pins.get("user"):
            return stage
        stage = 11
        tasks = catalog.catalog(root, request.get("domain"))
        request["native"], = [native for key, split, native in tasks
                              if key == request.get("task_id") and split == request.get("split")]
        os.environ["TAU2_DATA_DIR"] = str(root / "data")
        stage = 13
        load_module("tau2", sdk / "__init__.py")
        with sierra.observe(request.get("mode")):
            sierra.configure_judge(request.get("judge_model"))
            config, runner = build(request)
            stage = 14
            result = sierra.run(config, runner, request.get("guidance"), request.get("mode"))
        if result.task_id != request.get("native") or result.reward_info is None:
            return 15
        stage = 16
        trial = dict(reward=result.reward_info.reward, termination=result.termination_reason.value,
                     messages=len(result.messages), components=result.reward_info.reward_breakdown or {})
        Path("trial.json").write_text(json.dumps(trial, allow_nan=False), encoding="utf-8")
    except ImportError:
        return 12
    except Exception as exc:
        # SDK exceptions can contain raw user messages and provider responses.
        codes = {"AuthenticationError": 17, "RateLimitError": 18, "Timeout": 19,
                 "TimeoutError": 19, "ServiceUnavailableError": 20, "APIConnectionError": 20}
        return codes.get(type(exc).__name__, stage)
    return 0


if __name__ == "__main__":
    sys.exit(main())
