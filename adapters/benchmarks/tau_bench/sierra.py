# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Version-specific integration points for Sierra v1.0.1, in the child process only."""

import json
from contextlib import contextmanager
from pathlib import Path
from threading import Lock


def configure_judge(model):
    from tau2.evaluator import evaluator_nl_assertions

    if not isinstance(model, str) or not model.strip():
        raise ValueError("Missing Sierra judge model")
    evaluator_nl_assertions.DEFAULT_LLM_NL_ASSERTIONS = model


class Observation:
    """Checkpoint aggregate LiteLLM counts so a killed trial can report partial usage."""

    def __init__(self, mode):
        self.complete = mode == "text"
        self.calls = 0
        self.tokens = {}
        self.lock = Lock()

    def record(self, usage):
        with self.lock:
            self.calls += 1
            observed = 0
            for source, key in (("prompt_tokens", "input_tokens"), ("completion_tokens", "output_tokens")):
                count = getattr(usage, source, None)
                # LiteLLM defaults absent counters to zero. Preserve only positive observations.
                if type(count) is int and count > 0:
                    observed += count
                    self.tokens[key] = self.tokens.get(key, 0) + count
                else:
                    self.complete = False
            total = getattr(usage, "total_tokens", None)
            if type(total) is not int or total != observed:
                self.complete = False
            data = dict(complete=self.complete, usage=self.tokens, call_count=self.calls)
            pending = Path("usage.tmp")
            pending.write_text(json.dumps(data), encoding="utf-8")
            pending.replace("usage.json")


@contextmanager
def observe(mode):
    # All text generations (including user and NL judge) share this SDK binding.
    from tau2.utils import llm_utils

    meter = Observation(mode)
    original = llm_utils.completion

    def measured(*args, **kwargs):
        response = None
        try:
            response = original(*args, **kwargs)
            return response
        finally:
            meter.record(getattr(response, "usage", None))

    llm_utils.completion = measured
    try:
        yield
    finally:
        llm_utils.completion = original


def run(config, runner, guidance, mode):
    from tau2.runner.build import _build_env_kwargs
    from tau2.runner.simulation import run_simulation

    policy = runner.agent.domain_policy
    guided = policy + "\n\nAdditional service guidance (subject to policy):\n" + guidance
    if mode == "voice":
        # Unlike the text agent, the voice agent caches the prompt at construction.
        prompt = runner.agent.system_prompt
        if not policy or prompt.count(policy) != 1:
            raise ValueError("Unexpected Sierra voice policy template")
        runner.agent.system_prompt = prompt.replace(policy, guided, 1)
    runner.agent.domain_policy = guided
    # Keep the official banking read-log allowlist when the evaluator rebuilds the environment.
    return run_simulation(runner, env_kwargs=_build_env_kwargs(config, runner.task) or None)
