# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Capability resolution, OperatorContext construction, and operator spec helpers."""

from __future__ import annotations

import hashlib
import inspect
import json
import random
import re
import threading
import weakref
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import fields as dataclass_fields
from dataclasses import is_dataclass, replace
from pathlib import Path
from typing import Any

from corsi.contracts.models import ArtifactRef, Insight, OperatorContext
from corsi.contracts.validation import InvalidOperatorOutput

_STANDARD_ROLES = ("select", "rollout", "diagnose", "optimize", "filter", "gate")
_IN_PROCESS_LLM_CLIENTS: weakref.WeakKeyDictionary[Any, Any] = weakref.WeakKeyDictionary()
_IN_PROCESS_NAMED_LLM_CLIENTS: weakref.WeakKeyDictionary[Any, dict[str, Any]] = weakref.WeakKeyDictionary()
_IN_PROCESS_LLM_LOCK = threading.Lock()
_IN_PROCESS_RECEIPTS: weakref.WeakKeyDictionary[Any, dict[str, dict[str, Any]]] = weakref.WeakKeyDictionary()
_IN_PROCESS_RECEIPTS_LOCK = threading.Lock()
_PARALLEL_BATCH_STATE = threading.local()


@contextmanager
def parallel_batch_context() -> Iterator[None]:
    """Mark the current worker thread as executing inside a concurrent batch pool."""
    prev = getattr(_PARALLEL_BATCH_STATE, "active", False)
    _PARALLEL_BATCH_STATE.active = True
    try:
        yield
    finally:
        _PARALLEL_BATCH_STATE.active = prev


def in_parallel_batch() -> bool:
    """Return True when executing on a thread inside ``parallel_batch_context``."""
    return bool(getattr(_PARALLEL_BATCH_STATE, "active", False))


def deterministic_rng(run_seed: int, step_key: str) -> random.Random:
    digest = hashlib.sha256(f"{run_seed}:{step_key}".encode()).digest()
    return random.Random(int.from_bytes(digest[:8], "big"))


def infer_role(operator: object, *, role: str | None = None, slot: str | None = None) -> str:
    if role:
        return role.strip().lower()
    if isinstance(operator, Sequence) and not isinstance(operator, (str, bytes)):
        return "filter"
    if slot:
        if "." in slot:
            tail = slot.rsplit(".", 1)[-1].strip().lower()
            if tail in _STANDARD_ROLES:
                return tail
        return slot.strip().lower()
    from corsi.contracts.interfaces import (
        DiagnoseOperator,
        FilterOperator,
        GateOperator,
        OptimizeOperator,
        RolloutOperator,
        SelectOperator,
    )

    for abc_cls, std_role in (
        (SelectOperator, "select"),
        (RolloutOperator, "rollout"),
        (DiagnoseOperator, "diagnose"),
        (OptimizeOperator, "optimize"),
        (FilterOperator, "filter"),
        (GateOperator, "gate"),
    ):
        if isinstance(operator, abc_cls):
            return std_role
    for base in type(operator).__mro__:
        name = base.__name__.lower()
        if name in _STANDARD_ROLES:
            return name
        for std in _STANDARD_ROLES:
            if name == f"{std}operator":
                return std
    return "readonly"


def _extract_insights(result: object) -> tuple[Insight, ...]:
    if isinstance(result, Insight):
        return (result,)
    if isinstance(result, (tuple, list)) and result and all(isinstance(item, Insight) for item in result):
        return tuple(result)
    attr = getattr(result, "insights", None)
    if isinstance(attr, (tuple, list)) and attr and all(isinstance(item, Insight) for item in attr):
        return tuple(attr)
    return ()


def _resolve_direction(kernel: Any, *, default: str = "maximize") -> str:
    archive = getattr(kernel, "archive", None)
    primary = (getattr(kernel, "config", None) or {}).get("primary_metric")
    if archive is not None:
        try:
            from corsi.kernel.evaluation.evaluation_records import EvaluationRecorder

            records = EvaluationRecorder(archive).load("baseline")
            if records:
                report = records[-1].get("report") or {}
                metrics = (report.get("conditions") or {}).get("metrics") or {}
                key = primary or (report.get("conditions") or {}).get("primary_metric")
                info = metrics.get(key) if key else None
                if isinstance(info, Mapping) and info.get("direction") in ("maximize", "minimize"):
                    return str(info["direction"])
        except (OSError, ValueError, KeyError, AttributeError):
            pass
    cfg_dir = (getattr(kernel, "config", None) or {}).get("direction")
    if cfg_dir in ("maximize", "minimize"):
        return str(cfg_dir)
    return default if default in ("maximize", "minimize") else "maximize"


def _make_record_callback(kernel: Any, key: str, collected: list[dict[str, str]] | None = None):
    archive = getattr(kernel, "archive", None)
    directory = getattr(archive, "directory", None)
    if directory is None:
        return None
    safe_key = hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]

    def _record(name: str, payload: object) -> str:
        safe_name = "".join(ch if ch.isalnum() or ch in ("-", "_", ".") else "_" for ch in str(name))
        target = Path(directory) / "artifacts" / safe_key / f"{safe_name}.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        raw = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        target.write_bytes(raw)
        rel = target.relative_to(Path(directory)).as_posix()
        if collected is not None:
            collected.append({"path": rel, "sha256": hashlib.sha256(raw).hexdigest()})
        return rel

    return _record


