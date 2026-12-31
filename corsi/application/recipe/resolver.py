# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Component default expansion and field-level provenance for Recipes."""

from __future__ import annotations

from copy import deepcopy

from corsi.adapters.benchmark.profiles import expand_benchmark_reference
from corsi.application.evolution import ahe_path_allowed
from corsi.application.harness import effective_resource_profile, experiment_harness, resource_declaration
from corsi.contracts.recipe import record_user_fields
from corsi.harness.components import evolution_categories, rules
from corsi.harness.registry import harness
from corsi.orchestration.presets import expand_preset_mapping

DEFAULT_AGENT_SYSTEM_PROMPT = (
    "You are a careful assistant solving the user's task. Use the supplied question, "
    "context, skills, and any tools provided for this run. Check your work and follow "
    "the requested output format. Return a clear, concise final answer."
)


def harness_defaults(
    backend: str,
    *,
    raw_target: dict,
    evaluation_only: bool,
    minimal_mode: bool,
    selected=None,
) -> tuple[str | None, dict]:
    """Return component-owned default resource profile and runtime options for a Harness."""
    selected = selected or harness(backend)
    has_env = raw_target.get("environment") is not None
    default_resources = None
    if selected.target_options:
        return None, {}
    if minimal_mode and not evaluation_only:
        if backend == "liteagent":
            default_resources = "benchmark-evolution"
        elif backend == "jiuwenswarm" and not has_env:
            default_resources = "resources"
        elif selected.evolution_profiles:
            default_resources = selected.evolution_profiles[0]

    resources = raw_target.get("resources", default_resources)
    runtime_defaults: dict = {}
    wants_runtime_defaults = minimal_mode or "runtime" not in raw_target
    if selected.direct_target or not wants_runtime_defaults:
        return default_resources, runtime_defaults

    if not selected.external or not has_env:
        runtime_defaults.update(
            {
                "api_key_env": "OPENAI_API_KEY",
                "base_url_env": "OPENAI_BASE_URL",
                "model_env": "MODEL_NAME",
                "max_tokens": 16384 if minimal_mode else 1024,
                "timeout": 300 if minimal_mode else 120,
            }
        )
        if selected.model_api:
            runtime_defaults["model_api"] = selected.wire_api or "chat_completions"

    if backend in ("liteagent", "jiuwenswarm"):
        runtime_defaults.update({"max_turns": 10 if minimal_mode else 3, "failure_policy": "score"})

    liteagent_defaults = backend == "liteagent" and (
        resources == "benchmark-evolution" or (minimal_mode and not evaluation_only)
    )
    external_defaults = not has_env and ("runtime" not in raw_target or minimal_mode)
    if liteagent_defaults:
        runtime_defaults.update(
            {
                "model_api": "chat_completions",
                "enable_file_tools": True,
            }
        )
    elif backend == "jiuwenswarm" and external_defaults:
        runtime_defaults.update(
            {
                "prompt_profile": "qa_skill_v1" if resources == "resources" else "qa_text_v1",
            }
        )
    elif backend in ("claude", "dsh", "pi") and external_defaults:
        runtime_defaults.update(
            {
                "model_api": selected.wire_api or "chat_completions",
            }
        )
    elif backend == "codex" and external_defaults:
        runtime_defaults.update(
            {
                "model_api": "responses",
                "allow_web_search": False,
            }
        )
    return default_resources, runtime_defaults


def worker_defaults(target_backend: str, raw_worker: dict | None, *, operators: dict | None = None) -> dict:
    """Return component-owned default Worker settings for minimal evolution Recipes."""
    from corsi.application.harness import effective_worker

    worker_meta = effective_worker(target_backend, raw_worker, operators=operators)
    if worker_meta["client"] == "corsi.substrate.metering.model_client:AgentCoreClient":
        raw = raw_worker or {}
        defaults: dict = {
            "api_key_env": "OPENAI_API_KEY",
            "max_tokens": None,
            "timeout": 600,
        }
        if raw.get("api_base") is None and raw.get("api_base_env") is None and raw.get("base_url_env") is None:
            defaults["base_url_env"] = "OPENAI_BASE_URL"
        if raw.get("model") is None and raw.get("model_env") is None:
            defaults["model_env"] = "WORKER_MODEL_NAME"
        return defaults
    worker_backend = (raw_worker or {}).get("backend") or target_backend
    selected = harness(worker_backend)
    defaults: dict = {
        "api_key_env": "OPENAI_API_KEY",
        "base_url_env": "OPENAI_BASE_URL",
        "model_env": "WORKER_MODEL_NAME",
        "max_tokens": 32768,
        "max_turns": 1,
        "timeout": 600,
    }
    if selected.model_api:
        wire_api = selected.wire_api or "chat_completions"
        defaults["model_api"] = wire_api
        if wire_api == "chat_completions":
            defaults["upstream_stream"] = True
    return defaults


