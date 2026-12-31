# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Rebuild a metered model capability and durable artifacts inside one execution."""

import hashlib
from collections.abc import Mapping
from pathlib import Path

from filelock import FileLock

from corsi.kernel.evaluation.managed import construct
from corsi.substrate.execution.supervisor import encode, publish, read
from corsi.substrate.metering.llm_meter import CallContext, UsageMeter, UsageRecorder
from corsi.substrate.storage._archive_storage import encode_json, ensure_directory


class ArtifactFailure(RuntimeError):
    fatal = True


class WorkerArtifacts:
    def __init__(self, directory):
        self.directory = Path(directory)
        ensure_directory(self.directory / "artifacts")

    def __call__(self, name, value):
        if not name or any(c not in "abcdefghijklmnopqrstuvwxyz0123456789-" for c in name):
            raise ValueError("Invalid stage artifact name")
        try:
            publish(self.directory / "artifacts" / f"{name}.json", value)
        except OSError as exc:
            raise ArtifactFailure("Stage artifact persistence failed") from exc

    def allow_crash_retry(self):
        """Allow a retry-safe operator to recover an abrupt exit without a result."""
        publish(self.directory / "crash-retry.json", {})

    def previous_execution_result(self, execution_id):
        """Read an owned sibling execution through normal result admission."""
        from corsi.kernel.dispatch.worker import ProcessExecutor

        return ProcessExecutor(self.directory.parent).recover(execution_id)


class WorkerReceiptWriter:
    """Atomically overwrite the latest operator recovery receipt inside an execution directory."""

    def __init__(self, directory):
        self.directory = Path(directory)
        ensure_directory(self.directory)

    def __call__(self, receipt):
        if not isinstance(receipt, Mapping):
            raise TypeError("Operator receipt must be a mapping")
        payload = dict(receipt)
        encode_json(payload)
        try:
            publish(self.directory / "receipt.json", payload, replace=True)
        except OSError as exc:
            raise ArtifactFailure("Operator receipt persistence failed") from exc


def build_model(directory, configuration):
    return build_models(directory, configuration)[0]


def build_models(directory, configuration):
    """Return the Worker model and ``{name: model}`` for its named models (``worker.models``)."""
    model = construct(configuration["model"]["client"])
    declared = configuration["model"].get("models") or {}
    if getattr(model, "usage_protocol", None) == "corsi.external-agent.v1":
        if declared:
            raise ValueError("Named Worker models require a metered model Worker, not an external agent")
        from corsi.substrate.metering.external_agent_meter import BoundExternalAgent

        return BoundExternalAgent(directory, configuration, model), {}
    from corsi.substrate.metering.agent_core_meter import BoundModel, MeteredModel

    directory = Path(directory)
    ensure_directory(directory / "usage")

    def save(fact):
        token = hashlib.sha256(fact["call_id"].encode()).hexdigest()
        publish(directory / "usage" / f"{token}.json", fact)

    meter = UsageMeter(configuration["context"]["run_id"], save, **configuration["meter"])
    meter.restore(configuration["facts"])

    def trace(call_id, name, value):
        import dataclasses
        import json

        from corsi.substrate.storage._archive_storage import artifact_digest, redact
        from corsi.substrate.telemetry.log_redaction import redact_text, secrets_from
        from corsi.substrate.telemetry.runtime_logging import _emergency, emit

        def serialize(item):
            if hasattr(item, "model_dump"):
                return item.model_dump(mode="json")
            if dataclasses.is_dataclass(item):
                return dataclasses.asdict(item)
            if hasattr(item, "__dict__"):
                return vars(item)
            return str(item)

        try:
            secrets = secrets_from(configuration)
            data = json.loads(json.dumps(value, default=serialize, ensure_ascii=False))
            data = json.loads(redact_text(encode_json(redact(data, secrets)).decode(), secrets))
            path = directory / "artifacts" / f"model-{call_id}-{name}.json"
            ensure_directory(path.parent)
            publish(path, data)
            relative = path.relative_to(directory.parent.parent).as_posix()
            emit(
                "model_trace_recorded",
                model_call_id=call_id,
                part=name,
                artifacts=[dict(path=relative, sha256=artifact_digest(directory.parent.parent, relative))],
            )
        except Exception:
            _emergency()

    def _bound(client, declaration, *, role=None):
        wrapped = MeteredModel(
            client,
            meter,
            provider=declaration["provider"],
            model_name=declaration["model_name"],
            normalization=declaration.get("normalization"),
            metering=client.metering,
            trace=trace,
        )
        return BoundModel(wrapped, CallContext(**configuration["context"], worker_model_role=role))

    named = {}
    for name, declaration in declared.items():
        client = construct(declaration["client"])
        if getattr(client, "usage_protocol", None) == "corsi.external-agent.v1":
            raise ValueError(f"Named Worker model {name!r} must use a metered model client")
        named[name] = _bound(client, declaration, role=name)
    return _bound(model, configuration["model"]), named


