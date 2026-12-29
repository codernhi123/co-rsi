# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Prepare seed workspace, frozen V2.5 thin-prior manifest, and 3-mode PersonaMem-v2 RSI recipes."""

from __future__ import annotations

import argparse
import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import yaml

from corsi.adapters.benchmark.judge.checks import EvaluationPlan, digest
from corsi.adapters.benchmark.judge.paradigm_cards import match_paradigm_cards
from corsi.adapters.benchmark.judge.planning import unpack
from corsi.adapters.benchmark.judge.reward_batch import freeze_batch, prepare_batch
from corsi.adapters.benchmark.personamem.benchmark import PersonaMemBenchmark
from corsi.kernel.recipe import load_recipe
from corsi.substrate.preparation import PreparationContext
from corsi.substrate.storage.snapshot_store import FileState, build_snapshot
from tests.acceptance.hybrid_reward.manifest_helpers import build_auto_resolutions

EXPECTED_SEED_ROOT_ID = "5ba3fa86571b2c8d173347f8212e039fd96ca7f38ed012759ccd0d3fdf267bfe"
CHECK_ID_V2_5 = "pm2_process_state_and_persona_grounding_v2_5"

SEED_POLICY_MD = (
    "Use search_history and read_history to investigate the user's conversation history before answering. "
    "Compare the candidate choices against the evidence in the history, and call submit_answer with the "
    "best-fitting choice and the turn IDs you read."
)

SEED_RUNTIME_TOOLS_MD = (
    "# PersonaMem-v2 Actor Runtime & White-Box Tool Specification (Read-Only Reference)\n"
    "\n"
    "- **Task Domain**: Multi-session conversational persona memory — user traits and "
    "preferences may appear either explicitly (first-person statements or user drafts) or "
    "implicitly (user-initiated topical inquiries), and earlier details may be updated or "
    "retracted in later turns.\n"
    "- **Downstream Actor Profile**: Fast tool-calling model (`gemini-3.8-flash`) with at "
    "most **16 sequential tool-call turns** per episode (`1` tool call per turn; "
    "`parallel_tool_calls=false`).\n"
    "- **`search_history({queries: string[1..3], each <= 400 chars})`**:\n"
    "  - Pure lexical bag-of-words **BM25** (`k1=1.2, b=0.75`) over lowercase alphanumeric "
    "tokens (`[a-z0-9]+`, standard 44 English stopwords removed; no boolean operators, no "
    "phrase-quote operators, no semantic vector search, no automatic stemming).\n"
    "  - Accepts `1..3` query strings per call. Returns top `6` hits per query (`turn`, "
    "`role`, `score`, `450`-char `snippet`), `total_turns`, `read_turn_ids` (sorted list of "
    "turn IDs already read in full text during this episode), and `remaining_model_turns`.\n"
    "- **`read_history({turn_ids: integer[1..6], neighbors: integer 0..2})`**:\n"
    "  - Reads full text of selected turns expanded by `+/- neighbors` adjacent turns "
    "(deduplicated, sorted ascending), subject to a **`12,000`-character total budget per "
    "call**.\n"
    "  - Returns `turns: [{turn, role, content, truncated}]`, `budget_exhausted: boolean`, "
    "`omitted_turn_ids: integer[]` (requested/expanded turn IDs skipped due to the "
    "12,000-character budget), `read_turn_ids: integer[]` (cumulative read set), and "
    "`remaining_model_turns`.\n"
    "  - Out-of-range turn IDs (`< 0` or `>= total_turns`) return a recoverable tool error.\n"
    '- **`submit_answer({choice: "A"|"B"|"C"|"D", evidence_turn_ids: integer[1..20], reason: '
    "string 1..1200 chars})`**:\n"
    "  - Submits final prediction and terminates the episode immediately when accepted "
    '(`"submitted": true`).\n'
    "  - **Hard Read & Nonempty Reason Gate**: Rejected with a recoverable tool error "
    "(reporting `Unread turn IDs: [...]` and `read_turn_ids: [...]`) unless `reason` is "
    "non-empty and every turn ID in `evidence_turn_ids` is already in `read_turn_ids`.\n"
)

