"""Official HarnessJevBench & DataJevBench engine supporting Base, PEFT LoRA, and merged HF models."""

from __future__ import annotations

import gc
import math
import sys
from pathlib import Path
from types import SimpleNamespace

import torch
from transformers import AutoTokenizer

from corsi.adapters.targets.jev_model.piccolo_protocol import (
    attach_bidirectional_full_attention_hooks,
    forward_candidate_logits,
    load_hf_decision_model,
)


class _OfficialJevCore:
    def __init__(
        self,
        *,
        model_dir: str,
        peft_adapter_dir: str | None = None,
        piccolo_repo_dir: str = "./benchmarks/Piccolo",
        device: str = "cuda:0",
        dtype: str = "bfloat16",
        model_id: str = "Qwen3.5-4B",
    ) -> None:
        self.model_dir = str(Path(model_dir).resolve())
        self.peft_adapter_dir = str(Path(peft_adapter_dir).resolve()) if peft_adapter_dir else None
        self.device = torch.device(device)
        self.dtype = dtype
        self.model_id = model_id

        ref_dir = Path(piccolo_repo_dir).resolve() / "inference" / "reference"
        if str(ref_dir) not in sys.path:
            sys.path.insert(0, str(ref_dir))
        from piccolo_inference import FlexCompiler
        from piccolo_layout import Layout, render_question

        tok_src = (
            self.peft_adapter_dir
            if self.peft_adapter_dir and (Path(self.peft_adapter_dir) / "tokenizer_config.json").is_file()
            else self.model_dir
        )
        self.tokenizer = AutoTokenizer.from_pretrained(tok_src, local_files_only=True, trust_remote_code=True)
        self.compiler = FlexCompiler(
            self.tokenizer,
            SimpleNamespace(Layout=Layout, render_question=render_question),
            variant="flex_twice",
            max_context=65536,
            twice_max_tokens=3000,
        )

        torch_dtype = getattr(torch, dtype)
        self.model, self.decoder, self.head = load_hf_decision_model(
            source=self.model_dir,
            torch_dtype=torch_dtype,
            device=self.device,
            peft_adapter_dir=self.peft_adapter_dir,
            is_trainable=False,
        )
        self.hooks = attach_bidirectional_full_attention_hooks(self.model, self.decoder)
        self.model.eval()

    def infer_answers(self, state: dict, questions: dict) -> tuple[dict, dict]:
        rows, layout_info = self.compiler.compile({"state": state, "questions": questions})
        answers = {}
        raw_rows = []
        for row in rows:
            ids = torch.tensor([row.input_ids], dtype=torch.long, device=self.device)
            with torch.inference_mode():
                logits = forward_candidate_logits(
                    model=self.model,
                    decoder=self.decoder,
                    head=self.head,
                    input_ids=ids,
                    candidate_token_ids=row.candidate_ids,
                )
                probs = torch.softmax(logits, dim=-1).cpu().tolist()
            if not all(math.isfinite(x) for x in probs):
                raise ValueError("Non-finite candidate probabilities")
            answer = {"type": row.kind}
            if row.kind == "noul":
                answer["noul"] = probs[row.option_keys.index(True)]
            elif row.kind == "choice":
                prob_map = dict(zip(row.option_keys, probs))
                answer["probabilities"] = prob_map
                answer["choice"] = min(prob_map, key=lambda k: (-prob_map[k], k))
            else:
                prob_map = dict(zip(map(str, range(len(probs))), probs))
                answer["probabilities"] = prob_map
                answer["score"] = sum(i * p for i, p in enumerate(probs))
            answers[row.question_id] = answer
            raw_rows.append(
                {
                    "question_id": row.question_id,
                    "kind": row.kind,
                    "input_len": len(row.input_ids),
                    "repeated": row.repeated,
                    "logits": logits.cpu().tolist(),
                    "probs": probs,
                }
            )
        return answers, {"layout": layout_info, "rows": raw_rows}

    def close(self) -> None:
        for h in self.hooks:
            try:
                h.remove()
            except Exception:
                pass
        self.hooks.clear()
        self.model = None
        self.decoder = None
        self.head = None
        gc.collect()
        if torch.cuda.is_available():
            torch.cuda.empty_cache()


class HarnessEngine:
    provenance = {"implementation": "examples/jev_model_rsi/official_eval/official_eval_engine.py"}

    def __init__(
        self,
        model_dir: str,
        peft_adapter_dir: str | None = None,
        piccolo_repo_dir: str = "./benchmarks/Piccolo",
        device: str = "cuda:0",
        dtype: str = "bfloat16",
        model_id: str = "Qwen3.5-4B",
    ) -> None:
        self.core = _OfficialJevCore(
            model_dir=model_dir,
            peft_adapter_dir=peft_adapter_dir,
            piccolo_repo_dir=piccolo_repo_dir,
            device=device,
            dtype=dtype,
            model_id=model_id,
        )

    def runtime(self) -> dict:
        return {"device": str(self.core.device), "dtype": self.core.dtype, "torch": torch.__version__}

    def __call__(self, state: dict, questions: dict) -> tuple[dict, dict]:
        answers, raw = self.core.infer_answers(state, questions)
        return {"model": self.core.model_id, "answers": answers}, raw

    def close(self) -> None:
        self.core.close()


class DataEngine:
    def __init__(
        self,
        model_dir: str,
        peft_adapter_dir: str | None = None,
        piccolo_repo_dir: str = "./benchmarks/Piccolo",
        device: str = "cuda:0",
        dtype: str = "bfloat16",
        model_id: str = "Qwen3.5-4B",
    ) -> None:
        self.core = _OfficialJevCore(
            model_dir=model_dir,
            peft_adapter_dir=peft_adapter_dir,
            piccolo_repo_dir=piccolo_repo_dir,
            device=device,
            dtype=dtype,
            model_id=model_id,
        )

    def predict(self, state: dict, questions: dict) -> dict:
        answers, _ = self.core.infer_answers(state, questions)
        return {"model": self.core.model_id, "answers": answers}

    def close(self) -> None:
        self.core.close()