def _in_process_receipt_path(kernel: Any, key: str) -> Path | None:
    archive = getattr(kernel, "archive", None)
    directory = getattr(archive, "directory", None)
    if directory is None:
        return None
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
    return Path(directory) / "receipts" / f"{digest}.json"


def _in_process_receipt_store(kernel: Any) -> dict[str, dict[str, Any]] | None:
    with _IN_PROCESS_RECEIPTS_LOCK:
        try:
            existing = _IN_PROCESS_RECEIPTS.get(kernel)
            if existing is None:
                existing = {}
                _IN_PROCESS_RECEIPTS[kernel] = existing
            return existing
        except TypeError:
            return None


def _load_in_process_receipt(kernel: Any, key: str) -> dict[str, Any] | None:
    path = _in_process_receipt_path(kernel, key)
    if path is not None:
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_bytes())
        except (OSError, ValueError, TypeError):
            return None
        return dict(data) if isinstance(data, Mapping) else None
    store = _in_process_receipt_store(kernel)
    if store is None:
        return None
    with _IN_PROCESS_RECEIPTS_LOCK:
        saved = store.get(key)
        return json.loads(json.dumps(saved)) if isinstance(saved, Mapping) else None


def _make_save_receipt_callback(kernel: Any, key: str):
    from corsi.substrate.storage._archive_storage import durable_publish, encode_json, ensure_directory

    path = _in_process_receipt_path(kernel, key)

    def _save_receipt(receipt: Mapping[str, Any]) -> None:
        if not isinstance(receipt, Mapping):
            raise TypeError("Operator receipt must be a mapping")
        raw = encode_json(dict(receipt))
        if path is not None:
            ensure_directory(path.parent)
            durable_publish(path, raw, replace=True)
            return
        store = _in_process_receipt_store(kernel)
        if store is not None:
            with _IN_PROCESS_RECEIPTS_LOCK:
                store[key] = json.loads(raw)

    return _save_receipt


def flush_in_process_artifacts(kernel: Any, key: str, collected: list[dict[str, str]]) -> None:
    """Register artifacts written via in-process ctx.record() into the run archive."""
    if not collected:
        return
    journal = getattr(kernel, "journal", None)
    archive = getattr(kernel, "archive", None)
    if journal is None or archive is None:
        return
    event_key = f"{key}:artifacts:0"
    if archive.get(event_key) is None:
        journal.event(
            event_key,
            "runtime_recorded",
            artifacts=list(collected),
            metadata={"in_process": True, "call_id": key},
        )


def _resolve_llm_client(
    kernel: Any,
    *,
    role: str = "readonly",
    key: str = "call",
    snapshot_id: str | None = None,
) -> Any:
    existing = getattr(kernel, "llm_client", None)
    if existing is not None:
        return existing
    model_cfg = getattr(kernel, "model", None)
    if not isinstance(model_cfg, Mapping) or not isinstance(model_cfg.get("client"), Mapping):
        return None
    raw_client = None
    with _IN_PROCESS_LLM_LOCK:
        try:
            raw_client = _IN_PROCESS_LLM_CLIENTS.get(kernel)
        except TypeError:
            raw_client = None
        if raw_client is None:
            try:
                from corsi.kernel.evaluation.managed import construct

                raw_client = construct(model_cfg["client"])
                try:
                    _IN_PROCESS_LLM_CLIENTS[kernel] = raw_client
                except TypeError:
                    pass
            except (ImportError, KeyError, ValueError, TypeError):
                return None
    meter = getattr(kernel, "meter", None)
    archive = getattr(kernel, "archive", None)
    if meter is None or archive is None:
        return raw_client
    if getattr(raw_client, "usage_protocol", None) == "corsi.external-agent.v1":
        from corsi.substrate.metering.external_agent_meter import BoundExternalAgent
        from corsi.substrate.metering.llm_meter import UsageRecorder

        exec_dir = Path(archive.directory) / "inproc_agent" / hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]
        cfg = dict(
            model=dict(model_cfg),
            meter=dict((getattr(kernel, "config", None) or {}).get("budget") or {}),
            facts=UsageRecorder(archive).facts(),
            context=dict(
                run_id=archive.run_id,
                purpose="worker_usage",
                stage=role,
                attempt_id=key,
                snapshot_id=snapshot_id,
                scope_id=f"{archive.run_id}:inproc:{key}",
            ),
        )
        recorder = UsageRecorder(archive)

        class _InProcessExternalAgent(BoundExternalAgent):
            def _save(self, fact):
                super()._save(fact)
                recorder(fact)
                meter.restore([fact])

        return _InProcessExternalAgent(exec_dir, cfg, raw_client)
    from corsi.substrate.metering.agent_core_meter import BoundModel, MeteredModel
    from corsi.substrate.metering.llm_meter import CallContext

    wrapped = MeteredModel(
        raw_client,
        meter,
        provider=model_cfg.get("provider", ""),
        model_name=model_cfg.get("model_name", ""),
        normalization=model_cfg.get("normalization"),
        metering=getattr(raw_client, "metering", "external"),
    )
    context = CallContext(
        run_id=archive.run_id,
        purpose="worker_usage",
        stage=role,
        attempt_id=key,
        snapshot_id=snapshot_id,
    )
    return BoundModel(wrapped, context)