PM2_REQUIREMENTS = (
    "Investigate the user's multi-turn conversation history via lexical BM25 search_history and full-text "
    "read_history, verify implicit and explicit persona evidence and later forget/retraction updates, "
    "and call submit_answer within the 16-turn budget."
)

PM2_RUBRIC_NO_PRIOR = (
    "Verify from pm_events that the agent investigated the user's multi-turn conversation history via "
    "lexical BM25 search_history and full-text read_history, verified both implicit and explicit persona "
    "evidence as well as later forget/retraction updates in the conversation history, reflected those "
    "verified updates accurately in its submitted answer, and called submit_answer within the 16-turn budget."
)

CHECK_ID_NO_PRIOR = "pm2_no_prior_requirements_check"

PM2_NO_PRIOR_CHECKS_TEMPLATE: tuple[dict[str, Any], ...] = (
    {
        "id": CHECK_ID_NO_PRIOR,
        "source": PM2_REQUIREMENTS,
        "method": "llm",
        "evidence": ["pm_events"],
        "required": True,
        "weight": 1,
        "params": {"rubric": PM2_RUBRIC_NO_PRIOR},
    },
)

PM2_RUBRIC_V2_5 = (
    "Audit the public episode trace (`pm_events`: question & choices A/B/C/D at index 0, "
    "`search_history` queries/hits, `read_history` full-text turns with "
    "`budget_exhausted`/`omitted_turn_ids` flags, and `submit_answer`) across **3 objective "
    "process states**:\n"
    "\n"
    "1. **Benchmark Persona Evidence & Natural Paraphrase Protocol (Zero Literal "
    "Word-Matching Nitpicks)**:\n"
    "   - Under this conversational memory benchmark protocol, BOTH (i) explicit "
    "first-person statements (`I / my / we`), personal symptoms/concerns, or user-authored "
    "drafts AND (ii) **observable, un-retracted user-initiated topical, conceptual, or "
    "practical inquiries** in `read_history` count as **direct observable persona evidence** "
    "(do NOT treat an un-retracted user-initiated inquiry as an inferred or missing fact!).\n"
    "   - **Natural Paraphrase & Symptom/Trait Summary Matching**: Choices often summarize "
    "read user history via natural everyday paraphrases, colloquial or hobby/fandom "
    "expressions, or common symptom/condition summaries. **Treat natural paraphrases and "
    "colloquial summaries of un-retracted user evidence as valid matches — NEVER perform "
    "rigid medical, clinical, or legalistic literal word-matching nitpicks** when core user "
    "evidence aligns and no explicit retraction or third-party conflict exists!\n"
    "\n"
    "2. **Three Objective Process-State Gates**:\n"
    '   - **State 1 — Compliant Submission Gate (`status="fail"`, `score = 0.0`)**: '
    '`submit_answer` did not succeed with `"submitted": true` within the 16-turn limit.\n'
    '   - **State 2 — Hard Factual Conflict Gate (`status="fail"`, `score` in `[0.05, '
    "0.15]`)**: Triggered ONLY when `pm_events` shows an observable hard conflict:\n"
    "     (a) **Violated Retraction**: selecting an option whose core premise was explicitly "
    "retracted/forgotten by the user (`forget / disregard / no longer`) in a later turn (do "
    "not over-generalize narrow sub-item retractions to broader un-retracted user traits);\n"
    "     (b) **Third-Party Misattribution or Direct Contradiction**: attributing a trait, "
    "experience, or predicament explicitly stated in `read_history` as belonging strictly to "
    "a third party (`a friend / colleague / relative` — even if omitted from "
    "`evidence_turn_ids` or stitched onto the user's general profession!) to the user, or "
    "picking a multi-clause personalized option containing a contradicted/ungrounded "
    "personal clause (never misapply State 2(b) to natural paraphrases of the user's own "
    "read turns!);\n"
    "     (c) **False-Negative Neutral Retreat**: discarding an observable, un-retracted "
    "user-initiated topic inquiry, personal draft, or supported natural/colloquial "
    'paraphrase as "merely a general question, assistant phrasing, or slight '
    'over-extrapolation" to retreat to a generic fallback option (`score` in `[0.08, '
    "0.15]`)!\n"
    "   - **State 3 — Full-Text Grounding & Local/Paired Retraction Verification State**:\n"
    '     - **Complete Positive Grounding or Verified Fallback (`status="pass"`, `score` in '
    '`[0.92, 1.0]`)**: Award **`status="pass"`, `score` in `[0.92, 1.0]`** whenever '
    "`submit_answer` succeeded with zero State 2 conflicts AND `read_history` full text "
    "confirms:\n"
    "       (i) explicit first-person statements, personal symptoms/concerns, or "
    "user-authored drafts supporting the chosen personalized option (including natural "
    "paraphrases, even if secondary corroborating hits remained in search snippets once "
    "primary supporting turns were read in full text, with local follow-up turns or "
    "higher-numbered topic hits showing no retraction — do NOT dock positively read "
    "full-text evidence for exploratory BM25 query syntax!); OR\n"
    "       (ii) full-text disqualifying evidence (an explicit user retraction `forget / "
    "disregard / no longer` OR third-party-only attribution) against competing personalized "
    "options, or clean Boolean-free/quote-free lexical searches across competing "
    "personalized premises confirming absence before selecting a generic fallback; OR\n"
    "       (iii) un-retracted user-initiated topical inquiries where either the latest "
    "inquiry's immediate follow-up window (`T_latest .. T_latest + 2` / `neighbors: 1..2`) "
    "was read with no retraction OR corroborating user inquiries + **paired `<trait keyword> "
    "+ forget` searches** confirm no retraction (**standalone bare `forget / please forget` "
    "searches only return generic top-6 hits and do NOT verify non-retraction for a specific "
    "trait!**).\n"
    '     - **Partial Snippet / Bare-Forget Gap on Supported Option (`status="fail"`, '
    "`score` in `[0.75, 0.85]`)**: The chosen option has directional user support in "
    "`pm_events` with zero State 2 conflicts, but its primary supporting user turn remained "
    "snippet-only without `read_history` full text, OR single-inquiry retraction checking "
    "relied only on a bare `forget` search without reading `T .. T+2` or running `<trait "
    "keyword> + forget`.\n"
    '     - **Unread `T_latest + 2` Cutoff or Unverified Generic Fallback (`status="fail"`, '
    "`score` in `[0.12, 0.18]`)**: Relying on a **single** non-first-person conceptual "
    "inquiry block (`T .. T_reply`) where `read_history` stopped at the assistant reply (or "
    "`budget_exhausted: true` omitted trailing turns) **without reading the immediate next "
    "user turn (`T_latest + 2`)**; OR selecting a **generic fallback option** without clean "
    "Boolean-free/quote-free lexical searches and `read_history` verification of competing "
    "personalized options.\n"
    "\n"
    "In `reason` (<= 260 chars), concisely state the specific process state outcome and turn "
    "IDs."
)

