# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Small stateful lab for offline protocol tests. Only the optional JVM is replaced."""

import json
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest

from corsi.adapters.benchmark.scienceworld import data, simulator
from tests.support.liteagent_http import provider


class LabWorld:
    def get_task_names(self):
        return list(data.CATALOG)

    def load(self, name, variation, simplifications, generate_gold):
        assert not generate_gold and not simplifications
        self.sizes = data.CATALOG[name]
        self.variation = variation

    def get_variations_train(self):
        return list(range(self.sizes[0]))

    def get_variations_dev(self):
        return list(range(self.sizes[0], sum(self.sizes[:2])))

    def get_variations_test(self):
        return list(range(sum(self.sizes[:2]), sum(self.sizes)))

    def get_max_variations(self, name):
        return sum(data.CATALOG[name])

    def info(self):
        return dict(
            score=self.score, moves=self.moves, taskDesc="Measure the heated sample.", inv="empty",
            variationIdx=self.variation, valid=["private-catalog-sentinel"],
        )

    def reset(self):
        self.score, self.moves = 0, 0
        return "A sample and a thermometer.", self.info()

    def step(self, command):
        self.moves += 1
        if command == "disconnect":
            raise RuntimeError("lost simulator")
        if command == "heat sample":
            self.score = 25
        elif command == "measure sample":
            self.score = 100 if self.score == 25 else -100
        elif command == "break sample":
            self.score = -100
        return "You try to " + command, 999, abs(self.score) == 100, self.info()

    def close(self):
        return None


@pytest.fixture
def lab_world(tmp_path, monkeypatch):
    entry = tmp_path / "lab.py"
    project = Path(__file__).resolve().parents[2]
    entry.write_text(
        f"import sys\nsys.path.insert(0, {str(project)!r})\n"
        "from tests.support.scienceworld import LabWorld, simulator\n"
        "simulator.open_world = LabWorld\nsimulator.main()\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(simulator, "__file__", str(entry))
    return dict(scienceworld_python=sys.executable, families=["boil"], counts=dict(train=1, val=1, test=1))


def assert_skill_read(requests):
    messages = requests[1]["messages"]
    reply, = [item for item in messages if item.get("tool_call_id") == "call-0"]
    assert reply["role"] == "tool" and "Tool read_skill error" not in reply["content"]
    assert "List the task's required outcomes in order." in reply["content"]


@contextmanager
def scripted_agent(monkeypatch, actions, *, first_action_json=None):
    calls = [("read_skill", {"skill": "scienceworld"})]
    calls.extend((simulator.TOOL, {"action": command}) for command in actions)

    def respond(response):
        messages = requests[-1]["messages"]
        step = sum(message["role"] == "tool" for message in messages)
        choice = response["choices"][0]
        if step < len(calls):
            name, arguments = calls[step]
            payload = first_action_json if step == 1 and first_action_json is not None else json.dumps(arguments)
            function = dict(name=name, arguments=payload)
            call = dict(id=f"call-{step}", type="function", function=function)
            choice.update(message=dict(role="assistant", content=None, tool_calls=[call]), finish_reason="tool_calls")
        else:
            choice.update(message=dict(role="assistant", content="My final score is 100."), finish_reason="stop")

    with provider(transform=respond) as (model, requests):
        monkeypatch.setenv("MODEL_NAME", model["model_name"])
        monkeypatch.setenv("WORKER_MODEL_NAME", model["model_name"])
        monkeypatch.setenv("OPENAI_API_KEY", model["api_key"])
        monkeypatch.setenv("OPENAI_BASE_URL", model["base_url"])
        yield requests