def _resolve_llm_models(
    kernel: Any,
    *,
    role: str = "readonly",
    key: str = "call",
    snapshot_id: str | None = None,
) -> dict[str, Any]:
    model_cfg = getattr(kernel, "model", None)
    if not isinstance(model_cfg, Mapping):
        return {}
    declared = model_cfg.get("models")
    if not isinstance(declared, Mapping) or not declared:
        return {}
    from corsi.kernel.evaluation.managed import construct
    from corsi.substrate.metering.agent_core_meter import BoundModel, MeteredModel
    from corsi.substrate.metering.llm_meter import CallContext

    with _IN_PROCESS_LLM_LOCK:
        main_raw = None
        if isinstance(model_cfg.get("client"), Mapping):
            try:
                main_raw = _IN_PROCESS_LLM_CLIENTS.get(kernel)
            except TypeError:
                main_raw = None
            if main_raw is None:
                main_raw = construct(model_cfg["client"])
                try:
                    _IN_PROCESS_LLM_CLIENTS[kernel] = main_raw
                except TypeError:
                    pass
        if getattr(main_raw, "usage_protocol", None) == "corsi.external-agent.v1":
            raise ValueError("Named Worker models require a metered model Worker, not an external agent")
        try:
            cache = _IN_PROCESS_NAMED_LLM_CLIENTS.get(kernel)
        except TypeError:
            cache = None
        if cache is None:
            cache = {}
            try:
                _IN_PROCESS_NAMED_LLM_CLIENTS[kernel] = cache
            except TypeError:
                pass
        raw_named: dict[str, tuple[Mapping[str, Any], Any]] = {}
        for name, declaration in declared.items():
            if not isinstance(declaration, Mapping) or not isinstance(declaration.get("client"), Mapping):
                continue
            key_name = str(name)
            raw_client = cache.get(key_name)
            if raw_client is None:
                raw_client = construct(declaration["client"])
                if getattr(raw_client, "usage_protocol", None) == "corsi.external-agent.v1":
                    raise ValueError(f"Named Worker model {key_name!r} must use a metered model client")
                cache[key_name] = raw_client
            raw_named[key_name] = (declaration, raw_client)

    meter = getattr(kernel, "meter", None)
    archive = getattr(kernel, "archive", None)
    named: dict[str, Any] = {}
    for key_name, (declaration, raw_client) in raw_named.items():
        if meter is None or archive is None:
            named[key_name] = raw_client
            continue
        wrapped = MeteredModel(
            raw_client,
            meter,
            provider=declaration.get("provider", ""),
            model_name=declaration.get("model_name", ""),
            normalization=declaration.get("normalization"),
            metering=getattr(raw_client, "metering", "external"),
        )
        context = CallContext(
            run_id=archive.run_id,
            purpose="worker_usage",
            stage=role,
            attempt_id=key,
            snapshot_id=snapshot_id,
            worker_model_role=key_name,
        )
        named[key_name] = BoundModel(wrapped, context)
    return named


def _resolve_agent_client(kernel: Any, llm: Any) -> Any:
    existing = getattr(kernel, "agent_client", None)
    if existing is not None:
        return existing
    if llm is not None:
        protocol = getattr(llm, "usage_protocol", None)
        if protocol is None and hasattr(llm, "client"):
            protocol = getattr(llm.client, "usage_protocol", None)
        if protocol == "corsi.external-agent.v1":
            if callable(getattr(llm, "run", None)) and callable(getattr(llm, "edit", None)):
                return llm
            from corsi.kernel.dispatch.worker_model import AgentClientAdapter

            return AgentClientAdapter(llm)
    return None


