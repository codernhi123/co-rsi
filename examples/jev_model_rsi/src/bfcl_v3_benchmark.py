"""BFCL-v3 Multi-Turn Stateful Tool-Calling Benchmark for Hybrid H <-> M Co-Evolution.

Materializes a stateful multi-domain CLI environment (`$CORSI_CORPUS_DIR/bfcl_cli.py`)
backed by the official Berkeley Function Calling Leaderboard (BFCL-v3 `multi_turn_base`)
simulators (`GorillaFileSystem`, `TradingBot`, `TravelAPI`, `VehicleControlAPI`,
`MessageAPI`, `TwitterAPI`, `TicketAPI`, `MathAPI`).

Every task requires multi-step stateful execution across 3-5 user turns via `shell`
(`before_tool`, `after_tool`, `before_final` JEV hooks) and is graded by running both
ground-truth and predicted call sequences on fresh isolated simulator instances,
comparing final serialized object state and executed function multisets.
"""

from __future__ import annotations

import ast
import hashlib
import inspect
import json
import os
import random
import re
import sys
import urllib.request
from collections import Counter
from pathlib import Path
from typing import Any

from examples.jev_model_rsi.src.offline_searchqa import OfflineSearchQABenchmark
from corsi.adapters.benchmark.pinned_data import digest, encode
from corsi.contracts.benchmark import accuracy, observed_tokens
from corsi.substrate.configuration import fields, text
from corsi.substrate.json_io import load_json_strict

_ANSWER_TAG_RE = re.compile(r"<answer>(.*?)</answer>", re.I | re.S)

_HF_BASE = (
    "https://huggingface.co/datasets/gorilla-llm/"
    "Berkeley-Function-Calling-Leaderboard/raw/main"
)
_GH_SRC_BASE = (
    "https://raw.githubusercontent.com/ShishirPatil/gorilla/main/"
    "berkeley-function-call-leaderboard/bfcl_eval/eval_checker/"
    "multi_turn_eval/func_source_code"
)

_CLASS_INFO: dict[str, tuple[str, str, str]] = {
    "GorillaFileSystem": ("gorilla_file_system", "GorillaFileSystem", "gorilla_file_system.json"),
    "MathAPI": ("math_api", "MathAPI", "math_api.json"),
    "MessageAPI": ("message_api", "MessageAPI", "message_api.json"),
    "TwitterAPI": ("posting_api", "TwitterAPI", "posting_api.json"),
    "TicketAPI": ("ticket_api", "TicketAPI", "ticket_api.json"),
    "TradingBot": ("trading_bot", "TradingBot", "trading_bot.json"),
    "TravelAPI": ("travel_booking", "TravelAPI", "travel_booking.json"),
    "VehicleControlAPI": ("vehicle_control", "VehicleControlAPI", "vehicle_control.json"),
}
_EXTRA_SRC_FILES = ("long_context.py",)


