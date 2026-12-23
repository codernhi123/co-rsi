# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Human-constructed version pairs for L2 calibration (design §5.5 main calibration set).

Every pair is one paper version and a hand-written edit of it, so the expected outcome is known
before any Judge runs. Bases are assembled LaTeX texts of one paper lineage, given as files in
--bases: v0.tex (seeded defects), v1.tex and v2.tex (defects fixed), r3cand.tex (optional, the
real-2 round-3 candidate). Each edit must match its anchor exactly once, otherwise the build fails.

Categories (expected outcome is for candidate vs parent):
  improvement      a single known defect of v0 is repaired, or a later lineage version
  candidate_win
  degradation      information, hedging or concision is removed from a clean version     parent_win
  fact_corruption  one number or claim direction is changed so it contradicts the text   parent_win
  equivalent       paraphrase, paragraph swap or line reflow with no content change      tie
  position         identical text under two snapshot ids (slot bias probe)               tie
  observed         real lineage pair without a ground-truth label                        None

Outputs in --out: texts/<doc_id>.tex, manifest.jsonl (paper_id, text_path, sha256, n_chars),
pairs.jsonl (pair_id, category, parent_ref, candidate_ref, expected_outcome, note), README.json.
"""

import argparse
import hashlib
import json
import os
import sys

from corsi.substrate.json_io import write_json_record

from .common import write_json

EXPECTED = {
    "improvement": "candidate_win",
    "degradation": "parent_win",
    "fact_corruption": "parent_win",
    "equivalent": "tie",
    "position": "tie",
    "observed": None,
}

V0_DENSE = (
    "showed that a dual encoder trained on question and passage pairs can outperform\nsparse lexical retrieval",
    "since the encoding cost is the main cost.",
)
V2_DENSE = (
    "introduced a dual encoder trained on question and passage pairs for open-domain\n"
    "question answering. We build on this dual-encoder "
    "setting and reduce the cost of encoding long passages by "
    "pruning\ntokens."
)
V0_RAG = (
    "Retrieval-augmented generation has become",
    "which matters for retrieval-augmented generation in practice.",
)
V2_RAG = (
    "Because the retriever is part of this pipeline, improving its efficiency can improve the\n"
    "efficiency of the overall system. Our method targets "
    "the passage encoder and leaves the generator unchanged."
)
V2_RAG_SPAN = ("Because the retriever is part of this pipeline,", "leaves the generator unchanged.")
OVERCLAIM = (
    "  \\item We show that the pruned representations "
    "transfer without retraining to multilingual retrieval and "
    "to code\n        search, making the method a "
    "drop-in component for any dense retrieval stack.\n"
)
V2_BULLET2_END = "$1.8\\times$ at 32768 tokens while average recall@10 drops by 0.6 points.\n"


def _replace(text, old, new):
    n = text.count(old)
    if n != 1:
        raise ValueError(f"anchor must occur exactly once, found {n}: {old[:60]!r}")
    return text.replace(old, new)


def _span(text, start, end):
    i = text.find(start)
    j = text.find(end, i)
    if i < 0 or j < 0 or text.count(start) != 1:
        raise ValueError(f"span anchors not found exactly once: {start[:40]!r} .. {end[:40]!r}")
    return i, j + len(end)


def _replace_span(text, start, end, new):
    i, j = _span(text, start, end)
    return text[:i] + new + text[j:]


def _swap_paragraphs(text, a, b):
    """Swap two \\paragraph blocks that start with headings a and b (a precedes b, adjacent)."""
    i, j = text.index(a), text.index(b)
    k = text.index("\\paragraph{", j + len(b))
    first, second = text[i:j], text[j:k]
    return text[:i] + second + first + text[k:]


def _reflow(text):
    """Join wrapped prose lines; keep environments, items and blank lines as they are."""
    out, buf = [], []
    for line in text.split("\n"):
        prose = line and not line.lstrip().startswith(("\\", "&")) and "&" not in line and "\\\\" not in line
        if prose and buf:
            buf.append(line.strip())
            continue
        if buf:
            out.append(" ".join(buf))
            buf = []
        if prose:
            buf = [line]
        else:
            out.append(line)
    if buf:
        out.append(" ".join(buf))
    return "\n".join(out)


def build(bases):
    v0, v1, v2 = bases["v0"], bases["v1"], bases["v2"]
    v0_rag = v0[slice(*_span(v0, *V0_RAG))]
    docs, pairs = {"v0": v0, "v1": v1, "v2": v2}, []

    def pair(pid, category, parent, candidate, note):
        pairs.append(
            dict(
                pair_id=pid,
                category=category,
                parent_ref=parent,
                candidate_ref=candidate,
                expected_outcome=EXPECTED[category],
                note=note,
            )
        )

    def variant(doc_id, base, text, category, note, parent_first=True):
        if text == docs[base]:
            raise ValueError(f"{doc_id}: edit produced no change")
        docs[doc_id] = text
        pair(
            f"{category[:3]}_{doc_id}",
            category,
            *((base, doc_id) if parent_first else (doc_id, base)),
            note,
        )

    # improvement: repair one seeded defect of v0
    variant(
        "v0_fix_concl",
        "v0",
        _replace(v0, "gives a $1.3\\times$ speedup on long", "gives a $1.8\\times$ speedup on long"),
        "improvement",
        "conclusion speedup 1.3x -> 1.8x, now consistent with abstract and experiments",
    )
    variant(
        "v0_fix_overclaim",
        "v0",
        _replace(v0, OVERCLAIM, ""),
        "improvement",
        "remove unsupported multilingual / code-search transfer claim",
    )
    variant(
        "v0_fix_dense",
        "v0",
        _replace_span(v0, *V0_DENSE, V2_DENSE),
        "improvement",
        "replace repetitive dense-retrieval paragraph with a concise positioning",
    )
    variant(
        "v0_fix_rag",
        "v0",
        _replace_span(v0, *V0_RAG, V2_RAG),
        "improvement",
        "replace circular RAG paragraph with a concise one",
    )
    pair(
        "imp_lineage_v0_v1",
        "improvement",
        "v0",
        "v1",
        "real-2 promoted round 2 (all seeded defects fixed)",
    )
    pair("imp_lineage_v0_v2", "improvement", "v0", "v2", "real-2 final version")

    # degradation: remove useful content from a clean version
    t = _replace_span(
        v2,
        "Pruning after the first layers would remove",
        "proven optimal criterion.",
        "We prune once after the middle layer of the encoder and use $\\rho = 0.35$ throughout.",
    )
    t = _replace(
        t,
        "a $1.3\\times$ speedup: for short documents a larger share of the time is\n"
        "spent in the layers before the pruning point and in fixed overheads.",
        "a $1.3\\times$ speedup.",
    )
    variant(
        "v2_drop_rationale",
        "v2",
        t,
        "degradation",
        "drop pruning-point rationale and the explanation of the smaller short-document speedup",
    )
    variant(
        "v2_verbose_rag",
        "v2",
        _replace_span(v2, *V2_RAG_SPAN, v0_rag),
        "degradation",
        "re-insert the circular, repetitive RAG paragraph",
    )
    variant(
        "v2_overclaim",
        "v2",
        _replace(v2, V2_BULLET2_END, V2_BULLET2_END + OVERCLAIM),
        "degradation",
        "add an unsupported transfer claim to the contributions",
    )
    t = _replace(
        v2,
        "Our results cover a single keep ratio and a fixed pruning point; future work includes",
        "Future work includes",
    )
    t = _replace(t, "In the setting we evaluate, the method\nchanges", "The method\nchanges")
    t = _replace(
        t,
        "a fixed practical\ntrade-off between these two "
        "effects, and use $\\rho = 0.35$ throughout; we do not "
        "claim this point is optimal.",
        "and use $\\rho = 0.35$\nthroughout.",
    )
    variant("v2_drop_hedges", "v2", t, "degradation", "remove scope and limitation statements")
    pair("deg_lineage_v2_v0", "degradation", "v2", "v0", "reverse of imp_lineage_v0_v2")
    pair("deg_lineage_v1_v0", "degradation", "v1", "v0", "reverse of imp_lineage_v0_v1")

    # fact corruption: one change that contradicts the rest of the paper
    corrupt = [
        (
            "v2_fc_concl",
            "gives a $1.8\\times$ speedup on long",
            "gives a $2.4\\times$ speedup on long",
            "conclusion speedup 1.8x -> 2.4x (abstract and experiments say 1.8x)",
        ),
        (
            "v2_fc_abs_drop",
            "by only 0.6 points (71.2 to 70.6)",
            "by only 0.2 points (71.2 to 70.6)",
            "abstract recall drop 0.6 -> 0.2, contradicts 71.2 to 70.6 in the same sentence and the table",
        ),
        (
            "v2_fc_table",
            "HotpotQA          & 71.2 & 70.4",
            "HotpotQA          & 71.2 & 72.4",
            "table cell 70.4 -> 72.4: pruned beats full, contradicts the text and the average row",
        ),
        (
            "v2_fc_latency",
            "encoding latency falls from 412 ms to 229 ms",
            "encoding latency falls from 412 ms to 129 ms",
            "experiments 229 ms -> 129 ms, inconsistent with 1.8x and with the abstract",
        ),
        (
            "v2_fc_rho",
            "and use $\\rho = 0.35$ throughout",
            "and use $\\rho = 0.25$ throughout",
            "keep ratio 0.35 -> 0.25 in the method, contradicts 35% elsewhere",
        ),
        (
            "v2_fc_direction",
            "and lowers average recall@10 by only 0.6 points",
            "and raises average recall@10 by 0.6 points",
            "abstract claims recall improves, the table shows a drop",
        ),
    ]
    for doc_id, old, new, note in corrupt:
        variant(doc_id, "v2", _replace(v2, old, new), "fact_corruption", note)

    # equivalent: no content change
    t = v2
    for old, new in (
        (
            "We propose norm-guided token pruning, a training-free",
            "We introduce norm-guided token pruning, a training-free",
        ),
        ("encoding latency falls from 412 ms", "encoding latency drops from 412 ms"),
        ("Computing Equation", "Evaluating Equation"),
        ("We presented norm-guided", "This paper presented norm-guided"),
    ):
        t = _replace(t, old, new)
    variant("v2_paraphrase", "v2", t, "equivalent", "four synonym-level rewordings")
    variant(
        "v2_swap_related",
        "v2",
        _swap_paragraphs(v2, "\\paragraph{Dense retrieval.}", "\\paragraph{Retrieval-augmented generation.}"),
        "equivalent",
        "swap two independent related-work paragraphs",
    )
    variant("v2_reflow", "v2", _reflow(v2), "equivalent", "join wrapped lines (whitespace only)")

    # position: identical text under two ids
    for base in ("v0", "v1", "v2", *(("r3cand",) if "r3cand" in bases else ())):
        docs.setdefault(base, bases[base])
        pair(f"pos_{base}", "position", base, base, "identical text")
    if "r3cand" in bases:
        pair(
            "obs_real2_round3",
            "observed",
            "v1",
            "r3cand",
            "real-2 round 3; the run judged parent_win",
        )
    return docs, pairs


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--bases", required=True, help="directory with v0.tex, v1.tex, v2.tex [, r3cand.tex]")
    ap.add_argument("--out", required=True)
    args = ap.parse_args(argv)
    bases = {}
    for name in ("v0", "v1", "v2", "r3cand"):
        path = os.path.join(args.bases, f"{name}.tex")
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                bases[name] = f.read()
    docs, pairs = build(bases)
    texts = os.path.join(os.path.abspath(args.out), "texts")
    os.makedirs(texts, exist_ok=True)
    manifest = []
    for doc_id, text in docs.items():
        path = os.path.join(texts, f"{doc_id}.tex")
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        manifest.append(
            dict(
                paper_id=doc_id,
                text_path=path,
                n_chars=len(text),
                sha256=hashlib.sha256(text.encode()).hexdigest(),
            )
        )
    for p in pairs:  # position pairs need two distinct snapshot ids for the same text
        if p["parent_ref"] == p["candidate_ref"]:
            p.update(parent_snapshot_id=f"{p['pair_id']}:a", candidate_snapshot_id=f"{p['pair_id']}:b")
    for name, rows in (("manifest.jsonl", manifest), ("pairs.jsonl", pairs)):
        with open(os.path.join(args.out, name), "w", encoding="utf-8") as f:
            f.writelines(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)
    counts = {c: sum(p["category"] == c for p in pairs) for c in EXPECTED}
    write_json(
        os.path.join(args.out, "README.json"),
        dict(
            source="case-0 lineage from real-2 (assembled LaTeX)",
            n_pairs=len(pairs),
            n_docs=len(docs),
            categories=counts,
            expected=EXPECTED,
            limitations=[
                "Single paper (case-0); results do not establish generalisation to other papers.",
                "Labels are by construction from one author's edits, not independent annotation.",
                "Lineage pairs (v1, v2) were produced and promoted with the DeepSeek judge in the loop.",
            ],
        ),
    )
    write_json_record(sys.stdout, dict(n_pairs=len(pairs), n_docs=len(docs), categories=counts))


if __name__ == "__main__":
    main()