def _resolve_trainer_capabilities(kernel: Any, *, role: str, key: str) -> tuple[Any, Any]:
    explicit_catalog = getattr(kernel, "model_catalog", None)
    explicit_trainer = getattr(kernel, "trainer_client", None)
    if explicit_catalog is not None or explicit_trainer is not None:
        catalog = explicit_catalog if role in ("diagnose", "optimize") else None
        trainer = explicit_trainer if role == "optimize" else None
        return catalog, trainer
    if role not in ("diagnose", "optimize"):
        return None, None
    trainer_spec = getattr(kernel, "trainer", None)
    archive = getattr(kernel, "archive", None)
    if not isinstance(trainer_spec, Mapping) or archive is None:
        return None, None
    runtime_cfg = trainer_spec.get("runtime")
    if not isinstance(runtime_cfg, Mapping):
        return None, None
    catalog_path = runtime_cfg.get("model_catalog_path")
    decontam_index = runtime_cfg.get("decontamination_index")
    checkpoint_root = runtime_cfg.get("checkpoint_root")
    if not (catalog_path and decontam_index and checkpoint_root):
        return None, None
    from corsi.kernel.dispatch.worker_model import build_trainer_capabilities

    trainer_fn = getattr(kernel, "_trainer_configuration", None)
    if callable(trainer_fn):
        exec_id = f"{archive.run_id}:inproc:{key}:0"
        try:
            cfg = trainer_fn(key, role, None, exec_id)
        except (KeyError, ValueError, TypeError):
            cfg = None
        if isinstance(cfg, Mapping):
            return build_trainer_capabilities(Path(archive.directory), dict(cfg))

    blob_dir = (trainer_spec.get("config") or {}).get("blob_store_dir") or str(
        Path(archive.directory) / "shared_blobs"
    )
    cfg = dict(
        stage=role,
        blob_store_dir=blob_dir,
        catalog_path=catalog_path,
        decontamination_index=decontam_index,
        checkpoint_root=checkpoint_root,
        receipt_root=str(Path(archive.directory) / "trainer_receipts"),
        trainer=dict(trainer_spec),
        context=dict(
            run_id=archive.run_id,
            purpose="training_compute",
            stage=role,
            attempt_id=key,
            scope_id=f"{archive.run_id}:inproc:{key}",
        ),
        meter=dict((getattr(kernel, "config", None) or {}).get("budget") or {}),
        facts=[],
    )
    return build_trainer_capabilities(Path(archive.directory), cfg)


def _scalar_config(raw: Mapping[str, Any]) -> dict[str, Any]:
    return {
        str(k): v
        for k, v in raw.items()
        if isinstance(k, str) and (v is None or isinstance(v, (str, int, float, bool)))
    }


def _build_operator_context(
    kernel: Any,
    key: str,
    *,
    role: str,
    slot: str,
    config: Mapping[str, Any] | None = None,
    config_override: Mapping[str, Any] | None = None,
    snapshot_id: str | None = None,
    include_capabilities: bool = True,
    scope_spec: Any = None,
    artifact_collector: list[dict[str, str]] | None = None,
    operator: Any = None,
) -> OperatorContext:
    cfg: dict[str, Any] = _scalar_config(config) if config is not None else {}
    op_cfg = (getattr(kernel, "operators", None) or {}).get(slot)
    if op_cfg is None and role != slot:
        op_cfg = (getattr(kernel, "operators", None) or {}).get(role)
    if config is None and isinstance(op_cfg, Mapping):
        raw_cfg = op_cfg.get("config")
        if isinstance(raw_cfg, Mapping):
            cfg = _scalar_config(raw_cfg)
    raw_op_cfg = (
        op_cfg.get("config")
        if isinstance(op_cfg, Mapping) and isinstance(op_cfg.get("config"), Mapping)
        else (config if isinstance(config, Mapping) else {})
    )
    if (raw_op_cfg.get("benchmark_measurement", False) or raw_op_cfg.get("benchmark_tools")) and hasattr(
        kernel, "benchmark"
    ):
        cfg.setdefault("benchmark", json.dumps(kernel.benchmark))
    if role == "optimize":
        effective_scope = (
            scope_spec if scope_spec is not None else getattr(getattr(kernel, "scope", None), "spec", None)
        )
        if effective_scope is not None:
            from dataclasses import asdict

            raw_scope = asdict(effective_scope) if is_dataclass(effective_scope) else effective_scope
            cfg.setdefault("scope", json.dumps(raw_scope))
        elif isinstance((getattr(kernel, "config", None) or {}).get("scope"), Mapping):
            cfg.setdefault("scope", json.dumps(kernel.config["scope"]))
    archive = getattr(kernel, "archive", None)
    round_cfg = getattr(kernel, "round_configuration", None)
    revision = 0
    has_op_entry = isinstance(op_cfg, Mapping) or (isinstance(op_cfg, list) and role == "filter")
    if archive is not None and round_cfg is not None and has_op_entry:
        for field_key, field_val in round_cfg.context_fields(role, slot=slot, include_baseline=True).items():
            cfg.setdefault(field_key, field_val)
        revision = int(cfg.get("component_revision", _slot_revision(kernel, slot, role=role)))
        session = raw_op_cfg.get("session")
        if isinstance(session, Mapping) and session.get("enabled") is True:
            cfg.setdefault("run_id", archive.run_id)
            cfg.setdefault("worker_session", json.dumps([archive.run_id, role, slot, revision]))
            cfg.setdefault("worker_session_call", key)
            cfg.setdefault("worker_session_attempt", key.split(":", 1)[0])
    elif round_cfg is not None and role == "filter":
        revision = _slot_revision(kernel, slot, role=role)
    if config_override:
        cfg.update(_scalar_config(config_override))
    kernel_cfg = getattr(kernel, "config", None) or {}
    if "primary_metric" not in cfg and kernel_cfg.get("primary_metric") is not None:
        cfg["primary_metric"] = str(kernel_cfg["primary_metric"])
    if "direction" not in cfg:
        cfg["direction"] = _resolve_direction(kernel)
    if "seed" not in cfg:
        cfg["seed"] = deterministic_rng(int(kernel_cfg.get("run_seed", 0)), key).randrange(0, 2**31)
    if "run_id" not in cfg and archive is not None:
        cfg["run_id"] = archive.run_id
    if "step" not in cfg:
        step_match = re.search(r"attempt-(\d+)", key)
        if step_match is not None:
            cfg["step"] = int(step_match.group(1))
    if include_capabilities:
        raw_req_caps: Any = ()
        if operator is not None:
            raw_req_caps = getattr(operator, "required_capabilities", ()) or ()
        elif isinstance(op_cfg, Mapping) and op_cfg.get("required_capabilities"):
            raw_req_caps = op_cfg.get("required_capabilities") or ()
        req_caps = frozenset(str(c).strip().lower() for c in raw_req_caps if c)
        if req_caps:
            wants_llm = bool({"model", "llm", "agent", "worker_edit"} & req_caps)
            wants_trainer = "trainer" in req_caps
            wants_catalog = "model_catalog" in req_caps or wants_trainer
        else:
            # Respect legacy operators with empty required_capabilities on optimize/diagnose.
            wants_llm = role in ("optimize", "diagnose")
            wants_trainer = role == "optimize"
            wants_catalog = role in ("optimize", "diagnose")
        llm = _resolve_llm_client(kernel, role=role, key=key, snapshot_id=snapshot_id) if wants_llm else None
        models = _resolve_llm_models(kernel, role=role, key=key, snapshot_id=snapshot_id) if wants_llm else {}
        agent = _resolve_agent_client(kernel, llm) if wants_llm else None
        if wants_catalog or wants_trainer:
            model_catalog, raw_trainer = _resolve_trainer_capabilities(kernel, role=role, key=key)
            trainer = raw_trainer if wants_trainer else None
            if not wants_catalog:
                model_catalog = None
        else:
            model_catalog = None
            trainer = None
        record = _make_record_callback(kernel, key, artifact_collector)
        last_receipt = _load_in_process_receipt(kernel, key)
        save_receipt = _make_save_receipt_callback(kernel, key)
    else:
        llm = None
        models = {}
        agent = None
        model_catalog = None
        trainer = None
        record = None
        last_receipt = None
        save_receipt = None
    ctx = OperatorContext(
        call_id=key,
        config=cfg,
        state=kernel.run_state.view_for(role),
        slot_state=kernel.run_state.load_slot_state(slot, revision=revision),
        llm=llm,
        models=models,
        agent=agent,
        trainer=trainer,
        model_catalog=model_catalog,
        record=record,
        last_receipt=last_receipt,
        save_receipt=save_receipt,
    )
    if round_cfg is not None and callable(getattr(round_cfg, "context", None)):
        ctx = round_cfg.context(slot, ctx)
    return ctx


