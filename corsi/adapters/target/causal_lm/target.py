"""Autoregressive CausalLM Target supporting `bind_snapshot` and ModelGateway RL capture."""

from __future__ import annotations

import contextlib
import json
import threading
import time
import urllib.request
import uuid
from contextvars import ContextVar
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

from corsi.contracts.model_rsi import ModelRef
from corsi.kernel.evaluation.evaluator import AdapterError
from corsi.substrate.configuration import ConfigurationError, fields, integer, number, text
from corsi.substrate.sandbox.gateways.chat import Gateway as ModelGateway
from corsi.substrate.sandbox.gateways.chat import handler as gateway_handler
from corsi.substrate.storage.blob_store import BlobStore, validate_lightweight_model_workspace
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore

from .serving import LocalCausalServingSession, start_loopback_server


class LocalCausalChatTarget:
    """Autoregressive CausalLM Target mounting local weights once per split via `bind_snapshot`."""

    metering = "external"

    @classmethod
    def normalize_config(cls, config: dict, *, base_dir: Path | None) -> dict:
        cfg = fields(
            config,
            dict(
                backend="hf_causal_lm",
                devices=[0],
                dtype="bfloat16",
                max_tokens=256,
                temperature=0.0,
                disable_thinking=True,
                release_vram_on_exit=True,
                capture_rl_trajectories=True,
                max_gateway_calls=2000,
                timeout=120.0,
                system_prompt="Answer concisely and place the final answer inside <answer>...</answer>.",
            ),
            ("blob_store_dir",),
        )
        raw_blob = text(cfg["blob_store_dir"], "blob_store_dir")
        blob_path = Path(raw_blob)
        if base_dir is not None and not blob_path.is_absolute():
            blob_path = Path(base_dir) / blob_path
        cfg["blob_store_dir"] = str(blob_path.resolve())
        if cfg["backend"] not in ("hf_causal_lm", "mock_causal_lm"):
            raise ConfigurationError("backend", "Expected 'hf_causal_lm' or 'mock_causal_lm'")
        if cfg["dtype"] not in ("bfloat16", "float16", "float32"):
            raise ConfigurationError("dtype", "Expected 'bfloat16', 'float16', or 'float32'")
        integer(cfg["max_tokens"], "max_tokens", 1)
        integer(cfg["max_gateway_calls"], "max_gateway_calls", 1)
        number(cfg["timeout"], "timeout")
        return cfg

    @classmethod
    def from_runtime(cls, config: dict, runtime: dict) -> LocalCausalChatTarget:
        base_dir = Path(runtime["directory"]) if runtime.get("directory") else None
        normalized = cls.normalize_config(config, base_dir=base_dir)
        return cls(**normalized, runtime=runtime)

    def __init__(
        self,
        *,
        blob_store_dir: str,
        backend: str = "hf_causal_lm",
        devices: list[int] | None = None,
        dtype: str = "bfloat16",
        max_tokens: int = 256,
        temperature: float = 0.0,
        disable_thinking: bool = True,
        release_vram_on_exit: bool = True,
        capture_rl_trajectories: bool = True,
        max_gateway_calls: int = 2000,
        timeout: float = 120.0,
        system_prompt: str = "Answer concisely and place the final answer inside <answer>...</answer>.",
        runtime: dict | None = None,
        mock_generator: Any = None,
    ) -> None:
        self.blob_store_dir = blob_store_dir
        self.blob_store = BlobStore(blob_store_dir)
        self.backend = backend
        self.devices = list(devices if devices is not None else [0])
        self.dtype = dtype
        self.max_tokens = int(max_tokens)
        self.temperature = float(temperature)
        self.disable_thinking = bool(disable_thinking)
        self.release_vram_on_exit = bool(release_vram_on_exit)
        self.capture_rl_trajectories = bool(capture_rl_trajectories)
        self.max_gateway_calls = int(max_gateway_calls)
        self.execution_timeout = float(timeout)
        self.system_prompt = system_prompt
        self.runtime = dict(runtime or {})
        self._mock_generator = mock_generator
        self._session = ContextVar("causal_lm_bound_session", default=None)

    @staticmethod
    def validate_candidate(files: dict) -> None:
        validate_lightweight_model_workspace(files)

    def _load_snapshot_model_ref(self, snapshot_id: str) -> ModelRef:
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
        return ref

    @contextlib.contextmanager
    def bind_snapshot(self, snapshot_id: str, split: str):
        ref = self._load_snapshot_model_ref(snapshot_id)
        session = LocalCausalServingSession(
            backend=self.backend,
            model_ref=ref,
            blob_store=self.blob_store,
            devices=self.devices,
            dtype=self.dtype,
            disable_thinking=self.disable_thinking,
            default_max_tokens=self.max_tokens,
            mock_generator=self._mock_generator,
        )
        upstream_srv, upstream_thread, upstream_v1 = start_loopback_server(session)

        run_dir = Path(self.runtime.get("directory") or ".")
        audit_path = run_dir / f"causal-gateway-audit-{snapshot_id[:8]}-{uuid.uuid4().hex}.json"
        gw = ModelGateway(
            dict(
                llm=dict(
                    base_url=upstream_v1,
                    api_key="local-causal-key",
                    model_name=ref.model_id,
                    max_tokens=self.max_tokens,
                ),
                max_calls=self.max_gateway_calls,
                timeout=self.execution_timeout,
                capture_rl_trajectories=self.capture_rl_trajectories,
            ),
            audit_path,
        )
        gw_srv = ThreadingHTTPServer(("127.0.0.1", 0), gateway_handler(gw))
        gw_port = gw_srv.server_address[1]
        gw_thread = threading.Thread(target=gw_srv.serve_forever, daemon=True)
        gw_thread.start()

        info = dict(
            snapshot_id=snapshot_id,
            split=split,
            gateway_base_url=f"http://127.0.0.1:{gw_port}",
            upstream_base_url=upstream_v1,
            gateway_audit_path=str(audit_path),
        )
        token = self._session.set(info)
        try:
            yield info
        finally:
            self._session.reset(token)
            gw.settle(0)
            gw_srv.shutdown()
            gw_srv.server_close()
            gw_thread.join(timeout=2.0)
            upstream_srv.shutdown()
            upstream_srv.server_close()
            upstream_thread.join(timeout=2.0)
            session.close(release_vram=self.release_vram_on_exit)

    def _call_gateway(self, gateway_url: str, session_id: str, prompt: str, *, timeout: float) -> dict[str, Any]:
        prefix = f"/sessions/{session_id}" if self.capture_rl_trajectories else ""
        url = f"{gateway_url.rstrip('/')}{prefix}/v1/chat/completions"
        messages = []
        if self.system_prompt:
            messages.append({"role": "system", "content": self.system_prompt})
        messages.append({"role": "user", "content": prompt})
        payload = json.dumps(
            dict(
                messages=messages,
                max_tokens=self.max_tokens,
                temperature=self.temperature,
            )
        ).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=max(1.0, timeout)) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _execute_session(self, info, session_id, prompt, timeout):
        response = self._call_gateway(info["gateway_base_url"], session_id, prompt, timeout=timeout)
        audit = json.loads(Path(info["gateway_audit_path"]).read_text(encoding="utf-8"))
        trajectories = [row for row in audit.get("rl_trajectories", []) if row["session_id"] == session_id]
        return response, trajectories

    def execute(self, snapshot_id: str, task, *, timeout: float) -> dict:
        t0 = time.perf_counter()
        prompt = str(task.public_input.get("prompt") or task.public_input.get("question") or "")
        session_id = uuid.uuid4().hex
        bound_info = self.runtime.get("bound_session") or self._session.get()
        if not bound_info or bound_info["snapshot_id"] != snapshot_id:
            with self.bind_snapshot(snapshot_id, "ephemeral") as info:
                resp, session_trajs = self._execute_session(info, session_id, prompt, timeout)
        else:
            resp, session_trajs = self._execute_session(bound_info, session_id, prompt, timeout)

        answer = ""
        choices = resp.get("choices") or []
        if choices and isinstance(choices[0], dict):
            msg = choices[0].get("message") or {}
            answer = str(msg.get("content") or "")
        usage = resp.get("usage") or {}
        elapsed = max(1e-5, time.perf_counter() - t0)
        return dict(
            output=dict(
                answer=answer,
                session_id=session_id,
                rl_trajectories=session_trajs,
            ),
            elapsed=elapsed,
            token_usage=dict(
                provider="local_causal_lm",
                model=resp.get("model", ""),
                complete=True,
                usage=dict(
                    input_tokens=int(usage.get("prompt_tokens", 0)),
                    output_tokens=int(usage.get("completion_tokens", 0)),
                ),
            ),
        )
