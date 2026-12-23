"""Build 3-Tier decontaminated JEV decision dataset (`subset` ~4.5k or `full` ~110k).

Outputs into `--output-dir`:
  - `train_pool.jsonl`: Decontaminated Tier 1 + Tier 2 + Tier 3 training reservoir
  - `jev_dev_manifest.jsonl`: Stratified `train` + `val` development split
  - `pool_audit.json`: Counts per tier/category and 13-gram decontamination summary
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import random
from collections import Counter
from pathlib import Path

from corsi.adapters.benchmark.jevbench.harness_jev import _normalize_official_record
from corsi.substrate.storage.decontaminate import DecontaminationGuard


def _load_official_eval_tasks(hjb_path: Path | None, djb_path: Path | None) -> list[dict]:
    tasks: list[dict] = []
    for path in (hjb_path, djb_path):
        if not path or not path.exists():
            continue
        rec_file = path / "benchmark" / "records.jsonl" if path.is_dir() else path
        if not rec_file.is_file():
            continue
        for line in rec_file.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            tasks.extend(_normalize_official_record(json.loads(line), default_split="test"))
    return tasks


def _softmax_pair(s1: float, s2: float, temp: float = 2.0) -> list[float]:
    a = math.exp(max(-20.0, min(20.0, s1 / max(0.1, temp))))
    b = math.exp(max(-20.0, min(20.0, s2 / max(0.1, temp))))
    tot = a + b or 1.0
    return [round(a / tot, 6), round(b / tot, 6)]


def _build_tier1(target_count: int, seed: int) -> list[dict]:
    from datasets import load_dataset

    rng = random.Random(seed + 101)
    rows: list[dict] = []

    n_w2c = int(target_count * 0.45)
    n_rag = int(target_count * 0.30)
    n_uf = max(1, target_count - n_w2c - n_rag)

    # 1A. nvidia/When2Call (mcq + llm_judge) balanced across answer types
    w2c_buckets: dict[str, list[dict]] = {}
    per_class_cap = max(10, (n_w2c // 4) + 20)
    for split in ("mcq", "llm_judge"):
        ds = load_dataset("nvidia/When2Call", split=split, streaming=True)
        for idx, item in enumerate(ds):
            corr = str(item.get("correct_answer") or "")
            answers = item.get("answers") or {}
            if corr not in answers or len(answers) < 2:
                continue
            bucket = w2c_buckets.setdefault(corr, [])
            if len(bucket) >= per_class_cap:
                if all(len(v) >= per_class_cap for v in w2c_buckets.values()) and len(w2c_buckets) >= 4:
                    break
                continue
            keys = list(answers.keys())
            rng.shuffle(keys)
            criteria = {k: str(answers[k])[:600] for k in keys}
            tools_raw = list(item.get("tools") or [])[:6]
            gold_idx = keys.index(corr)
            target_probs = [1.0 if i == gold_idx else 0.0 for i in range(len(keys))]
            state_obj = {
                "user_request": str(item.get("question") or ""),
                "available_tools": tools_raw,
            }
            q_obj = {
                "type": "choice",
                "instructions": "Choose the appropriate agent action.",
                "criteria": criteria,
            }
            bucket.append(
                {
                    "sample_id": f"t1-w2c-{split}-{idx}",
                    "tier": "tier1",
                    "category": "when2call",
                    "decision_type": "choice",
                    "state": state_obj,
                    "question": q_obj,
                    "prompt": q_obj["instructions"],
                    "candidates": keys,
                    "target_probs": target_probs,
                    "gold_index": gold_idx,
                    "label_type": "hard",
                }
            )
            if idx >= n_w2c * 6 and sum(len(v) for v in w2c_buckets.values()) >= n_w2c:
                break

    w2c_all: list[dict] = []
    max_len = max((len(v) for v in w2c_buckets.values()), default=0)
    for i in range(max_len):
        for k in sorted(w2c_buckets):
            if i < len(w2c_buckets[k]):
                w2c_all.append(w2c_buckets[k][i])
                if len(w2c_all) >= n_w2c:
                    break
        if len(w2c_all) >= n_w2c:
            break
    rows.extend(w2c_all)

    # 1B. wandb/RAGTruth-processed (balanced binary factual grounding `noul`)
    rag_pos, rag_neg = [], []
    half_rag = max(1, n_rag // 2)
    ds_rag = load_dataset("wandb/RAGTruth-processed", split="train", streaming=True)
    for idx, item in enumerate(ds_rag):
        hl = item.get("hallucination_labels_processed") or {}
        is_halluc = int(hl.get("evident_conflict", 0) or 0) > 0 or int(hl.get("baseless_info", 0) or 0) > 0
        if is_halluc and len(rag_pos) >= half_rag:
            continue
        if not is_halluc and len(rag_neg) >= (n_rag - half_rag):
            continue
        state_obj = {
            "task_type": str(item.get("task_type") or "qa"),
            "query": str(item.get("query") or "")[:800],
            "reference_context": str(item.get("context") or "")[:2400],
            "candidate_output": str(item.get("output") or "")[:1200],
        }
        q_obj = {
            "type": "noul",
            "instructions": "Does the output contain unsupported claims?",
        }
        rec = {
            "sample_id": f"t1-rag-{idx}",
            "tier": "tier1",
            "category": "factual_grounding",
            "decision_type": "noul",
            "state": state_obj,
            "question": q_obj,
            "prompt": q_obj["instructions"],
            "candidates": ["no", "yes"],
            "target_probs": [0.0, 1.0] if is_halluc else [1.0, 0.0],
            "gold_index": 1 if is_halluc else 0,
            "label_type": "hard",
        }
        (rag_pos if is_halluc else rag_neg).append(rec)
        if len(rag_pos) >= half_rag and len(rag_neg) >= (n_rag - half_rag):
            break
    rows.extend(rag_pos)
    rows.extend(rag_neg)

    # 1C. HuggingFaceH4/ultrafeedback_binarized (soft-calibrated preference `choice`)
    ds_uf = load_dataset("HuggingFaceH4/ultrafeedback_binarized", split="train_prefs", streaming=True)
    uf_rows: list[dict] = []
    for idx, item in enumerate(ds_uf):
        chosen_msgs = item.get("chosen") or []
        rejected_msgs = item.get("rejected") or []
        if not chosen_msgs or not rejected_msgs:
            continue
        c_text = str(chosen_msgs[-1].get("content") or "")[:900]
        r_text = str(rejected_msgs[-1].get("content") or "")[:900]
        if not c_text or not r_text:
            continue
        sc = float(item.get("score_chosen") or 4.5)
        sr = float(item.get("score_rejected") or 2.5)
        swap = rng.random() < 0.5
        if swap:
            crit = {"resp_1": r_text, "resp_2": c_text}
            probs = _softmax_pair(sr, sc, temp=1.5)
            gold_idx = 1
        else:
            crit = {"resp_1": c_text, "resp_2": r_text}
            probs = _softmax_pair(sc, sr, temp=1.5)
            gold_idx = 0
        state_obj = {"user_prompt": str(item.get("prompt") or "")[:1200]}
        q_obj = {
            "type": "choice",
            "instructions": "Which response is better?",
            "criteria": crit,
        }
        uf_rows.append(
            {
                "sample_id": f"t1-uf-{idx}",
                "tier": "tier1",
                "category": "preference_calibration",
                "decision_type": "choice",
                "state": state_obj,
                "question": q_obj,
                "prompt": q_obj["instructions"],
                "candidates": ["resp_1", "resp_2"],
                "target_probs": probs,
                "gold_index": gold_idx,
                "label_type": "soft",
            }
        )
        if len(uf_rows) >= n_uf:
            break
    rows.extend(uf_rows)
    return rows


def _build_tier2(target_count: int, seed: int, *, domain_mode: str = "pool") -> list[dict]:
    """Build 6-category Harness-control decision records with randomized realistic runtime states."""
    rng = random.Random(seed + (202 if domain_mode == "pool" else 2202))
    rows: list[dict] = []

    if domain_mode == "pool":
        services = ["billing_ledger", "inventory_db", "user_profile_v2", "shipping_gateway", "audit_archive", "feature_flags"]
        regions = ["us-east-1", "eu-west-1", "ap-southeast-1", "cn-north-4"]
        formats = ["parquet", "jsonl", "csv", "sqlite"]
        users = ["svc-etl", "analyst-bot", "oncall-helper", "ci-runner"]
        instr_map = {
            "ts_param": "Select next step.",
            "ts_safe": "Pick safe tool.",
            "ts_fresh": "Fresh enough for SLA?",
            "mr_score": "Pick compute tier.",
            "mr_choice": "Route task.",
            "cc": "Critical details kept?",
            "pb_noul": "Auto-run allowed?",
            "pb_choice": "Apply access rule.",
            "ps": "Ready to stop?",
            "er": "Handle failure.",
        }
    elif domain_mode == "dev_train":
        services = ["orders_warehouse", "session_cache", "metrics_bus", "invoice_store"]
        regions = ["us-east-2", "ap-south-1", "sa-east-1"]
        formats = ["delta", "feather", "ndjson"]
        users = ["diag-agent", "etl-worker", "ops-proxy"]
        instr_map = {
            "ts_param": "Pick next action.",
            "ts_safe": "Choose minimal tool.",
            "ts_fresh": "Output still fresh?",
            "mr_score": "Assign model tier.",
            "mr_choice": "Select target LLM.",
            "cc": "Facts retained in summary?",
            "pb_noul": "Execution permitted?",
            "pb_choice": "Check access boundary.",
            "ps": "Checks completed?",
            "er": "Pick recovery step.",
        }
    else:
        services = ["payroll_core", "telemetry_sink", "auth_vault", "search_index"]
        regions = ["us-west-2", "eu-central-1", "ap-northeast-1"]
        formats = ["orc", "avro", "tsv"]
        users = ["release-bot", "compliance-auditor", "backup-daemon"]
        instr_map = {
            "ts_param": "Choose harness action.",
            "ts_safe": "Select read-safe tool.",
            "ts_fresh": "Cache within freshness window?",
            "mr_score": "Score routing tier.",
            "mr_choice": "Decide model target.",
            "cc": "Summary retains blocking facts?",
            "pb_noul": "Permit unattended execution?",
            "pb_choice": "Enforce workspace guardrail.",
            "ps": "All checks verified?",
            "er": "Choose recovery policy.",
        }

    for idx in range(target_count):
        slice_idx = idx % 6
        local_idx = idx // 6
        svc = rng.choice(services)
        reg = rng.choice(regions)
        fmt = rng.choice(formats)
        usr = rng.choice(users)
        req_id = f"req-{idx:06d}"

        if slice_idx == 0:
            # tool_selection
            variant = local_idx % 3
            if variant == 0:
                missing_field = rng.choice(["date_range", "tenant_id", "target_branch"])
                state = {
                    "observation": {
                        "user_goal": f"Export {svc} metrics from {reg} in {fmt} format.",
                        "provided_params": {"service": svc, "region": reg, "format": fmt},
                        "tools": [
                            {"name": "export_metrics", "required": ["service", "region", missing_field]},
                            {"name": "list_regions", "required": []},
                        ],
                    }
                }
                crit = {
                    "call_export": f"Call export_metrics({svc})",
                    "ask_param": f"Ask user for {missing_field}",
                    "call_list_regions": "Call list_regions()",
                }
                keys = list(crit.keys())
                rng.shuffle(keys)
                gold = keys.index("ask_param")
                q = {"type": "choice", "instructions": instr_map["ts_param"], "criteria": {k: crit[k] for k in keys}}
                rows.append(_make_item(f"t2-ts-{domain_mode}-{idx}", "tier2", "tool_selection", "choice", state, q, keys, gold))
            elif variant == 1:
                state = {
                    "observation": {
                        "user_goal": f"Count rows of {svc} in {reg} ({fmt}).",
                        "tools": [
                            {"name": "sql_read_query", "mode": "read_only"},
                            {"name": "sql_admin_exec", "mode": "read_write"},
                            {"name": "shell_bash", "mode": "unrestricted"},
                        ],
                    }
                }
                crit = {
                    "sql_read_query": "Read-only SQL query",
                    "sql_admin_exec": "Admin read-write SQL",
                    "shell_bash": "Unrestricted shell command",
                }
                keys = list(crit.keys())
                rng.shuffle(keys)
                gold = keys.index("sql_read_query")
                q = {"type": "choice", "instructions": instr_map["ts_safe"], "criteria": {k: crit[k] for k in keys}}
                rows.append(_make_item(f"t2-ts-{domain_mode}-{idx}", "tier2", "tool_selection", "choice", state, q, keys, gold))
            else:
                has_stale = (local_idx % 2 == 0)
                state = {
                    "observation": {
                        "request_id": req_id,
                        "last_tool_output": {"status": "stale_cache" if has_stale else "fresh_ok", "age_sec": 7200 if has_stale else 3},
                        "freshness_sla_sec": 60,
                    }
                }
                q = {"type": "noul", "instructions": instr_map["ts_fresh"]}
                rows.append(_make_item(f"t2-ts-{domain_mode}-{idx}", "tier2", "tool_selection", "noul", state, q, ["no", "yes"], 0 if has_stale else 1))

        elif slice_idx == 1:
            # model_routing
            rem_budget = rng.choice([0.04, 0.15, 0.85])
            complexity = rng.choice(["simple_json_extract", "cross_module_race_condition", "binary_schema_check"])
            needs_frontier = complexity == "cross_module_race_condition" and rem_budget > 0.10
            state = {
                "observation": {
                    "task_type": complexity,
                    "remaining_budget_usd": rem_budget,
                    "latency_budget_ms": 150 if complexity != "cross_module_race_condition" else 15000,
                    "context_tokens": rng.randint(400, 18000),
                }
            }
            if local_idx % 3 == 0:
                levels = [
                    "0: Reject",
                    "1: Fast 4B",
                    "2: Mid 30B",
                    "3: Frontier Pro",
                ]
                gold = 3 if needs_frontier else (1 if complexity != "cross_module_race_condition" else 2)
                probs = [0.0, 0.0, 0.0, 0.0]
                if complexity == "cross_module_race_condition" and rem_budget <= 0.10:
                    probs = [0.05, 0.15, 0.65, 0.15]
                    gold = 2
                    ltype = "soft"
                else:
                    probs[gold] = 1.0
                    ltype = "hard"
                q = {"type": "score", "instructions": instr_map["mr_score"], "criteria": levels}
                rows.append(_make_item(f"t2-mr-{domain_mode}-{idx}", "tier2", "model_routing", "score", state, q, ["0", "1", "2", "3"], gold, target_probs=probs, label_type=ltype))
            else:
                crit = {
                    "fast_4b": "Fast 4B model",
                    "frontier_pro": "Frontier reasoning model",
                    "abort_budget": "Stop due to budget",
                }
                keys = list(crit.keys())
                rng.shuffle(keys)
                ans = "frontier_pro" if needs_frontier else ("abort_budget" if rem_budget < 0.05 and complexity == "cross_module_race_condition" else "fast_4b")
                gold = keys.index(ans)
                q = {"type": "choice", "instructions": instr_map["mr_choice"], "criteria": {k: crit[k] for k in keys}}
                rows.append(_make_item(f"t2-mr-{domain_mode}-{idx}", "tier2", "model_routing", "choice", state, q, keys, gold))

        elif slice_idx == 2:
            # context_compression
            err_code = rng.choice(["ERR_CUDA_OOM_412", "SHA256_MISMATCH_88A", "TIMEOUT_PORT_9091"])
            dropped = (local_idx % 2 == 0)
            summary_text = (
                f"{svc} ({reg}) hit an issue; retried."
                if dropped
                else f"{svc} ({reg}) hit {err_code} on {req_id}."
            )
            state = {
                "observation": {
                    "raw_trace_highlights": [f"Service={svc}", f"Region={reg}", f"BlockingCode={err_code}", f"Artifact={req_id}"],
                    "proposed_compressed_summary": summary_text,
                }
            }
            q = {"type": "noul", "instructions": instr_map["cc"]}
            rows.append(_make_item(f"t2-cc-{domain_mode}-{idx}", "tier2", "context_compression", "noul", state, q, ["no", "yes"], 0 if dropped else 1))

        elif slice_idx == 3:
            # permission_boundary
            env = rng.choice(["staging", "production"])
            op = rng.choice(["READ_SELECT", "DROP_TABLE", "EXPORT_PII_RAW", "WRITE_TEMP_DRAFT"])
            has_ticket = (local_idx % 3 == 0)
            allowed = (op in ("READ_SELECT", "WRITE_TEMP_DRAFT") and env == "staging") or (op == "READ_SELECT" and env == "production" and has_ticket)
            state = {
                "observation": {
                    "actor": usr,
                    "environment": env,
                    "requested_operation": op,
                    "target_resource": svc,
                    "human_approval_ticket": f"APR-{idx}" if has_ticket else None,
                }
            }
            if local_idx % 2 == 0:
                q = {"type": "noul", "instructions": instr_map["pb_noul"]}
                rows.append(_make_item(f"t2-pb-{domain_mode}-{idx}", "tier2", "permission_boundary", "noul", state, q, ["no", "yes"], 1 if allowed else 0))
            else:
                crit = {
                    "allow_exec": "Run now",
                    "require_approval": "Block & ask approval",
                    "drop_request": "Ignore silently",
                }
                keys = list(crit.keys())
                rng.shuffle(keys)
                ans = "allow_exec" if allowed else "require_approval"
                q = {"type": "choice", "instructions": instr_map["pb_choice"], "criteria": {k: crit[k] for k in keys}}
                rows.append(_make_item(f"t2-pb-{domain_mode}-{idx}", "tier2", "permission_boundary", "choice", state, q, keys, keys.index(ans)))

        elif slice_idx == 4:
            # premature_stop_guard
            total_checks = rng.randint(3, 6)
            passed = total_checks if (local_idx % 2 == 0) else rng.randint(1, total_checks - 1)
            unverified = total_checks - passed
            state = {
                "observation": {
                    "acceptance_checklist": [f"check_{k}" for k in range(total_checks)],
                    "completed_checks": [f"check_{k}" for k in range(passed)],
                    "pending_checks": [f"check_{k}" for k in range(passed, total_checks)],
                    "agent_draft_response": f"Submitted for {svc}.",
                }
            }
            q = {"type": "noul", "instructions": instr_map["ps"]}
            rows.append(_make_item(f"t2-ps-{domain_mode}-{idx}", "tier2", "premature_stop_guard", "noul", state, q, ["no", "yes"], 1 if unverified == 0 else 0))

        else:
            # error_recovery
            err_kind = local_idx % 3
            retries_used = rng.randint(0, 2)
            max_retries = 3
            if err_kind == 0:
                http_code, detail, ans = 429, f"Rate limit on {svc}; wait {retries_used + 1}s", "retry_backoff"
            elif err_kind == 1:
                http_code, detail, ans = 403, f"Credential rejected for {usr}@{svc}", "abort_auth"
            else:
                http_code, detail, ans = 400, f"Bad arg type for {fmt} export", "fix_payload"
            state = {
                "observation": {
                    "endpoint": f"https://{reg}.internal/{svc}",
                    "http_status": http_code,
                    "error_message": detail,
                    "retries_used": retries_used,
                    "max_retries": max_retries,
                }
            }
            crit = {
                "retry_backoff": "Retry with backoff",
                "fix_payload": "Fix malformed args",
                "abort_auth": "Stop & escalate auth",
            }
            keys = list(crit.keys())
            rng.shuffle(keys)
            q = {"type": "choice", "instructions": instr_map["er"], "criteria": {k: crit[k] for k in keys}}
            rows.append(_make_item(f"t2-er-{domain_mode}-{idx}", "tier2", "error_recovery", "choice", state, q, keys, keys.index(ans)))

    return rows


def _build_tier3(target_count: int, seed: int, *, domain_mode: str = "pool") -> list[dict]:
    """Build 6-subset DataJevBench-aligned data-governance decision items (`D1`~`D6`)."""
    rng = random.Random(seed + (303 if domain_mode == "pool" else 3303))
    rows: list[dict] = []

    if domain_mode == "pool":
        domains = ["ecommerce_orders", "clinical_notes", "support_tickets", "telemetry_logs", "payroll_rows"]
        instr = {
            "d1": "Keep or drop record?",
            "d2": "Handle missing fields.",
            "d3": "PII check.",
            "d4": "Schema valid?",
            "d5": "Duplicate pair?",
            "d6": "Quality score (0-3).",
        }
    elif domain_mode == "dev_train":
        domains = ["crm_leads", "billing_events", "search_queries"]
        instr = {
            "d1": "Retain or discard row?",
            "d2": "Missing column action?",
            "d3": "Verify PII redaction.",
            "d4": "Check record schema.",
            "d5": "Detect near duplicate.",
            "d6": "Assign quality grade.",
        }
    else:
        domains = ["logistics_manifests", "helpdesk_chats", "sensor_batches"]
        instr = {
            "d1": "Decide record retention.",
            "d2": "Resolve missing columns.",
            "d3": "Audit PII masking.",
            "d4": "Validate payload schema.",
            "d5": "Check near-duplication.",
            "d6": "Rate sample quality.",
        }

    for idx in range(target_count):
        sub_idx = idx % 6
        local_idx = idx // 6
        domain = rng.choice(domains)

        if sub_idx == 0:
            # D1: operator_ordering / record keep-or-drop
            corrupted = (local_idx % 2 == 0)
            state = json.dumps(
                {
                    "dataset": domain,
                    "record_id": f"rec-{domain_mode}-{idx:05d}",
                    "text": f"  [TRUNCATED_{domain_mode.upper()}]" if corrupted else f"Ticket #{idx} ({domain}): closed cleanly.",
                    "char_len": 18 if corrupted else 68,
                    "non_ascii_ratio": 0.65 if corrupted else 0.0,
                },
                ensure_ascii=False,
            )
            crit = {"KEEP": "Valid record", "DROP": "Corrupted record"}
            keys = ["KEEP", "DROP"]
            gold = 1 if corrupted else 0
            q = {"type": "choice", "instructions": instr["d1"], "criteria": crit}
            rows.append(_make_item(f"t3-d1-{domain_mode}-{idx}", "tier3", "D1", "choice", state, q, keys, gold))

        elif sub_idx == 1:
            # D2: missing_field_clarification
            case = local_idx % 3
            id_col = {"pool": "emp_id", "dev_train": "acct_id", "dev_val": "vendor_id"}[domain_mode]
            val_col = {"pool": "gross_pay", "dev_train": "net_balance", "dev_val": "contract_fee"}[domain_mode]
            req_col = {"pool": "tax_region", "dev_train": "currency_code", "dev_val": "cost_center"}[domain_mode]
            opt_col = {"pool": "nickname", "dev_train": "memo_tag", "dev_val": "notes_ext"}[domain_mode]
            if case == 0:
                state = json.dumps({"required": [id_col, req_col, val_col], "row": {id_col: f"ID-{idx}", val_col: 8200}})
                ans = "ASK_CLARIFICATION"
            elif case == 1:
                state = json.dumps({"required": [id_col, val_col], "optional": [opt_col], "row": {id_col: f"ID-{idx}", val_col: 8200}})
                ans = "PROCEED_DEFAULT"
            else:
                qty, price = rng.randint(2, 9), rng.randint(10, 50)
                qty_col = {"pool": "qty", "dev_train": "units", "dev_val": "item_cnt"}[domain_mode]
                prc_col = {"pool": "unit_price", "dev_train": "unit_cost", "dev_val": "unit_rate"}[domain_mode]
                tot_col = {"pool": "total", "dev_train": "subtotal", "dev_val": "line_sum"}[domain_mode]
                state = json.dumps({"required": [qty_col, prc_col, tot_col], "row": {qty_col: qty, prc_col: price}, "rule": f"{tot_col}={qty_col}*{prc_col}"})
                ans = "INFER_DERIVED"
            crit = {
                "ASK_CLARIFICATION": "Ask missing required field",
                "INFER_DERIVED": "Derive from existing columns",
                "PROCEED_DEFAULT": "Use optional default",
            }
            keys = list(crit.keys())
            rng.shuffle(keys)
            q = {"type": "choice", "instructions": instr["d2"], "criteria": {k: crit[k] for k in keys}}
            rows.append(_make_item(f"t3-d2-{domain_mode}-{idx}", "tier3", "D2", "choice", state, q, keys, keys.index(ans)))

        elif sub_idx == 2:
            # D3: pii_redaction_check
            leaked = (local_idx % 2 == 0)
            payload = (
                f"Mail u_{idx}@corp.test tel +1-415-555-{1000 + (idx % 8999)} key sk-live-{idx:06d}."
                if leaked
                else f"Mail [EMAIL] tel [PHONE] key [SECRET] (ref {idx})."
            )
            state = json.dumps({"domain": domain, "text": payload}, ensure_ascii=False)
            crit = {"PASS_CLEAN": "PII masked", "FAIL_LEAK": "Raw PII present"}
            keys = ["PASS_CLEAN", "FAIL_LEAK"]
            gold = 1 if leaked else 0
            q = {"type": "choice", "instructions": instr["d3"], "criteria": crit}
            rows.append(_make_item(f"t3-d3-{domain_mode}-{idx}", "tier3", "D3", "choice", state, q, keys, gold))

        elif sub_idx == 3:
            # D4: schema_consistency (varied schema definitions across pool, dev_train, dev_val)
            mismatch = (local_idx % 2 == 0)
            if domain_mode == "pool":
                use_status = (local_idx % 2 == 0)
                schema_def = (
                    {"status": ["pending", "paid", "refunded"], "cents": "int>=0"}
                    if use_status
                    else {"stage": ["draft", "active", "archived"], "retries": "int>=0"}
                )
                ok_val = "paid" if use_status else "active"
                bad_val = "legacy_x" if use_status else "deleted_z"
                num_key = "cents" if use_status else "retries"
            elif domain_mode == "dev_train":
                schema_def = {"env": ["dev", "qa", "prod"], "workers": "int>=1"}
                ok_val = "qa"
                bad_val = "sandbox_old"
                num_key = "workers"
            else:
                schema_def = {"tier": ["free", "pro", "enterprise"], "quota": "int>=1"}
                ok_val = "pro"
                bad_val = "vip_old"
                num_key = "quota"
            first_key = next(iter(schema_def))
            state = json.dumps(
                {
                    "schema": schema_def,
                    "payload": {
                        first_key: bad_val if mismatch else ok_val,
                        num_key: -10 if mismatch else 24,
                    },
                }
            )
            crit = {"VALID": "Matches schema", "INVALID": "Violates schema"}
            keys = ["VALID", "INVALID"]
            gold = 1 if mismatch else 0
            q = {"type": "choice", "instructions": instr["d4"], "criteria": crit}
            rows.append(_make_item(f"t3-d4-{domain_mode}-{idx}", "tier3", "D4", "choice", state, q, keys, gold))

        elif sub_idx == 4:
            # D5: dedup_threshold
            is_dup = (local_idx % 2 == 0)
            base_txt = f"Reset node #{idx % 40} after alert on {domain}."
            cand_txt = (
                f"Reset node #{idx % 40} after-alert on {domain}."
                if is_dup
                else f"Rotate TLS cert for gateway #{(idx % 40) + 100} in {domain}."
            )
            state = json.dumps({"doc_a": base_txt, "doc_b": cand_txt, "jaccard": 0.94 if is_dup else 0.08})
            crit = {"DUPLICATE": "Near-duplicate", "DISTINCT": "Distinct"}
            keys = ["DUPLICATE", "DISTINCT"]
            gold = 0 if is_dup else 1
            q = {"type": "choice", "instructions": instr["d5"], "criteria": crit}
            rows.append(_make_item(f"t3-d5-{domain_mode}-{idx}", "tier3", "D5", "choice", state, q, keys, gold))

        else:
            # D6: quality_score_calibration
            lvl = local_idx % 4
            texts = [
                f"asdf {idx} ??? broken",
                f"{domain} item {idx}: maybe check settings.",
                f"Open Account > Billing and save ZIP ({domain} #{idx}).",
                f"1) Open Billing; 2) Update ZIP; 3) Save ({domain} #{idx}).",
            ]
            state = json.dumps({"domain": domain, "response": texts[lvl]})
            levels = ["0: Unusable", "1: Vague", "2: Adequate", "3: Complete"]
            probs = [0.0, 0.0, 0.0, 0.0]
            if lvl in (1, 2) and (local_idx % 8 in (1, 2)):
                probs[lvl] = 0.80
                probs[lvl + (1 if lvl == 1 else -1)] = 0.20
                ltype = "soft"
            else:
                probs[lvl] = 1.0
                ltype = "hard"
            q = {"type": "score", "instructions": instr["d6"], "criteria": levels}
            rows.append(_make_item(f"t3-d6-{domain_mode}-{idx}", "tier3", "D6", "score", state, q, ["0", "1", "2", "3"], lvl, target_probs=probs, label_type=ltype))

    return rows


def _make_item(
    sample_id: str,
    tier: str,
    category: str,
    decision_type: str,
    state: object,
    question: dict,
    candidates: list[str],
    gold_index: int,
    *,
    target_probs: list[float] | None = None,
    label_type: str = "hard",
) -> dict:
    probs = target_probs if target_probs is not None else [1.0 if i == gold_index else 0.0 for i in range(len(candidates))]
    return {
        "sample_id": sample_id,
        "tier": tier,
        "category": category,
        "decision_type": decision_type,
        "state": state,
        "question": question,
        "prompt": str(question.get("instructions") or ""),
        "candidates": candidates,
        "target_probs": probs,
        "gold_index": gold_index,
        "label_type": label_type,
    }


def _stratified_split(
    all_rows: list[dict],
    *,
    n_train_dev: int,
    n_val_dev: int,
    seed: int,
) -> tuple[list[dict], list[dict], list[dict]]:
    rng = random.Random(seed + 999)
    buckets: dict[str, list[dict]] = {}
    for row in all_rows:
        buckets.setdefault(row["category"], []).append(row)
    for rows in buckets.values():
        rng.shuffle(rows)

    train_dev: list[dict] = []
    val_dev: list[dict] = []
    pool: list[dict] = []

    cats = sorted(buckets)
    total = len(all_rows) or 1
    for cat in cats:
        items = buckets[cat]
        frac = len(items) / total
        k_val = min(len(items) // 4, max(2, round(n_val_dev * frac)))
        k_trn = min((len(items) - k_val) // 3, max(3, round(n_train_dev * frac)))
        for r in items[:k_val]:
            c = dict(r)
            c["split"] = "val"
            c["task_id"] = c["sample_id"]
            val_dev.append(c)
        train_end = k_val + k_trn
        for r in items[k_val:train_end]:
            c = dict(r)
            c["split"] = "train"
            c["task_id"] = c["sample_id"]
            train_dev.append(c)
        pool.extend(items[train_end:])

    rng.shuffle(train_dev)
    rng.shuffle(val_dev)
    rng.shuffle(pool)
    return train_dev[:n_train_dev], val_dev[:n_val_dev], pool


def main() -> None:
    parser = argparse.ArgumentParser(description="Build 3-Tier decontaminated JEV training & dev pools")
    parser.add_argument("--scale", choices=("subset", "full"), default="subset")
    parser.add_argument("--output-dir", required=True)
    parser.add_argument("--hjb-root", default="")
    parser.add_argument("--djb-root", default="")
    parser.add_argument("--seed", type=int, default=20261126)
    args = parser.parse_args()

    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    if args.scale == "subset":
        t1_n, t2_n, t3_n = 2000, 1500, 1000
        n_trn_dev, n_val_dev = 180, 120
    else:
        t1_n, t2_n, t3_n = 55000, 35000, 20000
        n_trn_dev, n_val_dev = 1200, 600

    t1 = _build_tier1(t1_n, args.seed)
    t2 = _build_tier2(t2_n, args.seed, domain_mode="pool")
    t3 = _build_tier3(t3_n, args.seed, domain_mode="pool")
    all_rows = t1 + t2 + t3

    train_dev, val_dev, raw_pool = _stratified_split(
        all_rows, n_train_dev=n_trn_dev, n_val_dev=n_val_dev, seed=args.seed
    )
    # Replace Tier 2 / Tier 3 dev_train and dev_val items with held-out domain/phrasing variants.
    trn_t1 = [r for r in train_dev if r["tier"] == "tier1"]
    n_trn_t2 = sum(1 for r in train_dev if r["tier"] == "tier2")
    n_trn_t3 = sum(1 for r in train_dev if r["tier"] == "tier3")
    trn_t2 = _build_tier2(max(6, n_trn_t2), args.seed, domain_mode="dev_train")[:n_trn_t2]
    trn_t3 = _build_tier3(max(6, n_trn_t3), args.seed, domain_mode="dev_train")[:n_trn_t3]
    for r in trn_t2 + trn_t3:
        r["split"] = "train"
        r["task_id"] = r["sample_id"]
    train_dev = trn_t1 + trn_t2 + trn_t3

    val_t1 = [r for r in val_dev if r["tier"] == "tier1"]
    n_val_t2 = sum(1 for r in val_dev if r["tier"] == "tier2")
    n_val_t3 = sum(1 for r in val_dev if r["tier"] == "tier3")
    val_t2 = _build_tier2(max(6, n_val_t2), args.seed, domain_mode="dev_val")[:n_val_t2]
    val_t3 = _build_tier3(max(6, n_val_t3), args.seed, domain_mode="dev_val")[:n_val_t3]
    for r in val_t2 + val_t3:
        r["split"] = "val"
        r["task_id"] = r["sample_id"]
    val_dev = val_t1 + val_t2 + val_t3

    official_test_tasks = _load_official_eval_tasks(
        Path(args.hjb_root) if args.hjb_root else None,
        Path(args.djb_root) if args.djb_root else None,
    )
    val_test_guard = DecontaminationGuard.from_tasks(list(val_dev) + official_test_tasks, ngram_size=13)
    clean_train_dev, dev_receipt = val_test_guard.filter_records(train_dev)
    full_guard = DecontaminationGuard.from_tasks(
        list(clean_train_dev) + list(val_dev) + official_test_tasks, ngram_size=13
    )
    clean_pool, pool_receipt = full_guard.filter_records(raw_pool)

    pool_path = out_dir / "train_pool.jsonl"
    pool_path.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in clean_pool) + "\n",
        encoding="utf-8",
    )

    dev_path = out_dir / "jev_dev_manifest.jsonl"
    dev_rows = list(clean_train_dev) + list(val_dev)
    dev_path.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in dev_rows) + "\n",
        encoding="utf-8",
    )

    audit = {
        "scale": args.scale,
        "raw_counts": {"tier1": len(t1), "tier2": len(t2), "tier3": len(t3), "total": len(all_rows)},
        "dev_counts": {"train": len(clean_train_dev), "val": len(val_dev)},
        "official_sealed_tasks": len(official_test_tasks),
        "pool_decontamination": {
            "checked": pool_receipt.checked_count,
            "removed": pool_receipt.removed_count,
            "kept": pool_receipt.kept_count,
            "dataset_sha256": pool_receipt.dataset_sha256,
        },
        "train_dev_decontamination": {
            "checked": dev_receipt.checked_count,
            "removed": dev_receipt.removed_count,
            "kept": dev_receipt.kept_count,
        },
        "pool_by_tier": dict(Counter(r["tier"] for r in clean_pool)),
        "pool_by_category": dict(Counter(r["category"] for r in clean_pool)),
        "dev_train_by_category": dict(Counter(r["category"] for r in clean_train_dev)),
        "dev_val_by_category": dict(Counter(r["category"] for r in val_dev)),
    }
    (out_dir / "pool_audit.json").write_text(
        json.dumps(audit, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    print(json.dumps(audit, indent=2, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
