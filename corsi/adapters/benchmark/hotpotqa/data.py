# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Interpret user-selected HotpotQA with supplied context records."""

import sys
import unicodedata
from pathlib import Path

from corsi.adapters.benchmark.pinned_data import digest, encode
from corsi.adapters.benchmark.split_dataset import SplitDataset
from corsi.substrate.json_io import load_json_strict
from corsi.substrate.storage._archive_storage import read_regular

SCORING = "hotpot_answer_em_f1"


def definition():
    return load_json_strict((Path(__file__).parent / "assets/source.json").read_bytes())


def required_text(value, field):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Invalid QA {field}")
    return value


def make_task(task_id, question, context, answers, scoring):
    question = required_text(question, "question")
    context = required_text(context, "context")
    prefix = "Answer the multi-hop question using the supplied Wikipedia context. "
    return dict(
        task_id=required_text(task_id, "id"),
        group=digest("".join(unicodedata.normalize("NFKC", question).casefold().split()).encode()),
        prompt=prefix + "Return only the short answer.\n\nContext:\n" + context + "\n\nQuestion:\n" + question,
        expected=encode(answers).decode(),
        grading=scoring,
    )


def task_from_row(row, scoring):
    answers = [required_text(row.get("answer"), "answer")]
    value = row.get("context")
    if isinstance(value, list):
        if any(not isinstance(p, (list, tuple)) or len(p) != 2 for p in value):
            raise ValueError("Invalid HotpotQA context")
        value = dict(title=[p[0] for p in value], sentences=[p[1] for p in value])
    invalid_context = "Invalid HotpotQA context"
    if not isinstance(value, dict):
        raise ValueError(invalid_context)
    titles, paragraphs = value.get("title"), value.get("sentences")
    if not isinstance(titles, list) or not isinstance(paragraphs, list):
        raise ValueError(invalid_context)
    if len(titles) != len(paragraphs):
        raise ValueError(invalid_context)
    lines = []
    for title, sentences in zip(titles, paragraphs, strict=True):
        if (
            not isinstance(title, str)
            or not isinstance(sentences, list)
            or any(not isinstance(s, str) for s in sentences)
        ):
            raise ValueError("Invalid HotpotQA paragraph")
        lines.append(title + ": " + "".join(sentences))
    context = "\n".join(lines) if lines else "(no paragraphs were retrieved)"
    return make_task(
        row.get("_id", row.get("id")),
        row.get("question"),
        context,
        answers,
        scoring,
    )


SPLITS = ("train", "val", "test")
SELECTION = "supplied-order-v1"


def resolve_splits(benchmark, base_dir):
    options = benchmark.get("options")
    files = options.get("splits") if isinstance(options, dict) else None
    if not isinstance(files, dict):
        return
    options["splits"] = {
        split: str((base_dir / required_text(path, f"{split} path")).resolve()) for split, path in files.items()
    }


def validate(config):
    options = config.get("options")
    files = options.get("splits") if isinstance(options, dict) else None
    if not isinstance(files, dict) or "test" not in files or files.keys() - set(SPLITS):
        raise ValueError("Local QA requires options.splits.test and accepts train and val")
    for split, path in files.items():
        required_text(path, f"{split} path")


def _rows(payload):
    # JSONL uses LF as the record separator. Unicode separators may be part
    # of the JSON strings, and the JSON parser accepts CR in CRLF records.
    for line in payload.decode("utf-8").split("\n"):
        if line.strip():
            row = load_json_strict(line)
            if not isinstance(row, dict):
                raise ValueError("QA JSONL rows must be objects")
            yield row


def counts_for(config):
    """Derive absent counts for scheduling without changing the supplied members."""
    validate(config)
    if "counts" not in config:
        paths = config["options"]["splits"]
        config["counts"] = {
            split: sum(1 for _ in _rows(_read(paths[split]))) if split in paths else 0 for split in SPLITS
        }
    config.setdefault("seed", 0)
    counts = config["counts"]
    invalid = "Local QA counts must match the supplied split files"
    if not isinstance(counts, dict) or counts.keys() != set(SPLITS):
        raise ValueError(invalid)
    if any(type(n) is not int or n < 0 for n in counts.values()):
        raise ValueError(invalid)
    populated = {split for split, count in counts.items() if count}
    if populated != config["options"]["splits"].keys() or type(config["seed"]) is not int:
        raise ValueError(invalid)
    return counts


def _read(path):
    path = Path(path)
    return read_regular(path.parent, path.name)


def build_local(files, scoring, *, cancelled):
    """Build in memory so invalid input fails before the dataset is written."""
    members, inputs, payloads, seen_ids, seen_groups = {}, {}, {}, set(), set()
    for split in SPLITS:
        if split not in files:
            continue
        payload = _read(files[split])
        inputs[split] = dict(sha256=digest(payload))
        tasks = []
        for row in _rows(payload):
            if cancelled():
                raise InterruptedError("QA preparation cancelled")
            task = task_from_row(row, scoring)
            if task["task_id"] in seen_ids or task["group"] in seen_groups:
                raise ValueError("Duplicate QA task ID or question across supplied splits")
            seen_ids.add(task["task_id"])
            seen_groups.add(task["group"])
            tasks.append(task)
        if not tasks:
            raise ValueError(f"QA {split} split is empty")
        members[split] = [task["task_id"] for task in tasks]
        payloads[f"{split}.jsonl"] = b"".join(encode(task) + b"\n" for task in tasks)
    source = definition()
    manifest = dict(
        schema_version=1,
        dataset=source["benchmark"].lower(),
        selection=SELECTION,
        scoring=scoring,
        source=source,
        counts={split: len(ids) for split, ids in members.items()},
        members=members,
        inputs=inputs,
        sha256={name: digest(payload) for name, payload in payloads.items()},
    )
    return manifest, payloads


def write_local_dataset(destination, manifest, payloads):
    root = Path(destination)
    root.mkdir(exist_ok=False)
    for name, payload in payloads.items():
        (root / name).write_bytes(payload)
    (root / "manifest.json").write_bytes(encode(manifest))
    return manifest


def verify_local_dataset(path, scoring):
    """Verify the frozen bytes and return the validated rows in file order."""
    manifest = load_json_strict(_read(path))
    invalid = "QA dataset manifest has an unsupported format or scorer"
    if not isinstance(manifest, dict) or manifest.get("schema_version") != 1:
        raise ValueError(invalid)
    if manifest.get("selection") != SELECTION or manifest.get("dataset") != "hotpotqa":
        raise ValueError(invalid)
    if manifest.get("scoring") != scoring:
        raise ValueError(invalid)
    members, checksums = manifest.get("members"), manifest.get("sha256")
    invalid_membership = "Invalid QA dataset membership or files"
    if not isinstance(members, dict) or "test" not in members or members.keys() - set(SPLITS):
        raise ValueError(invalid_membership)
    if not isinstance(checksums, dict) or checksums.keys() != {f"{split}.jsonl" for split in members}:
        raise ValueError(invalid_membership)
    splits = {}
    for split in members:
        name = f"{split}.jsonl"
        payload = _read(Path(path).parent / name)
        if digest(payload) != checksums[name]:
            raise ValueError("QA dataset split checksum mismatch")
        rows = list(_rows(payload))
        if [row.get("task_id") for row in rows] != members[split]:
            raise ValueError("QA dataset membership changed")
        splits[split] = rows
    if manifest.get("counts") != {split: len(items) for split, items in members.items()}:
        raise ValueError("QA dataset counts changed")
    return manifest, splits


DATASET = SplitDataset(sys.modules[__name__], source="local", local=True, scoring=SCORING)
