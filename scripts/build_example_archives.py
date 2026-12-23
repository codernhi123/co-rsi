#!/usr/bin/env python3
"""Build deterministic standalone example release archives from catalog.yaml."""

from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import json
import logging
import os
import sys
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.append(str(ROOT))

from corsi import __version__  # noqa: E402
from corsi.application.catalog.catalog import list_examples  # noqa: E402

SKIP_DIRS = frozenset({".git", ".paper_cache", ".pytest_cache", ".venv", "__pycache__", "local_runs", "runs"})
SKIP_FILES = frozenset({".DS_Store", ".env"})

logger = logging.getLogger(__name__)


def _iter_example_files(example_dir: Path) -> list[Path]:
    files: list[Path] = []
    for path in sorted(example_dir.rglob("*")):
        relative = path.relative_to(example_dir)
        if SKIP_DIRS.intersection(relative.parts):
            continue
        if path.is_symlink() or not path.is_file():
            continue
        if path.name in SKIP_FILES or path.suffix == ".pyc":
            continue
        files.append(relative)
    return sorted(files, key=lambda item: item.as_posix())


def validate_example_tree(entry: dict, *, root: Path = ROOT) -> Path:
    """Verify the standalone example directory and all required files exist."""
    example_dir = (root / str(entry["path"])).resolve()
    if not example_dir.is_dir():
        raise FileNotFoundError(f"Missing standalone example directory for {entry['name']}: {example_dir}")
    missing = [rel for rel in (entry.get("required_files") or ()) if not (example_dir / rel).is_file()]
    if missing:
        raise FileNotFoundError(f"Example {entry['name']} is missing required files: {missing}")
    return example_dir


def build_archive_bytes(name: str, example_dir: Path) -> bytes:
    """Build deterministic gzip-compressed tar bytes with `<name>/` root prefix."""
    tar_stream = io.BytesIO()
    with tarfile.open(fileobj=tar_stream, mode="w", format=tarfile.PAX_FORMAT) as archive:
        for rel in _iter_example_files(example_dir):
            src = example_dir / rel
            data = src.read_bytes()
            info = tarfile.TarInfo(name=f"{name}/{rel.as_posix()}")
            info.size = len(data)
            info.mtime = 0
            info.uid = 0
            info.gid = 0
            info.uname = ""
            info.gname = ""
            info.mode = 0o755 if os.access(src, os.X_OK) else 0o644
            archive.addfile(info, io.BytesIO(data))
    return gzip.compress(tar_stream.getvalue(), mtime=0)


def build_all(
    *,
    output_dir: Path,
    version: str,
    selected: list[str] | None = None,
    check_only: bool = False,
    root: Path = ROOT,
) -> dict:
    """Validate and optionally write standalone example release archives and manifests."""
    entries = list_examples(distribution="fetch", root=root)
    if selected:
        wanted = set(selected)
        known = {entry["name"] for entry in entries}
        unknown = sorted(wanted - known)
        if unknown:
            raise ValueError(f"Unknown fetch example(s): {', '.join(unknown)}")
        entries = [entry for entry in entries if entry["name"] in wanted]

    validated = [(entry, validate_example_tree(entry, root=root)) for entry in entries]
    if check_only:
        return {"version": version, "checked": [entry["name"] for entry, _ in validated]}

    output_dir.mkdir(parents=True, exist_ok=True)
    sums_lines: list[str] = []
    manifest_examples: dict[str, dict] = {}
    for entry, example_dir in validated:
        name = entry["name"]
        archive_template = str(entry.get("archive") or f"corsi-example-{name}-{{version}}.tar.gz")
        archive_name = archive_template.format(version=version)
        payload = build_archive_bytes(name, example_dir)
        sha256 = hashlib.sha256(payload).hexdigest()
        (output_dir / archive_name).write_bytes(payload)
        sums_lines.append(f"{sha256}  {archive_name}")
        manifest_examples[name] = {
            "archive": archive_name,
            "sha256": sha256,
            "size_bytes": len(payload),
            "required_files": list(entry.get("required_files") or []),
            "maturity": entry.get("maturity"),
            "target_kind": entry.get("target_kind"),
        }

    (output_dir / "SHA256SUMS.txt").write_text("\n".join(sorted(sums_lines)) + "\n", encoding="utf-8")
    manifest = {
        "schema_version": 1,
        "version": version,
        "release_tag": f"v{version}",
        "examples": manifest_examples,
    }
    (output_dir / "examples-manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return manifest


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Build deterministic CO-RSI standalone example archives.")
    parser.add_argument("--output-dir", type=Path, default=ROOT / "dist" / "examples")
    parser.add_argument("--version", default=__version__)
    parser.add_argument("--example", action="append", dest="examples")
    parser.add_argument("--check", action="store_true", help="Validate fetch catalog entries without writing archives.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stdout)
    args = _parse_args(argv)
    result = build_all(
        output_dir=args.output_dir,
        version=args.version,
        selected=args.examples,
        check_only=args.check,
    )
    if args.check:
        logger.info("Verified %d fetch example(s) for version=%s", len(result["checked"]), result["version"])
    else:
        logger.info(
            "Built %d standalone example archive(s) in %s (version=%s)",
            len(result["examples"]),
            args.output_dir,
            result["version"],
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