def _download_if_missing(url: str, dest: Path, *, offline: bool) -> Path:
    if dest.is_file() and dest.stat().st_size > 0:
        return dest
    if offline:
        raise FileNotFoundError(f"Offline mode enabled and cached file missing: {dest}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    req = urllib.request.Request(url, headers={"User-Agent": "CO-RSI/1.0"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        data = resp.read()
    dest.write_bytes(data)
    return dest


def _extract_answer_text(raw: str) -> str:
    tags = _ANSWER_TAG_RE.findall(raw or "")
    if tags:
        return tags[-1].strip()
    return (raw or "").strip()


def _parse_call_list(raw_answer: str) -> list[str] | None:
    """Parse `<answer>` JSON into a flat list of call strings, or None if invalid."""
    body = _extract_answer_text(raw_answer)
    if not body:
        return None
    # Strip optional markdown code fences if emitted inside <answer>
    fence = re.match(r"^```(?:json)?\s*(.*?)\s*```$", body, re.S)
    if fence:
        body = fence.group(1).strip()
    try:
        parsed = json.loads(body)
    except (ValueError, TypeError):
        # Try locating outermost JSON array in the text
        start = body.find("[")
        end = body.rfind("]")
        if start < 0 or end <= start:
            return None
        try:
            stop = end + 1
            parsed = json.loads(body[start:stop])
        except (ValueError, TypeError):
            return None

    if isinstance(parsed, dict) and "calls" in parsed:
        parsed = parsed["calls"]
    if not isinstance(parsed, list):
        return None

    flat: list[str] = []
    for item in parsed:
        if isinstance(item, str) and item.strip():
            flat.append(item.strip())
        elif isinstance(item, list):
            for sub in item:
                if isinstance(sub, str) and sub.strip():
                    flat.append(sub.strip())
                elif sub is not None:
                    return None
        elif item is not None:
            return None
    return flat


def _parse_single_call(call_str: str) -> tuple[str | None, str, list[Any], dict[str, Any]]:
    """Safely parse `func(a=1, b='x')` or `Cls.func(...)` via `ast.parse`."""
    node = ast.parse(call_str.strip(), mode="eval").body
    if not isinstance(node, ast.Call):
        raise ValueError(f"Not a function call expression: {call_str!r}")
    cls_hint: str | None = None
    if isinstance(node.func, ast.Name):
        fn_name = node.func.id
    elif isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name):
        cls_hint = node.func.value.id
        fn_name = node.func.attr
    else:
        raise ValueError(f"Unsupported callable target in: {call_str!r}")
    args = [ast.literal_eval(arg) for arg in node.args]
    kwargs = {kw.arg: ast.literal_eval(kw.value) for kw in node.keywords if kw.arg is not None}
    return cls_hint, fn_name, args, kwargs


def _normalize_state_value(obj: Any, *, seen: set[int] | None = None) -> Any:
    if seen is None:
        seen = set()
    if obj is None or isinstance(obj, (bool, int, float, str)):
        return obj
    if isinstance(obj, (list, tuple)):
        return [_normalize_state_value(x, seen=seen) for x in obj]
    if isinstance(obj, set):
        return sorted(_normalize_state_value(x, seen=seen) for x in obj)
    if isinstance(obj, dict):
        return {
            str(k): _normalize_state_value(v, seen=seen)
            for k, v in sorted(obj.items(), key=lambda kv: str(kv[0]))
        }
    oid = id(obj)
    if oid in seen:
        return "<cycle>"
    seen.add(oid)
    try:
        if hasattr(obj, "__dict__"):
            out: dict[str, Any] = {}
            for k, v in sorted(vars(obj).items()):
                if k.startswith("_") or k in ("parent", "long_context"):
                    continue
                out[k] = _normalize_state_value(v, seen=seen)
            return out
        return repr(obj)
    finally:
        seen.remove(oid)


def _instantiate_env(
    *,
    env_dir: Path | None,
    involved_classes: list[str],
    initial_config: dict[str, Any],
) -> dict[str, Any]:
    random.seed(42)
    instances: dict[str, Any] = {}

    if env_dir is None:
        raise ValueError("env_dir is required")
    env_str = str(env_dir.resolve())
    if env_str not in sys.path:
        sys.path.insert(0, env_str)

    import importlib

    for cls_name in involved_classes:
        if cls_name not in _CLASS_INFO:
            raise ValueError(f"Unsupported BFCL class: {cls_name}")
        mod_name, attr_name, _ = _CLASS_INFO[cls_name]
        mod = importlib.import_module(
            f"bfcl_eval.eval_checker.multi_turn_eval.func_source_code.{mod_name}"
        )
        cls_obj = getattr(mod, attr_name)
        inst = cls_obj()
        cfg = initial_config.get(cls_name) or {}
        if hasattr(inst, "_load_scenario"):
            sig = inspect.signature(inst._load_scenario)
            if "long_context" in sig.parameters:
                inst._load_scenario(cfg, long_context=False)
            else:
                inst._load_scenario(cfg)
        instances[cls_name] = inst
    return instances


