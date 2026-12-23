"""Hybrid Harness + System-1 JEV AgentTarget mounting a loopback JEV endpoint alongside LiteAgent."""

from __future__ import annotations

import contextlib
import hmac
import json
import secrets
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urljoin

from corsi.adapters.target.harness.agent import AgentTarget
from corsi.adapters.target.jev_model.target import _LoadedModelSession, _parse_inference_layout
from corsi.contracts.model_rsi import ModelRef
from corsi.kernel.checkpoint.model_ref import REF_PATH, load_model_ref
from corsi.substrate.configuration import ConfigurationError, fields, number, text
from corsi.substrate.storage.blob_store import BlobStore, validate_lightweight_model_workspace
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore

_JEV_CONFIG_DEFAULTS = dict(
    jev_backend="portable_jev",
    blob_store_dir=None,
    devices=[0],
    dtype="bfloat16",
    release_vram_on_exit=True,
    sglang_url=None,
    jev_timeout=10.0,
    jev_bind_host="127.0.0.1",
)


def _enrich_jev_telemetry(facts: dict) -> dict:
    output = facts.get("output")
    if not isinstance(output, dict):
        return facts
    trace = output.get("trace") or []
    decisions: list[dict] = []
    fallbacks: list[dict] = []
    for step in trace:
        if not isinstance(step, dict):
            continue
        rec = step.get("record") if step.get("type") == "runtime_event" else step
        if not isinstance(rec, dict):
            continue
        ev_kind = rec.get("kind") or rec.get("event")
        if ev_kind == "jev_gate_decision":
            decisions.append(rec)
        elif ev_kind == "jev_gate_fallback":
            fallbacks.append(rec)
    latencies = [float(d["latency_ms"]) for d in decisions if isinstance(d.get("latency_ms"), (int, float))]
    bad_fallbacks = [fb for fb in fallbacks if fb.get("reason") not in (None, "missing_endpoint")]
    hook_counts = {"before_tool": 0, "after_tool": 0, "before_final": 0}
    for d in decisions:
        hk = d.get("hook")
        if hk in hook_counts:
            hook_counts[hk] += 1
    output["jev_telemetry"] = dict(
        gate_calls=len(decisions),
        hook_counts=hook_counts,
        fallback_errors=len(bad_fallbacks),
        mean_latency_ms=(sum(latencies) / len(latencies)) if latencies else 0.0,
        interface_valid=0.0 if bad_fallbacks else 1.0,
    )
    return facts


