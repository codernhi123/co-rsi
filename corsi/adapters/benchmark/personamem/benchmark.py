# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""PersonaMem-v2 exact-choice benchmark with strict public/private answer isolation."""

from pathlib import Path

from corsi.adapters.benchmark.judge.identity import implementation_identity
from corsi.adapters.benchmark.pinned_data import digest, encode
from corsi.contracts.benchmark import AdapterError, Task, metric, prepared_benchmark
from corsi.substrate.configuration import fields, text
from corsi.substrate.json_io import load_json_strict
from corsi.substrate.storage._archive_storage import read_regular

GRADER = "personamem-v2:v1"
VALID_CHOICES = ("A", "B", "C", "D")
SPLIT_MAP = {"train": "train", "dev": "val", "val": "val", "test": "test"}


def _validate_limits(limits):
    if limits is None:
        return None
    valid_splits = {"train", "val", "test"}
    if not isinstance(limits, dict) or not limits or not set(limits).issubset(valid_splits):
        raise ValueError("limits must map train/val/test to positive integers or null")
    cleaned = {}
    for sp, cap in limits.items():
        if cap is None:
            continue
        if not isinstance(cap, int) or isinstance(cap, bool) or cap < 1:
            raise ValueError("limits values must be positive integers or null")
        cleaned[sp] = cap
    return cleaned or None


def _validate_task_ids(allow_ids):
    if allow_ids is None:
        return None
    if not isinstance(allow_ids, list) or not allow_ids:
        raise ValueError("task_ids must be a nonempty list of task IDs")
    if any(not isinstance(item, str) or not item.strip() for item in allow_ids):
        raise ValueError("task_ids entries must be nonempty strings")
    return list(allow_ids)


def _normalize_history(raw_history, tid):
    if not isinstance(raw_history, list) or not raw_history:
        raise ValueError(f"Task {tid} requires a nonempty conversation history")
    turns = []
    for turn in raw_history:
        if not isinstance(turn, dict):
            raise ValueError(f"Task {tid} contains a non-object history turn")
        role = text(turn.get("role"), f"history.role[{tid}]")
        content = turn.get("content")
        if not isinstance(content, str):
            raise ValueError(f"Task {tid} history content must be a string")
        # Keep strictly role and content so zero label metadata can ever enter public history.
        turns.append({"role": role, "content": content})
    return turns


def _normalize_choices(raw_choices, tid):
    if not isinstance(raw_choices, dict) or set(raw_choices) != set(VALID_CHOICES):
        raise ValueError(f"Task {tid} choices must contain exact keys A, B, C, D")
    return {letter: text(raw_choices.get(letter), f"choices.{letter}[{tid}]") for letter in VALID_CHOICES}


