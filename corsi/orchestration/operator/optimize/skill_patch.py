# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Bounded Skill text edits; no filesystem, evaluation, or selection authority."""

import json

START, END = "<!-- SLOW_UPDATE_START -->", "<!-- SLOW_UPDATE_END -->"


def document(text):
    def unique(pairs):
        value = {}
        for key, item in pairs:
            if key in value:
                raise ValueError("Duplicate JSON key")
            value[key] = item
        return value

    text = text.strip()
    if text.startswith("```") and text.endswith("```"):
        text = text.partition("\n")[2][:-3].strip()
    value = json.loads(text, object_pairs_hook=unique)
    if not isinstance(value, dict):
        raise ValueError("Expected a JSON object")
    return value


def parse(text, source=""):
    value = document(text)
    body = value.get("patch", value)
    if not isinstance(body, dict) or not isinstance(body.get("edits"), list):
        raise ValueError("Skill patch requires an edits list")
    if not isinstance(body.get("reasoning", value.get("reasoning", "")), str):
        raise ValueError("Skill reasoning must be text")
    edits = []
    for edit in body["edits"]:
        if not isinstance(edit, dict) or set(edit) - {
            "op",
            "path",
            "content",
            "target",
            "support_count",
            "source_type",
        }:
            raise ValueError("Invalid skill edit fields")
        op, path = edit.get("op"), edit.get("path")
        from corsi.contracts.models import validate_relative_path

        validate_relative_path(path)
        if not path.startswith("skills/") or op not in (
            "append",
            "insert_after",
            "replace",
            "delete",
        ):
            raise ValueError("Invalid Skill edit scope or operation")
        content, target = edit.get("content", ""), edit.get("target", "")
        if not isinstance(content, str) or not isinstance(target, str):
            raise ValueError("Skill content and target must be text")
        if op != "delete" and not content.strip():
            raise ValueError("Skill edit requires content/target")
        if op != "append" and not target:
            raise ValueError("Skill edit requires content/target")
        support = edit.get("support_count")
        if support is not None and (type(support) is not int or support < 0):
            raise ValueError("Invalid support_count")
        origin = source or edit.get("source_type", "failure")
        if origin not in ("failure", "success"):
            raise ValueError("Invalid source_type")
        edits.append(dict(edit, content=content, target=target, source_type=origin))
    return edits


def section(text):
    if START not in text and END not in text:
        return None
    if text.count(START) != 1 or text.count(END) != 1 or text.index(START) > text.index(END):
        raise ValueError("Unbalanced slow-update section")
    return text[text.index(START):text.index(END) + len(END)]


def apply(files, edits, budget):
    if len(edits) > budget:
        raise ValueError("Skill patch exceeds edit budget")
    after = dict(files)
    for edit in edits:
        op, path = edit["op"], edit["path"]
        if path not in after and op != "append":
            raise ValueError("Only append can create a Skill")
        before = after.get(path, "")
        no_access = section(before)
        content, target = edit["content"], edit["target"]
        if op == "append":
            separator = "" if not before else "\n" if before.endswith("\n") else "\n\n"
            changed = before + separator + content + ("" if content.endswith("\n") else "\n")
        else:
            if before.count(target) != 1:
                raise ValueError("Skill target must match exactly once")
            start, stop = before.index(target), before.index(target) + len(target)
            if no_access is not None and start < before.index(END) + len(END) and stop > before.index(START):
                raise ValueError("Fast edit targets the slow-update section")
            replacement = target + "\n" + content if op == "insert_after" else "" if op == "delete" else content
            changed = before[:start] + replacement + before[stop:]
        if section(changed) != no_access:
            raise ValueError("Fast edit changed slow-update guidance")
        after[path] = changed
    return after


def ranked(text, size, budget):
    indices = document(text).get("selected_indices")
    if not isinstance(indices, list) or any(type(i) is not int or not 0 <= i < size for i in indices):
        raise ValueError("Invalid edit ranking")
    if len(indices) > budget or len(set(indices)) != len(indices):
        raise ValueError("Invalid edit ranking")
    return indices
