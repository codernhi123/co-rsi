#!/usr/bin/env python3
"""Verify release packaging, wheel contents, and out-of-repo wheel installation."""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import yaml
from packaging.specifiers import SpecifierSet

ROOT = Path(__file__).resolve().parents[1]
SUBPACKAGES = (
    "adapters",
    "algorithm",
    "application",
    "cli",
    "contracts",
    "harness",
    "kernel",
    "lab",
    "mcp",
    "orchestration",
    "report",
    "substrate",
)
GA_ALGORITHMS = ("gepa", "ace", "ahe", "opro", "rrsi", "skillopt")


def _discover_algorithms(root: Path) -> tuple[str, ...]:
    algo_dir = root / "corsi" / "algorithm"
    if not algo_dir.is_dir():
        return GA_ALGORITHMS
    return tuple(sorted(p.name for p in algo_dir.iterdir() if p.is_dir() and not p.name.startswith("__")))


def _discover_fetch_examples(root: Path) -> frozenset[str]:
    catalog_path = root / "corsi" / "application" / "catalog" / "catalog.yaml"
    if not catalog_path.is_file():
        return frozenset()
    data = yaml.safe_load(catalog_path.read_text(encoding="utf-8")) or {}
    examples = data.get("examples") or {}
    return frozenset(
        name for name, meta in examples.items() if isinstance(meta, dict) and meta.get("distribution") == "fetch"
    )


def _discover_ga_examples(root: Path) -> tuple[str, ...]:
    catalog_path = root / "corsi" / "application" / "catalog" / "catalog.yaml"
    if not catalog_path.is_file():
        return ()
    data = yaml.safe_load(catalog_path.read_text(encoding="utf-8")) or {}
    examples = data.get("examples") or {}
    ga_names: list[str] = []
    for name, meta in examples.items():
        if (
            isinstance(meta, dict)
            and meta.get("distribution") == "fetch"
            and str(meta.get("maturity", "")).upper() == "GA"
        ):
            ga_names.append(name)
    return tuple(ga_names)


def _discover_ga_example_kinds(root: Path) -> dict[str, tuple[str, ...]]:
    catalog_path = root / "corsi" / "application" / "catalog" / "catalog.yaml"
    if not catalog_path.is_file():
        return {}
    data = yaml.safe_load(catalog_path.read_text(encoding="utf-8")) or {}
    examples = data.get("examples") or {}
    grouped: dict[str, list[str]] = {}
    for name, meta in examples.items():
        if (
            isinstance(meta, dict)
            and meta.get("distribution") == "fetch"
            and str(meta.get("maturity", "")).upper() == "GA"
        ):
            kind = str(meta.get("target_kind") or "other")
            grouped.setdefault(kind, []).append(name)
    return {kind: tuple(names) for kind, names in grouped.items()}


ALL_ALGORITHMS = _discover_algorithms(ROOT)
EXPERIMENTAL_ALGORITHMS = tuple(name for name in ALL_ALGORITHMS if name not in GA_ALGORITHMS)
EXPECTED_FETCH_EXAMPLES = _discover_fetch_examples(ROOT)
GA_EXAMPLES = _discover_ga_examples(ROOT)
GA_EXAMPLES_BY_KIND = _discover_ga_example_kinds(ROOT)
GA_BENCHMARKS = ("hello_world", "searchqa", "aime", "hotpotqa", "nq", "triviaqa", "musique", "local_command")
PUBLIC_CLI_COMMANDS = (
    "agent",
    "chat",
    "checkpoint",
    "doctor",
    "evaluate",
    "example",
    "harness",
    "hotfix",
    "init",
    "liteagent-acp",
    "mcp",
    "meta-agent",
    "plan",
    "prepare",
    "report",
    "run",
)
SENTINEL_SECRET = "sk-corsi-preflight-secret-99887766"
MAX_WHEEL_ENTRY_BYTES = 5 * 1024 * 1024
FORBIDDEN_WEIGHT_SUFFIXES = (".safetensors", ".bin", ".pt", ".pth", ".ckpt", ".gguf", ".onnx")
FORBIDDEN_ARCHIVE_SUFFIXES = (".tar", ".oci")
FORBIDDEN_PATH_SEGMENTS = frozenset({".env", ".agents", "tests", "local_runs"})
FORBIDDEN_WHEEL_ENTRIES = frozenset({"corsi/harness/AGENTS.md", "corsi/harness/CLAUDE.md"})
FORBIDDEN_RUNTIME_ASSET_ENTRIES = frozenset(
    {
        "corsi/substrate/container/runtime/pyproject.toml",
        "corsi/substrate/container/runtime/uv.lock",
        "corsi/substrate/container/runtime/README.md",
        "corsi/substrate/container/runtime/LICENSE",
        "corsi/substrate/container/runtime/Third_Party_Open_Source_Software_Notice.txt",
    }
)
REQUIRED_SDIST_ROOT_FILES = (
    "pyproject.toml",
    "uv.lock",
    "README.md",
    "README.zh.md",
    "CHANGELOG.md",
    "LICENSE",
    "Third_Party_Open_Source_Software_Notice.txt",
)
REQUIRED_SDIST_FILES = (*REQUIRED_SDIST_ROOT_FILES, "containers/liteagent.Dockerfile")
REQUIRED_LICENSE_ENTRIES = (
    ".dist-info/licenses/LICENSE",
    ".dist-info/licenses/Third_Party_Open_Source_Software_Notice.txt",
)
REQUIRED_WHEEL_ENTRIES = (
    "corsi/__init__.py",
    # 12 core subpackages (Item 1)
    *(f"corsi/{name}/__init__.py" for name in SUBPACKAGES),
    # All algorithm manifests + bundled recipes (Item 2)
    *(f"corsi/algorithm/{name}/manifest.py" for name in ALL_ALGORITHMS),
    *(
        f"corsi/algorithm/{name}/recipe.yaml"
        for name in ALL_ALGORITHMS
        if (ROOT / "corsi" / "algorithm" / name / "recipe.yaml").is_file()
    ),
    # Harnesses & capabilities (Item 3)
    "corsi/harness/capabilities.py",
    "corsi/harness/registry.py",
    "corsi/harness/claude/seed/AGENTS.md",
    "corsi/harness/codex/seed/AGENTS.md",
    "corsi/harness/dsh/seed/AGENTS.md",
    "corsi/harness/pi/seed/AGENTS.md",
    "corsi/harness/liteagent/runner.py",
    "corsi/harness/runtime/jiuwenswarm.py",
    "corsi/harness/jiuwenswarm/environment.py",
    "corsi/harness/jiuwenswarm/runtime/run_agent.py",
    # Benchmarks (Item 4)
    "corsi/adapters/benchmark/hello_world/benchmark.py",
    "corsi/adapters/benchmark/searchqa/benchmark.py",
    "corsi/adapters/benchmark/aime/benchmark.py",
    "corsi/adapters/benchmark/local_command/benchmark.py",
    # Catalog & fetch metadata under corsi/application/catalog (no bundled examples)
    "corsi/application/catalog/__init__.py",
    "corsi/application/catalog/catalog.yaml",
    "corsi/application/catalog/catalog.py",
    "corsi/application/catalog/fetch.py",
    # Only the host templates and seeds are installed. Full examples remain fetchable.
    "corsi/substrate/process/node_runtime.py",
    "corsi/lab/game_templates/kitchen_coop/src/practice_service.py",
    # RSI Lab frontend assets (Item 8)
    "corsi/lab/static/index.html",
    "corsi/lab/static/assistant-markdown.css",
    "corsi/lab/server.py",
)
FORBIDDEN_TOP_LEVEL = frozenset(
    {
        "examples",
        "tests",
        ".agents",
        ".env",
        "local_runs",
        "docs",
        "library",
        "adapters",
        "apps",
        "config",
        "containers",
        "experiments",
        "src",
    }
)

