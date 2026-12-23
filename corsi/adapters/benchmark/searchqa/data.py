# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""The pinned 2,000-task SkillOpt SearchQA export used by FlashRSI experiments."""

import random
import sys
from pathlib import Path

from corsi.adapters.benchmark.pinned_data import digest, encode, fetch_sources, full_pool
from corsi.adapters.benchmark.split_dataset import SplitDataset
from corsi.substrate.json_io import load_json_strict
from corsi.substrate.storage._archive_storage import read_regular

PREFIX = "Answer the question using the supplied context. Return only the short answer.\n\nContext:\n"
SEPARATOR = "\n\nQuestion:\n"
ROLES = {"train": "train", "val": "dev", "test": "test"}
SCORERS = ("skillopt_hard_f1", "text_em_f1")


def definition():
    return load_json_strict((Path(__file__).parent / "assets/source.json").read_bytes())


def local_definition():
    return dict(benchmark="searchqa", input_format="SkillOpt SearchQA supplied context")


def sources(cache, *, offline=False, cancelled=lambda: False):
    return fetch_sources(definition(), cache, offline=offline, cancelled=cancelled)


def required_text(value, field):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Invalid QA {field}")
    return value


def answer_list(value, *, allow_empty=False):
    if not isinstance(value, list) or (not value and not allow_empty):
        raise ValueError("Expected a list of QA answers")
    return [required_text(item, "answer") for item in value]


def task_from_row(row, scoring):
    prompt = required_text(row.get("input"), "input")
    context, separator, question = prompt[len(PREFIX):].rpartition(SEPARATOR)
    valid_context = prompt.startswith(PREFIX) and bool(context.strip())
    if not valid_context or not separator or not question.strip():
        raise ValueError("Invalid SearchQA supplied-context prompt")
    return dict(
        task_id=required_text(row.get("id"), "id"),
        group=digest(" ".join(question.split()).casefold().encode()),
        prompt=prompt,
        expected=encode(answer_list(row.get("answers"))).decode(),
        grading=scoring,
    )


def build(raw, *, counts, seed, scoring="skillopt_hard_f1"):
    counts = dict(counts)
    source = definition()
    if full_pool(counts):
        counts = {role: source["counts"][native] for role, native in ROLES.items()}
    if set(counts) != set(ROLES) or any(type(n) is not int or n < 1 for n in counts.values()):
        raise ValueError("SearchQA needs positive Train/Validation/Test counts")
    if type(seed) is not int or scoring not in SCORERS:
        raise ValueError("Invalid SearchQA sampling seed or scoring protocol")
    blobs = {name: read_regular(raw, name) for name in source["files"]}
    if any(digest(blobs.get(name, b"")) != entry["sha256"] for name, entry in source["files"].items()):
        raise ValueError("SearchQA raw source checksum mismatch")
    upstream = load_json_strict(blobs["manifest.json"])
    pools, ids, questions = {}, set(), set()
    for role, native in ROLES.items():
        name = native + ".jsonl"
        if upstream["metadata"]["sha256." + native] != digest(blobs.get(name, b"")):
            raise ValueError("SearchQA upstream manifest differs from source bytes")
        pool = []
        for line in blobs.get(name, b"").decode("utf-8").splitlines():
            row = load_json_strict(line)
            row_error = "Invalid SearchQA source row"
            if not isinstance(row, dict) or set(row) != {
                "id",
                "input",
                "answers",
                "grader",
                "metadata",
            }:
                raise ValueError(row_error)
            if row["grader"] != "qa" or row["metadata"] != {"task_type": "searchqa"}:
                raise ValueError(row_error)
            if not isinstance(row["id"], str) or not row["id"].strip():
                raise ValueError(row_error)
            if not isinstance(row["input"], str) or not row["input"].startswith(PREFIX):
                raise ValueError(row_error)
            answers = row["answers"]
            if (
                not isinstance(answers, list)
                or not answers
                or any(not isinstance(answer, str) or not answer.strip() for answer in answers)
            ):
                raise ValueError(row_error)
            context, separator, question = row["input"][len(PREFIX):].rpartition(SEPARATOR)
            has_context_question = bool(context.strip()) and bool(question.strip())
            if not separator or not has_context_question or PREFIX + context + SEPARATOR + question != row["input"]:
                raise ValueError("SearchQA prompt cannot be reconstructed losslessly")
            question_id = digest(" ".join(question.split()).casefold().encode())
            if row["id"] in ids or question_id in questions:
                raise ValueError("Duplicate SearchQA ID or question across source pools")
            ids.add(row["id"])
            questions.add(question_id)
            pool.append(
                dict(
                    task_id=row["id"],
                    group=question_id,
                    prompt=row["input"],
                    expected=encode(row["answers"]).decode(),
                    grading=scoring,
                )
            )
        role_count = counts.get(role, 0)
        if len(pool) != source["counts"][native] or role_count > len(pool):
            raise ValueError("SearchQA source or selected count mismatch")
        indices = (
            sorted(random.Random(seed).sample(range(len(pool)), role_count))
            if role_count < len(pool)
            else range(len(pool))
        )
        pools[role] = [pool[index] for index in indices]
    files = {role + ".jsonl": b"\n".join(encode(row) for row in rows) + b"\n" for role, rows in pools.items()}
    manifest = dict(
        schema_version=1,
        dataset="searchqa",
        source=source,
        counts=counts,
        seed=seed,
        scoring=scoring,
        native_roles=ROLES,
        selection="sorted-random-sample-indices-v1",
        members={role: [row["task_id"] for row in rows] for role, rows in pools.items()},
        sha256={name: digest(data) for name, data in files.items()},
    )
    return manifest, files, blobs


