#!/usr/bin/env python3
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Synchronize CO-RSI version and dependency mode without touching uv.lock."""

from __future__ import annotations

import argparse
import logging
import re
import subprocess
import sys
from pathlib import Path

from packaging.version import InvalidVersion, Version

LOGGER = logging.getLogger("set_version")
_INIT_VERSION_RE = re.compile(r'(?m)^(__version__\s*=\s*)["\'][^"\'\n]*["\']')
_SECTION_RE = re.compile(r"(?ms)^\[tool\.corsi\.dependencies\]\s*\n(?P<body>.*?)(?=^\[|\Z)")
_MODE_RE = re.compile(r'(?m)^(mode\s*=\s*)["\'][^"\'\n]*["\']')


def validate_version_and_mode(version_str: str, requested_mode: str = "auto") -> tuple[str, str]:
    """Validate PEP 440 version string (rejecting leading v) and resolve dependency mode."""
    cleaned = version_str.strip()
    if not cleaned:
        raise ValueError("Version string must not be empty.")
    if cleaned[0] in ("v", "V"):
        raise ValueError(f"Remove leading 'v' prefix from version {cleaned!r}; use PEP 440 (e.g. {cleaned[1:]!r}).")
    try:
        parsed = Version(cleaned)
    except InvalidVersion as exc:
        raise ValueError(f"Invalid PEP 440 version {cleaned!r}: {exc}") from exc
    if str(parsed) != cleaned:
        raise ValueError(f"Use canonical PEP 440 version string {str(parsed)!r} instead of {cleaned!r}.")

    inferred_mode = "develop" if parsed.is_devrelease else "release"
    if requested_mode == "auto":
        return cleaned, inferred_mode
    if requested_mode not in ("develop", "release"):
        raise ValueError(f"Unsupported mode {requested_mode!r}; expected 'auto', 'develop', or 'release'.")
    if requested_mode != inferred_mode:
        raise ValueError(
            f"Version {cleaned!r} implies mode {inferred_mode!r}, conflicting with requested --mode {requested_mode!r}."
        )
    return cleaned, requested_mode


def update_version_files(root: Path, version: str, mode: str) -> None:
    """Update corsi/__init__.py and pyproject.toml [tool.corsi.dependencies].mode with LF endings."""
    init_path = root / "corsi" / "__init__.py"
    pyproject_path = root / "pyproject.toml"
    if not init_path.is_file():
        raise FileNotFoundError(f"Missing version authority file: {init_path}")
    if not pyproject_path.is_file():
        raise FileNotFoundError(f"Missing pyproject.toml: {pyproject_path}")

    init_text = init_path.read_text(encoding="utf-8")
    updated_init, init_count = _INIT_VERSION_RE.subn(lambda match: f'{match.group(1)}"{version}"', init_text)
    if init_count != 1:
        raise RuntimeError(f"Expected exactly 1 __version__ assignment in {init_path}, found {init_count}.")

    pyproject_text = pyproject_path.read_text(encoding="utf-8")
    section = _SECTION_RE.search(pyproject_text)
    if section is None:
        raise RuntimeError(f"Missing [tool.corsi.dependencies] section in {pyproject_path}.")
    updated_body, mode_count = _MODE_RE.subn(lambda match: f'{match.group(1)}"{mode}"', section.group("body"))
    if mode_count != 1:
        raise RuntimeError(
            f"Expected exactly 1 mode assignment inside [tool.corsi.dependencies], found {mode_count}."
        )
    body_start = section.start("body")
    body_end = section.end("body")
    updated_pyproject = pyproject_text[:body_start] + updated_body + pyproject_text[body_end:]

    init_path.write_text(updated_init, encoding="utf-8", newline="\n")
    pyproject_path.write_text(updated_pyproject, encoding="utf-8", newline="\n")


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stdout)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True, help="Repository or worktree root directory.")
    parser.add_argument("--version", required=True, help="Canonical PEP 440 version (no leading 'v').")
    parser.add_argument("--mode", choices=("auto", "develop", "release"), default="auto")
    parser.add_argument("--skip-check", action="store_true", help="Skip invoking scripts/dependency_mode.py --check.")
    args = parser.parse_args(argv)

    root = args.root.expanduser().resolve()
    version, mode = validate_version_and_mode(args.version, args.mode)
    update_version_files(root, version, mode)

    if not args.skip_check:
        checker = root / "scripts" / "dependency_mode.py"
        if not checker.is_file():
            raise FileNotFoundError(f"Missing dependency checker script: {checker}")
        subprocess.run(
            [sys.executable, str(checker), "--check", "--mode", mode],
            cwd=root,
            check=True,
        )

    LOGGER.info(
        "Synchronized version=%s mode=%s in %s. Next: update CHANGELOG.md, run `uv lock --check`, "
        "and inspect `git diff uv.lock` semantically.",
        version,
        mode,
        root,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