def execute_bfcl_sequence(
    *,
    env_dir: Path | None,
    involved_classes: list[str],
    initial_config: dict[str, Any],
    calls: list[str],
) -> dict[str, Any]:
    """Execute a sequence of BFCL call strings on a fresh isolated state."""
    instances = _instantiate_env(
        env_dir=env_dir,
        involved_classes=involved_classes,
        initial_config=initial_config,
    )
    executed_funcs: list[str] = []
    outputs: list[dict[str, Any]] = []
    all_ok = True

    for call_str in calls:
        try:
            cls_hint, fn_name, args, kwargs = _parse_single_call(call_str)
        except Exception as exc:
            all_ok = False
            outputs.append({"call": call_str, "ok": False, "error": f"parse_error: {exc}"})
            continue

        if cls_hint and cls_hint in instances:
            cands = [instances[cls_hint]]
        else:
            cands = list(instances.values())

        target_fn = None
        for inst in cands:
            cand = getattr(inst, fn_name, None)
            if callable(cand) and not fn_name.startswith("_"):
                target_fn = cand
                break

        if target_fn is None:
            all_ok = False
            outputs.append({"call": call_str, "ok": False, "error": f"unknown_function: {fn_name}"})
            continue

        try:
            res = target_fn(*args, **kwargs)
            is_err_dict = isinstance(res, dict) and isinstance(res.get("error"), str) and bool(res["error"])
            if is_err_dict:
                all_ok = False
            executed_funcs.append(fn_name)
            outputs.append({"call": call_str, "ok": not is_err_dict, "result": res})
        except Exception as exc:
            all_ok = False
            outputs.append({"call": call_str, "ok": False, "error": f"{type(exc).__name__}: {exc}"})

    state = {
        cls_name: _normalize_state_value(inst)
        for cls_name, inst in sorted(instances.items())
    }
    return {
        "all_ok": all_ok,
        "executed_funcs": executed_funcs,
        "outputs": outputs,
        "state": state,
    }


def _flatten_state_pairs(state: Any, prefix: str = "") -> set[tuple[str, str]]:
    pairs: set[tuple[str, str]] = set()
    if isinstance(state, dict):
        if not state and prefix:
            pairs.add((prefix, "{}"))
            return pairs
        for k, v in state.items():
            sub = f"{prefix}.{k}" if prefix else str(k)
            if isinstance(v, dict):
                pairs.update(_flatten_state_pairs(v, sub))
            else:
                pairs.add((sub, json.dumps(v, sort_keys=True, ensure_ascii=False)))
    else:
        pairs.add((prefix or "$", json.dumps(state, sort_keys=True, ensure_ascii=False)))
    return pairs


def _multiset_f1(pred: list[str], gold: list[str]) -> tuple[float, float]:
    """Return (f1, recall) over multisets of function names."""
    if not gold and not pred:
        return 1.0, 1.0
    if not gold or not pred:
        return 0.0, 0.0
    pc = Counter(pred)
    gc = Counter(gold)
    overlap = sum((pc & gc).values())
    prec = overlap / sum(pc.values())
    rec = overlap / sum(gc.values())
    f1 = (2 * prec * rec / (prec + rec)) if (prec + rec) > 0 else 0.0
    return f1, rec