class PersonaMemBenchmark:
    """Deterministic 4-choice PersonaMem-v2 grader; private answer keys never reach Target."""

    metering = "none"
    no_model = True
    retry_safe = True
    grading_timeout = 60
    grader_id = GRADER
    metrics = {
        "reward": dict(
            metric("Exact choice match", "1.0 if submitted choice matches ground truth else 0.0", failure_score=0.0),
            zero_is_failure=True,
        )
    }

    @classmethod
    def resolve_config(cls, config, *, base_dir):
        options = fields(
            config,
            {"limits": None, "task_ids": None},
            required=("dataset_path",),
        )
        raw_path = Path(text(options.get("dataset_path"), "dataset_path"))
        root = Path.cwd() if base_dir is None else Path(base_dir)
        options["dataset_path"] = str((root / raw_path).resolve())
        limits = _validate_limits(options.get("limits"))
        if limits is not None:
            options["limits"] = limits
        else:
            options.pop("limits", None)
        allow_ids = _validate_task_ids(options.get("task_ids"))
        if allow_ids is not None:
            options["task_ids"] = allow_ids
        else:
            options.pop("task_ids", None)
        return options

    @staticmethod
    def input_resources(config):
        return [dict(field="dataset_path", path=config.get("dataset_path"), kind="file")]

    @classmethod
    def prepare(cls, config, context):
        options = cls.resolve_config(config, base_dir=Path.cwd())
        ds_path = Path(options.get("dataset_path"))
        payload = load_json_strict(read_regular(ds_path.parent, ds_path.name))
        raw_tasks = payload.get("tasks") if isinstance(payload, dict) else payload
        if not isinstance(raw_tasks, list) or not raw_tasks:
            raise ValueError("PersonaMem dataset requires a nonempty tasks list")

        limits = options.get("limits") or {}
        has_allow = "task_ids" in options
        allow_set = set(options.get("task_ids") or ())
        counts = {"train": 0, "val": 0, "test": 0}
        seen_ids = set()

        tasks = []
        histories = {}
        answers = {}
        for item in raw_tasks:
            if not isinstance(item, dict):
                raise ValueError("PersonaMem task entry must be an object")
            tid = text(item.get("id") or item.get("task_id"), "task.id")
            if tid in seen_ids:
                raise ValueError(f"Duplicate PersonaMem task_id: {tid}")
            seen_ids.add(tid)
            raw_split = text(item.get("split"), f"task.split[{tid}]")
            split = SPLIT_MAP.get(raw_split)
            if split is None:
                raise ValueError(f"Unknown PersonaMem split {raw_split!r} on {tid}")
            if has_allow and tid not in allow_set:
                continue
            cap = limits.get(split)
            if cap is not None and counts.get(split, 0) >= cap:
                continue
            counts[split] = counts.get(split, 0) + 1

            question = text(item.get("question"), f"task.question[{tid}]")
            choices = _normalize_choices(item.get("choices"), tid)
            gold = item.get("answer")
            if gold not in VALID_CHOICES:
                raise ValueError(f"Task {tid} answer must be one of A, B, C, D")
            history = _normalize_history(item.get("history"), tid)

            public_input = {"task_id": tid, "question": question, "choices": choices}
            content_id = digest(encode([GRADER, public_input, digest(encode(history)), split]))
            tasks.append(Task(tid, content_id, split, public_input).to_record())
            histories[tid] = history
            answers[tid] = {"answer": gold, "content_id": content_id, "split": split}

        if not tasks:
            raise ValueError("No PersonaMem tasks selected")

        hist_ref = context.write_json("public/personamem-histories.json", histories)
        ans_ref = context.write_json("private/personamem-answers.json", answers)
        execution = {"grader_id": cls.grader_id, "histories": hist_ref}
        grading = {
            "answers": ans_ref,
            "protocol": 1,
            "implementation": implementation_identity(__file__),
        }
        return prepared_benchmark(
            tasks=tasks,
            public_artifacts=[hist_ref],
            private_artifacts=[ans_ref],
            grader_id=cls.grader_id,
            runtime_id=digest(encode(grading)),
            metrics=cls.metrics,
            primary_metric="reward",
            execution=execution,
            grading=grading,
        )

    @classmethod
    def create(cls, prepared, context):
        conditions = prepared.get("conditions") or {}
        grading = conditions.get("grading") or {}
        bad_proto = conditions.get("grader_id") != cls.grader_id or grading.get("protocol") != 1
        bad_impl = grading.get("implementation") != implementation_identity(__file__) or conditions.get(
            "runtime_id"
        ) != digest(encode(grading))
        ans_ref = grading.get("answers")
        bad_meta = conditions.get("metrics") != cls.metrics or ans_ref not in (prepared.get("private_artifacts") or ())
        if bad_proto or bad_impl or bad_meta:
            raise ValueError("PersonaMem grading conditions changed")
        return cls(context, grading)

    def __init__(self, context, grading):
        self.context = context
        self.grading = grading

    def grade(self, task, result, *, timeout):
        _ = timeout
        if not isinstance(result, dict):
            raise AdapterError("Result payload must be a mapping", fatal=True)
        try:
            answers = load_json_strict(self.context.read_artifact(self.grading.get("answers")))
        except (OSError, ValueError, KeyError) as exc:
            raise AdapterError("Cannot read private PersonaMem answer key", fatal=True) from exc

        record = answers.get(task.task_id) if isinstance(answers, dict) else None
        if not isinstance(record, dict):
            raise AdapterError("Unknown PersonaMem task_id", fatal=True)
        if record.get("content_id") != task.content_id or record.get("split") != task.split:
            raise AdapterError("PersonaMem task identity mismatch", fatal=True)
        got_tuple = (result.get("task_id"), result.get("content_id"), result.get("repetition"))
        if got_tuple != (task.task_id, task.content_id, task.repetition):
            raise AdapterError("PersonaMem result identity mismatch", fatal=True)

        out_obj = result.get("payload") if isinstance(result.get("payload"), dict) else result.get("output")
        submitted = out_obj.get("submitted_choice") if isinstance(out_obj, dict) else None
        if submitted is not None and submitted not in VALID_CHOICES:
            submitted = None
        gold = record.get("answer")
        passed = bool(submitted is not None and submitted == gold)
        score = 1.0 if passed else 0.0
        payload = {"scores": {"reward": score}, "artifacts": []}
        if task.split == "train":
            # Strictly mask ground-truth letter even in train public_feedback!
            payload["public_feedback"] = {"submitted_choice": submitted, "passed": passed}
        return payload