def collect_usage(executor, archive, meter):
    if meter is None:
        return
    recorder = UsageRecorder(archive)
    coordinator = getattr(executor, "coordinator", None)
    active_tokens = {
        hashlib.sha256(work.request.args[0].encode()).hexdigest()
        for work in (coordinator.executions if coordinator is not None else ())
        if not work.done
    }

    from corsi.substrate.sandbox.audit import aggregate_usage, audit_records, role_usage, saved_audits

    for path in sorted(executor.directory.glob("*/artifacts/agentic-usage.json")):
        if path.parent.parent.name in active_tokens:
            continue
        receipt = read(path)
        directory = path.parent.parent
        request = read(directory / "request.json")
        execution_id = request["execution_id"]
        model_ctx = (request.get("model") or {}).get("context") if isinstance(request.get("model"), dict) else None
        stage = (
            receipt.get("stage")
            or (model_ctx.get("stage") if isinstance(model_ctx, dict) else None)
            or request.get("role")
            or ("diagnose" if request.get("method") == "diagnose" else "optimize")
        )
        gateway = path.parent / "agentic-gateway-usage.json"
        native = path.parent / "liteagent-usage.json"
        native_acp = path.parent / "native-usage.json"
        if native_acp.exists():
            acp_usage = read(native_acp)
            if isinstance(acp_usage, dict) and not acp_usage.get("usage_unknown", False):
                meter.record(
                    execution_id + ":acp-native",
                    CallContext(
                        run_id=archive.run_id,
                        purpose="worker_usage",
                        stage=stage,
                        attempt_id=receipt["attempt_id"],
                        snapshot_id=receipt["parent_snapshot"],
                        scope_id=execution_id,
                    ),
                    dict(
                        input_tokens=acp_usage.get("input_tokens"),
                        output_tokens=acp_usage.get("output_tokens"),
                        cache_read_tokens=acp_usage.get("cache_read_tokens"),
                        cache_write_tokens=acp_usage.get("cache_write_tokens"),
                        reasoning_tokens=acp_usage.get("reasoning_tokens"),
                    ),
                    provider=receipt["backend"],
                    model=acp_usage.get("model", receipt["model"]),
                    complete=bool(acp_usage.get("complete", True)),
                    scope_id=execution_id,
                )
                continue
        if receipt["backend"] == "liteagent" and native.exists():
            from corsi.substrate.metering.external_usage import collect_usage as validate_counters

            audit = read(native)
            calls = audit["model_calls"]
            for index, call in enumerate(calls):
                counters = validate_counters([call])
                raw = call.get("usage", {})
                detail = raw.get("prompt_tokens_details") or {}
                usage = dict(
                    input_tokens=raw.get("prompt_tokens"),
                    output_tokens=raw.get("completion_tokens"),
                    cache_read_tokens=detail.get("cached_tokens"),
                )
                meter.record(
                    execution_id + f":liteagent:{index}",
                    CallContext(
                        run_id=archive.run_id,
                        purpose="worker_usage",
                        stage=stage,
                        attempt_id=receipt["attempt_id"],
                        snapshot_id=receipt["parent_snapshot"],
                        scope_id=execution_id,
                    ),
                    usage,
                    provider=receipt["backend"],
                    model=call.get("model", receipt["model"]),
                    elapsed=call.get("latency_seconds"),
                    complete=not counters.usage_unknown and call.get("terminal_usage") is True,
                    scope_id=execution_id,
                )
            if calls and audit.get("trace_complete") is True:
                continue
            # Retain observed calls and an unknown receipt for an incomplete native trace.
        audits = saved_audits(directory / "sandbox-scopes")
        if audits:
            rows = list(audit_records(audits))
        elif gateway.exists():
            rows = read(gateway)["records"]
        elif receipt.get("metered_by_client") is True:
            continue
        else:
            meter.record(
                execution_id + ":external-agent",
                CallContext(
                    run_id=archive.run_id,
                    purpose="worker_usage",
                    stage=stage,
                    attempt_id=receipt["attempt_id"],
                    snapshot_id=receipt["parent_snapshot"],
                    scope_id=execution_id,
                ),
                None,
                provider=receipt["backend"],
                model=receipt["model"],
                complete=False,
                automatic=True,
                granularity="aggregate",
                call_count=None,
                scope_id=execution_id,
                metering="none",
            )
            continue
        for index, row in enumerate(rows):
            raw = row.get("usage") or {}
            roles = role_usage([row])
            meter.record(
                execution_id + f":gateway:{index}",
                CallContext(
                    run_id=archive.run_id,
                    purpose="worker_usage",
                    stage=stage,
                    attempt_id=receipt["attempt_id"],
                    snapshot_id=receipt["parent_snapshot"],
                    scope_id=execution_id,
                ),
                dict(
                    input_tokens=raw.get("prompt_tokens"),
                    output_tokens=raw.get("completion_tokens"),
                ),
                provider=receipt["backend"],
                model=row.get("model", receipt["model"]),
                metering="gateway",
                complete=row.get("usage") is not None,
                call_count=None if row.get("audit_missing") else 1,
                scope_id=execution_id,
                **({"role_usage": roles} if roles else {}),
            )
    for path in sorted(executor.directory.glob("*/usage-starts/*.json")):
        if path.parent.parent.name in active_tokens:
            continue
        if (path.parent.parent / "usage" / path.name).exists():
            continue
        receipt = read(path)
        scopes = []
        call_id = receipt["call_id"]
        for scope in saved_audits(path.parent.parent / "sandbox-scopes"):
            if scope["run_id"] != receipt["context"]["run_id"]:
                continue
            execution_id = scope["execution_id"]
            if execution_id == call_id or execution_id.startswith(f"{call_id}:worker:"):
                scopes.append(scope)
        recovered = aggregate_usage(scopes, provider=receipt["provider"], model=receipt["model"])
        roles = recovered.get("role_usage")
        meter.record(
            receipt["call_id"],
            CallContext(**receipt["context"]),
            recovered["usage"] if roles else None,
            provider=receipt["provider"],
            model=recovered["model"] if roles else receipt["model"],
            complete=recovered["complete"] if roles else False,
            automatic=True,
            granularity="aggregate",
            call_count=recovered["call_count"] if roles else None,
            scope_id=receipt["context"].get("scope_id"),
            metering=receipt.get("metering", "external"),
            **({"role_usage": roles} if roles else {}),
        )
    for path in sorted(executor.directory.glob("*/usage/*.json")):
        if path.parent.parent.name in active_tokens:
            continue
        fact = read(path)
        recorder(fact)
        meter.restore([fact])


