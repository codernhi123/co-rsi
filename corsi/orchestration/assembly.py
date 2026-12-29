# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Load and bind an orchestration implementation through its entry contract."""

import inspect
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass
from importlib import import_module
from types import MappingProxyType

from corsi.contracts.recipe import orchestrator_ref
from corsi.substrate.configuration import ConfigurationError, fields
from corsi.substrate.process.pythonpath import suggest_pythonpath_hint

from .context import OrchestrationContext


def _validate_dotted_identifier(value, path):
    if not isinstance(value, str) or not value or not all(part.isidentifier() for part in value.split(".")):
        raise ConfigurationError(path, "Expected a dotted Python identifier")
    return value


def _validate_normal_endings(raw, path="orchestrator.normal_endings"):
    if not isinstance(raw, (tuple, list)) or any(not isinstance(item, str) or not item.strip() for item in raw):
        raise ConfigurationError(path, "Expected a tuple or list of nonempty strings")
    return tuple(raw)


def _validate_fixed_operators(raw, path="orchestrator.fixed_operators"):
    if not isinstance(raw, Mapping):
        raise ConfigurationError(path, "Expected a mapping")
    normalized = {}
    for slot, binding in raw.items():
        slot_path = f"{path}.{slot}"
        if not isinstance(slot, str) or not slot:
            raise ConfigurationError(path, "Fixed operator slot names must be nonempty strings")
        if not isinstance(binding, Mapping):
            raise ConfigurationError(slot_path, "Expected a mapping")
        has_use = "use" in binding
        has_module = "module" in binding or "name" in binding
        if has_use and has_module:
            raise ConfigurationError(f"{slot_path}.use", "Use either use or module/name, not both")
        if has_use:
            use_val = binding.get("use")
            if not isinstance(use_val, str) or not use_val:
                raise ConfigurationError(f"{slot_path}.use", "Expected a nonempty string")
        elif has_module:
            _validate_dotted_identifier(binding.get("module"), f"{slot_path}.module")
            if "name" in binding:
                _validate_dotted_identifier(binding.get("name"), f"{slot_path}.name")
        else:
            raise ConfigurationError(slot_path, "Fixed operator must declare 'use' or 'module'/'name'")
        if "config" in binding and not isinstance(binding.get("config"), Mapping):
            raise ConfigurationError(f"{slot_path}.config", "Expected a mapping")
        normalized[slot] = deepcopy(dict(binding))
    return normalized


def validate_orchestrator_ref_mapping(raw, *, path="orchestrator"):
    """Validate a built-in `use` or external `module`/`name` orchestrator reference mapping."""
    if not isinstance(raw, Mapping):
        raise ConfigurationError(path, "Expected a mapping")
    has_use = "use" in raw
    has_module = "module" in raw or "name" in raw
    if has_use and has_module:
        raise ConfigurationError(f"{path}.use", "Use either use or module/name, not both")
    if has_module:
        try:
            ref = fields(dict(raw), {"name": "Orchestrator"}, ("module",))
        except ConfigurationError as exc:
            raise ConfigurationError(
                f"{path}.{exc.path}" if exc.path else path,
                exc.reason,
            ) from None
        _validate_dotted_identifier(ref.get("module"), f"{path}.module")
        _validate_dotted_identifier(ref.get("name"), f"{path}.name")
        return dict(module=ref["module"], name=ref["name"])
    if has_use:
        try:
            ref = fields(dict(raw), {}, ("use",))
        except ConfigurationError as exc:
            raise ConfigurationError(
                f"{path}.{exc.path}" if exc.path else path,
                exc.reason,
            ) from None
        use_val = ref.get("use")
        if not isinstance(use_val, str) or not use_val:
            raise ConfigurationError(f"{path}.use", "Expected a nonempty string")
        return use_val
    raise ConfigurationError(path, "Expected 'use' or 'module'/'name'")