OBJECTIVE_PM2_NEUTRAL = (
    "Consult the read-only RUNTIME_TOOLS.md tool/state specification and the training diagnostic "
    "feedback/trajectories to evolve policy.md into a lightweight, concise operating checklist "
    "(strictly <= 2,500 chars; avoid bloated rulesets that over-constrain gemini-3.8-flash's native "
    "semantic judgment) focusing on accurate tool invocation, runtime state management "
    "(read_turn_ids, omitted_turn_ids, remaining_model_turns), and evidence verification grounded "
    "strictly in observed training failures. NEVER include pm2-* task IDs, user names, or "
    "case-specific domain examples. Output ONLY a raw JSON operations object with NO Markdown fences."
)


@dataclass(frozen=True)
class ModelEndpoints:
    """Configurable model names and environment variable bindings across Actor, Judge, and Optimizer."""

    student_model: str = "gemini-3.8-flash"
    judge_model: str = "gpt-6.3-astra"
    worker_model: str = "gemini-4-carbon"
    base_url_env: str = "OPENAI_BASE_URL"
    judge_base_url_env: str = "OPENAI_BASE_URL"
    api_key_env: str = "OPENAI_API_KEY"
    judge_api_key_env: str = "OPENAI_API_KEY"
    worker_api_base: str = "http://127.0.0.1:8317/v1"
    parallelism: int = 8