class BoundTrainer:
    """Managed trainer capability enforcing decontamination, early-stop split isolation, and compute metering."""

    def __init__(
        self,
        *,
        directory: Path,
        adapter,
        catalog,
        guard,
        sealed_task_id_hashes: frozenset[str],
        meter: UsageMeter,
        context: CallContext,
        receipt_root: Path,
    ) -> None:
        self._directory = Path(directory)
        self._adapter = adapter
        self._catalog = catalog
        self._guard = guard
        self._sealed_hashes = sealed_task_id_hashes
        self._meter = meter
        self._context = context
        self._call_ordinal = 0
        self._receipt_root = receipt_root
        ensure_directory(receipt_root)

    def _check_no_sealed_task_ids(self, records: list[dict]) -> None:
        if not self._sealed_hashes:
            return
        for row in records:
            for key in ("task_id", "sample_id", "id"):
                val = row.get(key)
                if isinstance(val, str) and val:
                    digest = hashlib.sha256(val.encode("utf-8")).hexdigest()[:24]
                    if digest in self._sealed_hashes:
                        raise ValueError(
                            f"Sealed Validation/Test task identifier {val!r} is forbidden inside TrainerAdapter"
                        )

    def _record_compute(self, result, call_id) -> None:
        self._meter.record_training(
            call_id,
            self._context,
            result.compute_usage.to_dict(),
            provider=getattr(self._adapter, "backend_name", type(self._adapter).__name__),
            model=result.model_ref.model_id,
            scope_id=self._context.scope_id,
            job_fingerprint=result.job_fingerprint,
        )
        ensure_directory(self._directory / "artifacts")
        publish(
            self._directory / "artifacts" / f"trainer-receipt-{self._call_ordinal}.json",
            result.to_dict(),
        )

    def _execute_once(self, method, inputs):
        from corsi.contracts.model_rsi import TrainResult

        self._call_ordinal += 1
        call_id = f"{self._context.scope_id}:trainer:{self._call_ordinal}"
        key = hashlib.sha256(call_id.encode()).hexdigest()
        identity = hashlib.sha256(encode_json(encode((method, inputs)))).hexdigest()
        path = self._receipt_root / f"{key}.json"
        intent = path.with_suffix(".dispatch.json")
        with FileLock(str(path.with_suffix(".lock"))):
            if path.exists():
                saved = read(path)
                if saved["identity"] != identity:
                    raise ValueError("Trainer inputs changed during recovery")
                result = TrainResult.from_dict(saved["result"])
                if result.model_ref.blob_sha256:
                    self._catalog.blob_store.resolve(result.model_ref.blob_sha256, verify=True)
            else:
                if intent.exists():
                    raise ArtifactFailure(
                        f"Trainer dispatch outcome is unknown for {call_id}. "
                        f"Inspect its checkpoint and dispatch record {intent.name}."
                    )
                self._meter.check_budget()
                publish(intent, dict(identity=identity, method=method, call_id=call_id))

                def complete(result):
                    publish(path, dict(identity=identity, result=result.to_dict()))

                setter = getattr(self._adapter, "set_completion_sink", None)
                if setter is not None:
                    setter(complete)
                try:
                    result = getattr(self._adapter, method)(**inputs)
                    if not path.exists():
                        complete(result)
                finally:
                    if setter is not None:
                        setter(None)
            self._catalog.register(
                result.model_ref,
                attempt_id=self._context.attempt_id,
                promoted=False,
            )
            self._record_compute(result, call_id)
            return result

    def train(
        self,
        *,
        parent_ref,
        records,
        recipe_config,
        output_model_id,
        slice_scores_hint=None,
    ):
        self._check_no_sealed_task_ids(records)
        clean_records, receipt = self._guard.filter_records(records)
        if not clean_records:
            raise ValueError(f"All {receipt.checked_count} training records were empty or removed by decontamination")
        return self._execute_once(
            "train",
            dict(
                parent_ref=parent_ref,
                records=clean_records,
                recipe_config=recipe_config,
                output_model_id=output_model_id,
                decontamination_receipt=receipt,
                slice_scores_hint=slice_scores_hint,
            ),
        )

    def merge(self, *, parent_refs, recipe_config, output_model_id, slice_scores_hint=None):
        return self._execute_once(
            "merge",
            dict(
                parent_refs=parent_refs,
                recipe_config=recipe_config,
                output_model_id=output_model_id,
                slice_scores_hint=slice_scores_hint,
            ),
        )