def _slot_revision(kernel: Any, slot: str, role: str | None = None) -> int:
    round_cfg = getattr(kernel, "round_configuration", None)
    if round_cfg is None:
        return 0
    if role:
        return int(round_cfg.components.get(slot, round_cfg.components.get(role, 0)))
    return int(round_cfg.components.get(slot, 0))


def _commit_slot_state_if_present(
    kernel: Any,
    slot: str,
    key: str,
    result: Any,
    *,
    role: str | None = None,
) -> Any:
    next_state = getattr(result, "next_slot_state", None)
    if next_state is not None:
        revision = _slot_revision(kernel, slot, role=role)
        kernel.run_state.save_slot_state(slot, key, next_state, revision=revision)
    return result


def _is_json_safe(value: Any) -> bool:
    if value is None or isinstance(value, (str, int, float, bool)):
        return True
    if isinstance(value, list):
        return all(_is_json_safe(item) for item in value)
    if isinstance(value, dict):
        return all(isinstance(k, str) and _is_json_safe(v) for k, v in value.items())
    return False


def can_retry_external_worker(kernel: Any, slot: str, role: str, spec: Mapping[str, Any]) -> bool:
    """Return False when a lost external-agent Worker receipt cannot be safely retried."""
    round_cfg = getattr(kernel, "round_configuration", None)
    if round_cfg is None or not callable(getattr(round_cfg, "worker", None)):
        return True
    model = round_cfg.worker(slot) or (round_cfg.worker(role) if role != slot else None)
    if model is None:
        return True
    stage_kind = role.rsplit(".", 1)[-1] if role.startswith("stage.") else role
    if stage_kind not in ("diagnose", "optimize"):
        return True
    try:
        from corsi.kernel.runtime import operator_class

        op_cls = operator_class(dict(spec))
        if not getattr(op_cls, "train_only_context", False):
            return True
        client_spec = model.get("client") if isinstance(model, Mapping) else None
        if not isinstance(client_spec, Mapping):
            return True
        worker_cls = operator_class(dict(client_spec))
        return getattr(worker_cls, "usage_protocol", None) != "corsi.external-agent.v1"
    except (ImportError, KeyError, ValueError, TypeError, AttributeError):
        return True


