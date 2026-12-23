"""Build disjoint CO-RSI splits from Aider practice tasks and DGM ID lists."""

import io
import re
import sys
import tarfile
from pathlib import Path

from corsi.adapters.benchmark.pinned_data import digest, encode, fetch_sources
from corsi.adapters.benchmark.task_selection import SelectableDataset, bound_members, validate_members
from corsi.substrate.json_io import load_json_strict
from corsi.substrate.storage._archive_storage import read_regular

AIDER = "7e0611e77b54e2dea774cdc0aa00cf9f7ed6144f"
DGM = "a565fd2d1dca504ef5104a7cc0f3bdc4ab9b4fd2"
COUNTS = {"train": 10, "val": 49, "test": 166}
LANGUAGES = {"python", "go", "cpp", "java", "javascript", "rust"}
ARCHIVE = "polyglot.tar.gz"


def definition():
    subsets = f"https://raw.githubusercontent.com/jennyzzt/dgm/{DGM}/polyglot/subsets"
    return dict(
        benchmark="polyglot",
        cache_key=f"polyglot-{AIDER}",
        aider_revision=AIDER,
        dgm_revision=DGM,
        files={
            ARCHIVE: dict(
                url=f"https://codeload.github.com/Aider-AI/polyglot-benchmark/tar.gz/{AIDER}",
                sha256="331eb06fddbbc145e4a800b34c5afc2209b3664ce9a3267604fd9550b60bc68f",
            ),
            "small.json": dict(
                url=f"{subsets}/small.json",
                sha256="efb782a6260979f847c7cc5bb6af95f0bd1678aa7eb0cd075fdb663949efe2f9",
            ),
            "medium.json": dict(
                url=f"{subsets}/medium.json",
                sha256="11d06ac550fb0b15a2f855091308beffd918770a0ed4c4a64df6623652b1e0f3",
            ),
        },
    )


def sources(cache, *, offline=False, cancelled=lambda: False):
    return fetch_sources(definition(), cache, offline=offline, cancelled=cancelled)


def partition(ids, small, medium):
    for group, size in ((small, 10), (medium, 50)):
        if not isinstance(group, list) or len(group) != size or not all(isinstance(item, str) for item in group):
            raise ValueError("Invalid DGM Polyglot subset")
        if len(set(group)) != size or not set(group) <= ids:
            raise ValueError("Invalid DGM Polyglot subset")
    if len(ids) != 225 or set(small) & set(medium) != {"python__dominoes"}:
        raise ValueError("Unexpected Aider pool or DGM overlap")
    return dict(
        train=small,
        val=[item for item in medium if item not in small],
        test=sorted(ids.difference(small, medium)),
    )


def _exercises(blob):
    # Never extract to disk. Exclude reference implementations, articles and approaches.
    tasks = {}
    prefix = f"polyglot-benchmark-{AIDER}/"
    with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as archive:
        for entry in archive:
            if not entry.isfile() or not entry.name.startswith(prefix):
                continue
            parts = entry.name.removeprefix(prefix).split("/", 4)
            if len(parts) != 5 or parts[1:3] != ["exercises", "practice"]:
                continue
            language, _, _, slug, path = parts
            if language not in LANGUAGES or not re.fullmatch(r"[a-z0-9-]+", slug):
                raise ValueError("Unexpected Polyglot exercise")
            if path.startswith(".") and path != ".meta/config.json" and not path.startswith(".docs/"):
                continue
            if path.startswith(("gradle", "benches/")):
                continue
            files = tasks.setdefault(f"{language}__{slug}", {})
            if not safe_path(path) or path in files:
                raise ValueError("Invalid or duplicate exercise path")
            files[path] = archive.extractfile(entry).read().decode("utf-8")
    return tasks


def safe_path(path):
    return bool(
        isinstance(path, str)
        and re.fullmatch(r"[A-Za-z0-9_./-]+", path)
        and all(part not in ("", ".", "..") for part in path.split("/"))
    )


def _support(language, path):
    # Trusted compilation inputs needed alongside the immutable tests.
    if language == "go":
        return path == "go.mod" or ("/" not in path and path.endswith(".go"))
    if language == "cpp":
        return path in ("test/catch.hpp", "test/tests-main.cpp")
    if language == "java":
        return path.startswith("src/") and path.endswith(".java")
    if language == "javascript":
        return path.startswith("data/")
    if language == "rust":
        return path == "Cargo.toml" or path.startswith(("src/", "tests/"))
    return False