def _set_default(container: dict, key: str, default_value, path: str, source: str, provenance: dict[str, str]) -> None:
    if key in container:
        return
    container[key] = deepcopy(default_value)
    provenance[path] = source


def _resolve_and_validate_preset_scope(
    doc: dict,
    raw_doc: dict,
    provenance: dict[str, str],
    preset_meta: dict | None,
) -> None:
    if not isinstance(preset_meta, dict) or not preset_meta.get("preset"):
        return
    scope_limit = preset_meta.get("scope_limit")
    if not isinstance(scope_limit, dict):
        return
    target = doc.get("target")
    if not isinstance(target, dict) or not isinstance(target.get("backend"), str):
        return

    preset = preset_meta["preset"]
    backend = target["backend"]
    try:
        selected = harness(backend)
    except ValueError:
        return

    raw_scope = raw_doc.get("scope")
    profile = effective_resource_profile(target, raw_scope if isinstance(raw_scope, dict) else None)
    declarations = rules(
        resource_declaration(selected, target.get("components"), profile=profile, runtime=target.get("runtime"))
    )
    available_cats = sorted(cat for cat, paths in declarations.items() if paths)
    req_editable = scope_limit["editable"]

    if isinstance(raw_scope, dict) and raw_scope.get("editable") is not None:
        user_cats = evolution_categories(raw_scope["editable"], declarations)
        if req_editable != "any":
            disallowed = [cat for cat in user_cats if cat is None or cat not in req_editable]
            if disallowed:
                names = ", ".join(str(c) for c in disallowed)
                raise ValueError(
                    f"Algorithm preset {preset!r} only permits editable {req_editable}; "
                    f"scope.editable contains incompatible category {names}"
                )
        for cat in user_cats:
            if cat is None or cat not in available_cats:
                raise ValueError(
                    f"Algorithm preset {preset!r} cannot edit {raw_scope['editable']}; "
                    f"target {backend!r} ({profile}) exposes {available_cats}"
                )
        return

    if raw_scope is not None:
        return

    if req_editable == "any":
        if preset == "ahe":
            allowed_cats = [
                cat
                for cat in available_cats
                if any(ahe_path_allowed(doc, path) for path in declarations.get(cat, ()))
            ]
            editable = allowed_cats or available_cats
        else:
            editable = ["prompt"] if "prompt" in available_cats else available_cats
    else:
        missing = [cat for cat in req_editable if cat not in available_cats]
        if missing:
            raise ValueError(
                f"Algorithm preset {preset!r} requires editable {req_editable}, "
                f"but target {backend!r} ({profile}) only exposes {available_cats}"
            )
        editable = list(req_editable)

    doc["scope"] = {"editable": editable, "readonly": []}
    provenance["scope.editable"] = f"preset:{preset}"
    provenance["scope.readonly"] = f"preset:{preset}"