class BfclV3MultiTurnBenchmark(OfflineSearchQABenchmark):
    """Stateful multi-turn BFCL-v3 tool-calling benchmark."""

    dataset = "bfcl_v3_multi_turn"
    scoring = "bfcl_v3_state_exec"
    grading_modes = (scoring,)
    grader_id = "bfcl-v3-multi-turn:state-exec:v1"
    metrics = {key: accuracy(key) for key in ("correct", "exact_match", "f1")}
    metrics["tokens"] = observed_tokens()
    failure_scores = {key: 0 for key in metrics}

    @classmethod
    def resolve_config(cls, config, *, base_dir):
        result = fields(config, {}, required=("manifest",))
        text(result["manifest"], "manifest")
        path = Path(result["manifest"])
        result["manifest"] = str((path if path.is_absolute() else Path(base_dir) / path).resolve())
        return result

    @classmethod
    def input_resources(cls, config):
        return [dict(field="manifest", path=config["manifest"], kind="file")]

    @classmethod
    def prepare(cls, config, context):
        manifest_path = Path(config["manifest"]).resolve()
        manifest = load_json_strict(manifest_path.read_bytes())
        if (
            not isinstance(manifest, dict)
            or manifest.get("schema_version") != 1
            or manifest.get("scoring") != cls.scoring
        ):
            raise ValueError("Invalid BFCL-v3 multi-turn manifest")

        env_dir = Path(manifest["env_dir"]).resolve()
        if not env_dir.is_dir():
            raise ValueError(f"BFCL env directory missing: {env_dir}")

        base_dir = manifest_path.parent
        paths = {
            split: str((base_dir / manifest["files"][split]).resolve())
            for split in ("train", "val", "test")
            if manifest["files"].get(split)
        }
        result = OfflineSearchQABenchmark.prepare.__func__(cls, paths, context)
        for task in result["tasks"]:
            task["public_input"]["corpus_dir"] = str(env_dir)

        provenance = context.write_json("private/bfcl-v3-provenance.json", manifest)
        result["private_artifacts"].append(provenance)
        result["conditions"]["runtime_id"] = digest(encode(
            dict(
                prepared=result["conditions"]["runtime_id"],
                provenance_sha256=provenance["sha256"],
                env_dir=str(env_dir),
            )
        ))
        return result

    @classmethod
    def score_answer(cls, answer, expected, grading):
        spec = load_json_strict(expected)
        pred_calls = _parse_call_list(answer)
        if pred_calls is None:
            return {"correct": 0, "exact_match": 0.0, "f1": 0.0}

        env_dir = Path(spec["env_dir"]) if spec.get("env_dir") else None
        involved = list(spec["involved_classes"])
        init_cfg = dict(spec.get("initial_config") or {})

        gt_flat = [c for turn in spec["ground_truth"] for c in turn]
        gt_res = execute_bfcl_sequence(
            env_dir=env_dir,
            involved_classes=involved,
            initial_config=init_cfg,
            calls=gt_flat,
        )
        pred_res = execute_bfcl_sequence(
            env_dir=env_dir,
            involved_classes=involved,
            initial_config=init_cfg,
            calls=pred_calls,
        )

        gt_pairs = _flatten_state_pairs(gt_res["state"])
        pred_pairs = _flatten_state_pairs(pred_res["state"])
        state_exact = gt_res["state"] == pred_res["state"]

        if not gt_pairs and not pred_pairs:
            state_f1 = 1.0
        elif not gt_pairs or not pred_pairs:
            state_f1 = 0.0
        else:
            inter = len(gt_pairs & pred_pairs)
            p = inter / len(pred_pairs)
            r = inter / len(gt_pairs)
            state_f1 = (2 * p * r / (p + r)) if (p + r) > 0 else 0.0

        func_f1, func_recall = _multiset_f1(pred_res["executed_funcs"], gt_res["executed_funcs"])
        exact = bool(state_exact and func_recall >= 1.0 and pred_res["all_ok"] and len(pred_calls) > 0)
        f1 = 1.0 if exact else round(0.6 * state_f1 + 0.4 * func_f1, 4)
        return {
            "correct": int(exact),
            "exact_match": 1.0 if exact else 0.0,
            "f1": float(f1),
        }