def write_dataset(destination, raw, **options):
    manifest, files, blobs = build(raw, **options)
    root = Path(destination)
    root.mkdir(exist_ok=False)
    (root / "raw").mkdir()
    for name, payload in blobs.items():
        (root / "raw" / name).write_bytes(payload)
    for name, payload in files.items():
        (root / name).write_bytes(payload)
    (root / "manifest.json").write_bytes(encode(manifest))
    return manifest


def verify_dataset(manifest_path):
    manifest, _ = _verified_files(manifest_path)
    return manifest


def verified_splits(manifest_path):
    manifest, files = _verified_files(manifest_path)
    splits = {
        name.removesuffix(".jsonl"): [
            load_json_strict(line) for line in payload.decode("utf-8").split("\n") if line.strip()
        ]
        for name, payload in files.items()
    }
    return manifest, splits


def _verified_files(manifest_path):
    root = Path(manifest_path).parent
    manifest = load_json_strict(read_regular(root, Path(manifest_path).name))
    if not isinstance(manifest, dict) or not isinstance(manifest.get("counts"), dict):
        raise ValueError("Invalid SearchQA manifest")
    expected, files, _ = build(
        root / "raw",
        counts=manifest["counts"],
        seed=manifest.get("seed"),
        scoring=manifest.get("scoring"),
    )
    if manifest != expected or any(read_regular(root, name) != payload for name, payload in files.items()):
        raise ValueError("SearchQA dataset or manifest changed")
    return manifest, files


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
    count_error = "Local QA counts must match the supplied split files"
    if not isinstance(counts, dict) or counts.keys() != set(SPLITS):
        raise ValueError(count_error)
    if any(type(n) is not int or n < 0 for n in counts.values()):
        raise ValueError(count_error)
    populated = {split for split, n in counts.items() if n}
    if populated != config["options"]["splits"].keys() or type(config["seed"]) is not int:
        raise ValueError(count_error)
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
    source = local_definition()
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
    format_error = "QA dataset manifest has an unsupported format or scorer"
    if not isinstance(manifest, dict) or manifest.get("schema_version") != 1:
        raise ValueError(format_error)
    if (
        manifest.get("selection") != SELECTION
        or manifest.get("dataset") != "searchqa"
        or manifest.get("scoring") != scoring
    ):
        raise ValueError(format_error)
    members, checksums = manifest.get("members"), manifest.get("sha256")
    membership_error = "Invalid QA dataset membership or files"
    if not isinstance(members, dict) or "test" not in members or members.keys() - set(SPLITS):
        raise ValueError(membership_error)
    if not isinstance(checksums, dict) or checksums.keys() != {f"{split}.jsonl" for split in members}:
        raise ValueError(membership_error)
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


class SearchQADataset(SplitDataset):
    """Carry the opt-in training feedback policy without changing dataset bytes."""

    @staticmethod
    def _feedback(config):
        value = config.get("train_reference_feedback", False)
        if not isinstance(value, bool):
            raise ValueError("train_reference_feedback must be a boolean")
        return value

    def validate_sampling(self, config):
        self._feedback(config)
        sampling = {k: v for k, v in config.items() if k != "train_reference_feedback"}
        result = super().validate_sampling(sampling)
        config.update(sampling)
        return result

    def recipe_config(self, config):
        result = super().recipe_config({k: v for k, v in config.items() if k != "train_reference_feedback"})
        if "train_reference_feedback" in config:
            result["train_reference_feedback"] = self._feedback(config)
        return result

    def experiment_config(self, config):
        result = super().experiment_config(config)
        if "train_reference_feedback" in config:
            result["train_reference_feedback"] = self._feedback(config)
        return result


SKILLOPT_DATASET = SearchQADataset(
    sys.modules[__name__],
    source="skillopt2000",
    local=True,
    scoring="skillopt_hard_f1",
    supports_full_pool=True,
)
TEXT_DATASET = SearchQADataset(
    sys.modules[__name__],
    source="skillopt2000",
    local=True,
    scoring="text_em_f1",
    supports_full_pool=True,
)
