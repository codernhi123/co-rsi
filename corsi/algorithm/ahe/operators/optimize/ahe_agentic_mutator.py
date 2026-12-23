# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""AHE manifest delivery layered onto the existing supervised Agentic Mutator."""

import json
import re

from corsi.algorithm.ahe.operators.optimize.prompt_templates import AHE_MANIFEST_INSTRUCTIONS
from corsi.orchestration.operator.optimize.agentic_mutator import AgenticMutator, normalize
from corsi.substrate.configuration import ConfigurationError, fields


class AHEAgenticMutator(AgenticMutator):
    session_scope = None

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        value = dict(config)
        obj = value.pop("optimization_object", None)
        obj = fields(obj, {}, ("kind",))
        if obj["kind"] != "harness":
            raise ConfigurationError("optimization_object.kind", "Expected harness")
        return dict(normalize(value), optimization_object=obj)

    def __init__(self, optimization_object, **config):
        obj = fields(optimization_object, {}, ("kind",))
        if obj["kind"] != "harness":
            raise ConfigurationError("optimization_object.kind", "Expected harness")
        super().__init__(**config)
        self.optimization_object = obj

    @staticmethod
    def delivery_instructions(ctx):
        return AHE_MANIFEST_INSTRUCTIONS

    def prepare_delivery(self, candidate, before, after, state, log, ctx):
        # Only generated runtime artifacts are ignored. Never hide the deletion
        # or alteration of a runtime-looking file present in the parent.
        after = {p: b for p, b in after.items() if p in before or not runtime_path(p)}
        changed = sorted(p for p in before.keys() | after.keys() if before.get(p) != after.get(p))
        try:
            if not changed:
                raise ManifestError("the harness was left unchanged")
            if any(candidate.access(p) != "editable" for p in changed):
                raise ManifestError("edit changed a non-editable path")
            manifest = parse_manifest(agent_reply(state, log, self.config["max_log_bytes"]))
        except ManifestError as exc:
            record_decline(ctx, problem=str(exc))
            return before
        ctx.record("ahe-manifest", manifest)
        return after


def record_decline(ctx, *, problem, attempt_reason=None):
    decline = dict(problem=problem)
    if attempt_reason:
        decline["attempt_reason"] = attempt_reason
    ctx.record("ahe-declined", decline)
    ctx.record("optimize-no-change", dict(reason=attempt_reason or problem))


def runtime_path(path):
    parts = path.split("/")
    ignored = {
        ".git",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        ".cache",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
    }
    return (
        any(
            p in ignored or p == ".env" or (p.startswith(".env.") and p not in {".env.example", ".env.template"})
            for p in parts
        )
        or parts[0] in {"logs", "runs"}
        or path.endswith((".pyc", ".pyo", ".log"))
    )


class ManifestError(ValueError):
    pass


def parse_manifest(reply):
    tagged = re.findall(r"<MANIFEST>(.*?)</MANIFEST>", reply, flags=re.S)
    text = tagged[-1] if tagged else reply.strip()
    try:
        value = json.loads(text)
    except RecursionError:
        raise ManifestError("nesting is too deep") from None
    except (ValueError, TypeError):
        raise ManifestError("manifest is not valid JSON") from None
    if not isinstance(value, dict):
        raise ManifestError("manifest must be an object")
    evidence = value.get("failure_evidence")
    if not isinstance(evidence, list) or any(not isinstance(s, str) or not s.strip() for s in evidence):
        raise ManifestError("failure_evidence must be a list of nonempty strings")
    for name in ("root_cause", "targeted_fix"):
        if not isinstance(value.get(name), str) or not value[name].strip():
            raise ManifestError(f"{name} must be nonempty text")

    def impact(row, fallback=((), ())):
        if not isinstance(row, dict):
            raise ManifestError("predicted impact must be an object")
        result = []
        for key, default in zip(("fix_tasks", "risk_tasks"), fallback, strict=True):
            tasks = row.get(key, row.get("predicted_" + key))
            if tasks is None:
                tasks = list(default)
            if not isinstance(tasks, list) or any(not isinstance(t, str) for t in tasks):
                raise ManifestError(f"{key} must be a string list")
            result.append(tasks)
        return result

    overall = impact(value.get("predicted_impact", {}))
    rows = value.get("changes", [])
    if not isinstance(rows, list):
        raise ManifestError("changes must be a list")
    changes = []
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("path"), str):
            raise ManifestError("each change requires a path")
        fixes, risks = impact(row, overall)
        changes.append(dict(path=row["path"], predicted_fix_tasks=fixes, risk_tasks=risks))
    return dict(
        failure_evidence=evidence,
        root_cause=value["root_cause"].strip(),
        targeted_fix=value["targeted_fix"].strip(),
        changes=changes,
    )


def agent_reply(state, log, limit):
    last = state / "last-message.txt"
    if last.is_file() and not last.is_symlink():
        with last.open(encoding="utf-8", errors="replace") as stream:
            return stream.read(limit)
    with log.open(encoding="utf-8", errors="replace") as stream:
        raw = stream.read(limit)
    messages = []
    for line in raw.splitlines():
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if not isinstance(value, dict):
            continue
        item = value.get("item", {})
        if isinstance(item, dict) and item.get("type") == "agent_message" and isinstance(item.get("text"), str):
            messages.append(item["text"])
        message = value.get("message", {})
        if isinstance(message, dict) and message.get("role") == "assistant":
            content = message.get("content", [])
            if isinstance(content, str):
                messages.append(content)
            elif isinstance(content, list):
                messages.append(
                    "\n".join(p["text"] for p in content if isinstance(p, dict) and isinstance(p.get("text"), str))
                )
        if isinstance(value.get("output"), str):
            messages.append(value["output"])
    return messages[-1] if messages else raw
