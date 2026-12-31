# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Detached Recipe loading; no run resources or model clients are created here."""

import ast
import copy
import importlib
import inspect
import shutil
import tempfile
import warnings as py_warnings
from collections.abc import Mapping, Sequence
from decimal import Decimal, InvalidOperation
from pathlib import Path

import yaml

from corsi.contracts.models import ScopeSpec
from corsi.contracts.recipe import ResolvedRecipe as ResolvedRecipe
from corsi.contracts.registry import OperatorRegistry, RegistryError
from corsi.kernel.dispatch.worker import ExecutionUncertain, ProcessExecutor, decode
from corsi.orchestration.registry import builtin_registry
from corsi.substrate.configuration import (
    ConfigurationError,
    config_warning,
    fields,
    integer,
    json_copy,
    number,
    stage_overrides,
    text,
)
from corsi.substrate.process.pythonpath import effective_pythonpath_override
from corsi.substrate.storage.scope_guard import ScopeGuard, ScopeWarning, _compile
from corsi.substrate.yaml_config import load_configuration


def bind_scoped_filter(operators, backend, *, registry=None):
    """Freeze the selected Harness into built-in resource Filter options."""
    filter_binding = operators.get("filter")
    if not filter_binding:
        return
    scoped = [entry for entry in (registry or builtin_registry()).list("filter") if entry.bind_backend]
    items = filter_binding if isinstance(filter_binding, list) else [filter_binding]
    for item in items:
        if not isinstance(item, dict):
            continue
        module = item.get("module")
        name = item.get("name")
        use = item.get("use")
        if any((module, name) == (entry.module, entry.implementation) or use == entry.name for entry in scoped):
            options = item.get("config", {})
            item["config"] = dict(options, backend=backend)


def bind_target_scoped_filter(target, operators, *, registry=None):
    """Derive the resource Filter backend from an AgentTarget binding."""
    adapter = target["adapter"]
    if (adapter["module"], adapter["name"]) in {
        ("corsi.adapters.target.agent", "AgentTarget"),
        ("corsi.adapters.target.local", "LocalTarget"),
    }:
        bind_scoped_filter(operators, adapter["config"].get("backend", "liteagent"), registry=registry)


def normalize_target_adapter_config(config, base_dir, *, reference=None):
    """Normalize target adapter configuration for read-only comparison."""
    if reference == ("corsi.adapters.target.sandbox_agent", "SandboxAgentTarget"):
        from corsi.adapters.target.sandbox_agent import SandboxAgentTarget

        return SandboxAgentTarget.normalize_config(config, base_dir=base_dir)
    from corsi.harness.harness_options import normalize_native

    return normalize_native(config, base_dir)


METHODS = dict(
    select="select",
    rollout="plan_rollout",
    diagnose="diagnose",
    optimize="optimize",
    filter="check",
    gate="decide",
    target="execute",
    benchmark="grade",
    client="invoke",
    trainer="train",
    experience="summarize",
    pairwise="compare",
)


class RecipeError(ValueError):
    def __init__(self, errors):
        self.errors = copy.deepcopy(errors)
        super().__init__("; ".join(f"{e['path']}: {e['reason']}" for e in errors))


def _no_secrets(value, path=""):
    if isinstance(value, dict):
        for key, child in value.items():
            location = f"{path}.{key}".strip(".")
            if str(key).lower() in {
                "api_key",
                "password",
                "authorization",
                "access_token",
                "secret",
            }:
                raise ConfigurationError(location, "Use a credential environment reference")
            _no_secrets(child, location)
    elif isinstance(value, list):
        for i, child in enumerate(value):
            _no_secrets(child, f"{path}[{i}]")


def load_recipe(
    path: str | Path,
    *,
    content: bytes | str | None = None,
    validation_timeout: float = 20,
    registry: OperatorRegistry | None = None,
    components: bool = True,
    cancelled=lambda: False,
    frozen: bool = False,
    pythonpath_override=None,
) -> ResolvedRecipe:
    path = Path(path).resolve(strict=content is None)
    try:
        raw = (
            path.read_bytes()
            if content is None
            else (content.encode("utf-8") if isinstance(content, str) else content)
        )
        data = load_configuration(raw)
    except (yaml.YAMLError, ConfigurationError, RecursionError) as exc:
        reason = getattr(exc, "problem", None) or "Invalid YAML mapping"
        raise RecipeError([dict(path="recipe", reason=reason)]) from None
    try:
        return normalize_recipe(
            data,
            base_dir=path.parent,
            validation_timeout=validation_timeout,
            registry=registry,
            components=components,
            cancelled=cancelled,
            frozen=frozen,
            pythonpath_override=effective_pythonpath_override(pythonpath_override),
        )
    except RecursionError:
        raise RecipeError([dict(path="recipe", reason="Recursive YAML aliases are unsupported")]) from None


_PACKAGE_ROOT = Path(__file__).resolve().parents[1]


def _resource(value, base, path):
    raw = text(value, path)
    if raw.startswith("pkg:corsi/"):
        rel = raw.removeprefix("pkg:corsi/")
        parts = rel.split("/")
        if not rel or any(part in ("", ".", "..") for part in parts):
            raise ConfigurationError(path, f"Invalid package resource path: {raw!r}")
        resolved = (_PACKAGE_ROOT.joinpath(*parts)).resolve()
        if not resolved.is_relative_to(_PACKAGE_ROOT):
            raise ConfigurationError(path, f"Package resource path escapes corsi package: {raw!r}")
        return str(resolved)
    return str((base / raw).resolve())


def _patterns(value, path):
    if not isinstance(value, list) or any(not isinstance(v, str) for v in value):
        raise ConfigurationError(path, "Expected a list of path patterns")
    for pattern in value:
        try:
            _compile(pattern)
        except ValueError:
            raise ConfigurationError(path, "Unsupported path pattern") from None
    return sorted(set(value))