class HybridJevAgentTarget(AgentTarget):
    """AgentTarget extended with per-split System-1 JEV model serving via loopback HTTP."""

    @classmethod
    def normalize_config(cls, config: dict, *, base_dir: Path | None) -> dict:
        if not isinstance(config, dict):
            raise ConfigurationError("", "Target configuration must be a mapping")
        jev_raw = {k: config[k] for k in _JEV_CONFIG_DEFAULTS if k in config}
        harness_raw = {k: v for k, v in config.items() if k not in _JEV_CONFIG_DEFAULTS}

        normalized_harness = super().normalize_config(harness_raw, base_dir=base_dir)
        jev_cfg = fields(jev_raw, dict(_JEV_CONFIG_DEFAULTS))
        if normalized_harness["backend"] != "liteagent":
            raise ConfigurationError("backend", "Hybrid JEV requires LiteAgent")

        if jev_cfg["jev_backend"] not in (
            "portable_jev",
            "piccolo_reference_engine",
            "sglang_systemone",
            "none",
        ):
            raise ConfigurationError(
                "jev_backend",
                "Expected 'portable_jev', 'piccolo_reference_engine', 'sglang_systemone', or 'none'",
            )
        if jev_cfg["blob_store_dir"] is not None:
            raw_blob = text(jev_cfg["blob_store_dir"], "blob_store_dir")
            blob_path = Path(raw_blob)
            if base_dir is not None and not blob_path.is_absolute():
                blob_path = Path(base_dir) / blob_path
            jev_cfg["blob_store_dir"] = str(blob_path.resolve())
        if jev_cfg["dtype"] not in ("bfloat16", "float16", "float32"):
            raise ConfigurationError("dtype", "Expected 'bfloat16', 'float16', or 'float32'")
        if not isinstance(jev_cfg["devices"], list) or any(type(d) is not int for d in jev_cfg["devices"]):
            raise ConfigurationError("devices", "Expected list of integer device indices")
        if not isinstance(jev_cfg["release_vram_on_exit"], bool):
            raise ConfigurationError("release_vram_on_exit", "Expected boolean")
        number(jev_cfg["jev_timeout"], "jev_timeout")
        text(jev_cfg["jev_bind_host"], "jev_bind_host")
        if jev_cfg["sglang_url"] is not None:
            text(jev_cfg["sglang_url"], "sglang_url")

        return {**normalized_harness, **jev_cfg}

    @classmethod
    def from_runtime(cls, config: dict, runtime: dict) -> HybridJevAgentTarget:
        return cls(
            runtime["directory"],
            runtime["run_id"],
            cls.normalize_config(config, base_dir=None),
            runtime=runtime,
        )

    def __init__(
        self,
        directory: str | Path,
        run_id: str,
        config: dict,
        *,
        runtime: dict | None = None,
    ) -> None:
        normalized = self.normalize_config(config, base_dir=None)
        self.jev_config = {k: normalized[k] for k in _JEV_CONFIG_DEFAULTS}
        harness_only = {k: v for k, v in normalized.items() if k not in _JEV_CONFIG_DEFAULTS}
        AgentTarget.__init__(self, directory, run_id, harness_only)
        # Preserve full normalized config (including JEV keys) for callers inspecting self.config
        self.config = normalized
        self.runtime = dict(runtime or {})
        blob_dir = self.jev_config["blob_store_dir"] or str(Path(self.directory) / "blobs")
        self.blob_store = BlobStore(blob_dir)
        self.bind_events: list[dict] = []

    def validate_candidate(self, files: dict) -> None:
        super().validate_candidate(files)
        if REF_PATH in files:
            validate_lightweight_model_workspace(files)

    def _load_snapshot_jev_artifacts(self, snapshot_id: str) -> tuple[ModelRef, dict] | None:
        if self.jev_config["jev_backend"] == "none":
            return None
        store = SnapshotStore(self.directory, FileRules(lambda _: True, "hybrid-jev"), create=False)
        snap = store.load(snapshot_id)
        ref = load_model_ref(snap.files)
        if ref is None:
            return None
        layout_bytes = (
            snap.files[ref.inference_config_path].content if ref.inference_config_path in snap.files else None
        )
        return ref, _parse_inference_layout(layout_bytes)

    @contextlib.contextmanager
    def _serve_session(self, ref: ModelRef, layout: dict):
        session = _LoadedModelSession(
            backend=self.jev_config["jev_backend"],
            model_ref=ref,
            layout=layout,
            blob_store=self.blob_store,
            devices=list(self.jev_config["devices"]),
            dtype=self.jev_config["dtype"],
            sglang_url=self.jev_config["sglang_url"],
        )

        token = secrets.token_urlsafe(32)

        class _HybridJevHandler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def handle_post(self):
                if self.path != "/predict" or not hmac.compare_digest(
                    self.headers.get("Authorization", "").encode(),
                    ("Bearer " + token).encode(),
                ):
                    self.send_error(403)
                    return
                self.connection.settimeout(10)
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    if not 0 < length <= 256 * 1024:
                        raise ValueError("Invalid JEV request size")
                    req = json.loads(self.rfile.read(length))
                    out = session.predict(req["public_input"])
                except (ValueError, TypeError, KeyError):
                    self.send_error(400)
                    return
                raw = json.dumps(out).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            # BaseHTTPRequestHandler dispatches HTTP methods through do_<METHOD>.
            do_POST = handle_post

        host = self.jev_config["jev_bind_host"]
        server = ThreadingHTTPServer((host, 0), _HybridJevHandler)
        port = server.server_address[1]
        # Every evaluation closes its listener before returning. Bound the
        # idle wait so shutdown does not spend up to half a second per split.
        thread = threading.Thread(
            target=server.serve_forever,
            kwargs={"poll_interval": 0.02},
            daemon=True,
        )
        thread.start()
        try:
            yield dict(
                loopback_url=f"http://{host}:{port}",
                model_id=ref.model_id,
                jev_token=token,
                jev_port=port,
            )
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2.0)
            session.close(release_vram=self.jev_config["release_vram_on_exit"])

    @contextlib.contextmanager
    def bind_snapshot(self, snapshot_id: str, split: str):
        loaded = self._load_snapshot_jev_artifacts(snapshot_id)
        if loaded is None:
            yield {}
            return
        ref, layout = loaded
        self.bind_events.append(dict(event="enter", snapshot_id=snapshot_id, split=split))
        with self._serve_session(ref, layout) as info:
            try:
                yield dict(snapshot_id=snapshot_id, split=split, **info)
            finally:
                self.bind_events.append(dict(event="exit", snapshot_id=snapshot_id, split=split))

    def _task_context(self, task, snapshot_id):
        context = super()._task_context(task, snapshot_id)
        corpus = task.public_input.get("corpus_dir")
        if corpus:
            if self.config.get("container_image"):
                raise ValueError("A local corpus requires the host LiteAgent Target")
            context["corpus_dir"] = str(Path(corpus).resolve(strict=True))
        session = self.runtime.get("bound_session") or {}
        loopback_url = session.get("loopback_url")
        if session.get("snapshot_id") == snapshot_id and loopback_url:
            context.update(
                jev_endpoint=urljoin(f"{loopback_url}/", "predict"),
                jev_model_id=session["model_id"],
                jev_token=session["jev_token"],
                jev_port=session["jev_port"],
            )
        return context

    def execute_with_recovery(self, snapshot_id, task, *, timeout, previous_failures):
        bound = self.runtime.get("bound_session") or {}
        if bound.get("snapshot_id") != snapshot_id:
            with self.bind_snapshot(snapshot_id, task.split) as session:
                if session:
                    target = self.from_runtime(
                        self.config, dict(directory=self.directory, run_id=self.run_id, bound_session=session)
                    )
                    return target.execute_with_recovery(
                        snapshot_id, task, timeout=timeout, previous_failures=previous_failures
                    )
        return _enrich_jev_telemetry(
            super().execute_with_recovery(
                snapshot_id,
                task,
                timeout=timeout,
                previous_failures=previous_failures,
            )
        )