_CLI_SCRIPT = '''"""Stateful CLI runner for BFCL-v3 multi-turn tasks."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ENV_DIR = Path(__file__).resolve().parent
if str(ENV_DIR) not in sys.path:
    sys.path.insert(0, str(ENV_DIR))

from bfcl_runtime import execute_bfcl_sequence  # noqa: E402


def _state_path(task_id: str) -> Path:
    safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in task_id)
    return Path.cwd() / f".bfcl_session_{safe}.json"


def main() -> None:
    parser = argparse.ArgumentParser(description="BFCL-v3 stateful environment CLI")
    parser.add_argument("--task", required=True, help="Task ID")
    parser.add_argument("--reset", action="store_true", help="Reset session state")
    parser.add_argument("--tools", action="store_true", help="Show full tool JSON schemas")
    parser.add_argument("--history", action="store_true", help="Show executed call history")
    parser.add_argument("--call", action="append", default=[], help="Execute a tool call string")
    parser.add_argument("--calls", default=None, help="JSON list of tool call strings")
    args = parser.parse_args()

    task_file = ENV_DIR / "tasks" / f"{args.task}.json"
    if not task_file.is_file():
        print(json.dumps({"error": f"Unknown task_id: {args.task}"}))
        raise SystemExit(2)
    task = json.loads(task_file.read_text(encoding="utf-8"))

    if args.tools:
        print(json.dumps(task.get("func_docs") or [], indent=2, ensure_ascii=False))
        return

    sp = _state_path(args.task)
    if args.reset or not sp.is_file():
        session_calls: list[str] = []
        if sp.is_file():
            sp.unlink()
    else:
        session_calls = json.loads(sp.read_text(encoding="utf-8")).get("calls", [])

    if args.history and not args.call and not args.calls:
        print(json.dumps({"task_id": args.task, "calls": session_calls}, ensure_ascii=False))
        return

    new_calls = list(args.call or [])
    if args.calls:
        parsed = json.loads(args.calls)
        if not isinstance(parsed, list):
            print(json.dumps({"error": "--calls must be a JSON list of strings"}))
            raise SystemExit(2)
        for item in parsed:
            if isinstance(item, list):
                new_calls.extend(str(x) for x in item)
            else:
                new_calls.append(str(item))

    accepted_calls = list(session_calls)
    delta_outputs = []
    for call_item in new_calls:
        trial_calls = accepted_calls + [call_item]
        res = execute_bfcl_sequence(
            env_dir=ENV_DIR,
            involved_classes=task["involved_classes"],
            initial_config=task["initial_config"],
            calls=trial_calls,
        )
        out_item = res["outputs"][-1]
        delta_outputs.append(out_item)
        if out_item.get("ok"):
            accepted_calls = trial_calls

    sp.write_text(json.dumps({"calls": accepted_calls}, indent=2, ensure_ascii=False), encoding="utf-8")

    print(
        json.dumps(
            {
                "task_id": args.task,
                "executed": delta_outputs,
                "total_calls": len(accepted_calls),
                "calls_so_far": accepted_calls,
            },
            indent=2,
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
'''


def _format_compact_signatures(func_docs: list[dict[str, Any]]) -> str:
    sigs: list[str] = []
    for doc in func_docs:
        name = doc.get("name", "")
        params = (doc.get("parameters") or {}).get("properties") or {}
        req = set((doc.get("parameters") or {}).get("required") or [])
        arg_parts = []
        for pname in params:
            arg_parts.append(pname if pname in req else f"{pname}=?")
        sigs.append(f"{name}({', '.join(arg_parts)})")
    return ", ".join(sigs)


def _format_task_prompt(task_id: str, turns: list[str], func_docs: list[dict[str, Any]]) -> str:
    turn_lines = [f"Turn {idx}: {txt.strip()}" for idx, txt in enumerate(turns, start=1)]
    sig_line = _format_compact_signatures(func_docs)
    return (
        f"Environment: $CORSI_CORPUS_DIR\n"
        f"Task ID: {task_id}\n"
        f"Available tools: {sig_line}\n\n"
        f"Run calls in the stateful environment via `shell`:\n"
        f"  python \"$CORSI_CORPUS_DIR/bfcl_cli.py\" --task {task_id} --tools\n"
        f"  python \"$CORSI_CORPUS_DIR/bfcl_cli.py\" --task {task_id} --call \"func_name(arg=val)\"\n\n"
        + "\n".join(turn_lines)
        + "\n\nAfter verifying execution, output ONLY the final executed call list as JSON "
        "inside <answer>...</answer>, e.g. <answer>[[\"func(arg=val)\"]]</answer>."
    )


