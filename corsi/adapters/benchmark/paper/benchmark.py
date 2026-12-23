# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""PaperJudgeBenchmark (design §4.3): L1 absolute rubric scoring per version.

Splits:
train   one task per section file: section-level L0 soft warnings + General rubric x1 ->
public_feedback
gate    one task for the whole paper: full L1 (General + Experiment, ``l1_samples`` each)
sealed  same as gate under separate Judge conditions (``sealed_judge_model_env`` or a sealed tag)

L2 (candidate vs parent) is not a per-version grade; it runs once per attempt through the
``evaluation.pairwise`` port (``PaperPairwiseEvaluator``), which reuses the conditions prepared
here.

Judge reports stay private (grading artifacts); only numeric scores reach the Gate and only the
train projection reaches the Worker. Judge usage is returned as ``token_usage`` (grading_usage).
"""

import hashlib
import json
import os
import threading
import uuid
from pathlib import Path

from corsi.adapters.benchmark.paper.document import assemble, includes
from corsi.adapters.benchmark.paper.evidence import EvidenceIndex, check_citations, check_numbers
from corsi.adapters.benchmark.paper.judge import pairwise, rubric
from corsi.adapters.benchmark.paper.judge.blind import blind
from corsi.adapters.benchmark.paper.judge.cache import JudgeCache
from corsi.adapters.benchmark.paper.judge.client import (
    OpenAICompatJudge,
    billed_usage,
    token_usage,
)
from corsi.adapters.target.paper import load_files
from corsi.contracts.benchmark import AdapterError, Task, metric, prepared_benchmark
from corsi.substrate.configuration import fields, integer, number, text

GRADER_ID = "paper-judge:rubric-v2"


def _identity(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def make_clients(judge: dict, *, temperature: float, max_tokens: int):
    """Create the rubric and pairwise clients using the API key from the environment."""
    if judge["kind"] == "fake":
        return (
            rubric.FakeRubricJudge(judge["rubric_policy"], seed=judge.get("seed", 0)),
            pairwise.FakePairwiseJudge(judge["pairwise_policy"], seed=judge.get("seed", 0)),
        )
    base = OpenAICompatJudge(
        judge["model"],
        base_url=os.environ.get(judge["base_url_env"]) or None,
        api_key_env=judge["api_key_env"],
        temperature=temperature,
        max_tokens=max_tokens,
    )
    return base, base.with_temperature(0.0)


class PaperJudgeBenchmark:
    grading_timeout = 3600
    retry_safe = True
    metering = "external"  # judge usage is reported per grade as token_usage
    grader_id = GRADER_ID
    metrics = {
        "l1_composite": metric(
            "Composite",
            "Combined General and Experiment rubric score.",
            failure_score=0,
            unit="score",
            format="number",
        ),
        "l1_general": metric(
            "General",
            "General rubric score.",
            failure_score=0,
            unit="score",
            format="number",
        ),
        "l1_experiment": metric(
            "Experiment",
            "Experiment rubric score.",
            failure_score=0,
            unit="score",
            format="number",
        ),
        "l1_dispersion_flag": metric(
            "Judge disagreement",
            "Whether any rubric has significant Judge disagreement.",
            unit="flag",
            direction="minimize",
            aggregation="max",
            failure_score=1,
            format="integer",
            visibility="detail",
        ),
        "l1_valid": metric(
            "Valid",
            "Whether every rubric has enough valid Judge responses.",
            failure_score=0,
            unit="flag",
            aggregation="min",
            format="integer",
            visibility="detail",
        ),
    }

    # ------------------------------------------------------------------ configuration / preparation

    @classmethod
    def resolve_config(cls, config, *, base_dir):
        r = fields(
            config,
            dict(
                judge_model_env="CORSI_JUDGE_MODEL",
                judge_base_url_env="CORSI_JUDGE_BASE_URL",
                judge_api_key_env="CORSI_JUDGE_API_KEY",
                sealed_judge_model_env=None,
                fake_judge=None,
                l1_samples=5,
                l1_temperature=0.1,
                max_tokens=32000,
                max_concurrency=2,
                main="main.tex",
                bib="refs.bib",
                judge_timeout=900,
                judge_backoff_s=2.0,
                seed=0,
            ),
            required=("paper",),
        )
        for key in (
            "judge_model_env",
            "judge_base_url_env",
            "judge_api_key_env",
            "main",
            "bib",
            "paper",
        ):
            text(r[key], key)
        if r["sealed_judge_model_env"] is not None:
            text(r["sealed_judge_model_env"], "sealed_judge_model_env")
        integer(r["l1_samples"], "l1_samples", 1)
        integer(r["max_tokens"], "max_tokens", 1)
        integer(r["max_concurrency"], "max_concurrency", 1)
        integer(r["seed"], "seed", 0)
        number(r["l1_temperature"], "l1_temperature", 0, inclusive=True)
        number(r["judge_timeout"], "judge_timeout")
        number(r["judge_backoff_s"], "judge_backoff_s", 0, inclusive=True)
        fake = r["fake_judge"]
        if fake is not None:
            fake = fields(fake, {"rubric": "length", "pairwise": "longer"})
            text(fake["rubric"], "fake_judge.rubric")
            text(fake["pairwise"], "fake_judge.pairwise")
            r["fake_judge"] = fake
        path = Path(r["paper"])
        r["paper"] = str((path if path.is_absolute() else Path(base_dir) / path).resolve())
        return r

    @classmethod
    def _judge(cls, config, model_env):
        if config["fake_judge"] is not None:
            return dict(
                kind="fake",
                rubric_policy=config["fake_judge"]["rubric"],
                pairwise_policy=config["fake_judge"]["pairwise"],
                seed=config["seed"],
            )
        model = os.environ.get(model_env, "").strip()
        if not model:
            raise ValueError(f"Judge model is not configured (set {model_env})")
        return dict(
            kind="openai_compatible",
            model=model,
            base_url_env=config["judge_base_url_env"],
            api_key_env=config["judge_api_key_env"],
        )

    @classmethod
    def _grading(cls, config, sections):
        settings = dict(
            rubric.DEFAULT_SETTINGS,
            rubric_samples=config["l1_samples"],
            temperature=config["l1_temperature"],
        )
        judges = {"gate": cls._judge(config, config["judge_model_env"])}
        judges["sealed"] = (
            cls._judge(config, config["sealed_judge_model_env"])
            if config["sealed_judge_model_env"]
            else dict(judges["gate"])
        )
        conditions = {}
        gate_rubric = None
        for split, judge in judges.items():
            rc, pc = make_clients(judge, temperature=config["l1_temperature"], max_tokens=config["max_tokens"])
            extra = {"grader_id": GRADER_ID, "split_role": split}
            rubric_conditions = rubric.rubric_conditions(rc, settings, extra)
            conditions[split] = dict(
                rubric=rubric_conditions,
                pairwise=pairwise.pairwise_conditions(pc, extra=extra),
            )
            if split == "gate":
                gate_rubric = rubric_conditions
        conditions["train"] = dict(
            rubric=dict(
                gate_rubric,
                settings=dict(settings, rubric_samples=1),
                split_role="train",
            )
        )
        return dict(
            judges=judges,
            settings=settings,
            conditions=conditions,
            sections=sections,
            main=config["main"],
            bib=config["bib"],
            max_tokens=config["max_tokens"],
            max_concurrency=config["max_concurrency"],
            judge_timeout=config["judge_timeout"],
            judge_backoff_s=config["judge_backoff_s"],
            seed=config["seed"],
        )

    @classmethod
    def prepare(cls, config, context):
        root = Path(config["paper"])
        files = {p.relative_to(root).as_posix(): p.read_bytes() for p in sorted(root.rglob("*.tex")) if p.is_file()}
        sections = includes(files, config["main"])
        if not sections:
            raise ValueError(f"{config['main']} includes no section files")
        tasks = []
        for path in sections:
            public = dict(split="train", scope="section", section=path)
            tasks.append(Task(f"train:{path}", _identity(public), "train", public).to_record())
        for split, role in (("val", "gate"), ("test", "sealed")):
            public = dict(split=role, scope="paper")
            tasks.append(Task(f"{role}:paper", _identity(public), split, public).to_record())
        grading = cls._grading(config, sections)
        runtime_id = _identity(dict(tasks=tasks, grading=grading))
        return prepared_benchmark(
            tasks=tasks,
            public_artifacts=[],
            private_artifacts=[],
            grader_id=cls.grader_id,
            runtime_id=runtime_id,
            metrics=cls.metrics,
            primary_metric="l1_composite",
            execution={},
            grading=grading,
        )

    @classmethod
    def create(cls, prepared, context):
        config = context.config
        conditions = prepared["conditions"]
        if conditions["grader_id"] != cls.grader_id or conditions["metrics"] != cls.metrics:
            raise ValueError("Paper judge grading conditions changed")
        grading = conditions["grading"]
        for key in ("max_tokens", "max_concurrency", "main", "bib", "seed"):
            if grading[key] != config[key]:
                raise ValueError(f"Paper judge configuration changed since preparation: {key}")
        if grading["settings"]["rubric_samples"] != config["l1_samples"]:
            raise ValueError("Paper judge configuration changed since preparation: l1_samples")
        return cls(context, grading)

    def __init__(self, context, grading, clients=None):
        """``clients``: optional {split: (rubric_client, pairwise_client)} override (tests)."""
        self.context = context
        self.directory, self.run_id, self.root_id = (
            context.directory,
            context.run_id,
            context.root_id,
        )
        self.grading = grading
        self.cache = JudgeCache(self.directory / "paper-judge" / "judge")
        self._clients = dict(clients or {})
        self._lock = threading.Lock()
        self._slots = threading.BoundedSemaphore(grading["max_concurrency"])

    # ------------------------------------------------------------------ helpers

    def clients(self, split):
        key = {"train": "gate", "val": "gate", "test": "sealed"}.get(split, split)
        with self._lock:
            if key not in self._clients:
                self._clients[key] = make_clients(
                    self.grading["judges"][key],
                    temperature=self.grading["settings"]["temperature"],
                    max_tokens=self.grading["max_tokens"],
                )
            return self._clients[key]

    def _redact(self, snapshot_id, files):
        return [snapshot_id, self.root_id, self.run_id, *files]

    def _doc(self, snapshot_id, files):
        return blind(
            assemble(files, self.grading["main"]),
            redact=self._redact(snapshot_id, files),
            fmt="latex",
        )

    def save_grading_report(self, kind, report):
        relative = f"paper-judge/{kind}-{uuid.uuid4().hex}.json"
        data = json.dumps(report, sort_keys=True, ensure_ascii=False).encode("utf-8")
        return self.context.write_artifact(relative, data)

    @staticmethod
    def grading_usage(calls, client):
        usage = billed_usage(calls)
        if usage["requests"] == 0:
            return None
        return token_usage(usage, provider=client.provider, model=client.model)

    # ------------------------------------------------------------------ grading

    def grade(self, task, result, *, timeout):
        if result["status"] != "completed" or not isinstance(result["payload"], dict):
            raise AdapterError("Paper target did not complete", facts=dict(status=result["status"]))
        snapshot_id = result["snapshot_id"]
        files = load_files(self.directory, snapshot_id)
        call_kw = dict(
            timeout=min(float(self.grading["judge_timeout"]), float(timeout)),
            backoff_s=float(self.grading["judge_backoff_s"]),
        )
        with self._slots:
            if task.split == "train":
                return self._grade_section(task, snapshot_id, files, call_kw)
            return self._grade_paper(task, snapshot_id, files, call_kw)

    def _grade_section(self, task, snapshot_id, files, call_kw):
        path = task.public_input["section"]
        tex = files.get(path, b"").decode("utf-8", "replace")
        index = EvidenceIndex.from_files(files)
        bib = files.get(self.grading["bib"], b"").decode("utf-8", "replace")
        warnings = [str(v) for v in (*check_citations(tex, bib, index, path), *check_numbers(tex, index, path))]
        client, _ = self.clients("train")
        cond = self.grading["conditions"]["train"]["rubric"]
        doc = blind(tex, redact=self._redact(snapshot_id, files), fmt="latex")
        report = rubric.score(
            client,
            run_id=self.run_id,
            split="train",
            task_id=task.task_id,
            snapshot_id=snapshot_id,
            doc=doc,
            conditions=cond,
            cache=self.cache,
            settings=cond["settings"],
            families=("general",),
            **call_kw,
        )
        valid = report["status"] == "scored"
        general = report["general"]["score"] if valid else 0.0
        weak = {}
        if valid:
            review = report["calls"][0]["review"]
            weak = {
                d: dict(
                    score=review[d]["score"],
                    weaknesses=review[d]["weaknesses"][:3],
                    justification=review[d]["justification"][:400],
                )
                for d in rubric.GENERAL_DIMENSIONS
            }
        scores = dict(
            l1_composite=general,
            l1_general=general,
            l1_experiment=0.0,
            l1_dispersion_flag=0,
            l1_valid=int(valid),
        )
        feedback = dict(
            section=path,
            judge_status=report["status"],
            l0_warnings=warnings[:50],
            general=weak,
            general_score=general,
        )
        result = dict(
            scores=scores,
            artifacts=[self.save_grading_report("rubric", report)],
            public_feedback=feedback,
        )
        usage = self.grading_usage(report["calls"], client)
        if usage:
            result["token_usage"] = usage
        return result

    def _grade_paper(self, task, snapshot_id, files, call_kw):
        split = {"val": "gate", "test": "sealed"}.get(task.split, task.split)
        rc, _ = self.clients(split)
        cond = self.grading["conditions"][split]
        doc = self._doc(snapshot_id, files)
        report = rubric.score(
            rc,
            run_id=self.run_id,
            split=split,
            task_id=task.task_id,
            snapshot_id=snapshot_id,
            doc=doc,
            conditions=cond["rubric"],
            cache=self.cache,
            settings=self.grading["settings"],
            **call_kw,
        )
        valid = report["status"] == "scored"
        artifacts = [self.save_grading_report("rubric", report)]
        scores = dict(
            l1_composite=report["composite_score"] if valid else 0.0,
            l1_general=report["general"]["score"] if valid else 0.0,
            l1_experiment=report["experiment"]["score"] if valid else 0.0,
            l1_dispersion_flag=int(bool(report["dispersion_flags"])) if valid else 1,
            l1_valid=int(valid),
        )
        result = dict(scores=scores, artifacts=artifacts)
        usage = self.grading_usage(report["calls"], rc)
        if usage:
            result["token_usage"] = usage
        return result