def validate_orchestrator_binding(raw, *, frozen=False):
    """Validate an orchestrator binding using either built-in `use` or external `module`/`name`."""
    if not isinstance(raw, Mapping):
        raise ConfigurationError("orchestrator", "Expected a mapping")
    has_use = "use" in raw
    has_module = "module" in raw or "name" in raw
    if has_use and has_module:
        raise ConfigurationError("orchestrator.use", "Use either use or module/name, not both")

    def _fields_prefixed(data, defaults, required):
        try:
            return fields(dict(data), defaults, required)
        except ConfigurationError as exc:
            raise ConfigurationError(
                "orchestrator." + exc.path if exc.path else "orchestrator",
                exc.reason,
            ) from None

    if has_module:
        defaults = {"config": {}, "name": "Orchestrator"}
        if frozen:
            defaults["normal_endings"] = None
        result = _fields_prefixed(raw, defaults, ("module", "operators"))
        ref_part = validate_orchestrator_ref_mapping(
            {k: result[k] for k in ("module", "name") if k in result},
            path="orchestrator",
        )
        result["module"] = ref_part["module"]
        result["name"] = ref_part["name"]
        raw_cfg = result.get("config")
        if not isinstance(raw_cfg, Mapping):
            raise ConfigurationError("orchestrator.config", "Expected a mapping")
        result["config"] = dict(raw_cfg)
        if frozen:
            endings = result.get("normal_endings")
            if endings is not None:
                result["normal_endings"] = list(_validate_normal_endings(endings, "orchestrator.normal_endings"))
            else:
                result.pop("normal_endings", None)
        return result

    result = _fields_prefixed(raw, dict(use="default", config={}), ("operators",))
    result["use"] = validate_orchestrator_ref_mapping({"use": result.get("use")}, path="orchestrator")
    raw_cfg = result.get("config")
    if not isinstance(raw_cfg, Mapping):
        raise ConfigurationError("orchestrator.config", "Expected a mapping")
    result["config"] = dict(raw_cfg)
    return result


_ORCHESTRATOR_HOOKS = (
    "validate_recipe",
    "validate_scope",
    "validate_loop",
    "derive_operator_defaults",
    "extract_stage_operators",
    "sync_resolved_stage_operators",
    "prepare",
)


class OrchestratorEntry:
    """Canonical entry contract for both built-in modules and external orchestrator classes."""

    def __init__(self, source, *, orchestrator_cls, module_name):
        from corsi.contracts.models import Stage

        self._source = source
        self.orchestrator_cls = orchestrator_cls
        self.module_name = module_name
        raw_configurable = getattr(source, "configurable_operators", None)
        if raw_configurable is None:
            self.configurable_operators = tuple(stage.value for stage in Stage)
        elif isinstance(raw_configurable, (tuple, list)) and all(
            isinstance(item, str) and item for item in raw_configurable
        ):
            self.configurable_operators = tuple(raw_configurable)
        else:
            raise ConfigurationError(
                "orchestrator.configurable_operators",
                "Expected a tuple or list of nonempty strings",
            )
        raw_fixed = getattr(source, "fixed_operators", None)
        self.fixed_operators = {} if raw_fixed is None else _validate_fixed_operators(raw_fixed)
        overlap = sorted(set(self.configurable_operators) & set(self.fixed_operators))
        if overlap:
            raise ConfigurationError(
                "orchestrator.operators",
                f"Slots cannot be both configurable and fixed: {', '.join(overlap)}",
            )
        raw_kinds = getattr(source, "operator_kinds", None)
        if raw_kinds is None:
            self.operator_kinds = {}
        elif isinstance(raw_kinds, Mapping):
            self.operator_kinds = dict(raw_kinds)
        else:
            raise ConfigurationError("orchestrator.operator_kinds", "Expected a mapping")
        raw_splits = getattr(source, "required_training_splits", frozenset({"train", "val"}))
        self.required_training_splits = frozenset(raw_splits)
        raw_endings = getattr(source, "normal_endings", None)
        self.normal_endings = () if raw_endings is None else _validate_normal_endings(raw_endings)
        self.scope_limit = getattr(source, "scope_limit", None)
        self.checkpoint = getattr(source, "checkpoint", None)
        self.retires_orchestrator_seed = bool(getattr(source, "RETIRES_ORCHESTRATOR_SEED", False))
        self.allow_extended_readonly_roles = bool(getattr(source, "ALLOW_EXTENDED_READONLY_ROLES", False))
        for hook_name in _ORCHESTRATOR_HOOKS:
            hook = getattr(source, hook_name, None)
            setattr(self, hook_name, hook if callable(hook) else None)

    @classmethod
    def from_module(cls, module):
        """Wrap a built-in orchestrator module."""
        return cls(module, orchestrator_cls=module.Orchestrator, module_name=module.__name__)

    @classmethod
    def from_class(cls, target, *, module_name=None):
        """Wrap an external orchestrator class."""
        return cls(
            target,
            orchestrator_cls=target,
            module_name=module_name or getattr(target, "__module__", ""),
        )

    def normalize_config(self, raw_config, *, base_dir=None):
        """Normalize raw orchestrator config with optional base_dir forwarding."""
        fn = getattr(self._source, "normalize_config", None)
        if fn is None:
            return fields(raw_config or {}, {})
        params = inspect.signature(fn).parameters
        accepts_var_kw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
        if "base_dir" in params or accepts_var_kw:
            return fn(raw_config, base_dir=base_dir)
        return fn(raw_config)


