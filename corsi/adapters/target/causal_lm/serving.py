"""OpenAI-compatible local CausalLM serving session with lossless token_ids & logprobs."""

from __future__ import annotations

import gc
import json
import math
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from corsi.adapters.target.jev_model.piccolo_protocol import is_qwen35_conditional_arch
from corsi.contracts.model_rsi import ModelRef
from corsi.substrate.storage.blob_store import BlobStore


def _normalize_prompt_ids(raw: Any) -> list[int]:
    if isinstance(raw, dict) or hasattr(raw, "get"):
        ids = raw["input_ids"]
        if hasattr(ids, "tolist"):
            ids = ids.tolist()
        if ids and isinstance(ids[0], list):
            ids = ids[0]
        return [int(x) for x in ids]
    if hasattr(raw, "tolist"):
        raw = raw.tolist()
    if raw and isinstance(raw[0], list):
        raw = raw[0]
    return [int(x) for x in raw]


class LocalCausalServingSession:
    """In-memory autoregressive CausalLM session supporting LoRA hot-loading and exact token capture."""

    def __init__(
        self,
        *,
        backend: str,
        model_ref: ModelRef,
        blob_store: BlobStore,
        devices: list[int] | None = None,
        dtype: str = "bfloat16",
        disable_thinking: bool = True,
        default_max_tokens: int = 256,
        mock_generator: Any = None,
    ) -> None:
        self.backend = backend
        self.model_ref = model_ref
        self.blob_store = blob_store
        self.devices = list(devices if devices is not None else [0])
        self.dtype = dtype
        self.disable_thinking = bool(disable_thinking)
        self.default_max_tokens = int(default_max_tokens)
        self._mock_generator = mock_generator
        self._lock = threading.Lock()
        self._model = None
        self._tokenizer = None
        self._device = None

        if backend == "hf_causal_lm":
            self._load_hf_model()
        elif backend != "mock_causal_lm":
            raise ValueError(f"Unsupported causal_lm serving backend: {backend!r}")

    def _load_hf_model(self) -> None:
        import torch
        from transformers import AutoModelForCausalLM, AutoModelForImageTextToText, AutoTokenizer

        dev_str = f"cuda:{self.devices[0]}" if torch.cuda.is_available() and self.devices else "cpu"
        self._device = torch.device(dev_str)
        torch_dtype = (
            torch.bfloat16
            if self.dtype == "bfloat16" and self._device.type == "cuda"
            else (torch.float16 if self.dtype == "float16" and self._device.type == "cuda" else torch.float32)
        )

        peft_dir: str | None = None
        if self.model_ref.blob_sha256 and self.model_ref.format == "hf_full_safetensors":
            source = str(self.blob_store.resolve(self.model_ref.blob_sha256))
        elif self.model_ref.blob_sha256 and self.model_ref.format == "peft_lora":
            source = self.model_ref.base_model
            peft_dir = str(self.blob_store.resolve(self.model_ref.blob_sha256))
        else:
            source = self.model_ref.base_model

        self._tokenizer = AutoTokenizer.from_pretrained(source, trust_remote_code=True)
        if self._tokenizer.pad_token_id is None and self._tokenizer.eos_token_id is not None:
            self._tokenizer.pad_token_id = self._tokenizer.eos_token_id

        load_kwargs: dict[str, Any] = {
            "dtype": torch_dtype,
            "attn_implementation": "sdpa",
            "trust_remote_code": True,
        }
        if is_qwen35_conditional_arch(source):
            model = AutoModelForImageTextToText.from_pretrained(source, **load_kwargs).to(self._device)
        else:
            try:
                model = AutoModelForCausalLM.from_pretrained(source, **load_kwargs).to(self._device)
            except TypeError:
                load_kwargs.pop("dtype", None)
                load_kwargs["torch_dtype"] = torch_dtype
                model = AutoModelForCausalLM.from_pretrained(source, **load_kwargs).to(self._device)

        if peft_dir is not None:
            from peft import PeftModel

            model = PeftModel.from_pretrained(model, peft_dir, is_trainable=False)
            if hasattr(model, "merge_and_unload"):
                model = model.merge_and_unload()

        model.eval()
        self._model = model

    def _encode_messages(self, messages: list[dict[str, Any]]) -> list[int]:
        if self._tokenizer is None:
            raise AssertionError("Tokenizer must be loaded before encoding messages")
        chat_template = getattr(self._tokenizer, "chat_template", None)
        if chat_template:
            kwargs: dict[str, Any] = {}
            if self.disable_thinking and "enable_thinking" in chat_template:
                kwargs["enable_thinking"] = False
            encoded = self._tokenizer.apply_chat_template(
                messages,
                tokenize=True,
                add_generation_prompt=True,
                **kwargs,
            )
            return _normalize_prompt_ids(encoded)
        rendered = "\n".join(f"{m.get('role', 'user')}: {m.get('content', '')}" for m in messages) + "\nassistant: "
        return [int(t) for t in self._tokenizer.encode(rendered, add_special_tokens=True)]

    def chat_completion(self, request: dict[str, Any]) -> dict[str, Any]:
        messages = list(request.get("messages") or [])
        return_token_ids = bool(request.get("return_token_ids", False))
        want_logprobs = bool(request.get("logprobs", False))
        max_tokens = int(request.get("max_tokens") or self.default_max_tokens)
        temperature = float(request.get("temperature", 0.0))
        top_p = float(request.get("top_p", 1.0))

        if self.backend == "mock_causal_lm":
            return self._mock_chat_completion(
                messages=messages,
                request=request,
                return_token_ids=return_token_ids,
                want_logprobs=want_logprobs,
            )

        import torch
        import torch.nn.functional as F

        with self._lock:
            if self._model is None or self._tokenizer is None:
                raise RuntimeError("LocalCausalServingSession has been closed")
            prompt_ids = self._encode_messages(messages)
            input_tensor = torch.tensor([prompt_ids], dtype=torch.long, device=self._device)
            attention_mask = torch.ones_like(input_tensor)
            do_sample = temperature > 1e-4
            gen_kwargs: dict[str, Any] = dict(
                input_ids=input_tensor,
                attention_mask=attention_mask,
                max_new_tokens=max_tokens,
                do_sample=do_sample,
                pad_token_id=self._tokenizer.pad_token_id,
                eos_token_id=self._tokenizer.eos_token_id,
                return_dict_in_generate=True,
                output_scores=True,
            )
            if do_sample:
                gen_kwargs["temperature"] = temperature
                gen_kwargs["top_p"] = top_p
            with torch.inference_mode():
                out = self._model.generate(**gen_kwargs)

            prompt_len = len(prompt_ids)
            comp_ids = [int(t) for t in out.sequences[0, prompt_len:].tolist()]
            comp_logprobs: list[float] = []
            scores = tuple(getattr(out, "scores", None) or ())
            for tok_id, step_logits in zip(comp_ids, scores, strict=False):
                lp = F.log_softmax(step_logits[0].float(), dim=-1)[tok_id].item()
                comp_logprobs.append(float(lp) if math.isfinite(lp) else -20.0)
            while len(comp_logprobs) < len(comp_ids):
                comp_logprobs.append(-1.0)

            text = self._tokenizer.decode(comp_ids, skip_special_tokens=True)
            eos_id = self._tokenizer.eos_token_id
            hit_stop = bool(comp_ids and eos_id is not None and comp_ids[-1] == eos_id)
            finish_reason = "stop" if (hit_stop or len(comp_ids) < max_tokens) else "length"

        return self._format_response(
            model_name=self.model_ref.model_id,
            text=text,
            finish_reason=finish_reason,
            prompt_ids=prompt_ids,
            comp_ids=comp_ids,
            comp_logprobs=comp_logprobs,
            return_token_ids=return_token_ids,
            want_logprobs=want_logprobs,
        )

    def _mock_chat_completion(
        self,
        *,
        messages: list[dict[str, Any]],
        request: dict[str, Any],
        return_token_ids: bool,
        want_logprobs: bool,
    ) -> dict[str, Any]:
        if callable(self._mock_generator):
            gen = self._mock_generator(messages, request, self.model_ref)
            text = str(gen.get("content", ""))
            prompt_ids = [int(x) for x in gen["prompt_token_ids"]]
            comp_ids = [int(x) for x in gen["token_ids"]]
            comp_logprobs = [float(x) for x in gen.get("logprobs") or [-0.1] * len(comp_ids)]
            finish_reason = str(gen.get("finish_reason", "stop"))
        else:
            joined = "\n".join(f"{m.get('role')}:{m.get('content')}" for m in messages)
            prompt_ids = [100 + (ord(c) % 900) for c in joined[:64]] or [101]
            answer = f"<answer>mock:{self.model_ref.model_id}</answer>"
            comp_ids = [1000 + (ord(c) % 900) for c in answer[:16]]
            comp_logprobs = [-0.05 * ((i % 4) + 1) for i in range(len(comp_ids))]
            text = answer
            finish_reason = "stop"

        return self._format_response(
            model_name=self.model_ref.model_id,
            text=text,
            finish_reason=finish_reason,
            prompt_ids=prompt_ids,
            comp_ids=comp_ids,
            comp_logprobs=comp_logprobs,
            return_token_ids=return_token_ids,
            want_logprobs=want_logprobs,
        )

    @staticmethod
    def _format_response(
        *,
        model_name: str,
        text: str,
        finish_reason: str,
        prompt_ids: list[int],
        comp_ids: list[int],
        comp_logprobs: list[float],
        return_token_ids: bool,
        want_logprobs: bool,
    ) -> dict[str, Any]:
        choice: dict[str, Any] = {
            "index": 0,
            "message": {"role": "assistant", "content": text},
            "finish_reason": finish_reason,
        }
        if want_logprobs:
            choice["logprobs"] = {
                "content": [
                    {"token": f"tok_{tid}", "logprob": lp} for tid, lp in zip(comp_ids, comp_logprobs, strict=False)
                ]
            }
        if return_token_ids:
            choice["token_ids"] = list(comp_ids)

        payload: dict[str, Any] = {
            "id": f"chatcmpl-{uuid.uuid4().hex[:12]}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": model_name,
            "choices": [choice],
            "usage": {
                "prompt_tokens": len(prompt_ids),
                "completion_tokens": len(comp_ids),
                "total_tokens": len(prompt_ids) + len(comp_ids),
            },
        }
        if return_token_ids:
            payload["prompt_token_ids"] = list(prompt_ids)
        return payload

    def close(self, *, release_vram: bool = True) -> None:
        self._model = None
        self._tokenizer = None
        if release_vram:
            gc.collect()
            try:
                import torch

                if torch.cuda.is_available():
                    torch.cuda.empty_cache()
            except ImportError:
                pass


def build_openai_chat_handler(session: LocalCausalServingSession):
    """Create a BaseHTTPRequestHandler serving POST /v1/chat/completions over a session."""

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def handle_post(self):
            if not self.path.rstrip("/").endswith("/v1/chat/completions"):
                self.send_error(404)
                return
            length = int(self.headers.get("Content-Length", "0"))
            req = json.loads(self.rfile.read(length).decode("utf-8"))
            resp = session.chat_completion(req)
            raw = json.dumps(resp).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        # BaseHTTPRequestHandler dispatches HTTP methods through do_<METHOD>.
        do_POST = handle_post

    return _Handler


def start_loopback_server(session: LocalCausalServingSession) -> tuple[ThreadingHTTPServer, threading.Thread, str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), build_openai_chat_handler(session))
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, f"http://127.0.0.1:{port}/v1"
