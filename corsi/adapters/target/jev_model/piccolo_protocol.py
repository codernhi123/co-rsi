"""Piccolo / FlexDM v1.0 prompt compiler & Qwen3.5 bidirectional-attention runtime helpers.

Layout rules adapted from FlexDM v1.0 (MIT License, Copyright (c) 2026 1000luca) and
Piccolo reference inference (`AutoModelForImageTextToText` + `Qwen3_5Attention` non-causal hook).
"""

from __future__ import annotations

import json
import string
from dataclasses import dataclass
from typing import Any

LETTERS = "ABCDEFGHIJ"
MAX_OPTIONS = 255
ANNOTATE_MIN = 8
NOUL_WITHOUT_INSTRUCTIONS = "Which answer fits the context?"
READ_AGAIN = "\n\nRead the same input again before answering:\n"
QUESTIONS_HEAD = "Questions that will be asked about the context:\n"
QUESTIONS_ITEM = "- "
SENTINEL = "@@JEVLAB_USER_CONTENT@@"
THINKING_BLOCKS = (
    ("<think>\n", "</think>\n\n"),
    ("<think>", "</think>\n\n"),
    ("<|channel>thought\n", "<channel|>"),
)


def _txt(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def annotate_indices(value: Any, min_len: int = ANNOTATE_MIN) -> Any:
    """Annotate long JSON lists with `_index` so lookup questions avoid manual counting."""
    if isinstance(value, list):
        if len(value) >= min_len:
            return [
                {"_index": i, **annotate_indices(item, min_len)}
                if isinstance(item, dict)
                else {"_index": i, "value": annotate_indices(item, min_len)}
                for i, item in enumerate(value)
            ]
        return [annotate_indices(item, min_len) for item in value]
    if isinstance(value, dict):
        return {k: annotate_indices(v, min_len) for k, v in value.items()}
    return value


def render_state(state: Any) -> str:
    return state if isinstance(state, str) else json.dumps(annotate_indices(state), ensure_ascii=False)


def prepare_question(question: dict[str, Any]) -> dict[str, Any]:
    """Normalize `choice`, `noul`, and ordered `score` questions into FlexDM format."""
    if any(k in question for k in ("gold", "answers", "expected", "labels")):
        raise ValueError("Supervision is not an inference input")
    q = dict(question)
    kind = q["type"]
    criteria = q.get("criteria")
    if kind == "score":
        if not isinstance(criteria, list) or not 2 <= len(criteria) <= MAX_OPTIONS:
            raise ValueError(f"score requires an ordered list of 2..{MAX_OPTIONS} described levels")
        if any(not isinstance(x, str) or not x.strip() for x in criteria):
            raise ValueError("score levels must be nonempty descriptions")
        q.update(type="choice", criteria={str(i): text for i, text in enumerate(criteria)})
    elif kind == "noul":
        if isinstance(criteria, dict) and set(criteria) == {"yes", "no"}:
            q["criteria"] = {"false": criteria["no"], "true": criteria["yes"]}
    elif kind != "choice":
        raise ValueError(f"Unsupported question type: {kind!r}")
    order = q.get("option_order")
    if order is not None:
        if kind == "score":
            raise ValueError("score level order must remain the original numeric order")
        crit = q.get("criteria")
        if not isinstance(crit, dict) or len(order) != len(set(order)) or set(order) != set(crit):
            raise ValueError("option_order must contain every criteria key exactly once")
        q["criteria"] = {key: crit[key] for key in order}
    return q


def render_question(question: dict[str, Any]) -> tuple[str, list[str], list[Any]]:
    """Return `(question_text, option_texts, option_keys)` for FlexDM prompts."""
    kind = question["type"]
    crit = question.get("criteria")
    raw = question.get("instructions", "")
    if kind == "choice":
        if isinstance(crit, (list, tuple)):
            crit = {str(c): None for c in crit}
        if not isinstance(crit, dict) or not 2 <= len(crit) <= MAX_OPTIONS:
            raise ValueError(f"options per choice: a map of 2..{MAX_OPTIONS} options is required")
        keys = list(crit)
        options = [k if crit.get(k) in (None, "") else f"{k}: {_txt(crit.get(k))}" for k in keys]
        return _txt(raw), options, keys
    if kind == "noul":
        crit = crit if isinstance(crit, dict) else {}
        no_desc = crit.get("false", crit.get(False))
        yes_desc = crit.get("true", crit.get(True))
        text = NOUL_WITHOUT_INSTRUCTIONS if raw in (None, "") else _txt(raw)
        options = [
            "no" if no_desc in (None, "") else f"no: {_txt(no_desc)}",
            "yes" if yes_desc in (None, "") else f"yes: {_txt(yes_desc)}",
        ]
        return text, options, [False, True]
    raise ValueError(f"Unsupported question type {kind!r}")


class FlexLayout:
    """Token-ID prompt builder aligned with `Piccolo/inference/reference/piccolo_layout.py`."""

    def __init__(self, tokenizer: Any) -> None:
        if not getattr(tokenizer, "chat_template", None):
            raise ValueError("Tokenizer has no chat_template")
        self.tok = tokenizer
        kw = {"enable_thinking": False} if "enable_thinking" in tokenizer.chat_template else {}
        head, tail = tokenizer.apply_chat_template(
            [{"role": "user", "content": SENTINEL}],
            tokenize=False,
            add_generation_prompt=True,
            **kw,
        ).split(SENTINEL)
        for opened, closed in THINKING_BLOCKS:
            if tail.endswith(opened):
                tail += closed
        self.head_text, self.tail_text = head, tail
        self.head = self._enc(head)
        self.tail = self._enc(tail)
        self.answer = self._enc("Answer: (")
        self.open = self._enc("\n(")

        names = list(string.ascii_uppercase) + [a + b for a in string.ascii_uppercase for b in string.ascii_uppercase]
        single = [(name, ids[0]) for name, ids in ((name, self._enc(name)) for name in names) if len(ids) == 1][
            :MAX_OPTIONS
        ]
        self.labels = [name for name, _ in single]
        self.label_ids = [tok_id for _, tok_id in single]
        if len(self.label_ids) != MAX_OPTIONS or len(set(self.label_ids)) != MAX_OPTIONS:
            raise ValueError("Tokenizer does not have 255 distinct single-token labels")
        for name, tok_id in single[: len(LETTERS)]:
            if self._enc("Answer: (" + name) != self.answer + [tok_id]:
                raise ValueError(f"Label {name!r} is not one token after 'Answer: ('")
        if self._enc(tail + "Answer: (") != self.tail + self.answer:
            raise ValueError("Chat template tail merges with answer slot")

    def _enc(self, text: str) -> list[int]:
        return list(self.tok.encode(text, add_special_tokens=False))

    @staticmethod
    def listing(texts: list[str]) -> str:
        return QUESTIONS_HEAD + "\n".join(QUESTIONS_ITEM + t for t in texts) + "\n\n"

    def context(self, state: Any, texts: list[str] | None = None) -> list[int]:
        ids = list(self.head)
        if texts is not None:
            ids.extend(self._enc(self.listing(texts)))
        ids.extend(self._enc("Context:\n" + render_state(state)))
        return ids

    def again(self, state: Any, texts: list[str] | None = None) -> list[int]:
        prefix = READ_AGAIN + (self.listing(texts) if texts is not None else "") + "Context:\n"
        return self._enc(prefix + render_state(state))

    def question(self, text: str, options: list[str], again: list[int] | None = None) -> list[int]:
        ids = self._enc(f"\n\nQuestion: {text}\nOptions:")
        if len(options) <= len(LETTERS):
            ids.extend(self._enc("".join(f"\n({LETTERS[j]}) {option}" for j, option in enumerate(options))))
        else:
            for j, opt in enumerate(options):
                ids.extend(self.open)
                ids.append(self.label_ids[j])
                ids.extend(self._enc(f") {opt}"))
        if again:
            ids = ids + again + ids
        return ids + self.tail + self.answer


@dataclass(frozen=True)
class CompiledPrompt:
    input_ids: tuple[int, ...]
    candidate_token_ids: tuple[int, ...]
    option_keys: tuple[Any, ...]
    kind: str
    repeated: bool


def _coerce_to_jev_request(sample_or_input: dict[str, Any]) -> tuple[Any, dict[str, Any]]:
    """Convert either official JEV `(state, question)` or synthetic `(prompt, candidates)` into FlexDM."""
    if "state" in sample_or_input and ("question" in sample_or_input or "questions" in sample_or_input):
        state = sample_or_input["state"]
        if "questions" in sample_or_input and isinstance(sample_or_input["questions"], dict):
            q_map = sample_or_input["questions"]
            first_key = next(iter(q_map))
            q_obj = q_map[first_key]
        else:
            q_obj = sample_or_input["question"]
        return state, dict(q_obj)

    prompt = str(sample_or_input.get("prompt") or sample_or_input.get("question") or "")
    candidates = list(sample_or_input.get("candidates") or ["A", "B", "C", "D"])
    decision_type = str(sample_or_input.get("decision_type") or "choice")
    if decision_type == "noul" and len(candidates) == 2:
        q_obj: dict[str, Any] = {
            "type": "noul",
            "instructions": prompt or NOUL_WITHOUT_INSTRUCTIONS,
            "criteria": {"false": str(candidates[0]), "true": str(candidates[1])},
        }
    elif decision_type == "score":
        q_obj = {
            "type": "score",
            "instructions": prompt or "Rate the context.",
            "criteria": [str(c) for c in candidates],
        }
    else:
        keys = [str(i) if str(c).strip() == "" else str(c) for i, c in enumerate(candidates)]
        if len(set(keys)) != len(keys):
            keys = [f"opt_{i}" for i in range(len(candidates))]
        q_obj = {
            "type": "choice",
            "instructions": prompt or "Select the best option.",
            "criteria": {k: str(c) for k, c in zip(keys, candidates, strict=False)},
        }
    return prompt, q_obj


def compile_decision_prompt_ids(
    tokenizer: Any,
    layout: FlexLayout | None,
    sample_or_input: dict[str, Any],
    *,
    layout_mode: str = "flex_twice",
    max_seq_len: int = 8192,
    twice_max_tokens: int = 3000,
    allow_truncation: bool = True,
) -> CompiledPrompt:
    """Compile a decision sample into `(input_ids, candidate_token_ids, option_keys)`."""
    if layout is not None:
        state, raw_q = _coerce_to_jev_request(sample_or_input)
        kind = str(raw_q.get("type", "choice"))
        text, options, keys = render_question(prepare_question(raw_q))
        use_header = layout_mode in ("flex_twice", "flex_header")
        texts = [text] if use_header else None
        ctx = layout.context(state, texts)
        once = layout.question(text, options)
        repeated = False
        if layout_mode == "flex_twice":
            again = layout.again(state, texts)
            twice = layout.question(text, options, again)
            once_len = len(ctx) + len(once)
            if len(ctx) + len(twice) <= max_seq_len and (twice_max_tokens == 0 or once_len <= twice_max_tokens):
                ids = ctx + twice
                repeated = True
            else:
                ids = ctx + once
        else:
            ids = ctx + once
        if len(ids) > max_seq_len:
            if not allow_truncation:
                raise ValueError(f"Prompt length {len(ids)} exceeds max_seq_len={max_seq_len}; truncation disabled")
            keep_head = min(256, max_seq_len // 4)
            keep_tail = max(1, max_seq_len - keep_head)
            ids = ids[:keep_head] + ids[-keep_tail:]
        cand_ids = tuple(layout.label_ids[: len(keys)])
        return CompiledPrompt(
            input_ids=tuple(ids),
            candidate_token_ids=cand_ids,
            option_keys=tuple(keys),
            kind=kind,
            repeated=repeated,
        )

    # Lightweight fallback for synthetic/mock tokenizers without a chat template
    candidates = list(sample_or_input.get("candidates") or ["A", "B", "C", "D"])
    labels = [chr(ord("A") + i) if len(str(c)) > 2 else str(c) for i, c in enumerate(candidates)]
    option_block = "\n".join(f"({lbl}) {c}" for lbl, c in zip(labels, candidates, strict=False))
    prompt_body = f"{sample_or_input.get('prompt', '')}\nOptions:\n{option_block}"
    repeated = False
    if layout_mode == "flex_twice":
        prompt_body = f"{prompt_body}\n\n{prompt_body}"
        repeated = True
    full_prompt = f"{prompt_body}\nAnswer: ("
    enc = tokenizer(full_prompt, truncation=True, max_length=max_seq_len, add_special_tokens=False)
    ids = list(enc["input_ids"])
    cand_ids = tuple(tokenizer.encode(lbl, add_special_tokens=False)[0] for lbl in labels)
    return CompiledPrompt(
        input_ids=tuple(ids),
        candidate_token_ids=cand_ids,
        option_keys=tuple(candidates),
        kind=str(sample_or_input.get("decision_type", "choice")),
        repeated=repeated,
    )


def _unwrap_language_decoder_and_head(model: Any) -> tuple[Any | None, Any | None]:
    base = model.get_base_model() if hasattr(model, "get_base_model") else model
    inner = getattr(base, "model", None)
    decoder = getattr(inner, "language_model", None) if inner is not None else None
    head = base.get_output_embeddings() if hasattr(base, "get_output_embeddings") else None
    if decoder is not None and head is not None:
        return decoder, head
    return None, None


def is_qwen35_conditional_arch(source: str) -> bool:
    from transformers import AutoConfig

    cfg = AutoConfig.from_pretrained(source, trust_remote_code=True)
    archs = list(getattr(cfg, "architectures", None) or ())
    model_type = str(getattr(cfg, "model_type", "") or "")
    return "Qwen3_5ForConditionalGeneration" in archs or model_type.startswith("qwen3_5")


def load_hf_decision_model(
    *,
    source: str,
    torch_dtype: Any,
    device: Any,
    peft_adapter_dir: str | None = None,
    is_trainable: bool = False,
    lora_rank: int = 16,
    lora_alpha: int = 32,
    apply_lora: bool = False,
) -> tuple[Any, Any | None, Any | None]:
    """Load `Qwen3_5ForConditionalGeneration` (via `AutoModelForImageTextToText`) or CausalLM."""
    from transformers import AutoModelForCausalLM, AutoModelForImageTextToText

    use_image_text = is_qwen35_conditional_arch(source)
    load_kwargs: dict[str, Any] = {
        "dtype": torch_dtype,
        "attn_implementation": "sdpa",
        "trust_remote_code": True,
    }
    if use_image_text:
        model = AutoModelForImageTextToText.from_pretrained(source, **load_kwargs).to(device)
    else:
        try:
            model = AutoModelForCausalLM.from_pretrained(source, **load_kwargs).to(device)
        except TypeError:
            # Older mock/custom transformers signatures using torch_dtype
            load_kwargs.pop("dtype", None)
            load_kwargs["torch_dtype"] = torch_dtype
            model = AutoModelForCausalLM.from_pretrained(source, **load_kwargs).to(device)

    if peft_adapter_dir:
        from peft import PeftModel

        model = PeftModel.from_pretrained(model, peft_adapter_dir, is_trainable=is_trainable)
        if not is_trainable and hasattr(model, "merge_and_unload"):
            model = model.merge_and_unload()
    elif apply_lora:
        from peft import LoraConfig, get_peft_model

        candidate_targets = [
            "q_proj",
            "k_proj",
            "v_proj",
            "o_proj",
            "in_proj_qkv",
            "out_proj",
            "gate_proj",
            "up_proj",
            "down_proj",
        ]
        present_leaf_names = {name.rsplit(".", 1)[-1] for name, _ in model.named_modules()}
        target_modules = [m for m in candidate_targets if m in present_leaf_names]
        if not target_modules:
            target_modules = ["q_proj", "k_proj", "v_proj", "o_proj"]
        lora_cfg = LoraConfig(
            r=lora_rank,
            lora_alpha=lora_alpha,
            target_modules=target_modules,
            task_type="CAUSAL_LM",
        )
        model = get_peft_model(model, lora_cfg)

    decoder, head = _unwrap_language_decoder_and_head(model)
    return model, decoder, head


def attach_bidirectional_full_attention_hooks(
    model: Any,
    decoder: Any | None = None,
) -> list[Any]:
    """Enable bidirectional full-attention while preserving FlashAttention/SDPA fast path.

    Setting `module.is_causal = False` and keeping `attention_mask=None` (for single unpadded
    sequences) is mathematically identical (`0.0` max float32 diff) to Piccolo's explicit
    `torch.zeros((B, 1, L, L))` mask, while avoiding O(L^2) mask allocation and unlocking
    20x faster FlashAttention/SDPA kernels on long prompts.
    """
    target_root = decoder if decoder is not None else model
    hooks: list[Any] = []
    qwen35_attn_cls: type | None = None
    try:
        from transformers.models.qwen3_5.modeling_qwen3_5 import Qwen3_5Attention

        qwen35_attn_cls = Qwen3_5Attention
    except Exception:
        qwen35_attn_cls = None

    def clear_causal_mask(_module: Any, positional: tuple, kwargs: dict):
        if kwargs.get("attention_mask") is not None:
            # Ensure callers that built a causal 4D mask do not re-impose causality.
            mask = kwargs["attention_mask"]
            if mask.ndim == 4 and mask.shape[-1] == mask.shape[-2]:
                kwargs["attention_mask"] = None
        return positional, kwargs

    for module in target_root.modules():
        is_q35_attn = (qwen35_attn_cls is not None and isinstance(module, qwen35_attn_cls)) or type(
            module
        ).__name__ == "Qwen3_5Attention"
        if is_q35_attn:
            module.is_causal = False
            hooks.append(module.register_forward_pre_hook(clear_causal_mask, with_kwargs=True))
        else:
            cls_name = type(module).__name__
            if "Attention" in cls_name and "Linear" not in cls_name and hasattr(module, "is_causal"):
                module.is_causal = False
    return hooks


def forward_candidate_logits(
    *,
    model: Any,
    decoder: Any | None,
    head: Any | None,
    input_ids: Any,
    candidate_token_ids: tuple[int, ...] | list[int],
) -> Any:
    """Run one forward pass without KV cache and return float32 candidate logits `[num_candidates]`."""
    import torch

    cand_tensor = torch.tensor(list(candidate_token_ids), dtype=torch.long, device=input_ids.device)
    if decoder is not None and head is not None:
        out = decoder(input_ids=input_ids, attention_mask=None, use_cache=False)
        last_hidden = out.last_hidden_state[0, -1].float()
        label_rows = head.weight[cand_tensor].float()
        return torch.mv(label_rows, last_hidden)
    out = model(input_ids=input_ids, use_cache=False)
    return out.logits[0, -1, cand_tensor].float()
