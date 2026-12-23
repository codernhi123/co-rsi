# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Shared SkillOpt evidence and patch transport helpers."""

import json

from corsi.algorithm.skillopt.prompt_templates import load as load_prompt
from corsi.contracts.validation import InvalidOperatorOutput
from corsi.orchestration.operator.optimize import skill_patch
from corsi.orchestration.operator.shared.resource_strategy import RULES


class PatchError(ValueError):
    """A proposal protocol error, distinct from a Worker execution failure."""


def bounded(value, limit):
    text = json.dumps(value, ensure_ascii=False)
    return text if limit is None or len(text) <= limit else text[:limit] + "\n[truncated evidence]"


def prompt(name):
    # Keep upstream reasoning instructions; adapt only the multi-file transport.
    return load_prompt(name) + "\nCO-RSI transport: every edit must include path (a skills/ path).\n" + RULES


def patch_call(function, *args):
    try:
        return function(*args)
    except (ValueError, TypeError, KeyError) as exc:
        raise PatchError(str(exc)) from exc


def texts(files):
    result = {}
    for path, content in files.items():
        if not path.startswith("skills/"):
            raise ValueError("SkillOpt received a non-Skill resource")
        text = content.decode("utf-8")
        if "\0" in text:
            raise ValueError("SkillOpt requires UTF-8 text without NUL bytes")
        skill_patch.section(text)
        result[path] = text
    if not result:
        raise ValueError("SkillOpt requires at least one visible Skill file")
    return result


def evidence(report):
    """Project public Target outputs, never grader artifacts or private answers."""
    rows = []
    for item in report["items"]:
        outputs = []
        for call in item.get("calls", ()):
            if call.get("stage") == "execute":
                output = call.get("result", {}).get("output")
                if isinstance(output, dict):
                    outputs.append({key: output.get(key) for key in ("task_prompt", "answer", "error", "trace")})
        rows.append(dict(task_id=item["task_id"], status=item["status"], scores=item["scores"], outputs=outputs,
                         feedback=item.get("public_feedback", {}), failure_reason=item.get("reason", "")))
    return rows


def string_field(reply, name):
    value = skill_patch.document(reply).get(name)
    if not isinstance(value, str) or "\0" in value:
        raise InvalidOperatorOutput(f"SkillOpt requires text {name}")
    return value
