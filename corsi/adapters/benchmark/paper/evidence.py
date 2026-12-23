# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Frozen-evidence whitelists (D-07): every number and citation in the paper must map to evidence/.

evidence/numbers.json    {"numbers": [{"id", "value", "aliases"?: [..], "source"?}], "allow"?: [..],
                          "allow_integers_upto"?: int}
evidence/citations.json  {"citations": [{"key", "supports"?}]} or a plain list of keys
evidence/claims.json     {"claims": [{"id", "text", "numbers"?: [ids], "citations"?: [keys]}]}
"""

import json
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

EVIDENCE_DIR = "evidence/"

_COMMENT = re.compile(r"(?<!\\)%.*")
# spans whose digits are not prose claims: labels / refs / cites / files / lengths / environment
# names
_NON_PROSE = re.compile(
    r"\\(?:label|ref|eqref|autoref|cref|Cref|pageref|cite\w*|input|include|includegraphics|bibliography"
    r"|bibliographystyle|usepackage|documentclass|begin|end|url|href|hypersetup|graphicspath)\*?"
    r"(?:\[[^\]]*\])*\{[^}]*\}"
    r"|\\(?:v|h)space\*?\{[^}]*\}|\\setlength\{[^}]*\}\{[^}]*\}"
    r"|-?\d*\.?\d+\s*(?:pt|em|ex|cm|mm|in|bp)\b"
    r"|-?\d*\.?\d+\s*\\(?:linewidth|textwidth|columnwidth|textheight)"
    r"|\\[A-Za-z]+\d*"
)
_NUMBER = re.compile(r"(?<![A-Za-z\d.])\d+(?:(?:\{,\}|,)\d{3})*(?:\.\d+)?(?![A-Za-z\d])")
_CITE = re.compile(r"\\[A-Za-z]*cite[A-Za-z]*\*?(?:\[[^\]]*\]){0,2}\{([^}]*)\}")
_BIB_KEY = re.compile(r"@\s*[A-Za-z]+\s*\{\s*([^,\s]+)\s*,")


@dataclass(frozen=True)
class Violation:
    kind: str  # number | citation_undefined | citation_not_whitelisted
    value: str
    line: int
    path: str = ""

    def __str__(self):
        where = f"{self.path}:{self.line}" if self.path else f"line {self.line}"
        return f"{self.kind} {self.value!r} at {where}"


def normalize_number(text: str) -> str | None:
    t = text.replace("{,}", "").replace(",", "")
    try:
        return format(Decimal(t).normalize(), "f")
    except InvalidOperation:
        return None


def _blank(m):
    return re.sub(r"[^\n]", " ", m.group())


def prose(tex: str) -> str:
    """Remove comments and non-prose command spans, keeping offsets (and so line numbers) stable."""
    return _NON_PROSE.sub(_blank, _COMMENT.sub(_blank, tex))


def _line(text, pos):
    return text.count("\n", 0, pos) + 1


class EvidenceIndex:
    def __init__(self, numbers=None, citations=None, claims=None):
        numbers = numbers or {}
        entries = numbers.get("numbers", []) if isinstance(numbers, dict) else numbers
        self.numbers = list(entries)
        allowed = set()
        for n in self.numbers:
            for v in [n["value"], *n.get("aliases", [])]:
                v = normalize_number(str(v))
                if v is not None:
                    allowed.add(v)
        for v in numbers.get("allow", []) if isinstance(numbers, dict) else []:
            allowed.add(normalize_number(str(v)))
        self.allow_integers_upto = numbers.get("allow_integers_upto", 0) if isinstance(numbers, dict) else 0
        self.allowed_numbers = frozenset(a for a in allowed if a is not None)
        cites = citations.get("citations", []) if isinstance(citations, dict) else (citations or [])
        self.citations = [c if isinstance(c, dict) else {"key": c} for c in cites]
        self.citation_keys = frozenset(c["key"] for c in self.citations)
        self.claims = list((claims or {}).get("claims", [])) if isinstance(claims, dict) else list(claims or [])

    @classmethod
    def from_files(cls, files, prefix: str = EVIDENCE_DIR):
        """``files``: path -> bytes (e.g. a SurfaceView mapping)."""

        def load(name):
            data = files.get(prefix + name)
            return json.loads(data.decode("utf-8")) if data is not None else None

        return cls(load("numbers.json"), load("citations.json"), load("claims.json"))

    def number_allowed(self, normalized: str) -> bool:
        if normalized in self.allowed_numbers:
            return True
        return "." not in normalized and int(normalized) <= self.allow_integers_upto

    def summary(self, max_chars: int = 12000) -> str:
        lines = ["Allowed numbers (id: value [aliases] - source):"]
        lines += [
            f"- {n.get('id', '?')}: {n['value']} {n.get('aliases', [])} - {n.get('source', '')}" for n in self.numbers
        ]
        lines.append("Allowed citations:")
        lines += [f"- {c['key']}: {c.get('supports', '')}" for c in self.citations]
        lines.append("Claims with evidence:")
        lines += [f"- {c.get('id', '?')}: {c.get('text', '')}" for c in self.claims]
        text = "\n".join(lines)
        return text if len(text) <= max_chars else text[:max_chars] + "\n[truncated]"


def check_numbers(tex: str, index: EvidenceIndex, path: str = "") -> list:
    body = prose(tex)
    out = []
    for m in _NUMBER.finditer(body):
        v = normalize_number(m.group())
        if v is not None and not index.number_allowed(v):
            out.append(Violation("number", v, _line(body, m.start()), path))
    return out


def bib_keys(bib: str) -> frozenset:
    return frozenset(_BIB_KEY.findall(_COMMENT.sub("", bib)))


def cite_keys(tex: str):
    body = _COMMENT.sub(_blank, tex)
    for m in _CITE.finditer(body):
        for k in m.group(1).split(","):
            if k.strip():
                yield k.strip(), _line(body, m.start())


def check_citations(tex: str, bib: str, index: EvidenceIndex, path: str = "") -> list:
    defined = bib_keys(bib)
    out = []
    for key, line in cite_keys(tex):
        if key not in defined:
            out.append(Violation("citation_undefined", key, line, path))
        elif key not in index.citation_keys:
            out.append(Violation("citation_not_whitelisted", key, line, path))
    return out
