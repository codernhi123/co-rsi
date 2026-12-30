# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Exercise the step protocol, negative terminals, budgets and package pins."""

import json
from types import SimpleNamespace

import pytest

from corsi.adapters.benchmark.scienceworld import simulator
from tests.support.scienceworld import LabWorld


def episode():
    return simulator.Episode(LabWorld(), dict(family="boil", variation=0))


@pytest.mark.parametrize("value", [
    None, {}, "wait", [None], [2], [True], [""], [" "], ["a\nb"], ["\x00"], ["\ud800"],
])
def test_reject_malformed_actions(value):
    with pytest.raises(ValueError):
        simulator.validate_actions(value)


@pytest.mark.parametrize("value", [["x" * 513], ["wait"] * 101])
def test_reject_action_length_or_count_over_limit(value):
    with pytest.raises(ValueError):
        simulator.validate_actions(value)


@pytest.mark.parametrize("payload", [
    b'{"name":"scienceworld_step","arguments":{"action":"look","action":"heat"}}',
    b'{"name":"scienceworld_step","arguments":{"action":null}}',
    b'{"name":"scienceworld_step","arguments":{"action":"wait","score":100}}',
    b'{"name":"get_gold_action_sequence","arguments":{"action":"wait"}}',
    b'{"name":"scienceworld_step","arguments":{"action":"wait"},"done":true}',
    b'[]', b'{}', b'\xff',
])
def test_reject_ambiguous_or_unsupported_calls(payload):
    with pytest.raises(ValueError):
        simulator.parse_call(payload)


def test_input_is_one_inert_text_command(tmp_path):
    path = tmp_path / "side-effect"
    action = f"$(touch {path})"
    body = dict(name=simulator.TOOL, arguments=dict(action=action))
    current = episode()
    current.step(simulator.parse_call(json.dumps(body).encode()))
    assert current.actions == [action] and not path.exists()
    assert current.view["observation"] == "You try to " + action
    assert set(current.view) == {"task", "observation", "inventory", "steps", "done"}
    assert simulator.validate_actions(["x" * 512]) == ["x" * 512]


def test_stop_at_terminal_and_limit_even_when_commands_do_nothing():
    current = episode()
    assert current.replay(["?"] * 100)["done"] is True
    assert current.receipt()["actions"] == ["?"] * 100
    with pytest.raises(ValueError, match="ended"):
        current.step("wait")
    with pytest.raises(ValueError, match="ended"):
        episode().replay(["measure sample", "heat sample"])
    report = episode().replay(["heat sample", "break sample"])
    assert report["raw_score"] == -100 and report["moves"] == 2
    assert report["trace"] != episode().replay(["heat sample", "measure sample"])["trace"]


def test_version_and_file_changes_are_rejected_before_jvm_start(tmp_path, monkeypatch):
    monkeypatch.setattr(simulator, "version", lambda _: "old")
    with pytest.raises(ValueError, match="Expected scienceworld"):
        simulator.verified_package()
    monkeypatch.setattr(simulator, "version", simulator.VERSIONS.get)
    monkeypatch.setattr(simulator, "distribution", lambda _: SimpleNamespace(locate_file=lambda _: tmp_path))
    (tmp_path / "scienceworld.jar").write_bytes(b"corrupt")
    with pytest.raises(ValueError, match="JAR digest"):
        simulator.verified_package()
    monkeypatch.setattr(simulator, "JAR_SHA", simulator.hashlib.sha256(b"corrupt").hexdigest())
    for name in simulator.SDK_FILES:
        (tmp_path / name).write_bytes(b"corrupt")
    with pytest.raises(ValueError, match="SDK digest"):
        simulator.verified_package()


@pytest.mark.parametrize("field", ["taskDesc", "inv", "observation", "done", "moves", "score"])
def test_invalid_step_state_is_never_published(field):
    class BrokenLab(LabWorld):
        def step(self, command):
            observation, reward, done, info = super().step(command)
            if field in info:
                del info[field]
            return (42 if field == "observation" else observation), reward, (1 if field == "done" else done), info

    lab = BrokenLab()
    current = simulator.Episode(lab, dict(family="boil", variation=0))
    with pytest.raises(ValueError, match="ScienceWorld"):
        current.step("heat sample")


@pytest.mark.parametrize("invalid", [dict(taskDesc=" "), dict(inv=None), dict(moves=False), dict(moves=-1)])
def test_invalid_initial_state_is_never_published(invalid):
    class BrokenLab(LabWorld):
        def reset(self):
            observation, info = super().reset()
            return observation, {**info, **invalid}

    with pytest.raises(ValueError, match="ScienceWorld"):
        simulator.Episode(BrokenLab(), dict(family="boil", variation=0))
