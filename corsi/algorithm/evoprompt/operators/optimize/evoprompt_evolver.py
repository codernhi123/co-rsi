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
from corsi.contracts.models import EditReceipt, EditTask, validate_relative_path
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


def _build_request(operation: str, stage_notes: dict, *, template: str, demo_domain: str) -> str:
    if operation == "paraphrase":
        prompt = stage_notes.get("prompt", "")
        if not isinstance(prompt, str) or not prompt.strip():
            raise InvalidOperatorOutput("EvoPrompt paraphrase requires a nonempty source prompt")
        return render_paraphrase_prompt(prompt)
    if operation == "ga":
        prompt1 = stage_notes.get("prompt1", "")
        prompt2 = stage_notes.get("prompt2", "")
        if not isinstance(prompt1, str) or not isinstance(prompt2, str):
            raise InvalidOperatorOutput("EvoPrompt GA requires prompt1 and prompt2")
        return render_ga_prompt(prompt1, prompt2, demo_domain=str(demo_domain or "cls"))
    if operation == "de":
        prompts = tuple(stage_notes.get(f"prompt{i}", "") for i in range(4))
        if any(not isinstance(item, str) for item in prompts):
            raise InvalidOperatorOutput("EvoPrompt DE requires prompt0, prompt1, prompt2, and prompt3")
        return render_de_prompt(
            prompts[0],
            prompts[1],
            prompts[2],
            prompts[3],
            template=str(template or "v1"),
            demo_domain=str(demo_domain or "sim"),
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

    def _resolve_target(self, candidate, target_path: str) -> str:
        if not isinstance(target_path, str) or not target_path:
            raise InvalidOperatorOutput("EvoPrompt requires a target path in focus_paths")
        validate_relative_path(target_path)
        if self.optimization_object is not None and target_path not in self.optimization_object["paths"]:
            raise InvalidOperatorOutput(f"Target path {target_path!r} is outside configured optimization_object")
        if candidate.access(target_path) != "editable":
            raise InvalidOperatorOutput(f"Target path {target_path!r} is not editable under Scope")
        return target_path

    def edit(self, workspace, request, ctx):
        if not isinstance(request, EditTask):
            raise InvalidOperatorOutput("EvoPromptEvolver requires EditTask with target path")
        self._apply_task(workspace, request, ctx)
        summary = f"{request.instruction}\n" + "\n".join(request.feedback)
        return EditReceipt(summary=summary.strip()[:200])

    def optimize(self, candidate, diagnosis, ctx):
        del candidate, diagnosis, ctx
        raise InvalidOperatorOutput(
            "EvoPromptEvolver requires EditTask with a target path and operation or instruction"
        )

    def _apply_generic_edit(self, candidate, target_path: str, current_bytes: bytes, task: EditTask, ctx):
        if getattr(ctx, "llm", None) is None:
            raise InvalidOperatorOutput("Generic EvoPrompt edit requires model capability")
        current_text = current_bytes.decode("utf-8", errors="replace")
        feedback_text = "\n".join(task.feedback).strip()
        instruction = task.instruction.strip() or self.objective
        parts = [f"Instruction:\n{instruction}"]
        if feedback_text:
            parts.append(f"Feedback:\n{feedback_text}")
        parts.append(f"Current prompt ({target_path}):\n{current_text}")
        parts.append("Return ONLY the revised prompt text bracketed with <prompt> and </prompt>.")
        messages = [dict(role="user", content="\n\n".join(parts))]
        if ctx.record is not None:
            ctx.record("evoprompt-edit-input", dict(target_path=target_path, messages=messages))
        raw_reply, _ = invoke_worker(
            ctx,
            "evoprompt-edit-response",
            messages=messages,
            error_artifact="evoprompt-edit-error",
        )
        extracted = extract_final_prompt(raw_reply)
        if not extracted or "\0" in extracted:
            if ctx.record is not None:
                ctx.record("evoprompt-edit-parse-failed", dict(target_path=target_path))
            return
        current_norm = current_text.replace("\r\n", "\n").strip()
        if extracted.replace("\r\n", "\n").strip() != current_norm:
            trailing = "\n" if current_bytes.endswith(b"\n") else ""
            candidate.write_bytes(target_path, (extracted + trailing).encode("utf-8"))

    def _apply_task(self, candidate, task: EditTask, ctx):
        notes = dict(task.stage_notes or {})
        cfg = dict(getattr(ctx, "config", None) or {})
        raw_target = (
            task.focus_paths[0]
            if task.focus_paths
            else (self.optimization_object["paths"][0] if self.optimization_object is not None else "")
        )
        target_path = self._resolve_target(candidate, raw_target)
        current_bytes = candidate.read_bytes(target_path)

        operation = notes.get("operation")
        if operation is None:
            operation = cfg.get("operation")
        if operation is None:
            self._apply_generic_edit(candidate, target_path, current_bytes, task, ctx)
            return
        if operation not in _OPERATIONS:
            raise InvalidOperatorOutput(f"Unknown EvoPrompt operation: {operation!r}")

        if operation == "seed":
            prompt_text = notes.get("prompt", "")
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

        template = str(cfg.get("template") if cfg.get("template") is not None else notes.get("template", "v1"))
        demo_domain = str(
            cfg.get("demo_domain") if cfg.get("demo_domain") is not None else notes.get("demo_domain", "cls")
        )
        request_text = _build_request(operation, notes, template=template, demo_domain=demo_domain)
        max_retries = (
            cfg.get("max_generation_retries")
            if cfg.get("max_generation_retries") is not None
            else notes.get("max_generation_retries", 2)
        )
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