def build_trainer_capabilities(directory, configuration):
    from corsi.substrate.storage.blob_store import BlobStore, ModelCatalog
    from corsi.substrate.storage.decontaminate import DecontaminationGuard

    directory = Path(directory)
    blob_store = BlobStore(configuration["blob_store_dir"])
    catalog = ModelCatalog(configuration["catalog_path"], blob_store=blob_store)
    catalog_view = catalog.read_view()
    if configuration.get("stage") != "optimize":
        return catalog_view, None

    ensure_directory(directory / "usage")

    def save(fact):
        token = hashlib.sha256(fact["call_id"].encode()).hexdigest()
        publish(directory / "usage" / f"{token}.json", fact)

    meter_kwargs = dict(configuration.get("meter") or {})
    meter = UsageMeter(configuration["context"]["run_id"], save, **meter_kwargs)
    meter.restore(configuration.get("facts") or [])
    guard = DecontaminationGuard.load(configuration["decontamination_index"])
    adapter = construct(configuration["trainer"])
    bound = BoundTrainer(
        directory=directory,
        adapter=adapter,
        catalog=catalog,
        guard=guard,
        sealed_task_id_hashes=frozenset(configuration.get("sealed_task_id_hashes") or ()),
        meter=meter,
        context=CallContext(**configuration["context"]),
        receipt_root=Path(configuration["receipt_root"]),
    )
    return catalog_view, bound