def _reference_fields(value, required=()):
    result = fields(value, {"config": {}, "metering": None}, required)
    if "metering" in value and result["metering"] not in ("gateway", "external", "none"):
        raise ConfigurationError("metering", "Expected gateway, external or none")
    if result["metering"] is None:
        result.pop("metering")
    if not isinstance(result["config"], dict):
        raise ConfigurationError("config", "Expected a mapping")
    return result


def _reference(value):
    result = _reference_fields(value, ("module", "name"))
    for key in ("module", "name"):
        text(result[key], key)
        if not all(part.isidentifier() for part in result[key].split(".")):
            raise ConfigurationError(key, "Expected a dotted Python identifier")
    return result


def validate_operator_binding(value, *, partial=False, stage=None):
    """Validate the binding envelope before resolving a registry alias."""
    workspace = None
    if isinstance(value, dict) and "workspace" in value:
        if stage != "optimize":
            raise ConfigurationError("workspace", "Only Optimize accepts a workspace policy")
        value = dict(value)
        workspace = value.pop("workspace")
        try:
            workspace = fields(workspace, dict(max_operations=None, resource_validator=None))
            if workspace["max_operations"] is not None:
                integer(workspace["max_operations"], "max_operations", 1)
            if workspace["resource_validator"] is not None:
                from corsi.harness.registry import normalize_resource_validator

                try:
                    normalize_resource_validator(workspace["resource_validator"])
                except ValueError as exc:
                    raise ConfigurationError("resource_validator", str(exc)) from None
        except ConfigurationError as exc:
            raise ConfigurationError(".".join(filter(None, ("workspace", exc.path))), exc.reason) from None
    if isinstance(value, dict) and "use" in value:
        if "module" in value or "name" in value:
            raise ConfigurationError("use", "Use either use or module/name, not both")
        result = _reference_fields(value, ("use",))
        text(result["use"], "use")
    elif partial and isinstance(value, dict) and not value.keys() & {"module", "name"}:
        result = _reference_fields(value)
    else:
        result = _reference(value)
    if workspace is not None:
        result["workspace"] = workspace
    return result


_STANDARD_ORTHOGONAL_SLOTS = frozenset({"select", "rollout", "diagnose", "optimize", "filter", "gate"})


def _validate_single_orthogonal_binding(
    path,
    slot,
    binding,
    *,
    available_caps,
    allow_unused_optimize_model=False,
    check_capabilities=True,
    errors,
):
    has_use = isinstance(binding, Mapping) and isinstance(binding.get("use"), str) and bool(binding.get("use"))
    has_plugin = (
        isinstance(binding, Mapping)
        and isinstance(binding.get("module"), str)
        and bool(binding.get("module"))
        and isinstance(binding.get("name"), str)
        and bool(binding.get("name"))
    )
    if not isinstance(binding, Mapping) or (not has_use and not has_plugin):
        errors.append(
            dict(path=path, reason="Operator binding must be a mapping with nonempty 'use' or 'module'/'name'")
        )
        return
    permission = binding.get("permission", "workspace_write" if slot == "optimize" else "readonly")
    if permission not in ("readonly", "workspace_write"):
        errors.append(dict(path=path, reason=f"Unsupported permission declaration: {permission!r}"))
        return
    if slot != "optimize" and permission == "workspace_write":
        errors.append(
            dict(
                path=path,
                reason="Only the optimize slot may declare workspace_write permission",
            )
        )
    writes_insights = binding.get("writes_insights", False)
    if not isinstance(writes_insights, bool):
        errors.append(dict(path=path, reason="writes_insights must be a boolean"))
    elif writes_insights and (slot == "optimize" or permission == "workspace_write"):
        errors.append(dict(path=path, reason="EditOperator cannot declare writes_insights=True"))
    required = binding.get("required_capabilities", ())
    if not isinstance(required, (tuple, list)) or any(not isinstance(cap, str) for cap in required):
        errors.append(dict(path=path, reason="required_capabilities must be a sequence of strings"))
        return
    if not check_capabilities:
        return
    required_set = set(required)
    unused_optimize_model = (
        slot == "optimize" and required_set and required_set <= {"model", "llm"} and allow_unused_optimize_model
    )
    missing = sorted(required_set - available_caps)
    if missing and not unused_optimize_model:
        errors.append(dict(path=path, reason=f"Unsatisfied capabilities: {', '.join(missing)}"))


def _available_capabilities(
    slot: str,
    *,
    worker_present: bool,
    trainer_present: bool,
    worker_operations: Sequence[str] | None = None,
    has_experience_model: bool = False,
) -> set[str]:
    if slot == "experience":
        return {"model"} if has_experience_model else set()
    supported: set[str] = set()
    if worker_present:
        supported.update({"model", "llm"})
        if worker_operations is None or "edit" in worker_operations:
            supported.add("agent")
            if slot == "optimize":
                supported.add("worker_edit")
    if trainer_present:
        if slot in ("optimize", "diagnose"):
            supported.add("model_catalog")
        if slot == "optimize":
            supported.add("trainer")
    return supported


