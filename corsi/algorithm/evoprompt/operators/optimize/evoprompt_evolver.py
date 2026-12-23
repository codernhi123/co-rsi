# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""EvoPrompt Optimize operator executing paraphrase, GA, DE, and seed materialization."""

from __future__ import annotations

from corsi.algorithm.evoprompt.prompt_templates import (
    extract_final_prompt,
    render_de_prompt,
    render_ga_prompt,
    render_paraphrase_prompt,
)
from corsi.contracts.interfaces import OptimizeOperator
from corsi.contracts.models import validate_relative_path
from corsi.contracts.validation import InvalidOperatorOutput
from corsi.orchestration.worker_capability import invoke_worker
from corsi.substrate.configuration import ConfigurationError, fields, text

_OPERATIONS = frozenset({"seed", "paraphrase", "ga", "de"})


def _normalize_optimization_object(value: object) -> dict | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ConfigurationError("optimization_object", "Expected a mapping")
    parsed = fields(value, {}, ("kind", "paths"))
    if parsed["kind"] != "instruction":
        raise ConfigurationError("optimization_object.kind", "EvoPrompt supports only 'instruction'")
    paths = parsed["paths"]
    if not isinstance(paths, list) or len(paths) != 1 or not isinstance(paths[0], str):
        raise ConfigurationError("optimization_object.paths", "Expected a single relative prompt path")
    validate_relative_path(paths[0])
    return dict(kind="instruction", paths=[paths[0]])


def _build_request(payload: dict) -> str:
    operation = payload.get("operation")
    if operation == "paraphrase":
        prompt = payload.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            raise InvalidOperatorOutput("EvoPrompt paraphrase requires a nonempty source prompt")
        return render_paraphrase_prompt(prompt)
    if operation == "ga":
        prompt1 = payload.get("prompt1")
        prompt2 = payload.get("prompt2")
        if not isinstance(prompt1, str) or not isinstance(prompt2, str):
            raise InvalidOperatorOutput("EvoPrompt GA requires prompt1 and prompt2")
        return render_ga_prompt(prompt1, prompt2, demo_domain=str(payload.get("demo_domain", "cls")))
    if operation == "de":
        prompts = tuple(payload.get(f"prompt{i}") for i in range(4))
        if any(not isinstance(item, str) for item in prompts):
            raise InvalidOperatorOutput("EvoPrompt DE requires prompt0, prompt1, prompt2, and prompt3")
        return render_de_prompt(
            prompts[0],
            prompts[1],
            prompts[2],
            prompts[3],
            template=str(payload.get("template", "v1")),
            demo_domain=str(payload.get("demo_domain", "sim")),
        )
    raise InvalidOperatorOutput(f"Unsupported EvoPrompt operation: {operation!r}")


def _retry_hint(operation: str) -> str:
    if operation == "paraphrase":
        return "Your previous response was empty or invalid. Return a single nonempty instruction variation."
    return (
        "Your previous response did not contain a valid evolved prompt. "
        "Please return a nonempty final prompt bracketed with <prompt> and </prompt>."
    )