def _check_no_symlink_escape(ws_path: Path, target: Path) -> None:
    from corsi.substrate.storage.snapshot_store import ScopeViolation

    cur = ws_path
    rel_parts = target.relative_to(ws_path).parts
    for part in rel_parts:
        cur = cur / part
        if cur.is_symlink():
            raise ScopeViolation((str(cur),))
    if not target.resolve(strict=False).is_relative_to(ws_path):
        raise ScopeViolation((str(target),))


class AgentClientAdapter:
    """Adapt an async ``invoke(**kwargs)`` client to the sync ``AgentWorker`` protocol."""

    def __init__(self, client):
        self._client = client

    @staticmethod
    def _run_sync(coro):
        import asyncio
        from concurrent.futures import ThreadPoolExecutor

        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(coro)
        with ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(asyncio.run, coro).result()

    def ask(self, prompt: str, **kwargs):
        if callable(getattr(self._client, "ask", None)):
            return self._client.ask(prompt, **kwargs)
        return self._run_sync(
            self._client.invoke(
                operation="ask",
                messages=[{"role": "user", "content": str(prompt)}],
                **kwargs,
            )
        )

    def edit(self, workspace, instruction: str, *, scope=None, **kwargs):
        ws_dir = getattr(workspace, "path", workspace)
        ws_scope_obj = getattr(workspace, "scope", None)
        ws_guardrail_globs = tuple(getattr(ws_scope_obj, "guardrail_globs", ()) or ())
        if scope is None:
            scope = getattr(ws_scope_obj, "spec", ws_scope_obj)
        elif hasattr(scope, "guardrail_globs") and not ws_guardrail_globs:
            ws_guardrail_globs = tuple(getattr(scope, "guardrail_globs", ()) or ())
        if callable(getattr(self._client, "edit", None)):
            return self._client.edit(ws_dir, instruction, scope=scope, **kwargs)
        from dataclasses import asdict, is_dataclass

        from corsi.adapters.worker.workspace.staging import ScopeSpec as WorkerScopeSpec
        from corsi.adapters.worker.workspace.staging import scope_guard, tree
        from corsi.contracts.models import ScopeSpec as FrozenScopeSpec
        from corsi.substrate.storage.scope_guard import ScopeGuard
        from corsi.substrate.storage.snapshot_store import ScopeViolation

        ws_path = Path(ws_dir).resolve()
        # Some libraries extend pathlib.Path with delete(), but its writes still take only data.
        has_candidate_api = (
            not isinstance(workspace, Path)
            and callable(getattr(workspace, "write_bytes", None))
            and callable(getattr(workspace, "delete", None))
        )
        files = tree(ws_path)
        scope_dict = None
        if scope is not None:
            raw_obj = getattr(scope, "spec", scope)
            raw_scope = asdict(raw_obj) if is_dataclass(raw_obj) and not isinstance(raw_obj, type) else dict(raw_obj)
            guardrail_globs = tuple(raw_scope.get("guardrail_globs") or ws_guardrail_globs or ())
            scope_dict = {
                "editable_globs": list(dict.fromkeys(raw_scope.get("editable_globs") or ())),
                "readonly_globs": list(raw_scope.get("readonly_globs") or ()),
                "no_access_globs": list(raw_scope.get("no_access_globs") or ()),
                "allow_executable_agent_config": list(raw_scope.get("allow_executable_agent_config") or ()),
            }
            if guardrail_globs:
                scope_dict["guardrail_globs"] = list(guardrail_globs)
            guard_fields = {
                k: v
                for k, v in scope_dict.items()
                if k in ("editable_globs", "readonly_globs", "no_access_globs", "allow_executable_agent_config")
            }
            guard = scope_guard(WorkerScopeSpec(**guard_fields))
            if guardrail_globs:
                guard = ScopeGuard(FrozenScopeSpec(**guard_fields), guardrail_globs=guardrail_globs)
            editable = list(scope_dict["editable_globs"])
        else:
            guard = None
            editable = sorted(files)
        if not editable:
            raise ValueError("Agent edit requires at least one editable path or glob")
        result = self._run_sync(
            self._client.invoke(
                operation="edit",
                instruction=str(instruction),
                files=files,
                editable=editable,
                scope=scope_dict,
                **kwargs,
            )
        )
        if isinstance(result, dict) and not result.get("error") and isinstance(result.get("files"), dict):
            from corsi.contracts.models import validate_relative_path

            updated = result["files"]
            editable_set = set(editable)
            to_write: list[tuple[str, bytes]] = []
            for rel, content in updated.items():
                validate_relative_path(rel)
                if not isinstance(content, (bytes, bytearray)):
                    raise TypeError(f"Agent edit content for {rel!r} must be bytes")
                payload = bytes(content)
                if files.get(rel) == payload:
                    continue
                if guard is not None:
                    if guard.resolve(rel) != "editable":
                        raise ScopeViolation((rel,))
                elif rel not in editable_set:
                    raise ScopeViolation((rel,))
                to_write.append((rel, payload))
            to_delete: list[str] = []
            for rel in set(files) - set(updated):
                validate_relative_path(rel)
                if guard is not None:
                    if guard.resolve(rel) != "editable":
                        raise ScopeViolation((rel,))
                elif rel not in editable_set:
                    raise ScopeViolation((rel,))
                to_delete.append(rel)
            if has_candidate_api:
                for rel, payload in to_write:
                    workspace.write_bytes(rel, payload)
                for rel in to_delete:
                    workspace.delete(rel)
            else:
                for rel, payload in to_write:
                    target = ws_path / rel
                    _check_no_symlink_escape(ws_path, target)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(payload)
                for rel in to_delete:
                    target = ws_path / rel
                    _check_no_symlink_escape(ws_path, target)
                    target.unlink(missing_ok=True)
        return result

    def run(self, task: str, *, workspace=None, scope=None, **kwargs):
        if workspace is None:
            return self.ask(task, **kwargs)
        return self.edit(workspace, task, scope=scope, **kwargs)
