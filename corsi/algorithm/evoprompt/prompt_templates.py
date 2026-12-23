# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Loader and renderer for verbatim EvoPrompt templates (MIT licensed; see prompts/LICENSE)."""

from __future__ import annotations

import re
from functools import lru_cache
from importlib.resources import files

_PLACEHOLDER_RE = re.compile(r"<prompt[0-3]?>")
_DE_TEMPLATES = frozenset({"v1", "v2", "v3"})
_GA_DOMAINS = frozenset({"cls", "sim", "sum", "qa"})


@lru_cache(maxsize=16)
def _load_template(filename: str) -> str:
    return files("corsi.algorithm.evoprompt").joinpath("prompts", filename).read_text(encoding="utf-8")


def _substitute(template: str, mapping: dict[str, str]) -> str:
    return _PLACEHOLDER_RE.sub(lambda match: mapping.get(match.group(0), match.group(0)), template)


def render_paraphrase_prompt(prompt: str) -> str:
    """Render the Figure 4 variation template used for initial population diversification."""
    return _substitute(_load_template("paraphrase.txt"), {"<prompt>": prompt})


def render_ga_prompt(prompt1: str, prompt2: str, *, demo_domain: str = "cls") -> str:
    """Render the EvoPrompt GA crossover+mutation template."""
    key = "cls" if demo_domain == "auto" else demo_domain
    if key not in _GA_DOMAINS:
        key = "sim"
    return _substitute(_load_template(f"ga_{key}.txt"), {"<prompt1>": prompt1, "<prompt2>": prompt2})


def render_de_prompt(
    prompt0: str,
    prompt1: str,
    prompt2: str,
    prompt3: str,
    *,
    template: str = "v1",
    demo_domain: str = "sim",
) -> str:
    """Render the EvoPrompt DE differential mutation+crossover template."""
    if template not in _DE_TEMPLATES:
        raise ValueError(f"Unknown DE template: {template!r}")
    domain_key = "cls" if demo_domain == "cls" else "sim"
    return _substitute(
        _load_template(f"de_{template}_{domain_key}.txt"),
        {
            "<prompt0>": prompt0,
            "<prompt1>": prompt1,
            "<prompt2>": prompt2,
            "<prompt3>": prompt3,
        },
    )


def extract_final_prompt(raw_text: str) -> str:
    """Extract the evolved prompt text following EvoPrompt's get_final_prompt semantics."""
    parts = raw_text.split("<prompt>")
    if len(parts) > 1:
        extracted = parts[-1].split("</prompt>")[0]
        return extracted.strip()
    cleaned = raw_text.strip()
    if len(cleaned) >= 2 and cleaned.startswith('"') and cleaned.endswith('"'):
        cleaned = cleaned[1:-1].strip()
    return cleaned