def _write_self_contained_runtime(env_dir: Path) -> None:
    """Write a standalone `bfcl_runtime.py` inside `env_dir` so `bfcl_cli.py` works without PYTHONPATH."""
    src_text = Path(__file__).read_text(encoding="utf-8")
    # Extract everything needed by execute_bfcl_sequence without corsi imports
    marker_start = "_CLASS_INFO: dict[str, tuple[str, str, str]] ="
    marker_end = "class BfclV3MultiTurnBenchmark"
    idx_s = src_text.index(marker_start)
    idx_e = src_text.index(marker_end)
    body = src_text[idx_s:idx_e]
    header = (
        "from __future__ import annotations\n"
        "import ast\nimport inspect\nimport json\nimport random\nimport re\nimport sys\nimport urllib.request\n"
        "from collections import Counter\n"
        "from pathlib import Path\nfrom typing import Any\n\n"
    )
    (env_dir / "bfcl_runtime.py").write_text(header + body, encoding="utf-8")


def prepare_bfcl_v3_multi_turn(
    out_dir: Path,
    *,
    cache_root: Path,
    counts: dict[str, int],
    seed: int = 42,
    offline: bool = False,
) -> Path:
    """Materialize BFCL-v3 stateful multi-turn environment + deterministic train/val/test JSONL."""
    out_dir = Path(out_dir).resolve()
    manifest_path = out_dir / "manifest.json"
    if manifest_path.is_file():
        return manifest_path

    env_dir = out_dir / "env"
    tasks_dir = env_dir / "tasks"
    tasks_dir.mkdir(parents=True, exist_ok=True)
    _write_self_contained_runtime(env_dir)
    (env_dir / "bfcl_cli.py").write_text(_CLI_SCRIPT, encoding="utf-8")

    # Real BFCL-v3 download & cache
    bfcl_cache = Path(cache_root).resolve() / "bfcl_v3"
    pkg_dirs = [
        env_dir / "bfcl_eval",
        env_dir / "bfcl_eval" / "eval_checker",
        env_dir / "bfcl_eval" / "eval_checker" / "multi_turn_eval",
        env_dir / "bfcl_eval" / "eval_checker" / "multi_turn_eval" / "func_source_code",
    ]
    for d in pkg_dirs:
        d.mkdir(parents=True, exist_ok=True)
        (d / "__init__.py").write_text("", encoding="utf-8")

    src_dir = pkg_dirs[-1]
    for extra in _EXTRA_SRC_FILES:
        cached = _download_if_missing(
            f"{_GH_SRC_BASE}/{extra}", bfcl_cache / "func_source_code" / extra, offline=offline
        )
        (src_dir / extra).write_bytes(cached.read_bytes())

    func_docs_by_class: dict[str, list[dict[str, Any]]] = {}
    for cls_name, (mod_name, _, doc_file) in _CLASS_INFO.items():
        cached_src = _download_if_missing(
            f"{_GH_SRC_BASE}/{mod_name}.py",
            bfcl_cache / "func_source_code" / f"{mod_name}.py",
            offline=offline,
        )
        (src_dir / f"{mod_name}.py").write_bytes(cached_src.read_bytes())
        cached_doc = _download_if_missing(
            f"{_HF_BASE}/multi_turn_func_doc/{doc_file}",
            bfcl_cache / "multi_turn_func_doc" / doc_file,
            offline=offline,
        )
        docs: list[dict[str, Any]] = []
        for ln in cached_doc.read_text(encoding="utf-8").splitlines():
            if ln.strip():
                docs.append(json.loads(ln))
        func_docs_by_class[cls_name] = docs

    def _collect_verified_split(split_filename: str) -> list[dict[str, Any]]:
        q_path = _download_if_missing(
            f"{_HF_BASE}/{split_filename}",
            bfcl_cache / split_filename,
            offline=offline,
        )
        a_path = _download_if_missing(
            f"{_HF_BASE}/possible_answer/{split_filename}",
            bfcl_cache / f"possible_answer_{split_filename}",
            offline=offline,
        )
        answers_by_id: dict[str, Any] = {}
        for ln in a_path.read_text(encoding="utf-8").splitlines():
            if ln.strip():
                obj = json.loads(ln)
                answers_by_id[obj["id"]] = obj["ground_truth"]

        items: list[dict[str, Any]] = []
        for ln in q_path.read_text(encoding="utf-8").splitlines():
            if not ln.strip():
                continue
            item = json.loads(ln)
            tid = item["id"]
            gt = answers_by_id.get(tid)
            if not gt:
                continue
            involved = list(item.get("involved_classes") or [])
            if not involved or any(c not in _CLASS_INFO for c in involved):
                continue
            init_cfg = dict(item.get("initial_config") or {})
            flat_gt = [c for turn in gt for c in turn]
            res = execute_bfcl_sequence(
                env_dir=env_dir,
                involved_classes=involved,
                initial_config=init_cfg,
                calls=flat_gt,
            )
            if not res["all_ok"] or not res["executed_funcs"]:
                continue
            turns = []
            for turn_msgs in item.get("question") or []:
                text_parts = [
                    str(m.get("content", "")).strip()
                    for m in turn_msgs
                    if isinstance(m, dict) and m.get("role") == "user"
                ]
                turns.append("\n".join(p for p in text_parts if p))
            if not turns:
                continue
            items.append(
                {
                    "task_id": tid,
                    "involved_classes": involved,
                    "initial_config": init_cfg,
                    "turns": turns,
                    "ground_truth": gt,
                }
            )
        items.sort(
            key=lambda x: hashlib.sha256(f"{seed}:{x['task_id']}".encode("utf-8")).hexdigest()
        )
        return items

    verified_items = _collect_verified_split("BFCL_v3_multi_turn_base.json")
    needed = sum(int(counts[s]) for s in ("train", "val", "test"))
    if len(verified_items) < needed:
        # Preserve exact base train/val/test[:32] prefix and extend tail with verified long_context tasks.
        seen_ids = {x["task_id"] for x in verified_items}
        lc_items = _collect_verified_split("BFCL_v3_multi_turn_long_context.json")
        for it in lc_items:
            if it["task_id"] not in seen_ids:
                verified_items.append(it)
                seen_ids.add(it["task_id"])

    if len(verified_items) < needed:
        raise RuntimeError(
            f"Only {len(verified_items)} verified BFCL-v3 tasks available, need {needed}"
        )

    cursor = 0
    split_rows = {}
    for split in ("train", "val", "test"):
        n = int(counts[split])
        stop = cursor + n
        subset = verified_items[cursor:stop]
        cursor = stop
        out_rows: list[dict[str, Any]] = []
        for it in subset:
            tid = it["task_id"]
            docs = [d for cls_name in it["involved_classes"] for d in func_docs_by_class[cls_name]]
            task_meta = {
                "task_id": tid,
                "involved_classes": it["involved_classes"],
                "initial_config": it["initial_config"],
                "turns": it["turns"],
                "func_docs": docs,
            }
            (tasks_dir / f"{tid}.json").write_text(
                json.dumps(task_meta, indent=2, ensure_ascii=False), encoding="utf-8"
            )
            expected = {
                "task_id": tid,
                "involved_classes": it["involved_classes"],
                "initial_config": it["initial_config"],
                "ground_truth": it["ground_truth"],
                "env_dir": str(env_dir),
            }
            out_rows.append(
                {
                    "task_id": tid,
                    "group": f"{tid}-g0",
                    "prompt": _format_task_prompt(tid, it["turns"], docs),
                    "expected": json.dumps(expected, ensure_ascii=False),
                    "grading": BfclV3MultiTurnBenchmark.scoring,
                }
            )
        split_rows[split] = out_rows
        (out_dir / f"{split}.jsonl").write_text(
            "\n".join(json.dumps(r, ensure_ascii=False) for r in out_rows) + "\n",
            encoding="utf-8",
        )

    manifest = {
        "schema_version": 1,
        "dataset": BfclV3MultiTurnBenchmark.dataset,
        "scoring": BfclV3MultiTurnBenchmark.scoring,
        "env_dir": str(env_dir),
        "verified_pool_size": len(verified_items),
        "counts": {k: len(v) for k, v in split_rows.items()},
        "files": {k: f"{k}.jsonl" for k in split_rows},
    }
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return manifest_path