logger = logging.getLogger(__name__)


def _run(
    argv: list[str],
    *,
    cwd: Path,
    env: dict[str, str] | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(argv, cwd=cwd, env=env, capture_output=True, text=True)
    if check and result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip() or f"exit code {result.returncode}"
        raise RuntimeError(f"Command failed ({' '.join(argv)}): {detail}")
    return result


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Verify CO-RSI release packaging and clean-environment installs.")
    parser.add_argument("--mode", choices=("develop", "release"), default=None, help="Audit dependency mode first.")
    parser.add_argument(
        "--dist-dir",
        type=Path,
        default=None,
        help="Build and retain wheel/sdist in this directory (must not hold stale artifacts).",
    )
    parser.add_argument(
        "--online",
        action="store_true",
        help="Disable offline mode and install with --no-cache to test live dependency resolution.",
    )
    parser.add_argument(
        "--python-versions",
        default=None,
        help="Comma-separated Python versions for parallel clean-venv install checks (e.g. 3.11,3.12,3.13).",
    )
    parser.add_argument(
        "--require-twine",
        action="store_true",
        help="Fail if twine is unavailable (automatically enabled when --mode release).",
    )
    parser.add_argument(
        "--evidence-dir",
        type=Path,
        default=None,
        help="Optional directory outside source tree to write preflight-manifest.json evidence.",
    )
    parser.add_argument(
        "--check-catalog",
        action="store_true",
        help="Validate catalog.yaml fetch example directories and required files, then exit.",
    )
    return parser.parse_args(argv)


def _parse_python_versions(raw: str | None) -> tuple[str, ...]:
    if not raw:
        return ()
    return tuple(item.strip() for item in raw.split(",") if item.strip())


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(65536)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _redact_remote_url(url: str) -> str:
    parsed = urlsplit(url)
    if not parsed.scheme or "@" not in parsed.netloc:
        return url
    host = parsed.netloc.rsplit("@", 1)[-1]
    return urlunsplit((parsed.scheme, host, parsed.path, parsed.query, parsed.fragment))


def _tool_version(cmd: list[str]) -> str | None:
    try:
        done = subprocess.run(cmd, capture_output=True, text=True, timeout=10, check=False)
    except OSError:
        return None
    if done.returncode != 0:
        return None
    return (done.stdout or done.stderr or "").strip().splitlines()[0] if (done.stdout or done.stderr) else None


def capture_source_snapshot(root: Path) -> dict[str, Any]:
    """Capture non-secret source identity (HEAD SHA, remotes, manifest/lock hashes)."""
    git_bin = shutil.which("git")
    head_sha: str | None = None
    remotes: dict[str, str] = {}
    if git_bin is not None:
        head_done = subprocess.run(
            [git_bin, "-C", str(root), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if head_done.returncode == 0 and head_done.stdout.strip():
            head_sha = head_done.stdout.strip()
        remote_done = subprocess.run(
            [git_bin, "-C", str(root), "remote", "-v"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if remote_done.returncode == 0:
            for line in remote_done.stdout.splitlines():
                parts = line.split()
                if len(parts) >= 3 and parts[2] == "(fetch)":
                    remotes[parts[0]] = _redact_remote_url(parts[1])
    pyproject = root / "pyproject.toml"
    uv_lock = root / "uv.lock"
    return {
        "head_sha": head_sha,
        "remotes": remotes,
        "pyproject_sha256": _sha256_file(pyproject) if pyproject.is_file() else None,
        "uv_lock_sha256": _sha256_file(uv_lock) if uv_lock.is_file() else None,
    }


def assert_source_snapshot_unchanged(root: Path, before: dict[str, Any]) -> None:
    """Fail if HEAD, pyproject.toml, or uv.lock drifted during build or verification."""
    after = capture_source_snapshot(root)
    drifts: list[str] = []
    for field in ("head_sha", "pyproject_sha256", "uv_lock_sha256"):
        old_val = before.get(field)
        new_val = after.get(field)
        if old_val != new_val:
            drifts.append(f"{field}: {old_val!r} -> {new_val!r}")
    if drifts:
        raise RuntimeError("Source identity drifted during release preflight: " + "; ".join(drifts))


def write_evidence_manifest(
    evidence_dir: Path,
    *,
    snapshot: dict[str, Any],
    wheel_path: Path,
    sdist_path: Path,
    uv_bin: str,
    online: bool,
    mode: str | None,
    python_versions: tuple[str, ...],
    pip_track_status: str,
) -> Path:
    """Write a non-secret preflight-manifest.json record to an external evidence directory."""
    evidence_dir.mkdir(parents=True, exist_ok=True)
    manifest = {
        "head_sha": snapshot.get("head_sha"),
        "remotes": snapshot.get("remotes") or {},
        "pyproject_sha256": snapshot.get("pyproject_sha256"),
        "uv_lock_sha256": snapshot.get("uv_lock_sha256"),
        "wheel": {
            "name": wheel_path.name,
            "path": str(wheel_path.resolve()),
            "size_bytes": wheel_path.stat().st_size,
            "sha256": _sha256_file(wheel_path),
        },
        "sdist": {
            "name": sdist_path.name,
            "path": str(sdist_path.resolve()),
            "size_bytes": sdist_path.stat().st_size,
            "sha256": _sha256_file(sdist_path),
        },
        "toolchain": {
            "python": platform.python_version(),
            "uv": _tool_version([uv_bin, "--version"]),
            "platform": platform.platform(),
        },
        "online": online,
        "mode": mode,
        "python_versions": list(python_versions),
        "checks": {
            "uv_pip_check": "PASS",
            "standard_pip_install_and_check": pip_track_status,
        },
    }
    manifest_path = evidence_dir / "preflight-manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return manifest_path


def _install_flags(online: bool) -> list[str]:
    return ["--no-cache"] if online else ["--offline"]


def _venv_flags(online: bool) -> list[str]:
    return [] if online else ["--offline"]


def _check_dependency_mode(mode: str) -> None:
    root_str = str(ROOT)
    if root_str not in sys.path:
        sys.path.append(root_str)
    from scripts.dependency_mode import audit_dependencies

    report = audit_dependencies(ROOT, mode=mode)
    if not report["ok"]:
        raise RuntimeError(f"Dependency mode audit failed ({mode}): {report['issues']}")


def _clean_env(xdg_home: Path) -> dict[str, str]:
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    env.pop("PYTHONHOME", None)
    env.pop("CORSI_NODE", None)
    env["CORSI_HOME"] = str(xdg_home / "corsi-home")
    env["XDG_CONFIG_HOME"] = str(xdg_home)
    return env


def build_distributions(uv_bin: str, out_dir: Path, *, online: bool = False) -> tuple[Path, Path]:
    """Build wheel and sdist into ``out_dir`` (refusing stale pre-existing artifacts)."""
    if out_dir.exists():
        stale = sorted([*out_dir.glob("*.whl"), *out_dir.glob("*.tar.gz")])
        if stale:
            names = [item.name for item in stale]
            raise RuntimeError(f"Refusing to build into {out_dir} with stale artifacts: {names}")
    out_dir.mkdir(parents=True, exist_ok=True)
    cmd = [uv_bin, "build", "--out-dir", str(out_dir)]
    if not online:
        cmd.insert(2, "--offline")
    _run(cmd, cwd=ROOT)
    wheels = sorted(out_dir.glob("*.whl"))
    sdists = sorted(out_dir.glob("*.tar.gz"))
    if len(wheels) != 1 or len(sdists) != 1:
        raise RuntimeError(f"Expected 1 wheel and 1 sdist in {out_dir}, got wheels={wheels}, sdists={sdists}")
    return wheels[0], sdists[0]


def check_twine(
    wheel_path: Path,
    sdist_path: Path,
    *,
    required: bool,
    online: bool,
    uv_bin: str,
) -> None:
    """Validate built wheel and sdist metadata with ``twine check --strict``."""
    twine_bin = shutil.which("twine")
    if twine_bin is not None:
        _run([twine_bin, "check", "--strict", str(wheel_path), str(sdist_path)], cwd=wheel_path.parent)
        return
    if online:
        _run([uv_bin, "tool", "run", "twine", "check", "--strict", str(wheel_path), str(sdist_path)], cwd=ROOT)
        return
    if required:
        raise RuntimeError("twine executable not found on PATH; install twine or pass --online")
    logger.warning("Skipping twine check: twine not installed and running offline.")


def audit_wheel(wheel_path: Path) -> None:
    """Verify the wheel inclusion, exclusion, license, and metadata contract."""
    with zipfile.ZipFile(wheel_path) as archive:
        infos = archive.infolist()
        meta_names = [info.filename for info in infos if info.filename.endswith(".dist-info/METADATA")]
        if len(meta_names) != 1:
            raise RuntimeError(f"Expected 1 .dist-info/METADATA entry in wheel, got {meta_names}")
        metadata_text = archive.read(meta_names[0]).decode("utf-8")
    names = [info.filename for info in infos]
    top_levels = {name.split("/", 1)[0] for name in names}
    forbidden_present = sorted(top_levels & FORBIDDEN_TOP_LEVEL)
    if forbidden_present:
        raise RuntimeError(f"Wheel contains forbidden top-level entries: {forbidden_present}")
    non_dist_tops = sorted(top for top in top_levels if top != "corsi" and not top.endswith(".dist-info"))
    if non_dist_tops:
        raise RuntimeError(f"Wheel contains unexpected top-level entries: {non_dist_tops}")
    if any("Dockerfile" in Path(name).name for name in names):
        dockerfiles = sorted(name for name in names if "Dockerfile" in Path(name).name)
        raise RuntimeError(f"Wheel must not contain Dockerfiles: {dockerfiles[:5]}")
    if any(name.startswith("corsi/config/") for name in names):
        raise RuntimeError("Wheel must not contain legacy corsi/config/ entries")
    if any(name.startswith("corsi/examples/") for name in names):
        raise RuntimeError("Wheel must not contain bundled corsi/examples/ entries")
    if any(name.startswith("corsi/lab/frontend/") for name in names):
        raise RuntimeError("Wheel must exclude source frontend directory corsi/lab/frontend/")
    if any("workspace_quickstart" in name for name in names):
        raise RuntimeError("Wheel must exclude standalone workspace_quickstart example")
    bad_weights = sorted(name for name in names if name.lower().endswith(FORBIDDEN_WEIGHT_SUFFIXES))
    if bad_weights:
        raise RuntimeError(f"Wheel contains model-weight artifacts: {bad_weights[:5]}")
    bad_tarballs = sorted(name for name in names if name.lower().endswith(FORBIDDEN_ARCHIVE_SUFFIXES))
    if bad_tarballs:
        raise RuntimeError(f"Wheel contains container image tarballs: {bad_tarballs[:5]}")
    oversized = sorted((info.filename, info.file_size) for info in infos if info.file_size > MAX_WHEEL_ENTRY_BYTES)
    if oversized:
        raise RuntimeError(f"Wheel contains oversized entries (>5MB): {oversized[:5]}")
    forbidden_segments = sorted(name for name in names if set(Path(name).parts) & FORBIDDEN_PATH_SEGMENTS)
    if forbidden_segments:
        raise RuntimeError(f"Wheel contains forbidden internal segments: {forbidden_segments[:5]}")
    forbidden_entries = sorted(set(names) & FORBIDDEN_WHEEL_ENTRIES)
    if forbidden_entries:
        raise RuntimeError(f"Wheel contains forbidden internal dev docs: {forbidden_entries}")
    forbidden_runtime = sorted(set(names) & FORBIDDEN_RUNTIME_ASSET_ENTRIES)
    if forbidden_runtime:
        raise RuntimeError(
            f"Wheel contains forbidden runtime root assets (CONTAINER_NO_FRAMEWORK_BASE): {forbidden_runtime}"
        )
    missing = [req for req in REQUIRED_WHEEL_ENTRIES if req not in names]
    if missing:
        raise RuntimeError(f"Wheel is missing required entries: {missing}")
    missing_licenses = [
        suffix for suffix in REQUIRED_LICENSE_ENTRIES if not any(entry.endswith(suffix) for entry in names)
    ]
    if missing_licenses:
        raise RuntimeError(f"Wheel is missing required license metadata entries: {missing_licenses}")
    meta_headers, _, meta_body = metadata_text.partition("\n\n")
    required_meta = (
        "Description-Content-Type: text/markdown",
        "Project-URL: Homepage",
        "Project-URL: Repository",
        "Classifier: Development Status :: 4 - Beta",
    )
    missing_meta = [item for item in required_meta if item not in meta_headers]
    if missing_meta:
        raise RuntimeError(f"Wheel METADATA is missing required fields: {missing_meta}")
    req_py_lines = [
        line.split(":", 1)[1].strip()
        for line in meta_headers.splitlines()
        if line.startswith("Requires-Python:")
    ]
    if len(req_py_lines) != 1 or SpecifierSet(req_py_lines[0]) != SpecifierSet(">=3.11,<3.14"):
        raise RuntimeError(f"Wheel METADATA has unexpected Requires-Python: {req_py_lines!r}")
    if not meta_body.strip():
        raise RuntimeError("Wheel METADATA is missing rendered README description body")


def audit_sdist(sdist_path: Path) -> None:
    """Verify required root files (including CHANGELOG.md) and container templates exist in the built sdist."""
    with tarfile.open(sdist_path, "r:gz") as archive:
        member_names = {member.name.lstrip("./") for member in archive.getmembers() if member.isfile()}
    roots = sorted({name.split("/", 1)[0] for name in member_names if "/" in name})
    if len(roots) != 1:
        raise RuntimeError(f"Expected 1 root directory inside sdist {sdist_path.name}, got {roots}")
    root_prefix = roots[0]
    missing = [item for item in REQUIRED_SDIST_FILES if f"{root_prefix}/{item}" not in member_names]
    if missing:
        raise RuntimeError(f"sdist {sdist_path.name} is missing required files: {missing}")


def rebuild_wheel_from_sdist(uv_bin: str, sdist_path: Path, scratch_dir: Path, *, online: bool = False) -> Path:
    """Extract the built sdist into a clean directory, rebuild a wheel, and audit it."""
    extract_dir = scratch_dir / "sdist-src"
    extract_dir.mkdir(parents=True, exist_ok=True)
    with tarfile.open(sdist_path, "r:gz") as archive:
        archive.extractall(extract_dir, filter="data")
    roots = [path for path in extract_dir.iterdir() if path.is_dir()]
    if len(roots) != 1:
        raise RuntimeError(f"Expected 1 source directory inside sdist {sdist_path.name}, got {roots}")
    sdist_dist = scratch_dir / "sdist-dist"
    cmd = [uv_bin, "build", "--wheel", "--out-dir", str(sdist_dist)]
    if not online:
        cmd.insert(3, "--offline")
    _run(cmd, cwd=roots[0])
    rebuilt = sorted(sdist_dist.glob("*.whl"))
    if len(rebuilt) != 1:
        raise RuntimeError(f"Expected 1 wheel rebuilt from sdist, got {rebuilt}")
    audit_wheel(rebuilt[0])
    return rebuilt[0]


def smoke_test_sdist_install(
    uv_bin: str,
    sdist_path: Path,
    wheel_path: Path,
    scratch_dir: Path,
    *,
    online: bool = False,
) -> None:
    """Verify direct sdist install, wheel reinstall, and clean uninstall in a dedicated venv."""
    venv_dir = scratch_dir / "sdist-venv"
    run_cwd = scratch_dir / "sdist-run"
    run_cwd.mkdir(parents=True, exist_ok=True)
    _run([uv_bin, "venv", *_venv_flags(online), "--python", sys.executable, str(venv_dir)], cwd=scratch_dir)
    venv_python = venv_dir / "bin" / "python"
    venv_corsi = venv_dir / "bin" / "corsi"
    env = _clean_env(scratch_dir / "sdist-xdg")

    install_opts = _install_flags(online)
    _run([uv_bin, "pip", "install", *install_opts, "--python", str(venv_python), str(sdist_path)], cwd=scratch_dir)
    check_code = (
        "from pathlib import Path; import corsi; "
        f"root = Path({str(venv_dir)!r}).resolve(); "
        "pkg = Path(corsi.__file__).resolve(); "
        "raise SystemExit(0 if pkg.is_relative_to(root) else f'leaked: {pkg}')"
    )
    _run([str(venv_python), "-c", check_code], cwd=run_cwd, env=env)
    _run([str(venv_corsi), "--version"], cwd=run_cwd, env=env)

    _run(
        [uv_bin, "pip", "install", *install_opts, "--reinstall", "--python", str(venv_python), str(wheel_path)],
        cwd=scratch_dir,
    )
    _run([str(venv_corsi), "--version"], cwd=run_cwd, env=env)

    _run([uv_bin, "pip", "uninstall", "--python", str(venv_python), "corsi"], cwd=scratch_dir)
    if venv_corsi.exists():
        raise RuntimeError(f"Expected corsi console script to be removed on uninstall: {venv_corsi}")
    probe = _run([str(venv_python), "-c", "import corsi"], cwd=run_cwd, env=env, check=False)
    if probe.returncode == 0:
        raise RuntimeError("Expected `import corsi` to fail after uninstall")


def smoke_test_python_version(
    uv_bin: str,
    wheel_path: Path,
    version: str,
    scratch_dir: Path,
    *,
    online: bool = False,
) -> None:
    """Install wheel cleanly on a target Python version and check imports and GA benchmarks."""
    venv_dir = scratch_dir / f"venv-py{version}"
    run_cwd = scratch_dir / f"run-py{version}"
    run_cwd.mkdir(parents=True, exist_ok=True)
    _run([uv_bin, "venv", *_venv_flags(online), "--python", version, str(venv_dir)], cwd=scratch_dir)
    venv_python = venv_dir / "bin" / "python"
    venv_corsi = venv_dir / "bin" / "corsi"
    _run(
        [uv_bin, "pip", "install", *_install_flags(online), "--python", str(venv_python), str(wheel_path)],
        cwd=scratch_dir,
    )
    env = _clean_env(scratch_dir / f"xdg-py{version}")
    code = f"""
from pathlib import Path
import corsi
from corsi.adapters.benchmark.registry import BENCHMARKS

pkg = Path(corsi.__file__).resolve()
venv_root = Path({str(venv_dir)!r}).resolve()
if not pkg.is_relative_to(venv_root):
    raise SystemExit(f"corsi resolved outside venv: {{pkg}}")
missing = [name for name in {GA_BENCHMARKS!r} if name not in BENCHMARKS]
if missing:
    raise SystemExit(f"Missing GA benchmarks: {{missing}}")
"""
    _run([str(venv_python), "-c", code], cwd=run_cwd, env=env)
    _run([str(venv_corsi), "--version"], cwd=run_cwd, env=env)


def _verify_core_wheel_imports_and_lab(
    venv_python: Path,
    venv_dir: Path,
    run_cwd: Path,
    env: dict[str, str],
) -> None:
    smoke_code = f"""
import importlib
import json
import tempfile
import threading
import urllib.parse
import urllib.request
from pathlib import Path
import yaml
import corsi
import corsi.application.catalog.catalog as catalog
from corsi.application.assistant_store import official_workspace
from corsi.application.doctor import preflight_example
from corsi.adapters.benchmark.registry import BENCHMARKS
from corsi.application.plan import build_plan
from corsi.lab.server import make_server
from corsi.lab.tools.rsi_lab_api import load_ownership
from corsi.orchestration.registry import builtin_registry

repo_root = Path({str(ROOT)!r}).resolve()
venv_root = Path({str(venv_dir)!r}).resolve()
pkg_file = Path(corsi.__file__).resolve()
if pkg_file.is_relative_to(repo_root):
    raise RuntimeError(f"corsi resolved to repo checkout instead of wheel: {{pkg_file}}")
if not pkg_file.is_relative_to(venv_root):
    raise RuntimeError(f"corsi resolved outside isolated venv: {{pkg_file}}")

for subpkg in {SUBPACKAGES!r}:
    mod = importlib.import_module(f"corsi.{{subpkg}}")
    mod_file = Path(mod.__file__).resolve()
    if not mod_file.is_relative_to(venv_root):
        raise RuntimeError(f"corsi.{{subpkg}} resolved outside isolated venv: {{mod_file}}")

missing_benchmarks = [name for name in {GA_BENCHMARKS!r} if name not in BENCHMARKS]
if missing_benchmarks:
    raise RuntimeError(f"Missing GA benchmarks: {{missing_benchmarks}}")

cases = catalog.official_cases()
if not isinstance(cases, dict) or not cases.get("configurations"):
    raise RuntimeError("official_cases() returned invalid catalog")
if catalog.list_examples(distribution="builtin"):
    raise RuntimeError("Expected 0 builtin examples")
fetch_names = {{item["name"] for item in catalog.list_examples(distribution="fetch")}}
games = {{"kitchen_coop", "tank_arena", "tetris_group", "werewolf_arena"}}
expected_fetch_names = {set(EXPECTED_FETCH_EXAMPLES)!r}
if fetch_names != expected_fetch_names or not set({GA_EXAMPLES!r}) <= fetch_names:
    raise RuntimeError(
        f"Unexpected fetch catalog examples: got={{sorted(fetch_names)!r}} expected={{sorted(expected_fetch_names)!r}}"
    )

registry = builtin_registry()
if not registry.list():
    raise RuntimeError("builtin_registry() returned empty registry")

with tempfile.TemporaryDirectory(prefix="corsi-presets-") as ptmp:
    preset_root = Path(ptmp)
    for preset in {GA_ALGORITHMS!r}:
        recipe = preset_root / f"{{preset}}.yaml"
        recipe.write_text(
            yaml.safe_dump(
                {{
                    "name": f"preflight-{{preset}}",
                    "target": {{"kind": "agent", "backend": "liteagent"}},
                    "orchestrator": {{"preset": preset}},
                    "evaluation": {{"benchmark": {{"use": "searchqa", "profile": "smoke"}}}},
                }},
                sort_keys=False,
            ),
            encoding="utf-8",
        )
        plan = build_plan(recipe)
        if (plan.get("algorithm") or {{}}).get("preset") != preset:
            raise RuntimeError(f"Unexpected plan payload for preset {{preset}}: {{plan!r}}")

    bad_skillopt = preset_root / "bad-skillopt.yaml"
    bad_skillopt.write_text(
        yaml.safe_dump(
            {{
                "name": "bad-skillopt",
                "target": {{"kind": "agent", "backend": "liteagent"}},
                "orchestrator": {{"preset": "skillopt"}},
                "scope": {{"editable": ["prompt"]}},
                "evaluation": {{"benchmark": {{"use": "searchqa", "profile": "smoke"}}}},
            }},
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    try:
        build_plan(bad_skillopt)
    except Exception:
        pass
    else:
        raise RuntimeError("Expected invalid prompt-only skillopt recipe to be rejected")

server = make_server(port=0)
thread = threading.Thread(target=server.serve_forever, daemon=True)
thread.start()
try:
    port = server.server_address[1]
    base = f"http://127.0.0.1:{{port}}"
    for route in ("/", "/host-bridge.js", "/assistant-markdown.css"):
        with urllib.request.urlopen(base + route, timeout=10) as resp:
            if resp.status != 200 or not resp.read():
                raise RuntimeError(f"Unexpected Lab response on {{route}}: {{resp.status}}")
    for route in ("/api/meta", "/api/bootstrap", "/api/runs", "/api/overview"):
        with urllib.request.urlopen(base + route, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            if resp.status != 200 or not data.get("success"):
                raise RuntimeError(f"Unexpected Lab JSON on {{route}}: {{data!r}}")
            if route == "/api/meta" and (
                data.get("runtime") != "standalone"
                or data.get("capabilities", {{}}).get("assistant") is not True
            ):
                raise RuntimeError(f"Unexpected /api/meta payload: {{data!r}}")
            if route == "/api/bootstrap" and (data.get("experiments") != [] or not data.get("operators")):
                raise RuntimeError(f"Unexpected blank Lab bootstrap payload: {{data!r}}")
            if route == "/api/runs" and data.get("runs") != []:
                raise RuntimeError(f"Expected empty Lab runs in blank workspace: {{data!r}}")
    query = urllib.parse.urlencode(dict(root=str(official_workspace()), refresh=1))
    with urllib.request.urlopen(base + "/api/bootstrap?" + query, timeout=15) as resp:
        rows = json.load(resp)["experiments"]
    available = {{row["benchmark"]: row for row in rows if row.get("benchmark") in games}}
    if set(available) != games:
        raise RuntimeError(f"Missing wheel game templates: {{games - set(available)}}")
    for name, row in available.items():
        check = row["preflight"]
        if check.get("unknown") or check["docker_required"]:
            raise RuntimeError(f"Unexpected game requirements: {{name}} {{check}}")
        checks = preflight_example(name)["checks"]
        if not any(c["id"] == "probe.binary.node" for c in checks):
            raise RuntimeError(f"Game node preflight probe missing: {{name}} {{checks}}")
        body = dict(action="preview-yaml", base=row["path"], name="smoke", root=str(official_workspace()))
        request = urllib.request.Request(base + "/api/experiment", data=json.dumps(body).encode(),
                                         headers={{"Content-Type": "application/json"}})
        with urllib.request.urlopen(request, timeout=15) as resp:
            recipe = yaml.safe_load(json.load(resp)["content"])
        for key in ("source", "context"):
            resource = Path(recipe["target"][key])
            if not resource.is_relative_to(venv_root) or not resource.is_dir():
                raise RuntimeError(f"Missing {{name}} {{key}}: {{resource}}")
        service = recipe["orchestrator"]["operators"]["optimize"]["config"].get("session_service")
        if service:
            getattr(importlib.import_module(service["module"]), service["name"])
finally:
    server.shutdown()
    server.server_close()
    load_ownership().release_all()
"""
    _run([str(venv_python), "-c", smoke_code], cwd=run_cwd, env=env)


def _verify_cli_surface(venv_corsi: Path, run_cwd: Path, env: dict[str, str]) -> None:
    _run([str(venv_corsi), "--version"], cwd=run_cwd, env=env)
    _run([str(venv_corsi), "--help"], cwd=run_cwd, env=env)
    for command in PUBLIC_CLI_COMMANDS:
        _run([str(venv_corsi), command, "--help"], cwd=run_cwd, env=env)
    for argv in (
        ["doctor", "--format", "json"],
        ["example", "list", "--format", "json"],
        ["example", "show", "hello_world", "--format", "json"],
        ["harness", "list", "--format", "json"],
    ):
        done = _run([str(venv_corsi), *argv], cwd=run_cwd, env=env)
        json.loads(done.stdout)
    _run([str(venv_corsi), "init", "--dir", "demo"], cwd=run_cwd, env=env)
    plan_done = _run(
        [str(venv_corsi), "plan", "--config", "demo/recipe.yaml", "--format", "json"],
        cwd=run_cwd,
        env=env,
    )
    plan_payload = json.loads(plan_done.stdout)
    if (plan_payload.get("algorithm") or {}).get("preset") != "gepa":
        raise RuntimeError(f"Unexpected plan payload from wheel init: {plan_payload!r}")


def validate_catalog_examples(root: Path = ROOT) -> list[str]:
    """Verify every `fetch` example directory and its required_files exist under `root`."""
    catalog_path = root / "corsi" / "application" / "catalog" / "catalog.yaml"
    if not catalog_path.is_file():
        raise FileNotFoundError(f"Missing catalog manifest: {catalog_path}")
    data = yaml.safe_load(catalog_path.read_text(encoding="utf-8")) or {}
    examples = data.get("examples") or {}
    checked: list[str] = []
    for name, meta in examples.items():
        if not isinstance(meta, dict) or meta.get("distribution") != "fetch":
            continue
        example_dir = (root / str(meta.get("path") or f"examples/{name}")).resolve()
        if not example_dir.is_dir():
            raise FileNotFoundError(f"Missing standalone example directory for {name}: {example_dir}")
        missing = [rel for rel in (meta.get("required_files") or ()) if not (example_dir / rel).is_file()]
        if missing:
            raise FileNotFoundError(f"Example {name} is missing required files: {missing}")
        checked.append(str(name))
    return checked


def _build_local_example_git_repo(repo_dir: Path, version: str) -> str:
    git_bin = shutil.which("git")
    if git_bin is None:
        raise RuntimeError("git executable not found on PATH for offline example fetch verification")
    repo_dir.mkdir(parents=True, exist_ok=True)
    shutil.copytree(
        ROOT / "examples",
        repo_dir / "examples",
        ignore=shutil.ignore_patterns(
            ".git",
            "__pycache__",
            ".venv",
            ".pytest_cache",
            "local_runs",
            "runs",
            ".DS_Store",
            ".env",
            "*.pyc",
        ),
    )
    git_env = dict(os.environ)
    for git_var in (
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_COMMON_DIR",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    ):
        git_env.pop(git_var, None)
    git_env["GIT_AUTHOR_NAME"] = "CO-RSI Preflight"
    git_env["GIT_AUTHOR_EMAIL"] = "preflight@example.invalid"
    git_env["GIT_COMMITTER_NAME"] = "CO-RSI Preflight"
    git_env["GIT_COMMITTER_EMAIL"] = "preflight@example.invalid"
    _run([git_bin, "init", "-q"], cwd=repo_dir, env=git_env)
    _run([git_bin, "symbolic-ref", "HEAD", "refs/heads/develop"], cwd=repo_dir, env=git_env)
    _run([git_bin, "add", "examples"], cwd=repo_dir, env=git_env)
    _run([git_bin, "commit", "-q", "-m", "fixture examples"], cwd=repo_dir, env=git_env)
    tag_name = f"v{version.lstrip('v')}"
    _run([git_bin, "tag", tag_name], cwd=repo_dir, env=git_env)
    return _run([git_bin, "rev-parse", "HEAD"], cwd=repo_dir, env=git_env).stdout.strip()


def _pick_representative(candidates: tuple[str, ...], preferred: str) -> str:
    return preferred if preferred in candidates else candidates[0]


def _verify_example_fetch_suite(
    venv_python: Path,
    venv_corsi: Path,
    run_cwd: Path,
    scratch_dir: Path,
    env: dict[str, str],
) -> Path:
    if not GA_EXAMPLES:
        raise RuntimeError("No GA fetch examples discovered in corsi/application/catalog/catalog.yaml")
    ws_candidates = GA_EXAMPLES_BY_KIND.get("workspace") or GA_EXAMPLES
    ws_example = _pick_representative(ws_candidates, "workspace_quickstart")
    neg_example = _pick_representative(GA_EXAMPLES, "hello_world")

    version_out = _run(
        [str(venv_python), "-c", "import corsi; print(corsi.__version__, end='')"],
        cwd=run_cwd,
        env=env,
    ).stdout.strip()
    fixture_repo = scratch_dir / "example-fixture-repo"
    fixture_commit = _build_local_example_git_repo(fixture_repo, version_out)
    fetch_env = dict(env)
    fetch_env["CORSI_EXAMPLE_SOURCE"] = fixture_repo.resolve().as_uri()

    workspace_dir = run_cwd / f"fetched-{ws_example}"
    for example_name in GA_EXAMPLES:
        dest = run_cwd / f"fetched-{example_name}"
        fetched_done = _run(
            [str(venv_corsi), "example", "fetch", example_name, "--dest", str(dest), "--format", "json"],
            cwd=run_cwd,
            env=fetch_env,
        )
        fetched_payload = json.loads(fetched_done.stdout)
        if fetched_payload.get("commit") != fixture_commit:
            raise RuntimeError(f"Unexpected commit for fetched {example_name}: {fetched_payload!r}")
        if (dest / ".git").exists():
            raise RuntimeError(f"Fetched example directory must not retain .git: {dest}")
        refetch = _run(
            [str(venv_corsi), "example", "fetch", example_name, "--dest", str(dest)],
            cwd=run_cwd,
            env=fetch_env,
            check=False,
        )
        if refetch.returncode == 0:
            raise RuntimeError(f"Expected overwrite protection to reject re-fetch of {example_name}")
        _run(
            [str(venv_corsi), "example", "fetch", example_name, "--dest", str(dest), "--force"],
            cwd=run_cwd,
            env=fetch_env,
        )
        plan_done = _run(
            [str(venv_corsi), "plan", "--config", str(dest / "recipe.yaml"), "--format", "json"],
            cwd=run_cwd,
            env=fetch_env,
        )
        plan_data = json.loads(plan_done.stdout)
        if example_name == "hello_world" and (plan_data.get("evaluation") or {}).get("benchmark") != "hello_world":
            raise RuntimeError(f"Unexpected plan payload from fetched hello_world: {plan_data!r}")
        if example_name in GA_EXAMPLES_BY_KIND.get("workspace", ()) and plan_data.get("kind") != "workspace":
            raise RuntimeError(f"Unexpected plan payload from fetched {example_name}: {plan_data!r}")

    offline_source = scratch_dir / "offline-examples-dir"
    shutil.copytree(ROOT / "examples" / ws_example, offline_source)
    offline_dest = run_cwd / f"offline-{ws_example}"
    _run(
        [
            str(venv_corsi),
            "example",
            "fetch",
            ws_example,
            "--source",
            str(offline_source),
            "--dest",
            str(offline_dest),
        ],
        cwd=run_cwd,
        env=env,
    )

    bad_dest = run_cwd / f"invalid-ref-{neg_example}"
    bad_ref_res = _run(
        [
            str(venv_corsi),
            "example",
            "fetch",
            neg_example,
            "--ref",
            "nonexistent-ref-xyz",
            "--dest",
            str(bad_dest),
        ],
        cwd=run_cwd,
        env=fetch_env,
        check=False,
    )
    if bad_ref_res.returncode == 0:
        raise RuntimeError("Expected nonexistent --ref to fail `corsi example fetch`")
    if bad_dest.exists():
        raise RuntimeError(f"Failed fetch must not leave destination directory: {bad_dest}")
    return workspace_dir


def _assert_no_secret_in_dir(root: Path, secret: str) -> None:
    if not root.is_dir():
        return
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        try:
            content = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        if secret in content:
            raise RuntimeError(f"Plaintext sentinel secret leaked in {path}")


def _verify_workspace_execution_and_lab(
    venv_python: Path,
    venv_corsi: Path,
    workspace_dir: Path,
    scratch_dir: Path,
    env: dict[str, str],
) -> None:
    lab_root = scratch_dir / "ws-lab"
    eval_dir = lab_root / "local_runs" / "ws-eval"
    (lab_root / "local_runs").mkdir(parents=True, exist_ok=True)
    secret_env = dict(env)
    secret_env["CORSI_MODEL_API_KEY"] = SENTINEL_SECRET
    secret_env["OPENAI_API_KEY"] = SENTINEL_SECRET
    recipe = workspace_dir / "recipe.yaml"

    outputs: list[str] = []
    prep_done = _run(
        [str(venv_corsi), "prepare", "--config", str(recipe), "--output", str(eval_dir), "--format", "json"],
        cwd=workspace_dir,
        env=secret_env,
    )
    outputs.extend([prep_done.stdout, prep_done.stderr])
    prep_payload = json.loads(prep_done.stdout)
    root_id = str(prep_payload.get("root_id") or "")
    if prep_payload.get("status") != "prepared" or not root_id:
        raise RuntimeError(f"Unexpected prepare payload for workspace_quickstart: {prep_payload!r}")

    eval_done = _run(
        [
            str(venv_corsi),
            "evaluate",
            "--output",
            str(eval_dir),
            "--snapshot",
            root_id,
            "--split",
            "train",
            "--evaluation-id",
            "baseline-train",
            "--format",
            "json",
        ],
        cwd=workspace_dir,
        env=secret_env,
    )
    outputs.extend([eval_done.stdout, eval_done.stderr])
    eval_payload = json.loads(eval_done.stdout)
    if eval_payload.get("complete") is not True or len(eval_payload.get("items") or []) != 4:
        raise RuntimeError(f"Unexpected evaluate payload for workspace_quickstart: {eval_payload!r}")

    for argv in (
        ["report", "--output", str(eval_dir)],
        ["checkpoint", "list", "--source", str(eval_dir), "--format", "json"],
    ):
        done = _run([str(venv_corsi), *argv], cwd=workspace_dir, env=secret_env)
        outputs.append(done.stdout)
        outputs.append(done.stderr)
        if argv[0] == "checkpoint":
            json.loads(done.stdout)

    if any(SENTINEL_SECRET in text for text in outputs):
        raise RuntimeError("Plaintext sentinel secret leaked in CLI stdout/stderr")
    _assert_no_secret_in_dir(eval_dir, SENTINEL_SECRET)

    lab_code = f"""
import json
import threading
import urllib.request
from pathlib import Path
from corsi.lab.server import make_server
from corsi.lab.tools.rsi_lab_api import load_ownership

server = make_server(Path({str(lab_root)!r}), port=0)
thread = threading.Thread(target=server.serve_forever, daemon=True)
thread.start()
try:
    base = f"http://127.0.0.1:{{server.server_address[1]}}"
    with urllib.request.urlopen(base + "/api/runs", timeout=10) as resp:
        data = json.loads(resp.read().decode("utf-8"))
        if resp.status != 200 or not data.get("success") or not data.get("runs"):
            raise RuntimeError(f"Expected non-empty Lab runs payload: {{data!r}}")
    with urllib.request.urlopen(base + "/api/overview", timeout=10) as resp:
        overview = json.loads(resp.read().decode("utf-8"))
        if resp.status != 200 or not overview.get("success"):
            raise RuntimeError(f"Unexpected Lab overview payload: {{overview!r}}")
finally:
    server.shutdown()
    server.server_close()
    load_ownership().release_all()
"""
    _run([str(venv_python), "-c", lab_code], cwd=workspace_dir, env=secret_env)


def smoke_test_pip_install(wheel_path: Path, scratch_dir: Path) -> None:
    """Install the built wheel with standard pip (no-cache) and verify `pip check` + isolated import."""
    venv_dir = scratch_dir / "pip-venv"
    run_cwd = scratch_dir / "pip-run"
    run_cwd.mkdir(parents=True, exist_ok=True)
    _run([sys.executable, "-m", "venv", str(venv_dir)], cwd=scratch_dir)
    venv_python = venv_dir / "bin" / "python"
    venv_corsi = venv_dir / "bin" / "corsi"
    env = _clean_env(scratch_dir / "pip-xdg")

    _run([str(venv_python), "-m", "pip", "install", "--no-cache-dir", str(wheel_path)], cwd=scratch_dir, env=env)
    _run([str(venv_python), "-m", "pip", "check"], cwd=scratch_dir, env=env)
    check_code = (
        "from pathlib import Path; import corsi; "
        f"root = Path({str(venv_dir)!r}).resolve(); "
        "pkg = Path(corsi.__file__).resolve(); "
        "raise SystemExit(0 if pkg.is_relative_to(root) else f'leaked: {pkg}')"
    )
    _run([str(venv_python), "-c", check_code], cwd=run_cwd, env=env)
    _run([str(venv_corsi), "--version"], cwd=run_cwd, env=env)


def smoke_test_installed_wheel(
    uv_bin: str,
    wheel_path: Path,
    scratch_dir: Path,
    *,
    online: bool = False,
) -> None:
    """Install the built wheel in an isolated temp venv and run expanded L2/L3/L4/L5/L6 checks."""
    venv_dir = scratch_dir / "venv"
    run_cwd = scratch_dir / "run"
    run_cwd.mkdir(parents=True, exist_ok=True)
    _run([uv_bin, "venv", *_venv_flags(online), "--python", sys.executable, str(venv_dir)], cwd=scratch_dir)
    venv_python = venv_dir / "bin" / "python"
    venv_corsi = venv_dir / "bin" / "corsi"
    _run(
        [uv_bin, "pip", "install", *_install_flags(online), "--python", str(venv_python), str(wheel_path)],
        cwd=scratch_dir,
    )
    _run([uv_bin, "pip", "check", "--python", str(venv_python)], cwd=scratch_dir)
    env = _clean_env(scratch_dir / "xdg")

    _verify_core_wheel_imports_and_lab(venv_python, venv_dir, run_cwd, env)
    _verify_cli_surface(venv_corsi, run_cwd, env)
    workspace_dir = _verify_example_fetch_suite(venv_python, venv_corsi, run_cwd, scratch_dir, env)
    _verify_workspace_execution_and_lab(venv_python, venv_corsi, workspace_dir, scratch_dir, env)

    pkg_test_env = dict(env)
    pkg_test_env["CORSI_INSTALLED_PYTHON"] = str(venv_python)
    _run(
        [sys.executable, "-m", "pytest", str(ROOT / "tests/system_tests/packaging/test_swebench_wheel.py"), "-q"],
        cwd=ROOT,
        env=pkg_test_env,
    )


def validate_uv_lock(root: Path = ROOT, *, online: bool = False) -> None:
    """Verify uv.lock exists and matches pyproject.toml."""
    lock_path = root / "uv.lock"
    if not lock_path.is_file():
        raise FileNotFoundError(f"Missing uv.lock under {root}")
    uv_bin = shutil.which("uv")
    if uv_bin is None:
        raise RuntimeError("uv executable not found on PATH for uv.lock validation")
    cmd = [uv_bin, "lock", "--check"]
    if not online:
        cmd.append("--offline")
    _run(cmd, cwd=root)


def validate_catalog_recipes(root: Path = ROOT) -> list[str]:
    """Verify every recipe referenced in catalog.yaml exists and parses with load_config."""
    catalog_path = root / "corsi" / "application" / "catalog" / "catalog.yaml"
    if not catalog_path.is_file():
        raise FileNotFoundError(f"Missing catalog manifest: {catalog_path}")
    data = yaml.safe_load(catalog_path.read_text(encoding="utf-8")) or {}
    examples = data.get("examples") or {}
    root_str = str(root.resolve())
    inserted = False
    if root_str not in sys.path:
        sys.path.append(root_str)
        inserted = True
    try:
        from corsi.application.recipe.loader import load_config

        checked: list[str] = []
        seen: set[tuple[str, str]] = set()
        for name, meta in examples.items():
            if not isinstance(meta, dict):
                continue
            candidates: list[tuple[str, str]] = []
            if isinstance(meta.get("recipe"), str) and meta["recipe"].strip():
                candidates.append((str(name), str(meta["recipe"]).strip()))
            raw_modes = meta.get("execution_modes")
            if isinstance(raw_modes, dict):
                for mode_name, mode_cfg in raw_modes.items():
                    if isinstance(mode_cfg, dict) and isinstance(mode_cfg.get("recipe"), str) and mode_cfg["recipe"]:
                        candidates.append((f"{name}:{mode_name}", str(mode_cfg["recipe"]).strip()))
            for label, recipe_rel in candidates:
                key = (label, recipe_rel)
                if key in seen:
                    continue
                seen.add(key)
                recipe_path = (root / recipe_rel).resolve()
                if not recipe_path.is_file():
                    raise FileNotFoundError(f"Example {label} references missing recipe: {recipe_rel}")
                try:
                    load_config(recipe_path, components=False)
                except Exception as exc:
                    raise RuntimeError(
                        f"Example {label} recipe {recipe_rel} failed to parse ({type(exc).__name__}): {exc}"
                    ) from exc
                checked.append(f"{label}={recipe_rel}")
        return checked
    finally:
        if inserted and root_str in sys.path:
            sys.path.remove(root_str)


_CONCRETE_CONTAINER_PROBES = frozenset(
    {"docker_image", "harness_ready", "file_exists", "env_path_exists", "python_module"}
)


def validate_catalog_container_probes(root: Path = ROOT) -> list[str]:
    """Reject container_image entries that only declare a bare docker binary probe."""
    catalog_path = root / "corsi" / "application" / "catalog" / "catalog.yaml"
    if not catalog_path.is_file():
        raise FileNotFoundError(f"Missing catalog manifest: {catalog_path}")
    data = yaml.safe_load(catalog_path.read_text(encoding="utf-8")) or {}
    examples = data.get("examples") or {}
    checked: list[str] = []
    for name, meta in examples.items():
        if not isinstance(meta, dict):
            continue
        targets: list[tuple[str, dict[str, Any]]] = [(str(name), meta)]
        raw_modes = meta.get("execution_modes")
        if isinstance(raw_modes, dict):
            for mode_name, mode_cfg in raw_modes.items():
                if isinstance(mode_cfg, dict):
                    merged = dict(meta)
                    merged.update(mode_cfg)
                    targets.append((f"{name}:{mode_name}", merged))
        for label, cfg in targets:
            if cfg.get("readiness_tier") != "container_image":
                continue
            probes = cfg.get("preflight_probes") or []
            runtime_image = str(cfg.get("runtime_image") or "").strip()
            has_concrete = bool(runtime_image) or any(
                isinstance(probe, dict) and probe.get("kind") in _CONCRETE_CONTAINER_PROBES for probe in probes
            )
            if not has_concrete:
                raise RuntimeError(
                    f"Container example {label} only declares a bare docker probe without concrete image or "
                    "prerequisite probes"
                )
            checked.append(label)
    return checked


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    args = _parse_args(argv)
    if args.check_catalog:
        checked_examples = validate_catalog_examples(ROOT)
        checked_recipes = validate_catalog_recipes(ROOT)
        checked_containers = validate_catalog_container_probes(ROOT)
        validate_uv_lock(ROOT, online=args.online)
        logger.info(
            "Verified %d fetch example(s), %d recipe(s), %d container probe spec(s), and uv.lock",
            len(checked_examples),
            len(checked_recipes),
            len(checked_containers),
        )
        return 0
    if args.mode:
        _check_dependency_mode(args.mode)
    validate_catalog_examples(ROOT)
    validate_catalog_recipes(ROOT)
    validate_catalog_container_probes(ROOT)
    validate_uv_lock(ROOT, online=args.online)
    uv_bin = shutil.which("uv")
    if uv_bin is None:
        raise RuntimeError("uv executable not found on PATH")
    require_twine = args.require_twine or args.mode == "release"
    python_versions = _parse_python_versions(args.python_versions)

    with tempfile.TemporaryDirectory(prefix="corsi-release-preflight-") as tmp:
        scratch = Path(tmp)
        source_snapshot = capture_source_snapshot(ROOT)
        dist_dir = args.dist_dir.resolve() if args.dist_dir else scratch / "dist"
        wheel_path, sdist_path = build_distributions(uv_bin, dist_dir, online=args.online)
        assert_source_snapshot_unchanged(ROOT, source_snapshot)
        audit_wheel(wheel_path)
        audit_sdist(sdist_path)
        check_twine(wheel_path, sdist_path, required=require_twine, online=args.online, uv_bin=uv_bin)
        rebuilt_wheel = rebuild_wheel_from_sdist(uv_bin, sdist_path, scratch, online=args.online)

        workers = max(2, 3 + len(python_versions)) if args.online else max(2, 2 + len(python_versions))
        pip_track_status = "PASS" if args.online else "SKIPPED_OFFLINE"
        if not args.online:
            logger.info("Skipping standard online `pip install --no-cache-dir` + `pip check` track (offline mode).")
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [
                pool.submit(
                    smoke_test_sdist_install,
                    uv_bin,
                    sdist_path,
                    rebuilt_wheel,
                    scratch / "sdist-track",
                    online=args.online,
                ),
                pool.submit(
                    smoke_test_installed_wheel,
                    uv_bin,
                    rebuilt_wheel,
                    scratch / "isolated",
                    online=args.online,
                ),
            ]
            if args.online:
                futures.append(pool.submit(smoke_test_pip_install, rebuilt_wheel, scratch / "pip-track"))
            for version in python_versions:
                futures.append(
                    pool.submit(
                        smoke_test_python_version,
                        uv_bin,
                        rebuilt_wheel,
                        version,
                        scratch / f"py-{version}",
                        online=args.online,
                    )
                )
            for future in futures:
                future.result()

        assert_source_snapshot_unchanged(ROOT, source_snapshot)
        if args.evidence_dir is not None:
            manifest_path = write_evidence_manifest(
                args.evidence_dir.expanduser().resolve(),
                snapshot=source_snapshot,
                wheel_path=wheel_path,
                sdist_path=sdist_path,
                uv_bin=uv_bin,
                online=args.online,
                mode=args.mode,
                python_versions=python_versions,
                pip_track_status=pip_track_status,
            )
            logger.info("Evidence manifest written to: %s", manifest_path)

        logger.info(
            "Release preflight passed: head=%s wheel=%s (%dB sha256=%s) sdist=%s (%dB sha256=%s) "
            "rebuilt_from_sdist=%s pip_track=%s",
            source_snapshot.get("head_sha") or "unknown",
            wheel_path.name,
            wheel_path.stat().st_size,
            _sha256_file(wheel_path),
            sdist_path.name,
            sdist_path.stat().st_size,
            _sha256_file(sdist_path),
            rebuilt_wheel.name,
            pip_track_status,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