def validate_orthogonal_bindings(
    operators_spec,
    *,
    worker_present,
    trainer_present,
    allow_unused_optimize_model=False,
    check_capabilities=True,
):
    """Validate standard 6 slots, filter lists, extended readonly slots and capabilities."""
    errors = []
    if not isinstance(operators_spec, Mapping):
        return [dict(path="operators", reason="operators section must be a mapping")]
    for slot, raw in sorted(operators_spec.items()):
        path = f"operators.{slot}"
        slot_caps = frozenset(
            _available_capabilities(
                slot,
                worker_present=worker_present,
                trainer_present=trainer_present,
            )
        )
        if slot == "filter" and isinstance(raw, list):
            if not raw:
                errors.append(dict(path=path, reason="Filter operator list must be nonempty"))
                continue
            for idx, item in enumerate(raw):
                _validate_single_orthogonal_binding(
                    f"{path}[{idx}]",
                    slot,
                    item,
                    available_caps=slot_caps,
                    allow_unused_optimize_model=allow_unused_optimize_model,
                    check_capabilities=check_capabilities,
                    errors=errors,
                )
            continue
        _validate_single_orthogonal_binding(
            path,
            slot,
            raw,
            available_caps=slot_caps,
            allow_unused_optimize_model=allow_unused_optimize_model,
            check_capabilities=check_capabilities,
            errors=errors,
        )
    return errors


def _operator_reference(value, stage, registry):
    if stage == "filter" and isinstance(value, list):
        if not value:
            raise ConfigurationError("", "Filter operator list must be nonempty")
        return [_operator_reference(item, "filter", registry) for item in value]
    result = validate_operator_binding(value, stage=stage)
    if "use" in result:
        try:
            entry = registry.resolve_role(stage, result.pop("use"))
        except RegistryError as exc:
            raise ConfigurationError("use", str(exc)) from None
        result.update(module=entry.module, name=entry.implementation)
    return result


def _bind_method_signature(cls, name, *args, **keywords):
    raw = inspect.getattr_static(cls, name)
    func = getattr(cls, name)
    if isinstance(raw, (staticmethod, classmethod)):
        inspect.signature(func).bind(*args, **keywords)
    else:
        inspect.signature(func).bind(None, *args, **keywords)


_PRIVATE_INTERNAL_PREFIXES = ("corsi.kernel", "corsi.substrate")


def _is_private_internal_module(name: str) -> bool:
    return any(name == prefix or name.startswith(prefix + ".") for prefix in _PRIVATE_INTERNAL_PREFIXES)


def _scan_private_orchestrator_imports(module) -> list[str]:
    """Scan an external orchestrator source file for direct imports of private kernel/substrate modules."""
    try:
        source_path = inspect.getsourcefile(module) or getattr(module, "__file__", None)
    except TypeError:
        source_path = getattr(module, "__file__", None)
    if not isinstance(source_path, str) or not source_path:
        return []
    path = Path(source_path)
    if not path.is_file() or path.suffix != ".py":
        return []
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except (OSError, SyntaxError, ValueError):
        return []
    private: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if _is_private_internal_module(alias.name):
                    private.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            mod = node.module
            if _is_private_internal_module(mod):
                private.add(mod)
            elif mod == "corsi":
                for alias in node.names:
                    if alias.name in ("kernel", "substrate"):
                        private.add(f"corsi.{alias.name}")
    return sorted(private)


def _check_orchestrator(reference):
    module_name = reference.get("module")
    class_path = reference.get("name") or "Orchestrator"
    module = importlib.import_module(module_name)
    cls = module
    for part in class_path.split("."):
        cls = getattr(cls, part)
    if not isinstance(cls, type):
        raise ConfigurationError("name", f"Orchestrator {module_name}:{class_path} must be a class")
    if not callable(getattr(cls, "run", None)):
        raise ConfigurationError("", "Orchestrator must define a callable run(self, ctx) method")
    try:
        _bind_method_signature(cls, "run", None)
    except TypeError:
        raise ConfigurationError(
            "",
            "Orchestrator run method must accept at least one positional ctx argument",
        ) from None
    try:
        cls()
    except Exception as exc:
        raise ConfigurationError(
            "",
            f"Orchestrator cannot be instantiated without arguments ({type(exc).__name__})",
        ) from None
    from corsi.orchestration.assembly import OrchestratorEntry

    try:
        entry = OrchestratorEntry.from_class(cls)
    except ConfigurationError as exc:
        raise ConfigurationError(exc.path.removeprefix("orchestrator."), exc.reason) from None
    for slot, binding in entry.fixed_operators.items():
        try:
            validate_operator_binding(binding, stage=slot)
        except ConfigurationError as exc:
            err_path = ".".join(filter(None, ("fixed_operators", slot, exc.path)))
            raise ConfigurationError(err_path, exc.reason) from None
    private_imports = _scan_private_orchestrator_imports(module)
    warnings = [
        config_warning(
            "orchestrator.module",
            f"External orchestrator imports private internal module '{mod}'; prefer corsi.orchestration.sdk",
        )
        for mod in private_imports
    ]
    return dict(ok=True, warnings=warnings)