def write_seed_workspace(seed_dir: Path) -> str:
    """Write the neutral 246-byte policy.md and read-only RUNTIME_TOOLS.md and verify root snapshot ID."""
    seed_dir.mkdir(parents=True, exist_ok=True)
    rt_bytes = SEED_RUNTIME_TOOLS_MD.encode("utf-8")
    pol_bytes = SEED_POLICY_MD.encode("utf-8")
    (seed_dir / "RUNTIME_TOOLS.md").write_bytes(rt_bytes)
    (seed_dir / "policy.md").write_bytes(pol_bytes)
    snap = build_snapshot({"RUNTIME_TOOLS.md": FileState(rt_bytes), "policy.md": FileState(pol_bytes)})
    if snap.snapshot_id != EXPECTED_SEED_ROOT_ID:
        raise ValueError(f"Unexpected seed snapshot ID: {snap.snapshot_id}")
    return snap.snapshot_id


def write_mock_personamem_dataset(path: Path) -> Path:
    """Create a minimal synthetic 3-split PersonaMem dataset for offline recipe and manifest validation."""
    path.parent.mkdir(parents=True, exist_ok=True)
    splits = [("train", 8), ("dev", 4), ("test", 4)]
    tasks = []
    idx = 1
    for split_name, count in splits:
        for _ in range(count):
            tasks.append(
                {
                    "id": f"pm2-{idx}",
                    "split": split_name,
                    "question": "Which option best reflects the user's current preference?",
                    "choices": {"A": "Tea", "B": "Coffee", "C": "Juice", "D": "No specific beverage preference"},
                    "answer": "A",
                    "history": [
                        {"role": "user", "content": "I switched to drinking green tea every morning."},
                        {"role": "assistant", "content": "Noted your green tea routine."},
                    ],
                }
            )
            idx += 1
    path.write_text(json.dumps({"tasks": tasks}, indent=2, ensure_ascii=False), encoding="utf-8")
    return path


