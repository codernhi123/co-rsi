# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""
PaperPairwiseEvaluator (design §4.3): L2 bidirectional blind comparison \
of a candidate with its parent.

Wired through the optional ``evaluation.pairwise`` port. The kernel calls ``compare`` \
once per attempt
after both Gate L1 reports are complete and hands the returned outcome to the task Gate.
It shares the benchmark's prepared grading conditions \
(Judge model, prompt version, cache, seed), so the
L1 and L2 judges of one run are identical. The full report stays private (grading artifact); \
only the
outcome, the artifact reference and the Judge usage are returned.

When the kernel passes the Gate projections in ``context`` and the L1 rules alone already reject the
candidate (``judge.decision.l1_verdict``), no Judge is called and the outcome is ``skipped``. Keep
``l1_min_delta`` equal to the Gate's; on a mismatch the Gate abstains \
rather than promote without L2.
"""

import math

from corsi.adapters.benchmark.paper.benchmark import PaperJudgeBenchmark
from corsi.adapters.benchmark.paper.document import assemble
from corsi.adapters.benchmark.paper.judge import pairwise
from corsi.adapters.benchmark.paper.judge.blind import blind
from corsi.adapters.benchmark.paper.judge.decision import SKIPPED, l1_verdict
from corsi.adapters.target.paper import load_files
from corsi.substrate.configuration import ConfigurationError, fields
from corsi.substrate.preparation import ScoringContext

TASK_ID = "gate:paper"


class PaperPairwiseEvaluator:
    retry_safe = True

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        result = fields(config, dict(skip_when_l1_rejects=True, l1_min_delta=0.0))
        if not isinstance(result["skip_when_l1_rejects"], bool):
            raise ConfigurationError("skip_when_l1_rejects", "must be a boolean")
        delta = result["l1_min_delta"]
        if type(delta) not in (int, float) or not math.isfinite(delta) or delta < 0:
            raise ConfigurationError("l1_min_delta", "must be a finite number >= 0")
        return result

    @classmethod
    def from_runtime(cls, config, runtime):
        prepared = runtime["prepared"]
        context = ScoringContext(
            prepared,
            runtime["benchmark_config"],
            directory=runtime["directory"],
            run_id=runtime["run_id"],
            root_id=runtime["root_id"],
        )
        return cls(
            PaperJudgeBenchmark.create(prepared, context),
            skip_when_l1_rejects=config.get("skip_when_l1_rejects", True),
            l1_min_delta=float(config.get("l1_min_delta", 0.0)),
        )

    def __init__(self, benchmark: PaperJudgeBenchmark, *, skip_when_l1_rejects=True, l1_min_delta=0.0):
        self.benchmark = benchmark
        self.skip_when_l1_rejects, self.l1_min_delta = skip_when_l1_rejects, l1_min_delta

    def _l1_rejection(self, context):
        gates = [context.get(k) for k in ("candidate_gate", "parent_gate")]
        if not self.skip_when_l1_rejects or not all(isinstance(g, dict) for g in gates):
            return None
        try:
            return l1_verdict(gates[0]["metrics"], gates[1]["metrics"], l1_min_delta=self.l1_min_delta)
        except (KeyError, TypeError, ValueError):
            return None  # malformed projections: compare and let the Gate raise

    def _doc(self, snapshot_id, files, redact):
        main = self.benchmark.grading["main"]
        return blind(assemble(files, main), redact=[*redact, *files], fmt="latex")

    def compare(self, parent, candidate, *, context):
        rejected = self._l1_rejection(context)
        if rejected:
            return dict(outcome=SKIPPED, l2_reference="parent", skipped_because=rejected)
        bench = self.benchmark
        grading = bench.grading
        _, client = bench.clients("gate")
        redact = [parent, candidate, bench.root_id, bench.run_id]
        parent_files, candidate_files = (
            load_files(bench.directory, parent),
            load_files(bench.directory, candidate),
        )
        report = pairwise.compare(
            client,
            run_id=bench.run_id,
            split="gate",
            task_id=TASK_ID,
            parent_doc=self._doc(parent, parent_files, redact),
            candidate_doc=self._doc(candidate, candidate_files, redact),
            parent_snapshot_id=parent,
            candidate_snapshot_id=candidate,
            conditions=grading["conditions"]["gate"]["pairwise"],
            cache=bench.cache,
            seed=grading["seed"],
            timeout=float(grading["judge_timeout"]),
            backoff_s=float(grading["judge_backoff_s"]),
        )
        artifact = bench.save_grading_report(
            "pairwise", dict(report, l2_reference="parent", attempt_id=context.get("attempt_id"))
        )
        result = dict(
            outcome=report["outcome"],
            l2_reference="parent",
            report=artifact,
            dimension_outcomes=report["dimension_outcomes"],
            lengths=report["lengths"],
        )
        usage = bench.grading_usage(report["calls"], client)
        if usage:
            result["token_usage"] = usage
        return result
