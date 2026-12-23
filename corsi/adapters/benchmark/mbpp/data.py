"""Pinned Google MBPP, original roles with Test-first leakage prevention."""

import ast
import sys
import warnings
from pathlib import Path

from corsi.adapters.benchmark.pinned_data import digest, encode, fetch_sources, full_pool
from corsi.adapters.benchmark.split_dataset import SplitDataset
from corsi.substrate.json_io import load_json_strict
from corsi.substrate.storage._archive_storage import read_regular

REVISION = "70cd6b999d08b56034854e5db1a6fbc1b4853c05"
FILE = "mbpp.jsonl"
ROLES = {"test": range(11, 511), "val": range(511, 601), "train": range(601, 975)}


def definition():
    return dict(
        benchmark="MBPP", cache_key="mbpp-" + REVISION[:12],
        files={FILE: dict(
            url=f"https://raw.githubusercontent.com/google-research/google-research/{REVISION}/mbpp/{FILE}",
            sha256="ccf64ceae9c5403bf50a044cb6d505bfd2a2963ee58338ba268fd65beab92a9f",
        )},
    )


def sources(cache, *, offline=False, cancelled=lambda: False):
    return fetch_sources(definition(), cache, offline=offline, cancelled=cancelled)


def _entry(row):
    # Only expose the interface. Never evaluate the reference program or default arguments.
    code = row.get("code")
    test_list = row.get("test_list")
    if not isinstance(code, str) or not isinstance(test_list, list):
        raise ValueError("Invalid MBPP interface or tests")
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SyntaxWarning)
        tree = ast.parse(code)
        tests = ast.parse("\n".join(test_list))
    names = {node.id for node in ast.walk(tests) if isinstance(node, ast.Name)}
    funcs = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in names]
    if len(funcs) != 1 or len(tests.body) != 3 or not all(isinstance(node, ast.Assert) for node in tests.body):
        raise ValueError("Invalid MBPP interface or tests")
    func = funcs[0]
    return func.name, f"{func.name}({ast.unparse(func.args)})"


def _task(row):
    name, signature = _entry(row)
    test_setup_code = row.get("test_setup_code")
    if not isinstance(test_setup_code, str):
        raise ValueError("Invalid MBPP test setup code")
    prompt_text = str(row.get("text") or "").strip()
    if "Node(" in test_setup_code:
        prompt_text += "\nProvided Node(value) has val, data, key and left/right children (initially None)."
    return dict(
        task_id=f"mbpp:{row.get('task_id')}",
        prompt=f"{prompt_text}\nImplement {signature}. Return complete Python source only, including imports.",
        reference=dict(entry_point=name, test_list=row.get("test_list"), test_setup_code=test_setup_code),
    )


def _pools(raw):
    rows = {}
    for line in raw.decode("utf-8").splitlines():
        row = load_json_strict(line)
        key = row.get("task_id") if isinstance(row, dict) else None
        if type(key) is not int or key in rows:
            raise ValueError("Invalid or duplicate MBPP id")
        rows[key] = row
    pools, reserved, excluded = {}, set(), []
    for role, ids in ROLES.items():
        pool, current = [], set()
        for key in ids:
            row = rows.get(key)
            if row is None:
                raise ValueError(f"Missing MBPP task id: {key}")
            content = " ".join(str(row.get("text") or "").split()).casefold()
            if content in reserved:
                excluded.append(key)
                continue
            current.add(content)
            pool.append(row)
        reserved.update(current)
        pools[role] = pool
    return pools, excluded


def build(raw, *, counts, seed):
    source = definition()
    blob = read_regular(Path(raw), FILE)
    expected_sha = source.get("files", {}).get(FILE, {}).get("sha256")
    if digest(blob) != expected_sha:
        raise ValueError("MBPP source checksum mismatch")
    if type(seed) is not int or not isinstance(counts, dict) or set(counts) != set(ROLES):
        raise ValueError("Invalid MBPP seed or roles")
    pools, excluded = _pools(blob)
    members, files = {}, {}
    for split, pool in pools.items():
        n = len(pool) if full_pool(counts) else counts.get(split)
        if type(n) is not int or not 0 < n <= len(pool):
            raise ValueError(f"Invalid MBPP {split} count (1..{len(pool)})")
        selected = sorted(pool, key=lambda row: digest(encode([seed, row.get("task_id")])))[:n]
        tasks = [_task(row) for row in selected]
        members[split] = [task.get("task_id") for task in tasks]
        files[split + ".jsonl"] = b"".join(encode(task) + b"\n" for task in tasks)
    manifest = dict(
        schema_version=1, dataset="mbpp", source=source, seed=seed, members=members,
        counts={s: len(ids) for s, ids in members.items()}, excluded_overlap_ids=excluded,
        sha256={name: digest(payload) for name, payload in files.items()},
    )
    return manifest, files, {FILE: blob}


def write_dataset(destination, raw, *, counts, seed):
    manifest, files, blobs = build(raw, counts=counts, seed=seed)
    root = Path(destination)
    root.mkdir(exist_ok=False)
    (root / "raw").mkdir()
    (root / "raw" / FILE).write_bytes(blobs.get(FILE, b""))
    for name, payload in files.items():
        (root / name).write_bytes(payload)
    (root / "manifest.json").write_bytes(encode(manifest))
    return manifest


def verified_splits(manifest_path):
    path = Path(manifest_path)
    manifest = load_json_strict(read_regular(path.parent, path.name))
    if not isinstance(manifest, dict):
        raise ValueError("MBPP manifest or data changed")
    expected, files, _ = build(path.parent / "raw", counts=manifest.get("counts"), seed=manifest.get("seed"))
    if encode(expected) != encode(manifest) or any(read_regular(path.parent, k) != v for k, v in files.items()):
        raise ValueError("MBPP manifest or data changed")
    return manifest, {
        k.removesuffix(".jsonl"): [load_json_strict(line) for line in v.splitlines()] for k, v in files.items()
    }


def verify_dataset(manifest_path):
    return verified_splits(manifest_path)[0]


DATASET = SplitDataset(sys.modules[__name__], supports_full_pool=True)