class EvoPromptEvolver(OptimizeOperator):
    """Apply EvoPrompt evolutionary operators (paraphrase, GA, DE) to one editable prompt file."""

    implementation_dependencies = (
        render_paraphrase_prompt,
        render_ga_prompt,
        render_de_prompt,
        extract_final_prompt,
    )
    required_capabilities = ("model",)
    metering = "gateway"
    retry_safe = True
    train_only_context = True

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        result = fields(
            config or {},
            dict(
                objective="Improve reusable task-solving prompts through evolutionary search.",
                optimization_object=None,
            ),
        )
        text(result["objective"], "objective")
        result["optimization_object"] = _normalize_optimization_object(result["optimization_object"])
        return result

    def __init__(
        self,
        objective: str = "Improve reusable task-solving prompts through evolutionary search.",
        optimization_object: dict | None = None,
    ):
        # ``objective`` is retained for Experiment ``evolution.objective`` binding compatibility;
        # evolutionary requests use the verbatim upstream EvoPrompt templates directly.
        self.objective = objective
        self.optimization_object = optimization_object

    def _resolve_target(self, candidate, payload: dict) -> str:
        target_path = payload.get("target_path")
        if not isinstance(target_path, str) or not target_path:
            raise InvalidOperatorOutput("EvoPrompt requires a target_path in ctx.inputs['evoprompt']")
        validate_relative_path(target_path)
        if self.optimization_object is not None and target_path not in self.optimization_object["paths"]:
            raise InvalidOperatorOutput(f"Target path {target_path!r} is outside configured optimization_object")
        if candidate.access(target_path) != "editable":
            raise InvalidOperatorOutput(f"Target path {target_path!r} is not editable under Scope")
        return target_path

    def optimize(self, candidate, diagnosis, ctx):
        payload = ctx.inputs.get("evoprompt")
        if not isinstance(payload, dict):
            raise InvalidOperatorOutput("EvoPromptEvolver requires ctx.inputs['evoprompt']")
        operation = payload.get("operation")
        if operation not in _OPERATIONS:
            raise InvalidOperatorOutput(f"Unknown EvoPrompt operation: {operation!r}")
        target_path = self._resolve_target(candidate, payload)
        current_bytes = candidate.read_bytes(target_path)

        if operation == "seed":
            prompt_text = payload.get("prompt")
            if not isinstance(prompt_text, str) or not prompt_text.strip() or "\0" in prompt_text:
                raise InvalidOperatorOutput("EvoPrompt seed prompt must be nonempty UTF-8 text")
            cleaned = prompt_text.strip()
            if ctx.record is not None:
                ctx.record("evoprompt-seed", dict(target_path=target_path, prompt=cleaned))
            current_norm = current_bytes.decode("utf-8", errors="replace").replace("\r\n", "\n").strip()
            if cleaned.replace("\r\n", "\n") != current_norm:
                trailing = "\n" if current_bytes.endswith(b"\n") else ""
                candidate.write_bytes(target_path, (cleaned + trailing).encode("utf-8"))
            return

        request_text = _build_request(payload)
        max_retries = payload.get("max_generation_retries", 2)
        if not isinstance(max_retries, int) or max_retries < 0:
            raise InvalidOperatorOutput("max_generation_retries must be a non-negative integer")

        messages = [dict(role="user", content=request_text)]
        extracted = ""
        for attempt_idx in range(max_retries + 1):
            suffix = "" if attempt_idx == 0 else f"-retry-{attempt_idx}"
            if ctx.record is not None:
                ctx.record(f"evoprompt-{operation}-input{suffix}", dict(operation=operation, messages=messages))
            raw_reply, _ = invoke_worker(
                ctx,
                f"evoprompt-{operation}-response{suffix}",
                messages=messages,
                error_artifact=f"evoprompt-{operation}-error{suffix}",
            )
            extracted = extract_final_prompt(raw_reply)
            if extracted and "\0" not in extracted:
                break
            if attempt_idx < max_retries:
                messages = [
                    dict(role="user", content=request_text),
                    dict(role="assistant", content=raw_reply),
                    dict(role="user", content=_retry_hint(operation)),
                ]

        if not extracted or "\0" in extracted:
            if ctx.record is not None:
                ctx.record(
                    f"evoprompt-{operation}-parse-failed",
                    dict(operation=operation, attempts=max_retries + 1),
                )
            return

        if ctx.record is not None:
            ctx.record(
                f"evoprompt-{operation}-parsed",
                dict(operation=operation, target_path=target_path, prompt=extracted),
            )
        current_norm = current_bytes.decode("utf-8", errors="replace").replace("\r\n", "\n").strip()
        if extracted.replace("\r\n", "\n").strip() != current_norm:
            trailing = "\n" if current_bytes.endswith(b"\n") else ""
            candidate.write_bytes(target_path, (extracted + trailing).encode("utf-8"))
