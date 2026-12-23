"""System-1 JEV decision model Target supporting `bind_snapshot` VRAM session lifecycle."""

from __future__ import annotations

import contextlib
import gc
import http.client
import json
import logging
import posixpath
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import yaml

from corsi.adapters.target.jev_model.piccolo_protocol import (
    FlexLayout,
    attach_bidirectional_full_attention_hooks,
    compile_decision_prompt_ids,
    forward_candidate_logits,
    load_hf_decision_model,
)
from corsi.adapters.trainer.jev_trainer import score_portable_sample, softmax_probs
from corsi.contracts.model_rsi import ModelRef
from corsi.kernel.evaluation.evaluator import AdapterError
from corsi.substrate.configuration import ConfigurationError, fields, integer, number, text
from corsi.substrate.storage.blob_store import BlobStore, validate_lightweight_model_workspace
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore


def _parse_inference_layout(raw_bytes: bytes | None) -> dict:
    if not raw_bytes:
        return dict(temperature=1.0, layout_mode="standard", prior_bias=None)
    loaded = yaml.safe_load(raw_bytes.decode("utf-8")) or {}
    if not isinstance(loaded, dict):
        return dict(temperature=1.0, layout_mode="standard", prior_bias=None)
    return dict(
        temperature=float(loaded.get("temperature", 1.0)),
        layout_mode=str(loaded.get("layout_mode", "standard")),
        prior_bias=loaded.get("prior_bias"),
    )