class ComponentCheck:
    """Import and validate a selected implementation inside the supervised worker."""

    @staticmethod
    def check(reference, kind, base_dir):
        try:
            if kind == "orchestrator":
                return _check_orchestrator(reference)
            module = importlib.import_module(reference["module"])
            cls = module
            for part in reference["name"].split("."):
                cls = getattr(cls, part)
            arity_map = dict(
                select=3,
                rollout=4,
                diagnose=3,
                optimize=3,
                filter=5,
                gate=3,
                target=2,
                benchmark=2,
                client=0,
                trainer=0,
                experience=2,
                pairwise=2,
            )
            if kind not in METHODS:
                if getattr(cls, "permission", "readonly") == "workspace_write":
                    raise ConfigurationError(
                        "",
                        "Extended readonly role cannot declare workspace_write permission",
                    )
                method = "run"
                if not callable(getattr(cls, method, None)):
                    raise ConfigurationError("", "Missing required method")
                arity = 2
            else:
                if (
                    kind in ("select", "rollout", "diagnose", "filter", "gate")
                    and getattr(cls, "permission", "readonly") == "workspace_write"
                ):
                    raise ConfigurationError(
                        "",
                        f"Readonly stage {kind!r} cannot declare workspace_write permission",
                    )
                method = METHODS[kind]
                arity = arity_map[kind]
                if kind != "benchmark" and not callable(getattr(cls, method, None)):
                    if kind == "optimize" and callable(getattr(cls, "edit", None)):
                        method, arity = "edit", 3
                    elif kind in ("select", "rollout", "diagnose", "filter", "gate") and callable(
                        getattr(cls, "run", None)
                    ):
                        method, arity = "run", 2
                    else:
                        raise ConfigurationError("", "Missing required method")
            keywords = {"timeout": 1} if kind in ("target", "benchmark") else {}
            if kind == "client":
                keywords = {"messages": []}
            if kind == "trainer":
                keywords = dict(parent_ref=None, records=[], recipe_config=None, output_model_id="")
            if kind == "pairwise":
                keywords = {"context": {}}
            if kind != "benchmark":
                _bind_method_signature(cls, method, *([None] * arity), **keywords)

            def _default_resolve(cfg, *, base_dir):
                del base_dir
                return fields(cfg or {}, {})

            resolve_config = (
                cls.resolve_config
                if kind == "benchmark"
                else getattr(cls, "normalize_config", _default_resolve)
            )
            options = reference["config"]
            session = None
            if kind in ("select", "rollout", "diagnose", "optimize", "filter", "gate") and "session" in options:
                from corsi.adapters.worker.continuous_session.turn import session_options

                session = session_options(options)
                if session:
                    scope = getattr(cls, "session_scope", None)
                    if not callable(scope):
                        raise ConfigurationError(
                            "config.session.enabled", "Operator must implement session_scope(ctx)"
                        )
                    _bind_method_signature(cls, "session_scope", None)
                else:
                    options = {key: value for key, value in options.items() if key != "session"}
            config = resolve_config(options, base_dir=Path(base_dir))
            if session and not session_options(config):
                raise ConfigurationError("config.session.enabled", "Operator dropped the enabled session")
            config = json_copy(config)
            _no_secrets(config)
            if kind in ("target", "pairwise", "trainer"):
                inspect.signature(cls.from_runtime).bind(config, {})
            elif kind != "benchmark":
                inspect.signature(cls).bind(**config)
            if kind == "benchmark":
                inspect.signature(cls.prepare).bind(config, None)
                inspect.signature(cls.create).bind({}, None)
                _bind_method_signature(cls, "grade", None, None, timeout=1)
                no_model = getattr(cls, "no_model", False)
                if no_model is not True and no_model is not False:
                    raise ConfigurationError("", "Benchmark no_model must be a boolean")
            capabilities = getattr(cls, "required_capabilities", ())
            if not isinstance(capabilities, (tuple, list)) or any(not isinstance(v, str) for v in capabilities):
                raise ConfigurationError("", "Invalid required_capabilities declaration")
            metering = reference.get("metering", getattr(cls, "metering", "none"))
            if metering not in ("gateway", "external", "none"):
                raise ConfigurationError("metering", "Invalid metering declaration")
            default_mode = "subprocess" if kind in ("optimize", "diagnose") else "in_process"
            info = dict(
                metering=metering,
                retry_safe=getattr(cls, "retry_safe", False),
                required_capabilities=sorted(set(capabilities)),
                execution_mode=getattr(cls, "execution_mode", default_mode),
            )
            writes_insights = getattr(cls, "writes_insights", False)
            if not isinstance(writes_insights, bool):
                raise ConfigurationError("", "Invalid writes_insights declaration")
            if kind == "optimize" and writes_insights:
                raise ConfigurationError("", "EditOperator cannot declare writes_insights=True")
            info["writes_insights"] = writes_insights
            if kind == "target" and hasattr(cls, "broker_requirements"):
                from corsi.substrate.sandbox.options import normalize_target_requirements

                declaration = cls.broker_requirements(copy.deepcopy(config))
                try:
                    declared = normalize_target_requirements(declaration)
                except ValueError as exc:
                    raise ConfigurationError("broker_requirements", str(exc)) from None
                if declared is not None:
                    _no_secrets(declared)
                    info["broker_requirements"] = declared
            if kind == "diagnose":
                formats = getattr(cls, "provided_plan_formats", ())
                if not isinstance(formats, (tuple, list)) or any(
                    not isinstance(value, str) or not value.strip() for value in formats
                ):
                    raise ConfigurationError("", "Invalid provided_plan_formats declaration")
                if formats:
                    info["provided_plan_formats"] = sorted(set(formats))
            if kind == "optimize":
                info["uses_worker_edit"] = bool(
                    "worker_edit" in info["required_capabilities"] or getattr(cls, "supports_worker_edit", False)
                )
            operations = getattr(cls, "worker_operations", ())
            operation_resolver = getattr(cls, "configured_operations", None)
            if kind == "client" and isinstance(config, dict) and config.get("source") == "candidate_snapshot":
                info["worker_source"] = "candidate_snapshot"
            if kind == "client" and operation_resolver is not None:
                operations = operation_resolver(config)
                info["worker_backend"] = config["backend"]
            backend = getattr(cls, "required_worker_backend", None)
            if kind == "optimize" and backend is not None:
                info["required_worker_backend"] = backend
            retry = getattr(cls, "configured_retry_safe", None)
            if retry is not None:
                info["retry_safe"] = retry(config)
            if kind == "client" and operations:
                info["worker_operations"] = sorted(set(operations))
            if kind == "client" and getattr(cls, "usage_protocol", None) is not None:
                info["usage_protocol"] = cls.usage_protocol
            if not isinstance(info["retry_safe"], bool):
                raise ConfigurationError("", "retry_safe must be boolean")
            timeout_field = {"target": "execution_timeout", "benchmark": "grading_timeout"}.get(kind)
            if timeout_field:
                if kind == "benchmark":
                    from corsi.contracts.benchmark import DEFAULT_GRADING_TIMEOUT

                    timeout = getattr(cls, timeout_field, DEFAULT_GRADING_TIMEOUT)
                else:
                    timeout = getattr(cls, timeout_field)
                info[timeout_field] = number(timeout, timeout_field)
            from corsi.substrate.input_resources import declarations

            resources = declarations(cls, config)
            return dict(config=config, implementation=info, input_resources=resources)
        except ConfigurationError as exc:
            return dict(error=dict(path=exc.path, reason=exc.reason))
        except ModuleNotFoundError as exc:
            from corsi.substrate.process.pythonpath import suggest_pythonpath_hint

            hint = suggest_pythonpath_hint(reference.get("module", ""), Path(base_dir) if base_dir else None)
            reason = f"Component check failed ({type(exc).__name__})"
            if hint:
                reason = f"{reason}: {hint}"
            return dict(error=dict(path="", reason=reason))
        except Exception as exc:
            # Arbitrary constructor/import exceptions can contain configuration values.
            return dict(error=dict(path="", reason=f"Component check failed ({type(exc).__name__})"))


