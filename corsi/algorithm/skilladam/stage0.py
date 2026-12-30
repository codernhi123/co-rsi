# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Stage 0 cold-start skill draft validation and SKILL.md rendering for SkillAdam.

Clean-room implementation faithful to upstream ``skilladam/core/stage0.py``.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import yaml

_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
_HEADING_RE = re.compile(r"^#{1,3}\s+(.+?)\s*$", re.MULTILINE)
_TOP_LEVEL_KEYS = frozenset(("metadata_json", "skill_body_md"))
_METADATA_KEYS = frozenset(("name", "description", "when_to_use"))
_LEAKAGE_MARKERS = ("system_prompt_level", "system_prompt_zh", "system_prompt_en")
_LEAKAGE_PATTERNS = (
    re.compile(r"\bcase_[0-9]+\b"),
    re.compile(r"\brepeat_[0-9]+\b"),
    re.compile(r"\bround_[0-9]+\b"),
    re.compile(r"\bpair_[0-9]+\b"),
)


class Stage0ValidationError(ValueError):
    """Raised when a Stage 0 skill draft violates the output contract."""


class Stage0WordLimitError(Stage0ValidationError):
    """Raised with exact word-count evidence for a Stage 0 repair retry."""

    def __init__(self, *, actual_words: int, max_words: int) -> None:
        self.actual_words = actual_words
        self.max_words = max_words
        super().__init__(f"skill_body_md has {actual_words} words, exceeding max_words={max_words}")


def _strip_code_fence(raw_text: str) -> str:
    cleaned = raw_text.strip()
    if cleaned.startswith("```"):
        first_nl = cleaned.find("\n")
        if first_nl != -1 and cleaned.endswith("```"):
            body_start = first_nl + 1
            return cleaned[body_start:-3].strip()
    return cleaned


def _count_words(text: str) -> int:
    return len(re.findall(r"\S+", text))


def _check_leakage(metadata: Stage0Metadata, body: str) -> None:
    combined = "\n".join((metadata.name, metadata.description, *metadata.when_to_use, body))
    lowered = combined.lower()
    for marker in _LEAKAGE_MARKERS:
        if marker in lowered:
            raise Stage0ValidationError(f"Stage 0 output contains forbidden leakage marker: {marker!r}")
    for pattern in _LEAKAGE_PATTERNS:
        found = pattern.search(combined)
        if found is not None:
            raise Stage0ValidationError(f"Stage 0 output contains case/run identifier leakage: {found.group(0)!r}")


def _validate_sections(body: str, expected_sections: Sequence[str], max_words: int | None) -> None:
    if body.lstrip().startswith("---"):
        raise Stage0ValidationError("skill_body_md must not include YAML frontmatter")
    headings = [m.group(1).strip().lower() for m in _HEADING_RE.finditer(body)]
    for section in expected_sections:
        target = section.strip().lower()
        if not any(target in heading for heading in headings):
            raise Stage0ValidationError(f"skill_body_md is missing required section heading: {section!r}")
    if max_words is not None:
        actual = _count_words(body)
        if actual > max_words:
            raise Stage0WordLimitError(actual_words=actual, max_words=max_words)


@dataclass(frozen=True)
class Stage0Metadata:
    name: str
    description: str
    when_to_use: tuple[str, ...]

    @classmethod
    def from_dict(cls, payload: Any, *, min_when_to_use: int = 2) -> Stage0Metadata:
        if not isinstance(payload, Mapping):
            raise Stage0ValidationError("metadata_json must be a JSON object")
        unknown = set(payload) - _METADATA_KEYS
        if unknown:
            raise Stage0ValidationError(f"metadata_json has unknown keys: {sorted(unknown)}")
        name = str(payload.get("name") or "").strip()
        if not _NAME_RE.fullmatch(name):
            raise Stage0ValidationError(
                "metadata_json.name must be 1-64 lowercase alphanumeric/hyphen characters"
            )
        description = str(payload.get("description") or "").strip()
        if not description or len(description) > 1024 or "\n" in description:
            raise Stage0ValidationError("metadata_json.description must be a single nonempty line <= 1024 chars")
        raw_when = payload.get("when_to_use")
        if not isinstance(raw_when, list):
            raise Stage0ValidationError("metadata_json.when_to_use must be a JSON array")
        conditions = tuple(str(item).strip() for item in raw_when if isinstance(item, str) and item.strip())
        if len(conditions) < min_when_to_use:
            raise Stage0ValidationError(f"metadata_json.when_to_use requires at least {min_when_to_use} items")
        return cls(name=name, description=description, when_to_use=conditions)


@dataclass(frozen=True)
class Stage0SkillDraft:
    metadata: Stage0Metadata
    skill_body_md: str

    @classmethod
    def from_raw_text(
        cls,
        raw_text: str,
        *,
        expected_sections: Sequence[str] = ("Workflow", "Error Avoidance"),
        max_words: int | None = 300,
        min_when_to_use: int = 2,
    ) -> Stage0SkillDraft:
        cleaned = _strip_code_fence(raw_text)
        try:
            payload = json.loads(cleaned, strict=False)
        except json.JSONDecodeError as exc:
            raise Stage0ValidationError(f"Stage 0 output is not valid JSON: {exc}") from None
        if not isinstance(payload, Mapping):
            raise Stage0ValidationError("Stage 0 output must be a JSON object")
        if set(payload) != _TOP_LEVEL_KEYS:
            raise Stage0ValidationError("Stage 0 output must contain exactly keys 'metadata_json' and 'skill_body_md'")
        metadata = Stage0Metadata.from_dict(payload.get("metadata_json"), min_when_to_use=min_when_to_use)
        body = str(payload.get("skill_body_md") or "").strip()
        if not body:
            raise Stage0ValidationError("skill_body_md must be nonempty")
        _validate_sections(body, expected_sections=expected_sections, max_words=max_words)
        _check_leakage(metadata, body)
        return cls(metadata=metadata, skill_body_md=body)

    def render_skill_md(self, *, skill_name: str | None = None) -> str:
        """Render a complete SKILL.md document with YAML frontmatter compatible with CO-RSI LiteAgent."""
        resolved_name = (skill_name or "").strip() or self.metadata.name
        frontmatter = yaml.safe_dump(
            {
                "name": resolved_name,
                "description": self.metadata.description,
                "when_to_use": list(self.metadata.when_to_use),
            },
            sort_keys=False,
            allow_unicode=True,
        ).strip()
        return f"---\n{frontmatter}\n---\n\n{self.skill_body_md.strip()}\n"