def _public_support(path):
    if path in ("Cargo.toml", "go.mod") or path.startswith(("src/main/java/", "src/pre_implemented.rs")):
        return True
    return path.endswith(".go") and not path.endswith("_test.go")


def exercise(task_id, files):
    language = task_id.split("__")[0]
    spec = load_json_strict(files[".meta/config.json"])["files"]
    # The Cargo manifest is a fixed build input, never executable model configuration.
    outputs = [name for name in spec["solution"] if name != "Cargo.toml"]
    tests = spec["test"]
    if not outputs or not tests:
        raise ValueError("Missing Polyglot inputs")
    if set(outputs) & set(tests) or not set(outputs + tests) <= files.keys():
        raise ValueError("Missing or overlapping Polyglot inputs")
    skeleton = {path: files[path] for path in outputs}
    private, context = {}, {}
    for path, body in files.items():
        if path in skeleton or path in spec.get("example", ()):
            continue
        if path in tests:
            private[path] = body
        elif _support(language, path):
            private[path] = body
            if _public_support(path):
                context[path] = body
    docs = [
        files[f".docs/{name}.md"]
        for name in ("introduction", "instructions", "instructions.append", "hints")
        if f".docs/{name}.md" in files
    ]
    if not docs or not files.get(".docs/instructions.md", "").strip():
        raise ValueError("Missing Polyglot instructions")
    prompt = (
        f"Implement this {language} exercise. Submit exactly one JSON object mapping each listed "
        "implementation path to its complete UTF-8 source string. No other files, Markdown or prose. "
        "Do not modify the test harness or run external commands.\n\n"
        + "\n\n".join(docs)
        + "\n\nRead-only build context (JSON):\n"
        + encode(context).decode()
        + "\n\nImplementation files to return (JSON with starter code):\n"
        + encode(skeleton).decode()
    )
    return {"prompt": prompt}, dict(language=language, outputs=outputs, tests=tests, files=private)


def build(raw, *, counts, seed, members=None):
    if (members is None and counts != COUNTS) or type(seed) is not int:
        raise ValueError("Polyglot requires fixed Train/Validation/Test counts 10/49/166 and an integer seed")
    source = definition()
    blobs = {name: read_regular(Path(raw), name) for name in source["files"]}
    if any(digest(blobs.get(name, b"")) != item["sha256"] for name, item in source["files"].items()):
        raise ValueError("Polyglot source checksum mismatch")
    exercises = _exercises(blobs.get(ARCHIVE))
    pools = partition(set(exercises), load_json_strict(blobs["small.json"]), load_json_strict(blobs["medium.json"]))
    manifest = dict(
        schema_version=1 if members is None else 2,
        dataset="polyglot",
        source=source,
        seed=seed,
        counts=counts,
        protocol="corsi-dgm-deduplicated-v1" if members is None else "corsi-custom-v1",
        members=pools if members is None else validate_members(members, counts, pools),
    )
    return manifest, exercises, blobs


def write_dataset(destination, raw, *, counts, seed, members=None):
    manifest, _, blobs = build(raw, counts=counts, seed=seed, members=members)
    root = Path(destination)
    root.mkdir(exist_ok=False)
    (root / "raw").mkdir(mode=0o700)
    for name, blob in blobs.items():
        (root / "raw" / name).write_bytes(blob)
    (root / "manifest.json").write_bytes(encode(manifest))
    return manifest


def verified_exercises(manifest_path, *, selection_sha256=None):
    root = Path(manifest_path).parent
    manifest = load_json_strict(read_regular(root, Path(manifest_path).name))
    if not isinstance(manifest, dict):
        raise ValueError("Invalid Polyglot manifest")
    members = bound_members(manifest, selection_sha256)
    expected, exercises, _ = build(
        root / "raw",
        counts=COUNTS if members is None else manifest.get("counts"),
        seed=manifest.get("seed"),
        members=members,
    )
    if encode(manifest) != encode(expected):
        raise ValueError("Polyglot manifest changed")
    return expected, exercises


class PolyglotDataset(SelectableDataset):
    def validate_sampling(self, config):
        sampling = super().validate_sampling(config)
        if sampling and "members" not in config and config["counts"] != COUNTS:
            raise ValueError("Polyglot requires fixed counts 10/49/166")
        return sampling


DATASET = PolyglotDataset(sys.modules[__name__], options=("members",))