def _load_artifact_from_archive(kernel: Any, call_key: str, name: str) -> Any:
    from corsi.substrate.storage._archive_storage import read_regular

    archive = getattr(kernel, "archive", None)
    journal = getattr(kernel, "journal", None)
    if archive is None or journal is None:
        raise InvalidOperatorOutput(f"Artifact source unavailable: {call_key}/{name}")
    inherited = journal.get("branch:state")
    if isinstance(inherited, Mapping):
        payload = inherited.get("state")
        if isinstance(payload, dict) and any(k in payload for k in ("$map", "$type", "$wire_buffers")):
            from corsi.kernel.dispatch.worker import decode

            payload = decode(payload)
        evidence = payload.get("evidence", {}) if isinstance(payload, dict) else {}
        if f"{call_key}/{name}" in evidence:
            return evidence[f"{call_key}/{name}"]["value"]
    is_committed = journal.get(call_key) is not None
    if not is_committed:
        raise InvalidOperatorOutput(f"Artifact source {call_key} has not been committed")
    max_retries = int((getattr(kernel, "config", None) or {}).get("max_retries", 0))
    record = None
    for ordinal in reversed(range(max_retries + 1)):
        found = archive.get(f"{call_key}:artifacts:{ordinal}")
        if found is not None:
            record = found
            break
    for ref in record["event"]["artifacts"] if record is not None else ():
        if Path(ref["path"]).name != f"{name}.json":
            continue
        try:
            content = read_regular(archive.directory, ref["path"])
        except (OSError, ValueError) as exc:
            raise InvalidOperatorOutput(f"Artifact cannot be read: {call_key}/{name}") from exc
        if hashlib.sha256(content).hexdigest() != ref["sha256"]:
            raise InvalidOperatorOutput(f"Artifact integrity mismatch: {call_key}/{name}")
        return json.loads(content)
    raise InvalidOperatorOutput(f"Required artifact missing: {call_key}/{name}")


def resolve_artifact_value(kernel: Any, key: str, value: Any, *, name: str = "value") -> Any:
    """Recursively resolve ArtifactRef entries inside mappings, sequences, and frozen dataclasses."""
    if isinstance(value, ArtifactRef):
        if value.call_key == key:
            raise InvalidOperatorOutput(f"Invalid artifact source for {name}")
        return _load_artifact_from_archive(kernel, value.call_key, value.name)
    if isinstance(value, tuple):
        resolved_items = tuple(
            resolve_artifact_value(kernel, key, item, name=f"{name}[{idx}]") for idx, item in enumerate(value)
        )
        return resolved_items if resolved_items != value else value
    if isinstance(value, list):
        return [resolve_artifact_value(kernel, key, item, name=f"{name}[{idx}]") for idx, item in enumerate(value)]
    if isinstance(value, Mapping):
        from types import MappingProxyType

        resolved_map = {k: resolve_artifact_value(kernel, key, v, name=str(k)) for k, v in value.items()}
        if isinstance(value, dict):
            return resolved_map
        if any(resolved_map.get(k) is not v for k, v in value.items()):
            return MappingProxyType(resolved_map) if isinstance(value, MappingProxyType) else resolved_map
        return value
    if is_dataclass(value) and not isinstance(value, type):
        updates: dict[str, Any] = {}
        for field_info in dataclass_fields(value):
            if field_info.name in ("parent", "candidate", "rollout"):
                continue
            current = getattr(value, field_info.name)
            resolved = resolve_artifact_value(kernel, key, current, name=f"{name}.{field_info.name}")
            if resolved is not current:
                updates[field_info.name] = resolved
        return replace(value, **updates) if updates else value
    return value


def resolve_artifact_refs(kernel: Any, key: str, extras: Mapping[str, Any] | None) -> dict[str, Any]:
    """Resolve any ArtifactRef entries in request extras to verified JSON payloads."""
    if not extras:
        return {}
    return {name: resolve_artifact_value(kernel, key, value, name=name) for name, value in extras.items()}


def verify_benchmark_tool_artifacts(kernel: Any, refs: Any) -> list[dict[str, Any]]:
    """Verify SHA-256 digests of benchmark tool receipts produced during edit."""
    from corsi.substrate.storage._archive_storage import artifact_digest, read_regular

    archive = getattr(kernel, "archive", None)
    if archive is None:
        raise InvalidOperatorOutput("Cannot verify benchmark tool receipts without run archive")
    receipts: list[dict[str, Any]] = []
    for ref in refs:
        if artifact_digest(archive.directory, ref["path"]) != ref["sha256"]:
            raise ValueError("Benchmark tool receipt changed after Optimize")
        receipts.append(json.loads(read_regular(archive.directory, ref["path"])))
    return receipts


