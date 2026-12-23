# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Fixed instructions for Model-Harness RSI diagnosis."""

DISAGREEMENT_DIAGNOSIS_PRIORITY = (
    "## Disagreement-Aware Diagnosis Priority\n"
    "`train_diagnostics_summary.disagreement_vs_no_jev` lists Train tasks solved WITHOUT System-1 JEV "
    "that FAILED with JEV enabled, and `near_miss_format_tasks` lists tasks with high F1 (>=0.45) "
    "that missed Exact Match due to answer verbosity/prefix/yes-no framing. "
    "Prioritize fixing over-gating (`after_tool:need_more_hops`, `before_final:continue`), "
    "wasted Turn-1 commands (`ls`/unavailable `rg`), "
    "and strict shortest-exact `<answer>...</answer>` formatting."
)

REVERSE_PRUNING_DIRECTIVE_FORMAT = (
    "## Explicit M -> H Reverse Pruning Directive\n"
    "The System-1 4B JEV model has been promoted ({model_promoted_total} time(s)). "
    "Now perform explicit M -> H reverse pruning: remove redundant/defensive prompt & skill instructions "
    "that inflate turns or tokens, tighten `middleware/jev_gate*` thresholds/guards so `after_tool` stops "
    "triggering redundant `need_more_hops` loops after evidence is gathered, "
    "and drive down Mean Turns while preserving accuracy."
)