def reconcile_orchestrator_config(ref, entry, raw_options, *, frozen=False, base_dir=None):
    """Normalize orchestrator config and enforce retired seed keys for non-frozen runs."""
    try:
        options = entry.normalize_config(raw_options, base_dir=base_dir)
    except ConfigurationError as exc:
        raise ConfigurationError(
            "orchestrator.config" + ("." + exc.path if exc.path else ""),
            exc.reason,
        ) from None
    retires_seed = entry.retires_orchestrator_seed
    if not frozen:
        if retires_seed and isinstance(raw_options, Mapping) and "seed" in raw_options:
            raise ConfigurationError(
                "orchestrator.config.seed",
                "Use loop.run_seed instead of orchestrator.config.seed",
            )
        if retires_seed and isinstance(options, dict) and options.get("seed") is None:
            options.pop("seed", None)
    return options


def load(ref, *, base_dir=None):
    parsed = orchestrator_ref(ref)
    if parsed.is_builtin:
        from corsi.orchestration.orchestrator import BUILTINS

        use = parsed.use
        module = BUILTINS.get(use)
        if use == "batch":
            raise ConfigurationError(
                "orchestrator.use",
                "The batch orchestrator was retired. Start a new multi_candidate or opro run, "
                "or resume the archived run with its original CO-RSI version.",
            )
        if module is None:
            raise ConfigurationError("orchestrator.use", "Unknown orchestrator")
        return OrchestratorEntry.from_module(import_module(module))

    module_name = _validate_dotted_identifier(parsed.module, "orchestrator.module")
    class_path = _validate_dotted_identifier(parsed.name or "Orchestrator", "orchestrator.name")
    try:
        module = import_module(module_name)
    except ModuleNotFoundError as exc:
        hint = suggest_pythonpath_hint(module_name, base_dir)
        reason = f"Cannot import orchestrator module {module_name!r}: {exc}"
        if hint:
            reason = f"{reason}. {hint}"
        raise ConfigurationError("orchestrator.module", reason) from None
    target = module
    for part in class_path.split("."):
        if not hasattr(target, part):
            raise ConfigurationError(
                "orchestrator.name",
                f"Attribute {class_path!r} not found in module {module_name!r}",
            )
        target = getattr(target, part)
    if not isinstance(target, type):
        raise ConfigurationError(
            "orchestrator.name",
            f"Orchestrator {parsed.display_name!r} must be a class",
        )
    return OrchestratorEntry.from_class(target, module_name=module_name)


def required_training_splits(ref, *, base_dir=None):
    """Return the task splits needed for a search's evaluation plan."""
    return load(ref, base_dir=base_dir).required_training_splits


def operator_slots(ref, *, base_dir=None):
    """Return required configurable stages and method-owned bindings."""
    entry = load(ref, base_dir=base_dir)
    return entry.configurable_operators, deepcopy(entry.fixed_operators)


def configurable_bindings(ref, operators, *, base_dir=None):
    import re

    from corsi.contracts.models import Stage

    entry = load(ref, base_dir=base_dir)
    required = entry.configurable_operators
    fixed = deepcopy(entry.fixed_operators)
    allow_extended = entry.allow_extended_readonly_roles
    stages = {stage.value for stage in Stage}
    if not isinstance(operators, dict):
        raise ConfigurationError("orchestrator.operators", "Expected a mapping")
    for stage in operators:
        path = f"orchestrator.operators.{stage}"
        if stage in fixed:
            raise ConfigurationError(path, "Implementation is fixed by this orchestrator")
        if stage not in required:
            if allow_extended and isinstance(stage, str) and re.fullmatch(r"[a-z][a-z0-9_]*", stage):
                continue
            raise ConfigurationError(
                path,
                "Stage is not called by this orchestrator" if stage in stages else "Unknown field",
            )
    for stage in required:
        if stage not in operators:
            raise ConfigurationError(f"orchestrator.operators.{stage}", "Required by this orchestrator")
    return required, fixed


@dataclass(frozen=True)
class OrchestratorBinding:
    algorithm: object
    config: dict

    def run(self, runtime, root):
        ctx = OrchestrationContext(MappingProxyType(deepcopy(self.config)), runtime.operators, runtime, root)
        return self.algorithm.run(ctx)

    def recover(self, runtime, root):
        recover = getattr(self.algorithm, "recover", None)
        if recover is None:
            return False
        recover(OrchestrationContext(MappingProxyType(deepcopy(self.config)), runtime.operators, runtime, root))
        return True


def assemble(ref, config, *, base_dir=None):
    return OrchestratorBinding(load(ref, base_dir=base_dir).orchestrator_cls(), deepcopy(config))