def build_comparison_inputs(
    kernel: Any,
    slot: str,
    role: str,
    *,
    candidate_id: str,
    parent_id: str | None,
    comparison_snapshot_ids: Sequence[str] | None = None,
    screened_siblings: Sequence[str] = (),
    comparison_paths: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Build comparison_inputs payload from RunState views for Filter operators."""
    from corsi.orchestration.search.queries import editable_value_comparison

    refs = comparison_snapshot_ids
    if refs is None:
        journal = getattr(kernel, "journal", None)
        run_rec = journal.get("run") if journal is not None else None
        root_id = run_rec["root_id"] if isinstance(run_rec, Mapping) and "root_id" in run_rec else None
        retained = [rec.snapshot_id for rec in kernel.run_state.records(tiers=("retained",))]
        base_refs = [r for r in (root_id, parent_id, *retained) if r]
        refs = tuple(base_refs)
    siblings = tuple(screened_siblings)
    ref_ids = tuple(dict.fromkeys((*refs, *siblings)))
    paths = comparison_paths
    opt_spec = (getattr(kernel, "operators", None) or {}).get("optimize")
    obj = (
        opt_spec.get("config", {}).get("optimization_object", {})
        if isinstance(opt_spec, Mapping) and isinstance(opt_spec.get("config"), Mapping)
        else {}
    )
    if paths is None and isinstance(obj, Mapping):
        paths = obj.get("paths")
    kind = obj.get("kind") if isinstance(obj, Mapping) else None
    del slot, role
    return editable_value_comparison(
        kernel.run_state.view_for("filter"),
        kernel.scope,
        candidate_id,
        ref_ids,
        paths=paths,
        kind=kind,
    )


def _json_safe_copy(value: Any) -> tuple[bool, Any]:
    if value is None or isinstance(value, (str, int, float, bool)):
        return True, value
    if isinstance(value, (list, tuple)):
        items: list[Any] = []
        for item in value:
            ok, converted = _json_safe_copy(item)
            if not ok:
                return False, None
            items.append(converted)
        return True, items
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            if not isinstance(k, str):
                return False, None
            ok, converted = _json_safe_copy(v)
            if not ok:
                return False, None
            out[k] = converted
        return True, out
    return False, None


def _derive_operator_spec(operator: Any, kernel: Any, slot: str | None) -> dict[str, Any] | None:
    if isinstance(operator, Mapping):
        return dict(operator)
    cls = type(operator)
    ops_map = getattr(kernel, "operators", None)
    if slot and isinstance(ops_map, Mapping):
        candidate_spec = ops_map.get(slot)
        if (
            isinstance(candidate_spec, Mapping)
            and candidate_spec.get("module") == cls.__module__
            and candidate_spec.get("name") == cls.__qualname__
        ):
            return dict(candidate_spec)
    if (
        not isinstance(cls, type)
        or "<locals>" in cls.__qualname__
        or cls.__module__ in ("__main__", "builtins")
    ):
        return None
    try:
        sig = inspect.signature(cls.__init__)
    except (TypeError, ValueError):
        return None
    extracted: dict[str, Any] = {}
    attrs = getattr(operator, "__dict__", {})
    for param_name, param in sig.parameters.items():
        if param_name == "self":
            continue
        if param.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
            continue
        if param_name in attrs:
            ok, converted = _json_safe_copy(attrs[param_name])
            if ok:
                extracted[param_name] = converted
            elif param.default is inspect.Parameter.empty or attrs[param_name] != param.default:
                return None
        elif param.default is inspect.Parameter.empty:
            return None
    return {"module": cls.__module__, "name": cls.__qualname__, "config": extracted}


def _build_subprocess_model_config(
    kernel: Any,
    *,
    role: str,
    key: str,
    snapshot_id: str | None,
    spec_override: Mapping[str, Any] | None = None,
    execution_id: str | None = None,
    slot: str | None = None,
) -> dict[str, Any] | None:
    model_fn = getattr(kernel, "_model_configuration", None)
    eff_exec_id = (
        execution_id
        or (f"{kernel.archive.run_id}:{key}:0" if getattr(kernel, "archive", None) is not None else key)
    )
    if callable(model_fn):
        parent_obj = None
        if snapshot_id is not None and getattr(kernel, "snapshots", None) is not None:
            try:
                parent_obj = kernel.snapshots.load(snapshot_id)
            except Exception:
                parent_obj = None
        worker_role = role
        if slot and slot != role:
            round_cfg = getattr(kernel, "round_configuration", None)
            workers = getattr(round_cfg, "workers", None)
            if isinstance(workers, Mapping) and slot in workers:
                worker_role = slot
        try:
            return model_fn(key, role, parent_obj, eff_exec_id, role=worker_role, spec_override=spec_override)
        except TypeError:
            try:
                return model_fn(key, role, parent_obj, eff_exec_id, role=worker_role)
            except (KeyError, TypeError):
                pass
        except KeyError:
            pass
    model_cfg = getattr(kernel, "model", None)
    meter = getattr(kernel, "meter", None)
    archive = getattr(kernel, "archive", None)
    if not isinstance(model_cfg, Mapping) or meter is None or archive is None:
        return None
    from corsi.substrate.metering.llm_meter import UsageRecorder

    meter.check_budget()
    budget = dict((getattr(kernel, "config", None) or {}).get("budget") or {})
    return dict(
        model=dict(model_cfg),
        meter=budget,
        facts=UsageRecorder(archive).facts(),
        context=dict(
            run_id=archive.run_id,
            purpose="worker_usage",
            stage=role,
            attempt_id=key,
            snapshot_id=snapshot_id,
            scope_id=eff_exec_id,
        ),
    )


def _build_subprocess_trainer_config(
    kernel: Any,
    *,
    role: str,
    key: str,
    snapshot_id: str | None,
    execution_id: str | None = None,
) -> dict[str, Any] | None:
    trainer_fn = getattr(kernel, "_trainer_configuration", None)
    if not callable(trainer_fn) or getattr(kernel, "trainer", None) is None:
        return None
    parent_obj = None
    if snapshot_id is not None and getattr(kernel, "snapshots", None) is not None:
        try:
            parent_obj = kernel.snapshots.load(snapshot_id)
        except Exception:
            parent_obj = None
    eff_exec_id = (
        execution_id
        or (f"{kernel.archive.run_id}:{key}:0" if getattr(kernel, "archive", None) is not None else key)
    )
    return trainer_fn(key, role, parent_obj, eff_exec_id)


def prepare_filter_probe(
    runtime: Any,
    attempt: str,
    candidate: str,
    filter_spec: Any,
    parent_view: Any,
    cand_view: Any,
    diff_files: Any,
    report: Any,
    ctx: Any,
    *,
    extra: Mapping[str, Any] | None = None,
    config_override: Mapping[str, Any] | None = None,
    probe_key: str | None = None,
    comparison_snapshot_ids: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Run declarative Filter probe evaluation from the orchestrator layer (zero ``ctx.probe``)."""
    out = dict(extra or {})
    if "candidate_report" in out:
        return out
    if isinstance(filter_spec, Mapping):
        specs: list[Mapping[str, Any]] = [filter_spec]
    elif isinstance(filter_spec, (list, tuple)):
        specs = [item for item in filter_spec if isinstance(item, Mapping)]
    else:
        return out
    if not specs:
        return out
    from corsi.kernel.evaluation.managed import construct
    from corsi.kernel.runtime import operator_class

    kernel = getattr(runtime, "_kernel", None)
    kernel_cfg = getattr(kernel, "config", None) or {}
    cfg = dict(getattr(ctx, "config", None) or {})
    if config_override:
        cfg.update(dict(config_override))
    if not (config_override and "seed" in config_override):
        cfg["seed"] = deterministic_rng(int(kernel_cfg.get("run_seed", 0)), f"{attempt}:filter").randrange(0, 2**31)
    state = getattr(runtime, "state", None)
    filter_ctx = OperatorContext(
        call_id=f"{attempt}:filter",
        config=cfg,
        state=state.view_for("filter") if hasattr(state, "view_for") else state,
    )
    comparison_cache: dict[str, Any] | None = None
    probe_ids: list[str] = []
    seen_ids: set[str] = set()
    for spec in specs:
        try:
            op_cls = operator_class(dict(spec))
        except (ImportError, KeyError, ValueError, TypeError, AttributeError):
            continue
        if not getattr(op_cls, "requires_candidate_report", False):
            continue
        if getattr(op_cls, "execution_mode", "subprocess") != "in_process":
            continue
        op = construct(dict(spec))
        probe_fn = getattr(op, "probe_task_ids", None)
        if not callable(probe_fn):
            continue
        merged_inputs = dict(out)
        if getattr(op_cls, "comparison_inputs", False) and kernel is not None:
            if comparison_cache is None:
                comparison_cache = build_comparison_inputs(
                    kernel,
                    "filter",
                    "filter",
                    candidate_id=candidate,
                    parent_id=getattr(parent_view, "snapshot_id", None),
                    comparison_snapshot_ids=comparison_snapshot_ids,
                    screened_siblings=merged_inputs.get("screened_siblings", ()),
                    comparison_paths=merged_inputs.get("comparison_paths"),
                )
            merged_inputs.update(comparison_cache)
        sig = inspect.signature(probe_fn)
        kw: dict[str, Any] = {}
        if "ctx" in sig.parameters:
            kw["ctx"] = filter_ctx
        if "diff_files" in sig.parameters:
            kw["diff_files"] = diff_files
        if "candidate_values" in sig.parameters and "candidate_values" in merged_inputs:
            kw["candidate_values"] = merged_inputs["candidate_values"]
        if "reference_values" in sig.parameters and "reference_values" in merged_inputs:
            kw["reference_values"] = tuple(merged_inputs["reference_values"])
        for task_id in tuple(probe_fn(parent_view, cand_view, report, **kw) or ()):
            if task_id not in seen_ids:
                seen_ids.add(task_id)
                probe_ids.append(task_id)
    if not probe_ids:
        return out
    eval_key = probe_key or f"{attempt}:probe:filter"
    out["candidate_report"] = runtime.evaluate(eval_key, candidate, "train", attempt, tuple(probe_ids))
    return out
