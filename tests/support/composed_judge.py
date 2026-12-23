import json

from corsi.adapters.benchmark.configured.pairwise import ConfiguredPairwiseEvaluator
from corsi.adapters.benchmark.judge.client import attempt_usage


class FakeModel:
    provider = "test"
    model = "offline-pairwise"

    def decoding(self):
        return {}

    def complete(self, messages, timeout):
        content = messages[-1]["content"]
        if isinstance(content, list):
            values = {
                slot: "".join(
                    json.dumps(json.loads(p["text"]).get("content"))
                    for p in content
                    if p["type"] == "text" and json.loads(p["text"]).get("slot") == slot
                )
                for slot in ("A", "B")
            }
        else:
            values = json.loads(content)
        winner = "tie" if values["A"] == values["B"] else "A" if "optimized" in values["A"] else "B"
        return json.dumps(dict(winner=winner, reason="Controlled fixture marker")), attempt_usage(10, 5, 0)


class OfflineConfiguredPairwise(ConfiguredPairwiseEvaluator):
    @classmethod
    def from_runtime(cls, config, runtime):
        instance = super().from_runtime(config, runtime)
        instance.client = FakeModel()
        return instance
