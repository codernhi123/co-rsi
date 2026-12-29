# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Offline lexical baseline. Access only the current public prompt."""

import json
import re
import sys


def words(text):
    return set(re.findall(r"\w+", text.casefold()))


def predict(observation):
    goal = words(observation["task"])
    best, element = -1.0, None
    for index, snippet in observation["candidates"]:
        tokens = words(snippet)
        overlap = len(tokens & goal) / max(1, len(tokens | goal))
        if overlap > best:
            best, element = overlap, index
    return dict(element=element, op="CLICK", value="")


if __name__ == "__main__":
    prompt = json.load(sys.stdin)["public_input"]["prompt"]
    json.dump(predict(json.loads(prompt.split("\n", 1)[1])), sys.stdout)
