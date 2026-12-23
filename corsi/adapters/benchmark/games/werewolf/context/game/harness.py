# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Editable prompt, memory selection and decision transformation, bounded by the host."""

import hashlib
import json
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def dumps(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)


def publish(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(dumps(value), encoding="utf-8")
    os.replace(temporary, path)


def load(directory):
    """Resolve the optional optimized instruction before hashing or execution.

    The JSON retains memory and transformation code; system.md, when present,
    supplies the entire native system instruction (including ACE's suffix).
    """
    directory = Path(directory)
    product = json.loads((directory / "harness.json").read_text(encoding="utf-8"))
    instruction = directory / "system.md"
    if instruction.is_file():
        product["system"] = instruction.read_text(encoding="utf-8")
    return validate(product)


def validate(product):
    if not isinstance(product, dict) or set(product) != {
        "schema",
        "system",
        "source",
        "memory_events",
    }:
        raise ValueError("Product requires schema, system, source and memory_events")
    if product["schema"] != 1 or not isinstance(product["system"], str) or not 1 <= len(product["system"]) <= 16000:
        raise ValueError("Invalid system prompt")
    if not isinstance(product["source"], str) or not 1 <= len(product["source"]) <= 64000:
        raise ValueError("Invalid source")
    if type(product["memory_events"]) is not int or not 1 <= product["memory_events"] <= 256:
        raise ValueError("memory_events must be 1..256")
    return product


def digest(product):
    return hashlib.sha256(dumps(validate(product)).encode()).hexdigest()


def runtime_fingerprint():
    """Bind scores to the trusted rule/runner implementation used by this run."""
    names = (
        "game.py",
        "arena.py",
        "players.py",
        "conversation.py",
        "liteagent_conversation.py",
        "codex_conversation.py",
        "codex_text_gateway.py",
        "context.py",
        "harness.py",
        "harness-host.mjs",
    )
    return {name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest() for name in names}


async def transform(product, method, payload, timeout=10):
    from corsi.substrate.process.supervision import ProcessRun

    run = ProcessRun()
    raw, _ = await run.execute(
        [
            "node",
            "--experimental-vm-modules",
            "--max-old-space-size=64",
            str(ROOT / "harness-host.mjs"),
        ],
        dumps({"source": product["source"], "method": method, "input": payload}).encode(),
        cwd=ROOT,
        env={
            "PATH": os.environ.get("PATH", ""),
            **({"SystemRoot": os.environ["SystemRoot"]} if "SystemRoot" in os.environ else {}),
        },
        timeout=timeout,
        output_limit=128 * 1024,
        fail_on_output_limit=True,
    )
    if run.process.returncode:
        raise ValueError("harness_transform_failed")
    result = json.loads(raw)
    if not isinstance(result, dict):
        raise ValueError("harness_transform_requires_object")
    return result


def _repair_quote_delimiters(text):
    """Repair only smart quotes used as JSON string delimiters, not prose quotes."""
    result, inside, escaped = [], False, False
    for index, char in enumerate(text):
        if escaped:
            result.append(char)
            escaped = False
            continue
        if inside and char == "\\":
            result.append(char)
            escaped = True
            continue
        if char == '"':
            inside = not inside
        elif char in "\u201c\u201d":
            remaining = text[index + 1:].lstrip()
            if not inside or not remaining or remaining[0] in ",}:]":
                char, inside = '"', not inside
        result.append(char)
    return "".join(result)


def _action_before_invalid_memory(text):
    """Read only explicit complete action values; never repair or infer an action."""
    if not text.startswith("{") or not text.endswith("}"):
        return None
    decoder = json.JSONDecoder()

    def member(position):
        position += len(text[position:]) - len(text[position:].lstrip())
        key, position = decoder.raw_decode(text, position)
        position += len(text[position:]) - len(text[position:].lstrip())
        if text[position] != ":":
            raise ValueError("Missing member separator")
        position += 1
        position += len(text[position:]) - len(text[position:].lstrip())
        return key, position

    try:
        key, position = member(1)
        if key != "action" or text[position] != "{":
            return None
        position += 1
        action = {}
        while True:
            key, position = member(position)
            if key == "memory":
                return action or None
            if key not in {"speech", "target", "potion"} or key in action:
                return None
            value, position = decoder.raw_decode(text, position)
            action[key] = value
            position += len(text[position:]) - len(text[position:].lstrip())
            if text[position] == ",":
                position += 1
                continue
            if text[position] != "}":
                return None
            position += 1
            position += len(text[position:]) - len(text[position:].lstrip())
            if text[position] != ",":
                return None
            key, _ = member(position + 1)
            return action if key == "memory" else None
    except (ValueError, IndexError):
        return None


def parse_answer(text, *, on_repair=None):
    text = text.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[1].rsplit("```", 1)[0].strip()
    variants = [(text, [])]
    repaired = _repair_quote_delimiters(text)
    if repaired != text:
        variants.append((repaired, ["smart_quote_delimiters"]))
    error = None
    for candidate, repairs in variants:
        try:
            result = json.loads(candidate)
            break
        except json.JSONDecodeError as exc:
            error = error or exc
            # A complete action/memory object was emitted, but its enclosing
            # response object lacks exactly one closing brace. No value is added.
            if candidate.startswith("{") and candidate.endswith("}") and exc.pos >= len(candidate) - 1:
                try:
                    result = json.loads(candidate + "}")
                    if isinstance(result, dict) and isinstance(result.get("action"), dict):
                        repairs = repairs + ["closed_outer_object"]
                        break
                except json.JSONDecodeError:
                    pass
    else:
        action = _action_before_invalid_memory(text)
        if action is None:
            raise error
        result, repairs = {"action": action}, ["discarded_invalid_memory"]
    if not isinstance(result, dict):
        raise ValueError("Agent must return a JSON object")
    action = result.get("action")
    if isinstance(action, dict) and "memory" not in result and "memory" in action:
        action = dict(action)
        result["memory"] = action.pop("memory")
        result["action"] = action
        repairs = repairs + ["lifted_action_memory"]
    if on_repair:
        for repair in repairs:
            on_repair(repair)
    return result
