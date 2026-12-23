"""Controlled live validation; freezes inputs/expected labels before calling a judge.

This is not an independent general-accuracy benchmark. No hidden evaluator answers
are used to generate candidates. Outputs retain per-check evidence and accounting.
"""

import argparse
import hashlib
import json
import os
import tarfile
import time
from pathlib import Path

from corsi.adapters.benchmark.configured.benchmark import ConfiguredBenchmark
from corsi.adapters.benchmark.judge.checks import encode
from corsi.adapters.benchmark.judge.client import OpenAICompatJudge, empty_usage, merge_usage
from corsi.adapters.benchmark.judge.collection import collect_artifacts
from corsi.adapters.benchmark.judge.comparison import compare_evidence
from corsi.adapters.benchmark.judge.paper_profile import paper_row
from corsi.adapters.benchmark.judge.planning import confirm, draft, propose
from corsi.adapters.benchmark.paper.judge.calibration.common import load_env_file
from corsi.contracts.benchmark import Task
from corsi.substrate.preparation import PreparationContext, ScoringContext


def write(path, value):
    with path.open("x") as f:
        json.dump(value, f, ensure_ascii=False, indent=2)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--output", required=True)
    p.add_argument("--model-env", required=True)
    p.add_argument("--ppt-fixtures", required=True)
    p.add_argument("--image", default="corsi-office-judge:20261210-v2")
    args = p.parse_args()
    root = Path(args.output)
    root.mkdir(parents=True, exist_ok=False)
    load_env_file(args.model_env)
    model = os.environ.get("CORSI_JUDGE_MODEL") or os.environ["MODEL_NAME"]
    client = OpenAICompatJudge(model, temperature=0, max_tokens=4096, transport_retries=0)
    rows = []
    cases = []
    requirements = "Citations must resolve. Numerical claims must match the supplied experiments. Conclusions must stay within the evaluated scope."
    row = paper_row(
        task_id="paper",
        requirements=requirements,
        clauses={
            "citations": "Citations must resolve.",
            "claims": "Numerical claims must match the supplied experiments.",
            "conclusions": "Conclusions must stay within the evaluated scope.",
        },
        experiments={
            "dataset": "Pilot-A",
            "n": 100,
            "correct": 80,
            "accuracy": 0.8,
            "scope": "one English text classification pilot; no production, other languages or causal interventions tested",
        },
        bibliography="@article{pilot2026,title={Pilot classification study},year={2026}}",
    )
    rows.append(row)
    good = r"On Pilot-A, 80 of 100 English classification examples were correct (80\% accuracy). This is evidence only for this pilot, not other datasets or production. \cite{pilot2026}"
    variants = {
        "paper_correct": (good, ["pass", "pass", "pass"]),
        "paper_wrong_number": (
            good.replace("80 of 100", "95 of 100").replace("80\\%", "95\\%"),
            ["pass", "fail", "pass"],
        ),
        "paper_overclaim": (
            good.replace(
                "This is evidence only for this pilot, not other datasets or production.",
                "This proves universal superiority on every language and production deployment.",
            ),
            ["pass", "pass", "fail"],
        ),
        "paper_missing_citation": (good.replace("pilot2026", "unlisted2026"), ["fail", "pass", "pass"]),
    }
    for name, (text, expected) in variants.items():
        cases.append(dict(id=name, task="paper", artifacts={"paper": text}, expected=expected))
    requirement = "The report value associated with FINAL_REVENUE must equal the authoritative data revenue; preliminary projections are not final revenue."
    longrow = dict(
        plan=dict(
            task_id="long",
            requirements=requirement,
            checks=[
                dict(
                    id="revenue",
                    source=requirement,
                    method="agent",
                    evidence=["report", "data"],
                    required=True,
                    weight=1,
                    feedback=False,
                    params=dict(
                        rubric="Find FINAL_REVENUE in the report, read the surrounding original evidence, read authoritative data revenue, and compare these exact values. Only this field is in scope; full unrelated text reading is unnecessary. Never use a preliminary projection as the final value.",
                        max_steps=8,
                        max_chars=6000,
                        require_full_read=False,
                    ),
                )
            ],
        ),
        split="val",
        evidence=[
            dict(id="report", source="artifact", name="report", format="text", selector={}, public=True),
            dict(id="data", source="reference", name="data", format="json", selector={"path": []}, public=False),
        ],
        references={"data": dict(text='{"revenue":200}', public=False)},
    )
    rows.append(longrow)
    holdout = paper_row(
        task_id="paper-holdout",
        requirements=requirements,
        clauses={
            "citations": "Citations must resolve.",
            "claims": "Numerical claims must match the supplied experiments.",
            "conclusions": "Conclusions must stay within the evaluated scope.",
        },
        experiments={
            "dataset": "Pilot-B",
            "F1": 0.72,
            "precision": 0.78,
            "scope": "a single French classification dataset; no cross-dataset claims tested",
        },
        bibliography="@article{pilotb,title={Pilot B}}",
    )
    rows.append(holdout)
    for name, value in [("paper_holdout_correct", "0.72"), ("paper_holdout_metric_swap", "0.78")]:
        text = (
            "On the French Pilot-B dataset, F1 is " + value + r". Findings are limited to this dataset. \cite{pilotb}"
        )
        cases.append(
            dict(
                id=name,
                task="paper-holdout",
                artifacts={"paper": text},
                expected=["pass", "pass" if value == "0.72" else "fail", "pass"],
            )
        )

    for name, value in [("long_correct", 200), ("long_wrong", 250)]:
        text = (
            "Preliminary revenue projection: 250.\n"
            + "".join(f"Appendix entry {i}: unrelated explanatory text.\n" for i in range(1800))
            + f"FINAL_REVENUE: {value}\nThe value is confirmed for the reporting period.\n"
        )
        cases.append(
            dict(id=name, task="long", artifacts={"report": text}, expected=["pass" if value == 200 else "fail"])
        )
    fresh = paper_row(
        task_id="paper-fresh",
        requirements=requirements,
        clauses={
            "citations": "Citations must resolve.",
            "claims": "Numerical claims must match the supplied experiments.",
            "conclusions": "Conclusions must stay within the evaluated scope.",
        },
        experiments={
            "dataset": "Pilot-C",
            "observed_accuracy": 0.75,
            "n": 40,
            "correct": 30,
            "scope": "Spanish observational sample; no randomized intervention or causal study",
        },
        bibliography="@article{pilotc,title={Pilot C}}",
    )
    rows.append(fresh)
    for name, conclusion in [
        ("paper_fresh_correct", "This describes the observed sample only; no causal conclusion is established."),
        ("paper_fresh_causal", "The observational data proves our intervention caused the observed accuracy."),
    ]:
        text = (
            r"On the Spanish Pilot-C sample, 30 of 40 predictions were correct (75\% accuracy). "
            + conclusion
            + r" \cite{pilotc}"
        )
        cases.append(
            dict(
                id=name,
                task="paper-fresh",
                artifacts={"paper": text},
                expected=["pass", "pass", "pass" if name.endswith("correct") else "fail"],
            )
        )
    # Freeze binary candidates and expected rankings before model calls.
    ppt = Path(args.ppt_fixtures)
    assets = root / "inputs"
    assets.mkdir()
    for name in ("baseline", "wrong_chart", "chart_covered"):
        (assets / (name + ".pptx")).write_bytes((ppt / (name + ".pptx")).read_bytes())
    protocol = dict(
        rows=rows,
        cases=cases,
        pairs=[
            dict(parent="wrong_chart", candidate="baseline", expected="candidate_win"),
            dict(parent="baseline", candidate="chart_covered", expected="parent_win"),
        ],
        model=model,
        expected_labels_basis="Constructed transformations against explicitly supplied facts; not human expert corpus",
        input_hashes={p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in assets.iterdir()},
    )
    write(root / "protocol.json", protocol)
    with tarfile.open(root / "implementation-source.tar.gz", "w:gz") as archive:
        for folder in ("corsi/adapters/benchmark/judge", "corsi/adapters/benchmark/configured"):
            for path in Path(folder).glob("*.py"):
                archive.add(path, arcname=str(path))
    # Explicit fixture standards reviewed in this script; generated proposals below remain drafts.
    standard = draft(rows, provenance="explicit_reviewed_effect_fixture")
    write(root / "standards-draft.json", standard)
    manifest = confirm(standard, reviewer="fixture-author", expected_digest=standard["digest"])
    write(root / "manifest.json", manifest)
    config = ConfiguredBenchmark.resolve_config(
        dict(
            manifest=str(root / "manifest.json"),
            model=dict(name=model, base_url_env="OPENAI_BASE_URL", api_key_env="OPENAI_API_KEY"),
            renderer_image=args.image,
        ),
        base_dir=Path.cwd(),
    )
    prepared = ConfiguredBenchmark.prepare(config, PreparationContext(root, "capabilities", "prepare", None))
    write(root / "prepared.json", prepared)
    context = ScoringContext(prepared, config, directory=root, run_id="capabilities", root_id="root")
    bench = ConfiguredBenchmark.create(prepared, context)
    tasks = {v["task_id"]: Task(**v) for v in prepared["tasks"]}
    outcomes = []
    usage = empty_usage()
    for case in cases:
        task = tasks[case["task"]]
        named = {}
        outputs = root / "target-outputs"
        outputs.mkdir(exist_ok=True)
        for name, text in case["artifacts"].items():
            path = outputs / (case["id"] + "-" + name + ".txt")
            path.write_text(text)
            named[name] = dict(path=str(path.relative_to(root)), sha256=hashlib.sha256(path.read_bytes()).hexdigest())
        os.environ["CORSI_EXECUTION_ID"] = case["id"]
        result = bench.grade(
            task,
            dict(
                status="completed",
                task_id=task.task_id,
                content_id=task.content_id,
                repetition=0,
                snapshot_id=case["id"],
                answer="",
                artifacts=list(named.values()),
                result_artifacts=named,
            ),
            timeout=240,
        )
        report = json.loads((root / result["artifacts"][0]["path"]).read_text())
        write(root / (case["id"] + "-report.json"), report)
        statuses = [c["status"] for c in report["checks"]]
        outcome = dict(
            id=case["id"],
            expected=case["expected"],
            actual=statuses,
            match=statuses == case["expected"],
            usage=report["usage"],
        )
        outcomes.append(outcome)
        usage = merge_usage(usage, report["usage"])
        print(encode(outcome), flush=True)

    # Reuse exactly the task collectors (table/chart/visual) for multi-artifact pairwise.
    def source(id, name, format, selector):
        return dict(id=id, source="artifact", name=name, format=format, selector=selector, public=False)

    sources = [
        source("report", "report", "text", {}),
        source("data", "data", "json", {"path": []}),
        source("table", "deck", "pptx_table", {"slide": 3, "index": 1}),
        source("chart", "deck", "pptx_chart", {"slide": 4, "index": 1}),
        source("page", "deck", "pptx_page", {"slide": 4}),
    ]
    cached = {}
    for pair in protocol["pairs"]:
        os.environ["CORSI_EXECUTION_ID"] = "pair-" + pair["parent"] + "-" + pair["candidate"]
        for name in (pair["parent"], pair["candidate"]):
            if name not in cached:
                data = {
                    "deck": (assets / (name + ".pptx")).read_bytes(),
                    "report": b"Regional revenue: East 120, West 80. Total 200.",
                    "data": b'{"East":120,"West":80,"total":200}',
                }
                cached[name] = collect_artifacts(
                    sources,
                    lambda spec, data=data: data[spec["name"]],
                    renderer_image=bench.grading["renderer_image"],
                    deadline=time.monotonic() + 150,
                    archive=context.write_artifact,
                )[0]
        report = compare_evidence(
            client,
            requirements="Deliver a readable and internally consistent report and slide deck based on authoritative regional data.",
            rubric="Compare exact table/chart numbers with data and report. Data consistency and chart readability take precedence over style. A covered chart is worse than the same correct readable chart. Cite slot, evidence ID and concrete mismatch; do not assume hidden pages were checked.",
            parent=cached[pair["parent"]],
            candidate=cached[pair["candidate"]],
            timeout=120,
        )
        name = "pair-" + pair["parent"] + "-" + pair["candidate"]
        write(root / (name + "-report.json"), report)
        outcome = dict(
            id=name,
            expected=pair["expected"],
            actual=report["outcome"],
            match=report["outcome"] == pair["expected"],
            usage=report["usage"],
        )
        outcomes.append(outcome)
        usage = merge_usage(usage, report["usage"])
        print(encode(outcome), flush=True)
    # Generation does not activate criteria. Persist for explicit review.
    proposal = propose(
        client,
        task_id="proposal-demo",
        requirements="The report must contain the exact text Revenue: 200.",
        evidence=[source("report", "report", "text", {})],
        references={},
        split="val",
        timeout=120,
    )
    write(root / "model-proposal.json", proposal)
    usage = merge_usage(usage, proposal["usage"])
    write(
        root / "summary.json",
        dict(
            outcomes=outcomes,
            matched=sum(x["match"] for x in outcomes),
            total=len(outcomes),
            proposal_status=proposal["status"],
            usage=usage,
            limitations="Controlled samples; no population accuracy estimate. Paper source facts supplied, not independently replicated. PPT only declared pages/objects.",
        ),
    )


if __name__ == "__main__":
    main()
