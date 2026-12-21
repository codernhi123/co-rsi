# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Standard-library-only catalog shared with the isolated Sierra interpreter."""

import hashlib
import json
from pathlib import Path

REVISION = "fc0055dc4e0a316c3f83133267fbd6faaa770992"
DOMAINS = ("airline", "retail", "telecom", "banking_knowledge")
WORKFLOW = "telecom-workflow"
BANK = "banking_knowledge"


def fingerprint(root):
    """Bind relative paths and bytes, independent of checkout location."""
    checksum = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        if not path.is_file() or "__pycache__" in path.parts or path.name.startswith("."):
            continue
        checksum.update(path.relative_to(root).as_posix().encode() + b"\0")
        checksum.update(hashlib.sha256(path.read_bytes()).digest())
    return checksum.hexdigest()


def source_domain(domain):
    return "telecom" if domain == WORKFLOW else domain


def partition(root, domain):
    name = source_domain(domain)
    folder = Path(root) / "data/tau2/domains" / name
    if fingerprint(folder) != PINS.get(name):
        raise ValueError(f"Expected Sierra v1.0.1 data for {name}")
    if name == BANK:
        ids = [json.loads(p.read_bytes()).get("id") for p in sorted((folder / "tasks").glob("task_*.json"))]
        ids.sort(key=rank)
        train, test = ids[:70], ids[70:]
    else:
        split = json.loads((folder / "split_tasks.json").read_bytes())
        train, test = split.get("train"), split.get("test")
        if set(train + test) != set(split.get("base")):
            raise ValueError("Invalid base partition")
    boundary = 10 if name == "airline" else 20
    ordered = sorted(train, key=rank)
    return {"train": ordered[boundary:], "val": ordered[:boundary], "test": test}


def rank(value):
    return hashlib.sha256(("corsi-tau3-v1/" + value).encode()).hexdigest()


def catalog(root, domain):
    for split, ids in partition(root, domain).items():
        for native in ids:
            yield f"{domain}-{rank(native)}", split, native


PINS = {
    "airline": "560fc0c828868de738cad46827967b403fe85f798f571406e49952f5c33d1715",
    "retail": "2c431c1de80842af766cefe16955ab91fecc279e91d253107b83b336763a2c1f",
    "telecom": "ab4ec16330c4cfce7c1f2440529f8608d7540b29cd30f86302a6f4631db14ea8",
    "banking_knowledge": "173e9a2193f5107c54dcf2fcd5131258076cd95641269a26f0ede0ace678dc99",
    "sdk": "e024acde8dfe373c33ec13ed6aec8447b14ff1acf46481a1ecb2ea5fe6912ceb",
    "user": "b57175eba870dc1bd3454fe8a8c6c1b70f5c9b856a0b0f963a483a79213fe77e",
}