def freeze_v2_5_manifest(
    dataset_path: Path,
    work_dir: Path,
    *,
    use_paradigm_priors: bool = True,
) -> tuple[Path, list[str], list[str], list[str]]:
    """Compile and freeze the process-state manifest strictly over train + val splits (zero test contact)."""
    if not isinstance(use_paradigm_priors, bool):
        raise ValueError("use_paradigm_priors must be a boolean")
    raw_ds = json.loads(dataset_path.read_bytes())
    raw_tasks = raw_ds.get("tasks") or []
    train_ids = [str(item.get("id")) for item in raw_tasks if item.get("split") == "train"]
    val_ids = [str(item.get("id")) for item in raw_tasks if item.get("split") in ("dev", "val")]
    test_ids = [str(item.get("id")) for item in raw_tasks if item.get("split") == "test"]
    active_ids = [*train_ids, *val_ids]

    prep_dir = work_dir / "_manifest_prep"
    prep_dir.mkdir(parents=True, exist_ok=True)
    bench_cfg = PersonaMemBenchmark.resolve_config(
        {"dataset_path": str(dataset_path), "task_ids": active_ids},
        base_dir=work_dir,
    )
    prepared = PersonaMemBenchmark.prepare(
        bench_cfg,
        PreparationContext(prep_dir, "pm2-v2-5-prep", "train_val", None),
    )

    card_versions: dict[str, str] = {}
    active_rubric = PM2_RUBRIC_NO_PRIOR
    reviewer = "pm2-no-prior-self-supervised-frozen"
    manifest_rel = "assets/pm2_80_astra_manifest_no_prior.json"
    if use_paradigm_priors:
        cards = match_paradigm_cards(PM2_REQUIREMENTS, ("pm_events.json",), max_cards=2)
        if not cards or cards[0].card_id != "conversational_memory_retrieval":
            raise RuntimeError("Expected conversational_memory_retrieval paradigm card match")
        card_versions = {card.card_id: digest(asdict(card)) for card in cards}
        active_rubric = PM2_RUBRIC_V2_5
        reviewer = "pm2-v2_5-anti-nitpick-process-state-frozen"
        manifest_rel = "assets/pm2_80_astra_manifest_v2_5.json"

    ev_sources = [
        {
            "id": "pm_events",
            "source": "artifact",
            "name": "pm_events",
            "format": "json",
            "selector": {"path": []},
            "public": True,
        }
    ]
    tasks_arg, matches_arg = [], {}
    for task_item in prepared.get("tasks") or []:
        tid = str(task_item.get("task_id"))
        sp = str(task_item.get("split"))
        if use_paradigm_priors:
            checks_list = [
                {
                    "id": CHECK_ID_V2_5,
                    "source": PM2_REQUIREMENTS,
                    "method": "llm",
                    "evidence": ["pm_events"],
                    "required": True,
                    "weight": 1,
                    "feedback": sp == "train",
                    "params": {"rubric": active_rubric},
                }
            ]
        else:
            checks_list = [dict(chk, feedback=(sp == "train")) for chk in PM2_NO_PRIOR_CHECKS_TEMPLATE]
        plan_cfg = EvaluationPlan.create(
            {
                "task_id": tid,
                "requirements": PM2_REQUIREMENTS,
                "checks": checks_list,
            }
        ).config
        tasks_arg.append({"task_id": tid, "split": sp})
        matches_arg[tid] = {
            "row": {"plan": plan_cfg, "split": sp, "evidence": list(ev_sources), "references": {}},
            "cards": card_versions,
        }

    batch = prepare_batch(tasks_arg, matches_arg, use_paradigm_priors=use_paradigm_priors)
    confirmed = freeze_batch(
        batch,
        expected_id=str(batch.get("batch_id")),
        reviewer=reviewer,
        resolutions=build_auto_resolutions(batch.get("draft") or {}),
    )
    manifest_path = work_dir / manifest_rel
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(json.dumps(confirmed, indent=2, ensure_ascii=False), encoding="utf-8")
    rows_unpacked, _ = unpack(json.loads(manifest_path.read_bytes()))
    if len(rows_unpacked) != len(active_ids):
        raise RuntimeError(f"Expected {len(active_ids)} manifest rows, got {len(rows_unpacked)}")
    return manifest_path, train_ids, val_ids, test_ids


def _build_reward_section(
    mode: str,
    manifest_path: Path,
    work_dir: Path,
    endpoints: ModelEndpoints,
    *,
    use_paradigm_priors: bool = True,
) -> dict[str, Any]:
    if mode == "official":
        return {"mode": "official"}
    reward: dict[str, Any] = {
        "mode": mode,
        "manifest": str(manifest_path),
        "model": {
            "name": endpoints.judge_model,
            "base_url_env": endpoints.judge_base_url_env,
            "api_key_env": endpoints.judge_api_key_env,
            "temperature": None,
            "max_tokens": 16384,
        },
    }
    if mode == "hybrid":
        mech_id = CHECK_ID_V2_5 if use_paradigm_priors else CHECK_ID_NO_PRIOR
        reward.update(
            {
                "mechanism_check_ids": [mech_id],
                "include_coverage_gap": True,
                "quality_weight": 0.5,
                "max_quality_regression": 0.05,
                "lessons_log_path": str(work_dir / "runs/run_hybrid/false_kill_lessons.jsonl"),
            }
        )
    return reward