def expand_agent_recipe(
    raw_doc: dict,
    *,
    preset_expander=expand_preset_mapping,
) -> tuple[dict, dict[str, str], dict | None]:
    """Expand omitted fields on an Agent Recipe using Harness/Benchmark/Framework defaults.

    Precedence is strictly ``user > preset / profile > component default``.
    Explicitly provided values (even invalid ones) are preserved so validators reject them clearly.
    """
    if not isinstance(raw_doc, dict):
        return raw_doc, {}, None

    doc = deepcopy(raw_doc)
    provenance: dict[str, str] = record_user_fields(raw_doc)

    target = doc.get("target")
    raw_target = raw_doc.get("target") if isinstance(raw_doc.get("target"), dict) else {}
    if isinstance(target, dict):
        _set_default(target, "backend", "liteagent", "target.backend", "default:harness", provenance)

    benchmark_profile: str | None = None
    evaluation = doc.get("evaluation")
    has_preset_key = isinstance(doc.get("orchestrator"), dict) and "preset" in doc["orchestrator"]
    if isinstance(evaluation, dict) and isinstance(evaluation.get("benchmark"), dict):
        raw_bench = evaluation["benchmark"]
        apply_defaults = "profile" in raw_bench or "config" not in raw_bench
        expanded_bench, bench_prov, benchmark_profile = expand_benchmark_reference(
            raw_bench,
            apply_defaults=apply_defaults,
        )
        evaluation["benchmark"] = expanded_bench
        for key, source in bench_prov.items():
            if source != "user" or key not in provenance:
                provenance[key] = source
        if apply_defaults or has_preset_key:
            _set_default(evaluation, "repetitions", 1, "evaluation.repetitions", "default:framework", provenance)
            _set_default(
                evaluation,
                "grading_timeout",
                10,
                "evaluation.grading_timeout",
                "default:framework",
                provenance,
            )
            _set_default(
                evaluation,
                "recovery",
                {"max_retries": 0, "initial_delay": 1, "max_delay": 10},
                "evaluation.recovery",
                "default:framework",
                provenance,
            )

    preset_meta: dict | None = None
    if preset_expander is not None:
        doc, preset_meta = preset_expander(doc, provenance)

    orchestrator = doc.get("orchestrator")
    loop = doc.get("loop")
    has_preset = isinstance(preset_meta, dict) and bool(preset_meta.get("preset"))
    minimal_mode = has_preset or benchmark_profile is not None or ("runtime" not in raw_target)
    evaluation_only = (
        "orchestrator" not in doc
        or (isinstance(orchestrator, dict) and orchestrator.get("use") == "evaluation" and not has_preset)
        or (isinstance(loop, dict) and loop.get("max_attempts") == 0)
    )

    if isinstance(target, dict) and isinstance(target.get("backend"), str):
        backend = target["backend"]
        try:
            benchmark = evaluation.get("benchmark") if isinstance(evaluation, dict) else None
            selected = experiment_harness(backend, benchmark)
        except ValueError:
            selected = None
        if selected is not None:
            default_resources, runtime_defaults = harness_defaults(
                backend,
                raw_target=raw_target,
                evaluation_only=evaluation_only,
                minimal_mode=has_preset,
                selected=selected,
            )
            if default_resources is not None and "resources" not in raw_target:
                _set_default(
                    target,
                    "resources",
                    default_resources,
                    "target.resources",
                    "default:harness",
                    provenance,
                )
            if not selected.preserve_instruction and "system_prompt" not in raw_target:
                _set_default(
                    target,
                    "system_prompt",
                    DEFAULT_AGENT_SYSTEM_PROMPT,
                    "target.system_prompt",
                    "default:harness",
                    provenance,
                )
            if "runtime" not in raw_target or has_preset:
                if "runtime" not in target:
                    target["runtime"] = {}
                if isinstance(target.get("runtime"), dict):
                    runtime = target["runtime"]
                    for key, val in runtime_defaults.items():
                        _set_default(runtime, key, val, f"target.runtime.{key}", "default:harness", provenance)

            fill_worker = has_preset or ("worker" not in raw_doc and "runtime" not in raw_target)
            if not evaluation_only and fill_worker:
                raw_worker = raw_doc.get("worker") if isinstance(raw_doc.get("worker"), dict) else None
                if "worker" not in doc or doc["worker"] is None:
                    doc["worker"] = {}
                if isinstance(doc.get("worker"), dict):
                    orch_ops = orchestrator.get("operators") if isinstance(orchestrator, dict) else None
                    w_defaults = worker_defaults(backend, raw_worker, operators=orch_ops)
                    for key, val in w_defaults.items():
                        _set_default(doc["worker"], key, val, f"worker.{key}", "default:worker", provenance)

    if minimal_mode and (isinstance(doc.get("loop"), dict) or "loop" not in doc):
        if "loop" not in doc:
            doc["loop"] = {}
        if isinstance(doc["loop"], dict):
            _set_default(doc["loop"], "run_seed", 42, "loop.run_seed", "default:framework", provenance)
            _set_default(doc["loop"], "max_retries", 0, "loop.max_retries", "default:framework", provenance)
            _set_default(doc["loop"], "budget", {}, "loop.budget", "default:framework", provenance)

    if benchmark_profile is not None and isinstance(preset_meta, dict):
        preset_meta["benchmark_profile"] = benchmark_profile
    elif benchmark_profile is not None:
        preset_meta = {"benchmark_profile": benchmark_profile}

    if not evaluation_only:
        _resolve_and_validate_preset_scope(doc, raw_doc, provenance, preset_meta)

    return doc, provenance, preset_meta