def _normalize_observability(config):
    # Keep default fields out of the normalized Recipe to preserve frozen identity.
    defaults = dict(
        batch_size=32,
        flush_interval=0.25,
        log_level="INFO",
        queue_bytes=1048576,
        segment_bytes=4194304,
        retained_segments=16,
    )
    value = fields(config.pop("observability"), defaults)
    for key in ("batch_size", "queue_bytes", "segment_bytes", "retained_segments"):
        integer(value[key], key, 1)
    if value["log_level"] not in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"):
        raise ConfigurationError("log_level", "Invalid logging level")
    number(value["flush_interval"], "flush_interval")
    if value["flush_interval"] > 60:
        raise ConfigurationError("flush_interval", "Maximum is 60 seconds")
    if value != defaults:
        config["observability"] = value


def _normalize_components(
    mapping: Mapping,
    *,
    base_dir: str | Path,
    validation_timeout: float = 20,
    registry: OperatorRegistry | None = None,
    components: bool = True,
    cancelled=lambda: False,
    required_operators,
    operator_kinds=None,
    orchestrator_check=None,
    sub_orchestrator_checks=None,
) -> ResolvedRecipe:
    if registry is None:
        registry = builtin_registry()
    errors, implementations, resources, collected_warnings = [], {}, {}, []

    def checked(path, action):
        try:
            return action()
        except ConfigurationError as exc:
            errors.append(dict(path=".".join(filter(None, (path, exc.path))), reason=exc.reason))
        except (TypeError, ValueError, RecursionError):
            errors.append(dict(path=path, reason="Invalid configuration"))
        return None

    def structure():
        _no_secrets(mapping)
        value = json_copy(dict(mapping) if isinstance(mapping, Mapping) else mapping)
        if isinstance(value, dict) and "scope_limit" in value:
            raise ConfigurationError(
                "scope_limit",
                "scope_limit is declared by the algorithm library and cannot be set in a Recipe",
            )
        return fields(
            value,
            {"worker": None, "trainer": None, "loop": {}, "experience": None, "observability": {}},
            ("name", "target", "scope", "operators", "evaluation"),
        )

    config = checked("", structure)
    if config is None:
        raise RecipeError(errors)
    checked("observability", lambda: _normalize_observability(config))
    checked("name", lambda: text(config["name"], ""))
    checked("validation_timeout", lambda: number(validation_timeout, ""))
    base = Path(base_dir).resolve()

    def target_fields():
        t = fields(config["target"], {"exclude": [], "context": None}, ("source", "include", "adapter"))
        t["source"] = _resource(t["source"], base, "source")
        if t["context"] is None:
            t.pop("context")
        else:
            t["context"] = _resource(t["context"], base, "context")
        for k in ("include", "exclude"):
            t[k] = _patterns(t[k], k)
        if not t["include"]:
            raise ConfigurationError("include", "At least one managed file pattern is required")
        return t

    target = checked("target", target_fields)

    def scope_fields():
        s = fields(config["scope"], dict(editable=[], readonly=[], no_access=[]))
        s = {k: _patterns(v, k) for k, v in s.items()}
        with py_warnings.catch_warnings(record=True) as caught:
            py_warnings.simplefilter("always", ScopeWarning)
            ScopeGuard(ScopeSpec(s["editable"], s["readonly"], s["no_access"]))
        for item in caught:
            if issubclass(item.category, ScopeWarning):
                collected_warnings.append(config_warning("scope", str(item.message)))
        return s

    scope = checked("scope", scope_fields)

    def loop_fields():
        loop = fields(
            config["loop"],
            dict(
                max_attempts=1,
                candidate_train=False,
                run_seed=0,
                stage_timeout=60,
                stage_overrides={},
                max_retries=2,
                scheduling={},
                total_timeout=None,
                budget={},
            ),
        )
        if not isinstance(loop["candidate_train"], bool):
            raise ConfigurationError("candidate_train", "Expected a boolean")
        if not loop["candidate_train"]:
            loop.pop("candidate_train")
        for k in ("max_attempts", "max_retries"):
            integer(loop[k], k, 0)
        from corsi.substrate.configuration import scheduling_options

        scheduling = scheduling_options(loop.pop("scheduling"))
        if scheduling:
            loop["scheduling"] = scheduling
        integer(loop["run_seed"], "run_seed")
        number(loop["stage_timeout"], "stage_timeout")
        raw_operators = config.get("operators")
        extra_stages = tuple(k for k in raw_operators if isinstance(k, str)) if isinstance(raw_operators, dict) else ()
        overrides = stage_overrides(
            loop.pop("stage_overrides"),
            loop["stage_timeout"],
            extra_stages=extra_stages,
        )
        if overrides:
            loop["stage_overrides"] = overrides
        if loop["total_timeout"] is not None:
            number(loop["total_timeout"], "total_timeout")
        b = fields(
            loop["budget"],
            dict(
                token_limit=None,
                cost_limit=None,
                gpu_hours_limit=None,
                currency="USD",
                cost_basis="estimate",
                price_file=None,
            ),
        )
        if b["token_limit"] is not None:
            integer(b["token_limit"], "budget.token_limit", 0)
        if b["gpu_hours_limit"] is not None:
            number(b["gpu_hours_limit"], "budget.gpu_hours_limit", inclusive=True)
            b["gpu_hours_limit"] = float(b["gpu_hours_limit"])
        else:
            b.pop("gpu_hours_limit", None)
        if b["cost_limit"] is not None:
            try:
                cost = Decimal(str(b["cost_limit"]))
                if not cost.is_finite() or cost < 0:
                    raise InvalidOperation
                b["cost_limit"] = str(cost.normalize())
            except InvalidOperation:
                raise ConfigurationError("budget.cost_limit", "Expected a nonnegative decimal") from None
        if b["cost_basis"] not in ("estimate", "provider"):
            raise ConfigurationError("budget.cost_basis", "Unknown cost basis")
        currency = b["currency"]
        if not isinstance(currency, str) or len(currency) != 3:
            raise ConfigurationError("budget.currency", "Expected a three-letter currency")
        if not currency.isascii() or not currency.isalpha() or not currency.isupper():
            raise ConfigurationError("budget.currency", "Expected a three-letter currency")
        if b["price_file"] is not None:
            b["price_file"] = _resource(b["price_file"], base, "budget.price_file")
        loop["budget"] = b
        return loop

    loop = checked("loop", loop_fields)

    def evaluation_fields():
        e = fields(
            config["evaluation"],
            dict(
                repetitions=1,
                execution_timeout=None,
                grading_timeout=None,
                total_timeout=None,
                recovery={},
                primary_metric=None,
                pairwise=None,
            ),
            ("benchmark",),
        )
        if e["pairwise"] is None:
            e.pop("pairwise")  # optional port; absent keeps existing recipes byte-identical
        if e["primary_metric"] is not None:
            text(e["primary_metric"], "primary_metric")
        integer(e["repetitions"], "repetitions", 1)
        for k in ("execution_timeout", "grading_timeout", "total_timeout"):
            if e[k] is not None:
                number(e[k], k)
        r = fields(e["recovery"], dict(max_retries=2, initial_delay=1, max_delay=30))
        integer(r["max_retries"], "recovery.max_retries", 0)
        for k in ("initial_delay", "max_delay"):
            number(r[k], "recovery." + k, inclusive=True)
        if r["max_delay"] < r["initial_delay"]:
            raise ConfigurationError("recovery.max_delay", "Must be at least initial_delay")
        e["recovery"] = r
        return e

    evaluation = checked("evaluation", evaluation_fields)
    operators = checked("operators", lambda: fields(config["operators"], {}, required_operators))

    def worker_fields(value=None, *, named=True):
        if value is None:
            value = config["worker"]
        if value is None:
            return None
        defaults = {"normalization": {}, **({"models": None} if named else {})}
        w = fields(value, defaults, ("client", "provider", "model_name"))
        declared = w.pop("models", None)
        if declared is not None:
            if not isinstance(declared, dict) or not declared:
                raise ConfigurationError("models", "Expected a nonempty mapping of named models")
            for name in declared:
                if (
                    not isinstance(name, str)
                    or not name
                    or any(c not in "abcdefghijklmnopqrstuvwxyz0123456789_-" for c in name)
                ):
                    raise ConfigurationError("models", "Model names use lowercase letters, digits, - and _")
            models_out = {}
            for name, entry in sorted(declared.items()):
                try:
                    models_out[name] = worker_fields(entry, named=False)
                except ConfigurationError as exc:
                    sub_path = ".".join(filter(None, (f"models.{name}", exc.path)))
                    raise ConfigurationError(sub_path, exc.reason) from None
            w["models"] = models_out
        for k in ("provider", "model_name"):
            text(w[k], k)
        w["normalization"] = fields(
            w["normalization"],
            dict(
                input_includes_cache=True,
                output_includes_reasoning=True,
                absent_cache_is_zero=False,
            ),
        )
        for k, v in w["normalization"].items():
            if not isinstance(v, bool):
                raise ConfigurationError("normalization." + k, "Expected boolean")
        return w

    worker = checked("worker", worker_fields)
    trainer = checked(
        "trainer",
        lambda: None if config["trainer"] is None else _reference(config["trainer"]),
    )
    if trainer is not None:
        config["trainer"] = trainer

    def experience_fields():
        if config["experience"] is None:
            return None
        e = fields(config["experience"], {"timeout": 60, "model": None}, ("operator",))
        number(e["timeout"], "timeout")
        if e["model"] is not None:
            e["model"] = worker_fields(e["model"], named=False)
        return e

    experience = checked("experience", experience_fields)
    references = []
    if target:
        references.append(("target.adapter", target, "adapter", "target"))
    if evaluation:
        references.append(("evaluation.benchmark", evaluation, "benchmark", "benchmark"))
        if "pairwise" in evaluation:
            references.append(("evaluation.pairwise", evaluation, "pairwise", "pairwise"))
    if worker:
        references.append(("worker.client", worker, "client", "client"))
        for name, model in (worker.get("models") or {}).items():
            references.append((f"worker.models.{name}.client", model, "client", "client"))
    if trainer:
        references.append(("trainer", config, "trainer", "trainer"))
    if operators:
        for k, op_val in operators.items():
            op_kind = (operator_kinds or {}).get(k, k)
            if k == "filter" and isinstance(op_val, list):
                if not op_val:
                    errors.append(dict(path="operators.filter", reason="Filter operator list must be nonempty"))
                    continue
                for idx in range(len(op_val)):
                    references.append((f"operators.filter[{idx}]", op_val, idx, "filter"))
            else:
                references.append((f"operators.{k}", operators, k, op_kind))
    if experience:
        references.append(("experience.operator", experience, "operator", "experience"))
        if experience["model"]:
            references.append(("experience.model.client", experience["model"], "client", "client"))

    enriched_operators = None
    if operators:

        def _enrich_for_orthogonal_check(slot, raw):
            if not isinstance(raw, dict):
                return raw
            item = dict(raw)
            if isinstance(item.get("use"), str) and item.get("use"):
                try:
                    entry = registry.resolve_role(slot, item["use"])
                    item.setdefault("permission", entry.permission)
                    item.setdefault("writes_insights", entry.writes_insights)
                    item.setdefault("required_capabilities", entry.required_capabilities)
                except RegistryError:
                    pass
            return item

        enriched_operators = {}
        for slot, raw in operators.items():
            if slot == "filter" and isinstance(raw, list):
                enriched_operators[slot] = [_enrich_for_orthogonal_check(slot, elem) for elem in raw]
            else:
                enriched_operators[slot] = _enrich_for_orthogonal_check(slot, raw)

    def benchmark_reference(value, resolve):
        try:
            return _reference(resolve(value))
        except ValueError as exc:
            raise ConfigurationError("", str(exc)) from exc

    filter_list = (
        operators.get("filter")
        if isinstance(operators, dict) and isinstance(operators.get("filter"), list)
        else None
    )
    for path, parent, key, _kind in references:
        is_op_entry = (
            parent is operators
            or (filter_list is not None and parent is filter_list)
            or (parent is experience and key == "operator")
        )
        if is_op_entry:
            parent[key] = checked(path, lambda p=parent, k=key, kind=_kind: _operator_reference(p[k], kind, registry))
        elif _kind == "benchmark":
            from corsi.adapters.benchmark.binding import resolve_reference

            parent[key] = checked(
                path, lambda p=parent, k=key, resolve=resolve_reference: benchmark_reference(p[k], resolve)
            )
        else:
            parent[key] = checked(path, lambda p=parent, k=key: _reference(p[k]))
    if enriched_operators is not None and not errors:
        orth_errors = validate_orthogonal_bindings(
            enriched_operators,
            worker_present=worker is not None,
            trainer_present=trainer is not None,
            allow_unused_optimize_model=(worker is None and loop is not None and loop.get("max_attempts") == 0),
            check_capabilities=not components,
        )
        if orth_errors:
            errors.extend(orth_errors)
    if errors:
        raise RecipeError(errors)
    bind_target_scoped_filter(target, operators, registry=registry)
    if not components:
        config.update(
            target=target,
            scope=scope,
            loop=loop,
            evaluation=evaluation,
            operators=operators,
            worker=worker,
        )
        if trainer is None:
            config.pop("trainer", None)
        else:
            config["trainer"] = trainer
        if experience is None:
            config.pop("experience", None)
        else:
            config["experience"] = experience
        return ResolvedRecipe(config, {}, base_dir=base, warnings=collected_warnings)
    from corsi.kernel.dispatch.preflight import scope_self_check

    scope_self_check(cancelled=cancelled)
    temporary = Path(tempfile.mkdtemp(prefix="corsi-config-"))
    executor = ProcessExecutor(temporary)
    try:
        for path, parent, key, kind in references:
            result = executor.execute(
                path,
                dict(module=__name__, name="ComponentCheck"),
                "check",
                [parent[key], kind, str(base)],
                timeout=validation_timeout,
                cancelled=cancelled,
            )
            if cancelled():
                raise InterruptedError("Component validation cancelled; execution stopped")
            if result["status"] != "completed":
                errors.append(dict(path=path, reason="Component check failed or timed out"))
                continue
            value = decode(result["value"])
            if "error" in value:
                error = value["error"]
                errors.append(
                    dict(
                        path=".".join(filter(None, (path, "config", error["path"]))),
                        reason=error["reason"],
                    )
                )
                continue
            parent[key]["config"] = value["config"]
            parent[key]["metering"] = value["implementation"]["metering"]
            implementations[path] = value["implementation"]
            resources[path] = value["input_resources"]
            required = set(value["implementation"]["required_capabilities"])
            supported = _available_capabilities(
                kind,
                worker_present=worker is not None,
                trainer_present=trainer is not None,
                worker_operations=implementations.get("worker.client", {}).get("worker_operations", ()),
                has_experience_model=bool(experience and experience["model"]),
            )
            unused_optimize_model = (
                kind == "optimize"
                and bool(required)
                and required <= {"model", "llm"}
                and worker is None
                and loop["max_attempts"] == 0
            )
            required_backend = value["implementation"].get("required_worker_backend")
            if (
                required_backend is not None
                and implementations.get("worker.client", {}).get("worker_backend") != required_backend
            ):
                errors.append(dict(path=path, reason=f"Requires a {required_backend} Worker"))
            if required - supported and not unused_optimize_model:
                errors.append(dict(path=path, reason="Required capabilities are unavailable"))
        if orchestrator_check is not None:
            result = executor.execute(
                "orchestrator",
                dict(module=__name__, name="ComponentCheck"),
                "check",
                [orchestrator_check, "orchestrator", str(base)],
                timeout=validation_timeout,
                cancelled=cancelled,
            )
            if cancelled():
                raise InterruptedError("Component validation cancelled; execution stopped")
            if result["status"] != "completed":
                errors.append(dict(path="orchestrator.module", reason="Orchestrator check failed or timed out"))
            else:
                value = decode(result["value"])
                if "error" in value:
                    error = value["error"]
                    err_path = ".".join(filter(None, ("orchestrator", error.get("path", ""))))
                    errors.append(dict(path=err_path, reason=error.get("reason", "Orchestrator check failed")))
                else:
                    collected_warnings.extend(value.get("warnings") or ())
        for pos, sub_check in enumerate(sub_orchestrator_checks or ()):
            idx = sub_check.get("index")
            check_path = (
                f"orchestrator.config.stages[{idx}].sub_orchestrator"
                if idx is not None
                else f"orchestrator.config.stages[{sub_check.get('stage_id', pos)}].sub_orchestrator"
            )
            ref = dict(module=sub_check["module"], name=sub_check.get("name") or "Orchestrator")
            result = executor.execute(
                f"sub-orchestrator-{pos}",
                dict(module=__name__, name="ComponentCheck"),
                "check",
                [ref, "orchestrator", str(base)],
                timeout=validation_timeout,
                cancelled=cancelled,
            )
            if cancelled():
                raise InterruptedError("Component validation cancelled; execution stopped")
            if result["status"] != "completed":
                errors.append(dict(path=f"{check_path}.module", reason="Orchestrator check failed or timed out"))
            else:
                value = decode(result["value"])
                if "error" in value:
                    error = value["error"]
                    err_path = ".".join(filter(None, (check_path, error.get("path", ""))))
                    errors.append(dict(path=err_path, reason=error.get("reason", "Orchestrator check failed")))
                else:
                    for warning in value.get("warnings") or ():
                        if isinstance(warning, dict) and warning.get("path") == "orchestrator.module":
                            collected_warnings.append(dict(warning, path=f"{check_path}.module"))
                        else:
                            collected_warnings.append(warning)
    finally:
        try:
            executor.reconcile()
        except ExecutionUncertain:
            raise ExecutionUncertain(f"Component check termination is uncertain; evidence: {temporary}") from None
        else:
            shutil.rmtree(temporary)
    if not errors:
        if (
            "operators.optimize" in implementations
            and implementations.get("worker.client", {}).get("worker_source") == "candidate_snapshot"
            and not implementations["operators.optimize"].get("uses_worker_edit", False)
        ):
            errors.append(
                dict(
                    path="operators.optimize",
                    reason=(
                        "Candidate snapshot Worker requires an Optimize operator that uses native Worker edit "
                        "(for example native_agent)"
                    ),
                )
            )
        if worker and worker.get("models"):
            if implementations.get("worker.client", {}).get("usage_protocol") == "corsi.external-agent.v1":
                errors.append(
                    dict(
                        path="worker.models",
                        reason="Named Worker models require a metered model Worker, not an external agent",
                    )
                )
            for name in sorted(worker["models"]):
                if (
                    implementations.get(f"worker.models.{name}.client", {}).get("usage_protocol")
                    == "corsi.external-agent.v1"
                ):
                    errors.append(
                        dict(
                            path=f"worker.models.{name}.client",
                            reason="Named Worker model must use a metered model client",
                        )
                    )
    if errors:
        raise RecipeError(errors)
    if worker and worker["client"]["module"] == "corsi.substrate.metering.model_client":
        worker_model = worker["client"]["config"].get("model")
        if worker_model is not None and worker["model_name"] != worker_model:
            raise RecipeError([dict(path="worker.model_name", reason="Must match client.config.model")])
    if worker:
        for name, sub in sorted((worker.get("models") or {}).items()):
            if sub["client"]["module"] == "corsi.substrate.metering.model_client":
                sub_model = sub["client"]["config"].get("model")
                if sub_model is not None and sub["model_name"] != sub_model:
                    raise RecipeError(
                        [dict(path=f"worker.models.{name}.model_name", reason="Must match client.config.model")]
                    )
    if experience and experience["model"]:
        em = experience["model"]
        if em["client"]["module"] == "corsi.substrate.metering.model_client":
            em_model = em["client"]["config"].get("model")
            if em_model is not None and em["model_name"] != em_model:
                raise RecipeError([dict(path="experience.model.model_name", reason="Must match client.config.model")])
    for key, path in (
        ("execution_timeout", "target.adapter"),
        ("grading_timeout", "evaluation.benchmark"),
    ):
        if evaluation[key] is None:
            evaluation[key] = implementations[path][key]
    config.update(
        target=target,
        scope=scope,
        loop=loop,
        evaluation=evaluation,
        operators=operators,
        worker=worker,
    )
    if trainer is None:
        config.pop("trainer", None)
    if experience is None:
        config.pop("experience", None)
    else:
        config["experience"] = experience
    return ResolvedRecipe(
        config, implementations, base_dir=base, input_resources=resources, warnings=collected_warnings
    )


def normalize_recipe(
    mapping,
    *,
    base_dir,
    validation_timeout=20,
    registry=None,
    components=True,
    cancelled=lambda: False,
    frozen=False,
    pythonpath_override=None,
):
    from corsi.orchestration.recipe import normalize_recipe as normalize_builtin_recipe

    return normalize_builtin_recipe(
        mapping,
        base_dir=base_dir,
        validation_timeout=validation_timeout,
        registry=registry,
        components=components,
        cancelled=cancelled,
        normalize_components=_normalize_components,
        frozen=frozen,
        pythonpath_override=pythonpath_override,
    )


def normalize_worker_binding(worker, *, recipe, base_dir):
    """Check one Worker independently of other roles' backend requirements."""
    envelope = {}
    for key in ("name", "target", "scope", "evaluation", "loop"):
        envelope[key] = copy.deepcopy(recipe[key])
    envelope.update(worker=worker, operators={})
    resolved = _normalize_components(envelope, base_dir=base_dir, required_operators=())
    return resolved.config["worker"], resolved.implementations.get("worker.client", {})