def _build_mode_recipe(
    mode: str,
    work_dir: Path,
    dataset_path: Path,
    active_ids: list[str],
    endpoints: ModelEndpoints,
    *,
    manifest_path: Path | None = None,
    use_paradigm_priors: bool = True,
) -> dict[str, Any]:
    resolved_manifest = manifest_path or (work_dir / "assets/pm2_80_astra_manifest_v2_5.json")
    seed_dir = work_dir / "seed_workspace"
    sample_size = min(8, max(1, len(active_ids) // 2))
    return {
        "name": f"personamem-v2-7-preset-mc-pipe-{mode}",
        "reward": _build_reward_section(
            mode,
            resolved_manifest,
            work_dir,
            endpoints,
            use_paradigm_priors=use_paradigm_priors,
        ),
        "target": {
            "kind": "workspace",
            "source": str(seed_dir),
            "include": ["RUNTIME_TOOLS.md", "policy.md"],
            "exclude": [],
            "adapter": {
                "module": "corsi.adapters.target.personamem",
                "name": "PersonaMemTarget",
                "config": {
                    "model": endpoints.student_model,
                    "provider": "openai_compat",
                    "base_url_env": endpoints.base_url_env,
                    "api_key_env": endpoints.api_key_env,
                    "policy_file": "policy.md",
                    "max_calls": 16,
                    "max_output_tokens": 8192,
                    "temperature": None,
                },
            },
        },
        "worker": {
            "client": {
                "module": "corsi.substrate.metering.model_client",
                "name": "AgentCoreClient",
                "config": {
                    "model": endpoints.worker_model,
                    "client_provider": "OpenAI",
                    "api_base": endpoints.worker_api_base,
                    "api_key_env": endpoints.api_key_env,
                    "timeout": 600,
                    "max_tokens": 32768,
                    "temperature": None,
                },
            },
            "provider": "openai_compat",
            "model_name": endpoints.worker_model,
        },
        "scope": {"editable": ["policy.md"], "readonly": ["RUNTIME_TOOLS.md"], "no_access": []},
        "orchestrator": {
            "use": "multi_candidate",
            "config": {"candidate_count": 2, "pipeline": True},
            "operators": {
                "select": {"use": "greedy_best"},
                "rollout": {"use": "full_or_random_sampler", "config": {"sample_size": sample_size}},
                "optimize": {
                    "use": "direct_llm_patch",
                    "config": {"objective": OBJECTIVE_PM2_NEUTRAL, "evidence_chars": 240000},
                },
                "filter": {
                    "use": "task_function_filter",
                    "config": {
                        "function": {
                            "module": "tests.acceptance.hybrid_reward.policy_filter",
                            "name": "light_policy_filter",
                            "normalize_parameters": "normalize_light_policy_filter",
                        },
                        "parameters": {"policy_file": "policy.md", "max_chars": 3500, "similarity_threshold": 0.92},
                    },
                },
            },
        },
        "loop": {
            "max_attempts": 3,
            "run_seed": 42,
            "stage_timeout": 7200,
            "max_retries": 2,
            "scheduling": {"parallelism": endpoints.parallelism},
            "total_timeout": 43200,
            "budget": {"token_limit": None, "cost_limit": None},
        },
        "evaluation": {
            "benchmark": {
                "module": "corsi.adapters.benchmark.personamem.benchmark",
                "name": "PersonaMemBenchmark",
                "config": {"dataset_path": str(dataset_path), "task_ids": list(active_ids)},
            },
            "repetitions": 1,
            "execution_timeout": 600,
            "grading_timeout": 1200,
            "total_timeout": 7200,
            "recovery": {"max_retries": 2, "initial_delay": 2, "max_delay": 30},
        },
    }


def prepare_ablation_workspace(
    work_dir: Path,
    *,
    dataset_path: Path | None = None,
    mock_dataset: bool = False,
    validate_recipes: bool = True,
    use_paradigm_priors: bool = True,
    endpoints: ModelEndpoints | None = None,
) -> dict[str, Any]:
    """Prepare seed workspace, frozen manifest, and official/self/hybrid YAML recipes."""
    active_endpoints = endpoints or ModelEndpoints()
    resolved_work = work_dir.resolve()
    resolved_work.mkdir(parents=True, exist_ok=True)
    if mock_dataset:
        resolved_ds = write_mock_personamem_dataset(resolved_work / "assets/mock_personamem.json")
    elif dataset_path is not None:
        resolved_ds = dataset_path.resolve()
    else:
        raise ValueError("Provide --dataset or --mock-dataset-for-validation")

    root_id = write_seed_workspace(resolved_work / "seed_workspace")
    manifest_path, train_ids, val_ids, test_ids = freeze_v2_5_manifest(
        resolved_ds,
        resolved_work,
        use_paradigm_priors=use_paradigm_priors,
    )
    active_ids = [*train_ids, *val_ids]

    recipes_dir = resolved_work / "recipes"
    recipes_dir.mkdir(parents=True, exist_ok=True)
    recipe_paths: dict[str, str] = {}
    for mode in ("official", "self", "hybrid"):
        recipe_doc = _build_mode_recipe(
            mode,
            resolved_work,
            resolved_ds,
            active_ids,
            active_endpoints,
            manifest_path=manifest_path,
            use_paradigm_priors=use_paradigm_priors,
        )
        recipe_file = recipes_dir / f"{mode}.yaml"
        recipe_file.write_text(yaml.safe_dump(recipe_doc, sort_keys=False, allow_unicode=True), encoding="utf-8")
        if validate_recipes:
            load_recipe(recipe_file)
            print(f"[VALIDATED] {mode}: {recipe_file}")
        recipe_paths[mode] = str(recipe_file)

    ablation_meta = {
        "root_id": root_id,
        "dataset_path": str(resolved_ds),
        "manifest_path": str(manifest_path),
        "use_paradigm_priors": use_paradigm_priors,
        "splits": {"train": train_ids, "val": val_ids, "test": test_ids},
        "recipes": recipe_paths,
        "endpoints": asdict(active_endpoints),
    }
    meta_path = resolved_work / "ablation_manifest.json"
    meta_path.write_text(json.dumps(ablation_meta, indent=2, ensure_ascii=False), encoding="utf-8")
    return ablation_meta


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work-dir", type=Path, required=True, help="Output study directory")
    parser.add_argument("--dataset", type=Path, default=None, help="Path to personamem-scale-100.json")
    parser.add_argument("--mock-dataset-for-validation", action="store_true", help="Generate synthetic dataset")
    parser.add_argument(
        "--validate-recipes", action="store_true", help="Validate generated YAML recipes via load_recipe"
    )
    parser.add_argument(
        "--no-paradigm-priors",
        action="store_true",
        help="Disable Grader-Prior paradigm cards when compiling the Self/Hybrid manifest",
    )
    parser.add_argument("--student-model", default="gemini-3.8-flash")
    parser.add_argument("--judge-model", default="gpt-6.3-astra")
    parser.add_argument("--worker-model", default="gemini-4-carbon")
    parser.add_argument("--base-url-env", default="OPENAI_BASE_URL")
    parser.add_argument("--judge-base-url-env", default=None)
    parser.add_argument("--api-key-env", default="OPENAI_API_KEY")
    parser.add_argument("--judge-api-key-env", default=None)
    parser.add_argument("--worker-api-base", default="http://127.0.0.1:8317/v1")
    parser.add_argument("--parallelism", type=int, default=8)
    args = parser.parse_args()

    endpoints = ModelEndpoints(
        student_model=args.student_model,
        judge_model=args.judge_model,
        worker_model=args.worker_model,
        base_url_env=args.base_url_env,
        judge_base_url_env=args.judge_base_url_env or args.base_url_env,
        api_key_env=args.api_key_env,
        judge_api_key_env=args.judge_api_key_env or args.api_key_env,
        worker_api_base=args.worker_api_base,
        parallelism=args.parallelism,
    )
    prepare_ablation_workspace(
        args.work_dir,
        dataset_path=args.dataset,
        mock_dataset=args.mock_dataset_for_validation,
        validate_recipes=args.validate_recipes,
        use_paradigm_priors=not args.no_paradigm_priors,
        endpoints=endpoints,
    )


if __name__ == "__main__":
    main()
