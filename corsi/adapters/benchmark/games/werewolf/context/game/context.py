# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Incremental delivery within one player's continuous conversation."""

from copy import deepcopy


class ContextDelivery:
    STATIC = ("game_id", "seat", "role", "players", "rules", "teammates")

    def __init__(self):
        self.cursor, self.static, self.model_memory = -1, {}, None

    def select_events(self, events, window):
        selected = events[-window:]
        # A long gap between actions must not hide unseen events behind the
        # Harness memory window. Historical private checks remain available to
        # the editable prepare function even after transport deduplication.
        visible = []
        for event in events:
            if event in selected or event.get("seq", -1) > self.cursor or event.get("kind") == "check":
                visible.append(event)
        return visible

    def pack(self, transformed, observation):
        payload = deepcopy(transformed)
        obs = payload.get("observation") if isinstance(payload, dict) else None
        events = obs.get("events") if isinstance(obs, dict) else None
        originals = {event.get("seq"): event for event in observation["events"]}
        canonical = isinstance(events, list) and all(
            isinstance(event, dict) and type(event.get("seq")) is int and originals.get(event["seq"]) == event
            for event in events
        )
        receipt = dict(
            mode="full_custom",
            cursor=self.cursor,
            static=self.static,
            visible_events=len(observation["events"]),
            sent_events=len(events) if isinstance(events, list) else None,
        )
        if not canonical:
            # Custom summaries/rewritten event schemas remain exactly as the
            # candidate produced them; never drop data based on invented seqs.
            return payload, receipt
        receipt.update(
            mode="initial" if self.cursor < 0 else "delta",
            cursor=max([self.cursor, *[event["seq"] for event in events]]),
            static={key: deepcopy(obs[key]) for key in self.STATIC if key in obs},
        )
        obs["events"] = [event for event in events if event["seq"] > self.cursor]
        receipt["sent_events"] = len(obs["events"])
        for key in self.STATIC:
            if key in obs and key in self.static and obs[key] == self.static[key]:
                del obs[key]
        if self.model_memory is not None and payload.get("memory") == self.model_memory:
            payload.pop("memory", None)
        return payload, receipt

    def commit(self, receipt):
        if receipt["mode"] != "full_custom":
            self.cursor, self.static = receipt["cursor"], receipt["static"]