class _LoadedModelSession:
    """In-memory bound session holding model weights for a single evaluation split."""

    def __init__(
        self,
        *,
        backend: str,
        model_ref: ModelRef,
        layout: dict,
        blob_store: BlobStore,
        devices: list[int],
        dtype: str,
        sglang_url: str | None = None,
    ) -> None:
        self.backend = backend
        self.model_ref = model_ref
        self.layout = layout
        self.blob_store = blob_store
        self.devices = devices
        self.dtype = dtype
        self.sglang_url = sglang_url
        self._portable_weights: dict[str, object] | None = None
        self._hf_model = None
        self._hf_decoder = None
        self._hf_head = None
        self._hf_tokenizer = None
        self._hf_layout: FlexLayout | None = None
        self._hf_hooks: list[object] = []
        self._hf_device = None

        if backend == "portable_jev" or model_ref.format == "portable_json_weights":
            if model_ref.blob_sha256 is None:
                self._portable_weights = dict(
                    w=[0.0] * 256,
                    option_bias=[0.0] * 10,
                )
            else:
                slot = blob_store.resolve(model_ref.blob_sha256)
                self._portable_weights = json.loads((slot / "weights.json").read_text(encoding="utf-8"))
        elif backend == "piccolo_reference_engine":
            self._load_hf_model()
        elif backend == "sglang_systemone":
            if not sglang_url:
                raise AdapterError("sglang_systemone backend requires sglang_url", fatal=True)

    def _load_hf_model(self) -> None:
        try:
            import torch
            from transformers import AutoTokenizer
        except ImportError as exc:
            raise AdapterError(
                "piccolo_reference_engine requires PyTorch and transformers",
                fatal=True,
            ) from exc
        dev_str = f"cuda:{self.devices[0]}" if torch.cuda.is_available() and self.devices else "cpu"
        self._hf_device = torch.device(dev_str)
        torch_dtype = (
            torch.bfloat16
            if self.dtype == "bfloat16" and self._hf_device.type == "cuda"
            else (torch.float16 if self.dtype == "float16" and self._hf_device.type == "cuda" else torch.float32)
        )
        peft_dir: str | None = None
        if self.model_ref.blob_sha256 and self.model_ref.format == "hf_full_safetensors":
            source = str(self.blob_store.resolve(self.model_ref.blob_sha256))
        elif self.model_ref.blob_sha256 and self.model_ref.format == "peft_lora":
            source = self.model_ref.base_model
            peft_dir = str(self.blob_store.resolve(self.model_ref.blob_sha256))
        else:
            source = self.model_ref.base_model

        tokenizer_source = peft_dir if peft_dir and (Path(peft_dir) / "tokenizer_config.json").is_file() else source
        self._hf_tokenizer = AutoTokenizer.from_pretrained(tokenizer_source, trust_remote_code=True)
        try:
            self._hf_layout = FlexLayout(self._hf_tokenizer)
        except Exception:
            self._hf_layout = None

        model, decoder, head = load_hf_decision_model(
            source=source,
            torch_dtype=torch_dtype,
            device=self._hf_device,
            peft_adapter_dir=peft_dir,
            is_trainable=False,
        )
        self._hf_hooks = attach_bidirectional_full_attention_hooks(model, decoder)
        model.eval()
        self._hf_model = model
        self._hf_decoder = decoder
        self._hf_head = head

    def predict(self, public_input: dict) -> dict:
        t0 = time.perf_counter()
        candidates = list(public_input.get("candidates") or ["A", "B", "C", "D"])
        temperature = float(self.layout.get("temperature", 1.0))
        layout_mode = str(self.layout.get("layout_mode", "standard"))

        if self._portable_weights is not None:
            probs = score_portable_sample(
                self._portable_weights,
                public_input,
                temperature=temperature,
                layout_mode=layout_mode,
            )
        elif self._hf_model is not None:
            import torch

            max_seq_len = int(self.layout.get("max_seq_len", 65535))
            twice_max_tokens = int(self.layout.get("twice_max_tokens", 3000))
            compiled = compile_decision_prompt_ids(
                self._hf_tokenizer,
                self._hf_layout,
                public_input,
                layout_mode=layout_mode,
                max_seq_len=max_seq_len,
                twice_max_tokens=twice_max_tokens,
                allow_truncation=True,
            )
            ids_tensor = torch.tensor([compiled.input_ids], dtype=torch.long, device=self._hf_device)
            with torch.inference_mode():
                logits = forward_candidate_logits(
                    model=self._hf_model,
                    decoder=self._hf_decoder,
                    head=self._hf_head,
                    input_ids=ids_tensor,
                    candidate_token_ids=compiled.candidate_token_ids,
                )
                raw_logits = logits.detach().cpu().tolist()
            probs = softmax_probs([float(x) for x in raw_logits], temperature=temperature)
        else:
            parsed = urlsplit(str(self.sglang_url))
            conn = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=30)
            try:
                req_body = json.dumps(
                    dict(
                        model=self.model_ref.model_id,
                        prompt=public_input.get("prompt", ""),
                        candidates=candidates,
                        layout_mode=layout_mode,
                        temperature=temperature,
                    )
                ).encode("utf-8")
                conn.request(
                    "POST",
                    posixpath.join(parsed.path.rstrip("/") or "/", "v1/systemone"),
                    req_body,
                    {"Content-Type": "application/json"},
                )
                resp = conn.getresponse()
                data = json.loads(resp.read().decode("utf-8"))
                probs = [float(x) for x in data["probabilities"]]
            finally:
                conn.close()

        prior_bias = self.layout.get("prior_bias")
        if isinstance(prior_bias, list) and len(prior_bias) == len(probs):
            adjusted = [max(1e-8, p * float(b)) for p, b in zip(probs, prior_bias, strict=False)]
            total = sum(adjusted) or 1.0
            probs = [p / total for p in adjusted]

        elapsed_ms = max(0.01, (time.perf_counter() - t0) * 1000.0)
        pred_idx = max(range(len(probs)), key=probs.__getitem__)
        return dict(
            model_id=self.model_ref.model_id,
            probabilities=probs,
            predicted_index=pred_idx,
            predicted_candidate=candidates[pred_idx],
            latency_ms=elapsed_ms,
        )

    def close(self, *, release_vram: bool = True) -> None:
        self._portable_weights = None
        for hook in self._hf_hooks:
            try:
                hook.remove()
            except Exception:
                logging.getLogger(__name__).debug("Could not remove a serving hook", exc_info=True)
        self._hf_hooks.clear()
        if self._hf_model is not None:
            device = self._hf_device
            self._hf_model = None
            self._hf_decoder = None
            self._hf_head = None
            self._hf_tokenizer = None
            self._hf_layout = None
            if release_vram and device is not None and getattr(device, "type", None) == "cuda":
                try:
                    import torch

                    gc.collect()
                    torch.cuda.empty_cache()
                except Exception:
                    logging.getLogger(__name__).debug("Could not release the CUDA cache", exc_info=True)


