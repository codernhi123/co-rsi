"""Mandatory substrate decontamination guard using exact hashes and 13-gram shingles.

Only irreversible cryptographic digests of Benchmark splits (`train`, `val`, `test`) are
persisted in the decontamination index, ensuring sealed `Val`/`Test` wording never leaks
to Optimize subprocesses while still blocking contaminated training samples.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections.abc import Iterable, Sequence
from pathlib import Path

from corsi.contracts.model_rsi import DecontaminationReceipt
from corsi.substrate.storage._archive_storage import durable_publish, encode_json

_TOKEN_RE = re.compile(r"[a-z0-9_]+|[\u4e00-\u9fff]")
_WHITESPACE_RE = re.compile(r"\s+")


def normalize_text_for_overlap(text: str) -> str:
    """Canonicalize text for exact-match hashing across punctuation and whitespace drift."""
    normalized = unicodedata.normalize("NFKC", text).lower()
    tokens = _TOKEN_RE.findall(normalized)
    if tokens:
        return " ".join(tokens)
    return _WHITESPACE_RE.sub(" ", normalized).strip()


def tokenize_for_ngrams(text: str) -> list[str]:
    """Tokenize mixed English/code words and individual CJK characters for n-gram shingling."""
    normalized = unicodedata.normalize("NFKC", text).lower()
    return _TOKEN_RE.findall(normalized)


def _digest16(payload: str) -> str:
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]


def extract_ngrams(text: str, ngram_size: int = 13) -> set[str]:
    tokens = tokenize_for_ngrams(text)
    if len(tokens) < ngram_size:
        return set()
    shingles: set[str] = set()
    for idx in range(len(tokens) - ngram_size + 1):
        window = " ".join(tokens[idx:idx + ngram_size])
        shingles.add(_digest16(f"ng:{ngram_size}:{window}"))
    return shingles


def _collect_strings(obj: object, out: list[str]) -> None:
    if isinstance(obj, str):
        stripped = obj.strip()
        if len(stripped) >= 8:
            out.append(stripped)
    elif isinstance(obj, dict):
        for key, value in obj.items():
            if key in ("task_id", "content_id", "split", "category", "slice_key", "id"):
                continue
            _collect_strings(value, out)
    elif isinstance(obj, (list, tuple)):
        for value in obj:
            _collect_strings(value, out)


def extract_record_text(
    record: dict,
    *,
    text_fields: tuple[str, ...] = (
        "state",
        "prompt",
        "question",
        "input",
        "context",
        "instruction",
        "text",
        "messages",
    ),
) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for field_name in text_fields:
        if field_name in record:
            raw_found: list[str] = []
            _collect_strings(record[field_name], raw_found)
            for s in raw_found:
                if s not in seen:
                    seen.add(s)
                    found.append(s)
    if not found:
        _collect_strings(record, found)
    return found


class DecontaminationGuard:
    """Substrate-enforced 13-gram + exact-match overlap blocker against Benchmark tasks."""

    def __init__(
        self,
        *,
        exact_hashes: Iterable[str] = (),
        ngram_hashes: Iterable[str] = (),
        ngram_size: int = 13,
    ) -> None:
        if type(ngram_size) is not int or ngram_size < 3:
            raise ValueError("ngram_size must be an integer >= 3")
        self.ngram_size = ngram_size
        self.exact_hashes: frozenset[str] = frozenset(exact_hashes)
        self.ngram_hashes: frozenset[str] = frozenset(ngram_hashes)

    @classmethod
    def from_texts(cls, texts: Iterable[str], *, ngram_size: int = 13) -> DecontaminationGuard:
        exact: set[str] = set()
        ngrams: set[str] = set()
        for raw in texts:
            if not isinstance(raw, str) or not raw.strip():
                continue
            norm = normalize_text_for_overlap(raw)
            if norm:
                exact.add(_digest16(f"exact:{norm}"))
            ngrams.update(extract_ngrams(raw, ngram_size=ngram_size))
        return cls(exact_hashes=exact, ngram_hashes=ngrams, ngram_size=ngram_size)

    @classmethod
    def from_tasks(cls, tasks: Iterable[object], *, ngram_size: int = 13) -> DecontaminationGuard:
        """Build an irreversible hash index from Benchmark tasks (`train`, `val`, `test`)."""
        texts: list[str] = []
        min_exact_tokens = 8
        for task in tasks:
            public_input = getattr(task, "public_input", None)
            src = public_input if isinstance(public_input, dict) else (task if isinstance(task, dict) else None)
            if src is None:
                continue
            segs = extract_record_text(src)
            for s in segs:
                if len(tokenize_for_ngrams(s)) >= min_exact_tokens:
                    texts.append(s)
            combined = " ".join(segs)
            if combined:
                texts.append(combined)
        return cls.from_texts(texts, ngram_size=ngram_size)

    def save(self, path: str | Path) -> Path:
        target = Path(path).resolve()
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = dict(
            schema_version=1,
            ngram_size=self.ngram_size,
            exact_hashes=sorted(self.exact_hashes),
            ngram_hashes=sorted(self.ngram_hashes),
        )
        durable_publish(target, encode_json(payload), replace=True)
        return target

    @classmethod
    def load(cls, path: str | Path) -> DecontaminationGuard:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
        if payload.get("schema_version") != 1:
            raise ValueError("Unsupported decontamination index schema_version")
        return cls(
            exact_hashes=payload.get("exact_hashes", ()),
            ngram_hashes=payload.get("ngram_hashes", ()),
            ngram_size=int(payload.get("ngram_size", 13)),
        )

    def is_contaminated(self, record: dict) -> bool:
        if not self.exact_hashes and not self.ngram_hashes:
            return False
        segments = extract_record_text(record)
        if not segments:
            return False
        combined = " ".join(segments)
        long_segments = [s for s in segments if len(tokenize_for_ngrams(s)) >= 8]
        for text in (*long_segments, combined):
            norm = normalize_text_for_overlap(text)
            if norm and _digest16(f"exact:{norm}") in self.exact_hashes:
                return True
            if self.ngram_hashes:
                shingles = extract_ngrams(text, ngram_size=self.ngram_size)
                if shingles & self.ngram_hashes:
                    return True
        return False

    def filter_records(
        self,
        records: Sequence[dict],
    ) -> tuple[list[dict], DecontaminationReceipt]:
        """Strip any record overlapping the Benchmark index and emit an audit receipt."""
        clean: list[dict] = []
        removed_ids: list[str] = []
        for idx, row in enumerate(records):
            if not isinstance(row, dict):
                raise ValueError("Training dataset records must be JSON objects")
            sample_id = str(row.get("sample_id") or row.get("id") or f"row-{idx}")
            if self.is_contaminated(row):
                removed_ids.append(sample_id)
            else:
                clean.append(row)
        canonical_bytes = json.dumps(clean, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        dataset_sha256 = hashlib.sha256(canonical_bytes).hexdigest()
        receipt = DecontaminationReceipt(
            checked_count=len(records),
            removed_count=len(removed_ids),
            kept_count=len(clean),
            removed_sample_ids=tuple(removed_ids),
            dataset_sha256=dataset_sha256,
            ngram_size=self.ngram_size,
        )
        return clean, receipt
