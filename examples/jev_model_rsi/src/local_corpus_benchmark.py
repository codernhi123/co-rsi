"""Local-Corpus Multi-Hop Retrieval Benchmark built from HotpotQA distractor paragraphs.

Instead of stuffing all 10 Wikipedia paragraphs into the prompt, this benchmark places
deduplicated paragraphs as standalone `.txt` files inside a shared `corpus/` directory
and exposes its path via `$CORSI_CORPUS_DIR` (`task.public_input["corpus_dir"]`).
This forces multi-turn `shell` retrieval (`before_tool`, `after_tool`, `before_final`)
and ensures System-1 JEV gates + Harness skills/prompts genuinely co-evolve.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from tempfile import TemporaryDirectory

from adapters.benchmarks.hotpotqa.benchmark import HotpotQA, _answer_metrics
from examples.jev_model_rsi.src.offline_searchqa import OfflineSearchQABenchmark
from corsi.adapters.benchmarks.pinned_data import digest, encode
from corsi.adapters.benchmarks.registration import registration
from corsi.contracts.benchmark import accuracy, observed_tokens
from corsi.substrate.configuration import fields, text
from corsi.substrate.json_io import load_json_strict

_CONTEXT_MARKER = "\n\nContext:\n"
_QUESTION_MARKER = "\n\nQuestion:\n"
_ANSWER_TAG_RE = re.compile(r"<answer>(.*?)</answer>", re.I | re.S)


def _slugify(title: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", title.lower()).strip("_")
    return (slug[:40] or "doc")


def _extract_answer_text(raw: str) -> str:
    tags = _ANSWER_TAG_RE.findall(raw or "")
    if tags:
        return tags[-1].strip()
    return (raw or "").strip()


class LocalCorpusHotpotQA(HotpotQA):
    """Multi-hop QA over a shared local Wikipedia corpus directory."""

    dataset = "local_corpus_hotpotqa"
    scoring = "local_corpus_hotpot_em_f1"
    grading_modes = (scoring,)
    grader_id = "local-corpus-hotpotqa:em-f1:v1"
    metrics = {key: accuracy(key) for key in ("correct", "exact_match", "f1")}
    metrics["tokens"] = observed_tokens()
    failure_scores = {key: 0 for key in metrics}

    @classmethod
    def resolve_config(cls, config, *, base_dir):
        result = fields(config, {}, required=("manifest",))
        text(result["manifest"], "manifest")
        path = Path(result["manifest"])
        result["manifest"] = str((path if path.is_absolute() else Path(base_dir) / path).resolve())
        return result

    @classmethod
    def input_resources(cls, config):
        return [dict(field="manifest", path=config["manifest"], kind="file")]

    @classmethod
    def prepare(cls, config, context):
        manifest_path = Path(config["manifest"]).resolve()
        manifest = load_json_strict(manifest_path.read_bytes())
        if (
            not isinstance(manifest, dict)
            or manifest.get("schema_version") != 1
            or manifest.get("scoring") != cls.scoring
        ):
            raise ValueError("Invalid local-corpus HotpotQA manifest")

        corpus_dir = Path(manifest["corpus_dir"]).resolve()
        if not corpus_dir.is_dir():
            raise ValueError(f"Local corpus directory missing: {corpus_dir}")

        base_dir = manifest_path.parent
        paths = {
            split: str((base_dir / manifest["files"][split]).resolve())
            for split in ("train", "val", "test")
            if manifest["files"].get(split)
        }
        result = OfflineSearchQABenchmark.prepare.__func__(cls, paths, context)
        for task in result["tasks"]:
            task["public_input"]["corpus_dir"] = str(corpus_dir)

        provenance = context.write_json("private/local-corpus-hotpotqa-provenance.json", manifest)
        result["private_artifacts"].append(provenance)
        result["conditions"]["runtime_id"] = digest(encode(
            dict(
                prepared=result["conditions"]["runtime_id"],
                provenance_sha256=provenance["sha256"],
                corpus_dir=str(corpus_dir),
            )
        ))
        return result

    @classmethod
    def score_answer(cls, answer, expected, grading):
        return super().score_answer(_extract_answer_text(answer), expected, grading)


def prepare_local_corpus_hotpotqa(
    out_dir: Path,
    *,
    cache_root: Path,
    counts: dict[str, int],
    seed: int = 42,
    offline: bool = False,
    mock: bool = False,
    splits_dir: Path | None = None,
) -> Path:
    """Materialize deduplicated Wikipedia corpus files + clean split JSONL files."""
    out_dir = Path(out_dir).resolve()
    manifest_path = out_dir / "manifest.json"
    if manifest_path.is_file():
        return manifest_path

    raw_hp_dir = out_dir / "_raw_hotpotqa"
    raw_manifest = raw_hp_dir / "manifest.json"
    if not mock and raw_hp_dir.is_dir() and not raw_manifest.is_file() and any(raw_hp_dir.iterdir()):
        raise FileExistsError(
            f"HotpotQA directory {raw_hp_dir} is nonempty and missing manifest.json. "
            "Move the directory aside before retrying."
        )

    corpus_dir = out_dir / "corpus"
    corpus_dir.mkdir(parents=True, exist_ok=True)

    if mock:
        docs = {
            "Alpha City": "Alpha City is the capital of Mocklandia, founded by Jane Mock.",
            "Jane Mock": "Jane Mock was born in 1984 in Beta Town.",
            "Gamma River": "Gamma River flows north of Beta Town.",
        }
        for idx, (title, body) in enumerate(sorted(docs.items()), start=1):
            (corpus_dir / f"doc_{idx:04d}_{_slugify(title)}.txt").write_text(
                f"Title: {title}\n\n{body}\n", encoding="utf-8"
            )
        split_rows = {
            "train": [
                {
                    "task_id": "lc-hp-train-0",
                    "group": "lc-hp-train-g0",
                    "prompt": "Corpus: $CORSI_CORPUS_DIR\nQ: Where was the founder of Alpha City born?",
                    "expected": json.dumps(["Beta Town"]),
                    "grading": LocalCorpusHotpotQA.scoring,
                }
            ],
            "val": [
                {
                    "task_id": "lc-hp-val-0",
                    "group": "lc-hp-val-g0",
                    "prompt": "Corpus: $CORSI_CORPUS_DIR\nQ: Which river flows north of Jane Mock's birthplace?",
                    "expected": json.dumps(["Gamma River"]),
                    "grading": LocalCorpusHotpotQA.scoring,
                }
            ],
            "test": [
                {
                    "task_id": "lc-hp-test-0",
                    "group": "lc-hp-test-g0",
                    "prompt": "Corpus: $CORSI_CORPUS_DIR\nQ: In what year was the founder of Alpha City born?",
                    "expected": json.dumps(["1984"]),
                    "grading": LocalCorpusHotpotQA.scoring,
                }
            ],
        }
        for split, rows in split_rows.items():
            (out_dir / f"{split}.jsonl").write_text(
                "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
                encoding="utf-8",
            )
        manifest = {
            "schema_version": 1,
            "dataset": LocalCorpusHotpotQA.dataset,
            "scoring": LocalCorpusHotpotQA.scoring,
            "corpus_dir": str(corpus_dir),
            "corpus_doc_count": len(docs),
            "counts": {k: len(v) for k, v in split_rows.items()},
            "files": {k: f"{k}.jsonl" for k in split_rows},
        }
        manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        return manifest_path

    if not raw_manifest.is_file():
        inputs = splits_dir if splits_dir is not None else cache_root / "hotpotqa"
        splits = {name: str(inputs / f"{name}.jsonl") for name in ("train", "val", "test")}
        for file in splits.values():
            if not Path(file).is_file():
                raise FileNotFoundError(
                    f"Missing HotpotQA split {file}. Supply train.jsonl, val.jsonl and "
                    "test.jsonl with --hotpotqa-splits-dir."
                )
        provider = registration("hotpotqa").dataset_provider()
        config = dict(source="local", splits=splits, counts=counts, seed=seed)
        context = dict(benchmark="hotpotqa", cancelled=lambda: False, offline=offline)
        plan = provider.plan_dataset(config, context)
        with TemporaryDirectory(dir=out_dir) as temporary:
            root = Path(temporary)
            provider.materialize_dataset(plan, dict(context, root=root))
            (root / "dataset").replace(raw_hp_dir)

    paragraphs: dict[str, tuple[str, str]] = {}
    split_rows: dict[str, list[dict]] = {}

    for split in ("train", "val", "test"):
        src_file = raw_hp_dir / f"{split}.jsonl"
        out_rows: list[dict] = []
        for line in src_file.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            raw_prompt = row["prompt"]
            ctx_pos = raw_prompt.find(_CONTEXT_MARKER)
            q_pos = raw_prompt.find(_QUESTION_MARKER)
            if ctx_pos < 0 or q_pos < 0 or q_pos <= ctx_pos:
                raise ValueError(f"Unexpected HotpotQA prompt structure in {row.get('task_id')}")
            ctx_block = raw_prompt[ctx_pos + len(_CONTEXT_MARKER) : q_pos]
            question = raw_prompt[q_pos + len(_QUESTION_MARKER) :].strip()

            for p_line in ctx_block.splitlines():
                p_line = p_line.strip()
                if not p_line or ": " not in p_line:
                    continue
                title, body = p_line.split(": ", 1)
                digest = hashlib.sha256(f"{title}\n{body}".encode("utf-8")).hexdigest()
                paragraphs.setdefault(digest, (title.strip(), body.strip()))

            out_rows.append(
                {
                    "task_id": row["task_id"],
                    "group": row["group"],
                    "prompt": f"Corpus: $CORSI_CORPUS_DIR\nQ: {question}",
                    "expected": row["expected"],
                    "grading": LocalCorpusHotpotQA.scoring,
                }
            )
        split_rows[split] = out_rows
        (out_dir / f"{split}.jsonl").write_text(
            "\n".join(json.dumps(r, ensure_ascii=False) for r in out_rows) + "\n",
            encoding="utf-8",
        )

    # Sort deterministically by hash so doc indices carry zero split leakage.
    for idx, (_, (title, body)) in enumerate(sorted(paragraphs.items()), start=1):
        fname = f"doc_{idx:04d}_{_slugify(title)}.txt"
        (corpus_dir / fname).write_text(f"Title: {title}\n\n{body}\n", encoding="utf-8")

    manifest = {
        "schema_version": 1,
        "dataset": LocalCorpusHotpotQA.dataset,
        "scoring": LocalCorpusHotpotQA.scoring,
        "corpus_dir": str(corpus_dir),
        "corpus_doc_count": len(paragraphs),
        "counts": {k: len(v) for k, v in split_rows.items()},
        "files": {k: f"{k}.jsonl" for k in split_rows},
    }
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return manifest_path
