"""Integration fixture: configured native judge through the real trusted gateway."""

import json
import os

from corsi.adapters.benchmark.configured.benchmark import ConfiguredBenchmark
from corsi.adapters.benchmark.judge.client import JudgeTransportError, attempt_usage
from corsi.adapters.benchmark.judge.gateway_usage import receipts
from corsi.contracts.benchmark import AdapterError
from corsi.substrate.sandbox.gateways.chat import Gateway


class GatewayNative(ConfiguredBenchmark):
    metering = "gateway"
    retry_safe = False

    def grade(self, task, result, *, timeout):
        model = self.grading["model"]
        gateway = Gateway(
            dict(
                max_calls=10,
                timeout=timeout - 2,
                warn_unknown_usage=True,
                llm=dict(
                    model_name=model["name"],
                    max_tokens=4096,
                    base_url=model["base_url"],
                    api_key=os.environ[model["api_key_env"]],
                ),
            ),
            None,
        )

        class Client:
            provider = "trusted-gateway"

            def __init__(self):
                self.model = model["name"]

            def decoding(self):
                return {}

            def complete(self, messages, timeout):
                status, raw = gateway.invoke(dict(messages=messages, temperature=0))
                if status != 200:
                    raise JudgeTransportError("Gateway request failed")
                value = json.loads(raw)
                u = value.get("usage", {})
                return value["choices"][0]["message"]["content"], attempt_usage(
                    u.get("prompt_tokens"), u.get("completion_tokens"), 0
                )

        self.client = Client()
        out = None
        error = None
        try:
            out = super().grade(task, result, timeout=timeout)
        except AdapterError as exc:
            error = exc
        finally:
            audit = gateway.settle(1)
        ref = self.context.write_artifact("gateway/audit.json", json.dumps(audit).encode())
        usage = receipts(
            audit, scope_id=os.environ["CORSI_EXECUTION_ID"] + ":native-gateway", provider="trusted-gateway"
        )
        if error:
            raise AdapterError(str(error), fatal=True, facts=dict(artifacts=[ref], token_usage=usage)) from error
        out["token_usage"] = usage
        out["artifacts"].append(ref)
        return out
