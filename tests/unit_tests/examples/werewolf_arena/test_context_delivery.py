# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import json
from copy import deepcopy

from corsi.adapters.benchmark.games.werewolf.context.game.context import ContextDelivery


def observation(events):
    return dict(
        game_id="one-game",
        seat=3,
        role="guard",
        players=[dict(name="player-" + str(i)) for i in range(6)],
        rules="private player rules",
        day=1,
        phase="night_guard",
        alive=list(range(6)),
        legal_targets=[0, 1, 2, 3, 4, 5],
        events=events,
    )


def test_incremental_delivery_keeps_unseen_events_and_current_legal_actions():
    delivery = ContextDelivery()
    events = [dict(seq=0, kind="start"), dict(seq=1, kind="check", target=2, wolf=True)]
    first = observation(events)
    packet, receipt = delivery.pack(dict(observation=first, memory={}), first)
    assert packet["observation"] == first
    delivery.commit(receipt)
    delivery.model_memory = dict(suspect=2)
    later = observation(events + [dict(seq=i, kind="speech", text="message-" + str(i)) for i in range(2, 82)])
    later.update(day=2, alive=[0, 1, 2, 3, 5], legal_targets=[0, 1, 2, 3, 5])
    selected = delivery.select_events(later["events"], window=1)
    assert selected == later["events"][1:]  # Includes old check and every unseen event.
    transformed = dict(observation=dict(later, events=selected), memory=dict(suspect=2), guidance="current reasoning")
    original = deepcopy(transformed)
    packet, receipt = delivery.pack(transformed, later)
    assert transformed == original
    obs = packet["observation"]
    assert [event["seq"] for event in obs["events"]] == list(range(2, 82))
    assert obs["legal_targets"] == [0, 1, 2, 3, 5] and obs["day"] == 2
    assert not any(key in obs for key in delivery.STATIC)
    assert "memory" not in packet and packet["guidance"] == "current reasoning"
    assert len(json.dumps(packet)) < len(json.dumps(transformed))


def test_delivery_does_not_ack_failed_transport_or_rewrite_custom_harnesses():
    delivery = ContextDelivery()
    obs = observation([dict(seq=0, kind="start")])
    packet, receipt = delivery.pack(dict(observation=obs, memory={}), obs)
    assert delivery.cursor == -1
    retry, _ = delivery.pack(dict(observation=obs, memory={}), obs)
    assert retry == packet
    changed = dict(observation=dict(obs, events=[dict(seq=0, kind="custom-summary")]), memory=dict(keep=True))
    packet, custom = delivery.pack(changed, obs)
    assert packet == changed and custom["mode"] == "full_custom"
    delivery.commit(custom)
    assert delivery.cursor == -1


def test_private_delivery_state_is_not_shared_between_players():
    one, two = ContextDelivery(), ContextDelivery()
    obs = observation([dict(seq=2, kind="check", secret="owner-only")])
    _, receipt = one.pack(dict(observation=obs), obs)
    one.commit(receipt)
    assert one.cursor == 2 and two.cursor == -1 and two.static == {}