class JevBatchServingTarget:
    """Target adapter loading a 4B decision model once per evaluation split via `bind_snapshot`."""

    metering = "none"
    execution_timeout = 60.0
    retry_safe = True

    @classmethod
    def normalize_config(cls, config: dict, *, base_dir: Path) -> dict:
        cfg = fields(
            config,
            dict(
                backend="portable_jev",
                devices=[0],
                batch_size=16,
                dtype="bfloat16",
                release_vram_on_exit=True,
                sglang_url=None,
                timeout=60.0,
            ),
            ("blob_store_dir",),
        )
        cfg["blob_store_dir"] = str((Path(base_dir) / text(cfg["blob_store_dir"], "blob_store_dir")).resolve())
        if cfg["backend"] not in (
            "portable_jev",
            "piccolo_reference_engine",
            "sglang_systemone",
        ):
            raise ConfigurationError(
                "backend",
                "Expected 'portable_jev', 'piccolo_reference_engine', or 'sglang_systemone'",
            )
        if cfg["dtype"] not in ("bfloat16", "float16", "float32"):
            raise ConfigurationError("dtype", "Expected 'bfloat16', 'float16', or 'float32'")
        if not isinstance(cfg["devices"], list) or any(type(d) is not int for d in cfg["devices"]):
            raise ConfigurationError("devices", "Expected list of integer device indices")
        if not isinstance(cfg["release_vram_on_exit"], bool):
            raise ConfigurationError("release_vram_on_exit", "Expected boolean")
        integer(cfg["batch_size"], "batch_size", 1)
        number(cfg["timeout"], "timeout")
        if cfg["sglang_url"] is not None:
            text(cfg["sglang_url"], "sglang_url")
        return cfg

    @classmethod
    def from_runtime(cls, config: dict, runtime: dict) -> JevBatchServingTarget:
        return cls(**config, runtime=runtime)

    def __init__(
        self,
        *,
        blob_store_dir: str,
        backend: str = "portable_jev",
        devices: list[int] | None = None,
        batch_size: int = 16,
        dtype: str = "bfloat16",
        release_vram_on_exit: bool = True,
        sglang_url: str | None = None,
        timeout: float = 60.0,
        runtime: dict | None = None,
    ) -> None:
        self.blob_store_dir = blob_store_dir
        self.blob_store = BlobStore(blob_store_dir)
        self.backend = backend
        self.devices = list(devices if devices is not None else [0])
        self.batch_size = int(batch_size)
        self.dtype = dtype
        self.release_vram_on_exit = bool(release_vram_on_exit)
        self.sglang_url = sglang_url
        self.execution_timeout = float(timeout)
        self.runtime = dict(runtime or {})
        self._active_session: _LoadedModelSession | None = None
        self._active_snapshot_id: str | None = None
        self.bind_events: list[dict] = []

    @staticmethod
    def validate_candidate(files: dict) -> None:
        validate_lightweight_model_workspace(files)

    def _load_snapshot_artifacts(self, snapshot_id: str) -> tuple[ModelRef, dict]:
        run_dir = self.runtime.get("directory")
        if not run_dir:
            raise AdapterError("Target runtime lacks run directory", fatal=True)
        store = SnapshotStore(Path(run_dir), FileRules(lambda _: True, "target_read"), create=False)
        snapshot = store.load(snapshot_id)
        from corsi.kernel.checkpoint.model_ref import load_model_ref

        ref = load_model_ref(snapshot.files)
        if ref is None:
            raise AdapterError(
                f"Snapshot {snapshot_id} is missing model/checkpoint_ref.json",
                fatal=True,
            )
        layout_path = ref.inference_config_path
        layout_bytes = snapshot.files[layout_path].content if layout_path in snapshot.files else None
        return ref, _parse_inference_layout(layout_bytes)

    def _record_vram_state(self, *, active: bool, snapshot_id: str, split: str) -> None:
        run_dir = self.runtime.get("directory")
        if not run_dir:
            return
        state_path = Path(run_dir) / "vram_session_state.json"
        payload = dict(
            active=active,
            snapshot_id=snapshot_id,
            split=split,
            updated_at=time.time(),
        )
        try:
            state_path.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
        except OSError:
            pass

    @contextlib.contextmanager
    def bind_snapshot(self, snapshot_id: str, split: str):
        """Mount model weights once for the evaluation split and release VRAM on exit."""
        ref, layout = self._load_snapshot_artifacts(snapshot_id)
        session = _LoadedModelSession(
            backend=self.backend,
            model_ref=ref,
            layout=layout,
            blob_store=self.blob_store,
            devices=self.devices,
            dtype=self.dtype,
            sglang_url=self.sglang_url,
        )
        self._active_session = session
        self._active_snapshot_id = snapshot_id
        self._record_vram_state(active=True, snapshot_id=snapshot_id, split=split)
        self.bind_events.append(dict(event="enter", snapshot_id=snapshot_id, split=split))

        # Expose a loopback micro-endpoint so subprocess-isolated ManagedEvaluation calls
        # also reuse the single loaded model instance instead of reloading per task.
        class _LoopbackHandler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def handle_post(self):
                length = int(self.headers.get("Content-Length", "0"))
                req = json.loads(self.rfile.read(length).decode("utf-8"))
                out = session.predict(req["public_input"])
                raw = json.dumps(out).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            # BaseHTTPRequestHandler dispatches HTTP methods through do_<METHOD>.
            do_POST = handle_post

        server = ThreadingHTTPServer(("127.0.0.1", 0), _LoopbackHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield dict(
                snapshot_id=snapshot_id,
                split=split,
                loopback_url=f"http://127.0.0.1:{port}",
            )
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2.0)
            session.close(release_vram=self.release_vram_on_exit)
            self._active_session = None
            self._active_snapshot_id = None
            self._record_vram_state(active=False, snapshot_id=snapshot_id, split=split)
            self.bind_events.append(dict(event="exit", snapshot_id=snapshot_id, split=split))

    def execute(self, snapshot_id: str, task, *, timeout: float) -> dict:
        t_start = time.perf_counter()
        bound_info = self.runtime.get("bound_session")
        if self._active_session is not None and self._active_snapshot_id == snapshot_id:
            prediction = self._active_session.predict(task.public_input)
        elif isinstance(bound_info, dict) and bound_info.get("snapshot_id") == snapshot_id:
            parsed = urlsplit(bound_info["loopback_url"])
            conn = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=max(1.0, timeout))
            try:
                body = json.dumps({"public_input": task.public_input}).encode("utf-8")
                conn.request("POST", "/predict", body, {"Content-Type": "application/json"})
                resp = conn.getresponse()
                if resp.status != 200:
                    raise AdapterError(f"Loopback bound session returned HTTP {resp.status}")
                prediction = json.loads(resp.read().decode("utf-8"))
            finally:
                conn.close()
        else:
            ref, layout = self._load_snapshot_artifacts(snapshot_id)
            ephemeral = _LoadedModelSession(
                backend=self.backend,
                model_ref=ref,
                layout=layout,
                blob_store=self.blob_store,
                devices=self.devices,
                dtype=self.dtype,
                sglang_url=self.sglang_url,
            )
            try:
                prediction = ephemeral.predict(task.public_input)
            finally:
                ephemeral.close(release_vram=self.release_vram_on_exit)

        elapsed_sec = max(1e-5, time.perf_counter() - t_start)
        return dict(
            output=prediction,
            status="completed",
            elapsed=elapsed_sec,
        )
