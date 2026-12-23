#!/usr/bin/env python3
"""Verify release packaging, wheel contents, and out-of-repo wheel installation."""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import zipfile
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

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
    "orchestration",
    "report",
    "substrate",
)
GA_ALGORITHMS = ("gepa", "ace", "ahe", "opro", "rrsi", "skillopt")
EXPERIMENTAL_ALGORITHMS = ("arbor", "dgm", "evo_harness", "hgm", "hyperagents", "meta_harness", "model_harness_rsi")
ALL_ALGORITHMS = GA_ALGORITHMS + EXPERIMENTAL_ALGORITHMS
MAX_WHEEL_ENTRY_BYTES = 5 * 1024 * 1024
FORBIDDEN_WEIGHT_SUFFIXES = (".safetensors", ".bin", ".pt", ".pth", ".ckpt", ".gguf", ".onnx")
FORBIDDEN_ARCHIVE_SUFFIXES = (".tar", ".oci")
FORBIDDEN_PATH_SEGMENTS = frozenset({".env", ".agents", "tests", "local_runs"})
REQUIRED_WHEEL_ENTRIES = (
    "corsi/__init__.py",
    # 11 core subpackages (Item 1)
    *(f"corsi/{name}/__init__.py" for name in SUBPACKAGES),
    # 13 algorithm manifests + bundled recipes (Item 2)
    *(f"corsi/algorithm/{name}/manifest.py" for name in ALL_ALGORITHMS),
    *(f"corsi/algorithm/{name}/recipe.yaml" for name in ALL_ALGORITHMS if name != "model_harness_rsi"),
    # Harnesses & capabilities (Item 3)
    "corsi/harness/capabilities.py",
    "corsi/harness/registry.py",
    "corsi/harness/liteagent/runner.py",
    "corsi/harness/jiuwenswarm/runner.py",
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
    # Container self-bootstrap assets & sandbox broker config (Item 7)
    "corsi/substrate/container/__init__.py",
    "corsi/substrate/container/registry.py",
    "corsi/substrate/container/resolver.py",
    "corsi/substrate/container/builder.py",
    "corsi/substrate/container/runtime/Dockerfile",
    "corsi/substrate/container/runtime/uv.lock",
    "corsi/substrate/container/runtime/README.md",
    "corsi/substrate/container/runtime/LICENSE",
    "corsi/substrate/container/runtime/Third_Party_Open_Source_Software_Notice.txt",
    "corsi/substrate/container/builders/codex/Dockerfile",
    "corsi/substrate/container/builders/dsh/Dockerfile",
    "corsi/substrate/container/builders/pi/Dockerfile",
    "corsi/substrate/sandbox/broker.yaml",
    # RSI Lab frontend assets (Item 8)
    "corsi/lab/static/index.html",
    "corsi/lab/server.py",
    "corsi/substrate/container/runtime/pyproject.toml",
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


def _run(argv: list[str], *, cwd: Path, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(argv, cwd=cwd, env=env, capture_output=True, text=True)
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip() or f"exit code {result.returncode}"
        raise RuntimeError(f"Command failed ({' '.join(argv)}): {detail}")
    return result


def build_distributions(uv_bin: str, out_dir: Path) -> tuple[Path, Path]:
    """Build wheel and sdist offline into ``out_dir``."""
    _run([uv_bin, "build", "--offline", "--out-dir", str(out_dir)], cwd=ROOT)
    wheels = sorted(out_dir.glob("*.whl"))
    sdists = sorted(out_dir.glob("*.tar.gz"))
    if len(wheels) != 1 or len(sdists) != 1:
        raise RuntimeError(f"Expected 1 wheel and 1 sdist in {out_dir}, got wheels={wheels}, sdists={sdists}")
    return wheels[0], sdists[0]


def audit_wheel(wheel_path: Path) -> None:
    """Verify the 13-item wheel inclusion and exclusion contract."""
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
    if any(name.startswith("corsi/config/") for name in names):
        raise RuntimeError("Wheel must not contain legacy corsi/config/ entries")
    if any(name.startswith("corsi/examples/") for name in names):
        raise RuntimeError("Wheel must not contain bundled corsi/examples/ entries")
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
    missing = [
        req for req in REQUIRED_WHEEL_ENTRIES if not any(entry == req or entry.startswith(req) for entry in names)
    ]
    if missing:
        raise RuntimeError(f"Wheel is missing required entries: {missing}")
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
    if not meta_body.strip():
        raise RuntimeError("Wheel METADATA is missing rendered README description body")


def rebuild_wheel_from_sdist(uv_bin: str, sdist_path: Path, scratch_dir: Path) -> Path:
    """Extract the built sdist into a clean directory, rebuild a wheel offline, and audit it."""
    extract_dir = scratch_dir / "sdist-src"
    extract_dir.mkdir(parents=True, exist_ok=True)
    with tarfile.open(sdist_path, "r:gz") as archive:
        archive.extractall(extract_dir, filter="data")
    roots = [path for path in extract_dir.iterdir() if path.is_dir()]
    if len(roots) != 1:
        raise RuntimeError(f"Expected 1 source directory inside sdist {sdist_path.name}, got {roots}")
    sdist_dist = scratch_dir / "sdist-dist"
    _run([uv_bin, "build", "--wheel", "--offline", "--out-dir", str(sdist_dist)], cwd=roots[0])
    rebuilt = sorted(sdist_dist.glob("*.whl"))
    if len(rebuilt) != 1:
        raise RuntimeError(f"Expected 1 wheel rebuilt from sdist, got {rebuilt}")
    audit_wheel(rebuilt[0])
    return rebuilt[0]


def smoke_test_installed_wheel(uv_bin: str, wheel_path: Path, scratch_dir: Path) -> None:
    """Install the built wheel in an isolated temp venv and smoke-test imports, CLI, and Lab HTTP."""
    venv_dir = scratch_dir / "venv"
    run_cwd = scratch_dir / "run"
    empty_lab = scratch_dir / "empty-lab"
    run_cwd.mkdir(parents=True, exist_ok=True)
    empty_lab.mkdir(parents=True, exist_ok=True)
    _run([uv_bin, "venv", "--offline", "--python", sys.executable, str(venv_dir)], cwd=scratch_dir)
    venv_python = venv_dir / "bin" / "python"
    venv_corsi = venv_dir / "bin" / "corsi"
    _run([uv_bin, "pip", "install", "--offline", "--python", str(venv_python), str(wheel_path)], cwd=scratch_dir)

    clean_env = dict(os.environ)
    clean_env.pop("PYTHONPATH", None)
    clean_env["XDG_CONFIG_HOME"] = str(scratch_dir / "xdg")

    smoke_code = f"""
import importlib
import json
import threading
import urllib.request
from pathlib import Path
import corsi
import corsi.application.catalog.catalog as catalog
from corsi.lab.server import make_server
from corsi.lab.tools.rsi_lab_api import load_ownership
from corsi.orchestration.registry import builtin_registry

repo_root = Path({str(ROOT)!r}).resolve()
venv_root = Path({str(venv_dir)!r}).resolve()
pkg_file = Path(corsi.__file__).resolve()
if pkg_file.is_relative_to(repo_root):
    raise AssertionError(f"corsi resolved to repo checkout instead of wheel: {{pkg_file}}")
if not pkg_file.is_relative_to(venv_root):
    raise AssertionError(f"corsi resolved outside isolated venv: {{pkg_file}}")

for subpkg in {SUBPACKAGES!r}:
    mod = importlib.import_module(f"corsi.{{subpkg}}")
    mod_file = Path(mod.__file__).resolve()
    if not mod_file.is_relative_to(venv_root):
        raise AssertionError(f"corsi.{{subpkg}} resolved outside isolated venv: {{mod_file}}")

cases = catalog.official_cases()
if not isinstance(cases, dict) or not cases.get("configurations"):
    raise AssertionError("official_cases() returned invalid catalog")
if catalog.list_examples(distribution="builtin"):
    raise AssertionError("Expected 0 builtin examples")
fetch_names = {{item["name"] for item in catalog.list_examples(distribution="fetch")}}
if len(fetch_names) != 24 or not {{"hello_world", "searchqa", "aime", "workspace_quickstart"}} <= fetch_names:
    raise AssertionError(f"Unexpected fetch catalog examples: {{sorted(fetch_names)!r}}")

registry = builtin_registry()
if not registry.list():
    raise AssertionError("builtin_registry() returned empty registry")

server = make_server(Path({str(empty_lab)!r}), port=0)
thread = threading.Thread(target=server.serve_forever, daemon=True)
thread.start()
try:
    port = server.server_address[1]
    base = f"http://127.0.0.1:{{port}}"
    for route in ("/", "/host-bridge.js"):
        with urllib.request.urlopen(base + route, timeout=10) as resp:
            if resp.status != 200 or not resp.read():
                raise AssertionError(f"Unexpected Lab response on {{route}}: {{resp.status}}")
    for route in ("/api/meta", "/api/bootstrap", "/api/runs", "/api/overview"):
        with urllib.request.urlopen(base + route, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            if resp.status != 200 or not data.get("success"):
                raise AssertionError(f"Unexpected Lab JSON on {{route}}: {{data!r}}")
            if route == "/api/meta" and (
                data.get("runtime") != "standalone"
                or data.get("capabilities", {{}}).get("assistant") is not False
            ):
                raise AssertionError(f"Unexpected /api/meta payload: {{data!r}}")
            if route == "/api/bootstrap" and (data.get("experiments") != [] or not data.get("operators")):
                raise AssertionError(f"Unexpected blank Lab bootstrap payload: {{data!r}}")
            if route == "/api/runs" and data.get("runs") != []:
                raise AssertionError(f"Expected empty Lab runs in blank workspace: {{data!r}}")
finally:
    server.shutdown()
    server.server_close()
    load_ownership().release_all()
"""
    _run([str(venv_python), "-c", smoke_code], cwd=run_cwd, env=clean_env)
    _run([str(venv_corsi), "--version"], cwd=run_cwd, env=clean_env)
    _run([str(venv_corsi), "--help"], cwd=run_cwd, env=clean_env)
    for argv in (
        ["doctor", "--format", "json"],
        ["example", "list", "--format", "json"],
        ["harness", "list", "--format", "json"],
        ["image", "list", "--format", "json"],
    ):
        done = _run([str(venv_corsi), *argv], cwd=run_cwd, env=clean_env)
        json.loads(done.stdout)
    _run([str(venv_corsi), "init", "--dir", "demo"], cwd=run_cwd, env=clean_env)
    plan_done = _run(
        [str(venv_corsi), "plan", "--config", "demo/recipe.yaml", "--format", "json"],
        cwd=run_cwd,
        env=clean_env,
    )
    plan_payload = json.loads(plan_done.stdout)
    algorithm = plan_payload.get("algorithm") or {}
    if algorithm.get("preset") != "gepa":
        raise RuntimeError(f"Unexpected plan payload from wheel init: {plan_payload!r}")

    # Verify real loopback HTTP archive fetch & offline plan for a catalog example.
    class _QuietHandler(SimpleHTTPRequestHandler):
        def log_message(self, fmt, *args):
            del fmt, args
            _ = self.server

    http_dir = scratch_dir / "example-archives"
    fetched_dir = run_cwd / "fetched-hello-world"
    version_out = _run(
        [str(venv_python), "-c", "import corsi; print(corsi.__version__, end='')"],
        cwd=run_cwd,
        env=clean_env,
    ).stdout.strip()
    _run(
        [
            sys.executable,
            str(ROOT / "scripts" / "build_example_archives.py"),
            "--output-dir",
            str(http_dir),
            "--version",
            version_out,
            "--example",
            "hello_world",
        ],
        cwd=ROOT,
    )
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), partial(_QuietHandler, directory=str(http_dir)))
    http_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    http_thread.start()
    try:
        fetch_env = dict(clean_env)
        fetch_env["CORSI_EXAMPLE_BASE_URL"] = f"http://127.0.0.1:{httpd.server_address[1]}"
        _run(
            [str(venv_corsi), "example", "fetch", "hello_world", "--dest", str(fetched_dir)],
            cwd=run_cwd,
            env=fetch_env,
        )
        hw_plan_done = _run(
            [str(venv_corsi), "plan", "--config", str(fetched_dir / "recipe.yaml"), "--format", "json"],
            cwd=run_cwd,
            env=fetch_env,
        )
        hw_plan = json.loads(hw_plan_done.stdout)
        if (hw_plan.get("evaluation") or {}).get("benchmark") != "hello_world":
            raise RuntimeError(f"Unexpected plan payload from fetched hello_world: {hw_plan!r}")
    finally:
        httpd.shutdown()
        httpd.server_close()

    container_ctx = scratch_dir / "container-ctx"
    container_wheel = scratch_dir / "container-wheel"
    ctx_code = (
        "from pathlib import Path\n"
        "from corsi.substrate.container.resolver import materialize_build_context\n"
        f"materialize_build_context(Path({str(container_ctx)!r}), root=None)\n"
    )
    _run([str(venv_python), "-c", ctx_code], cwd=run_cwd, env=clean_env)
    _run(
        [uv_bin, "build", "--wheel", "--offline", "--out-dir", str(container_wheel)],
        cwd=container_ctx,
        env=clean_env,
    )
    rebuilt_in_ctx = sorted(container_wheel.glob("*.whl"))
    if len(rebuilt_in_ctx) != 1:
        raise RuntimeError(f"Expected 1 wheel from container bootstrap context, got {rebuilt_in_ctx}")
    audit_wheel(rebuilt_in_ctx[0])


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    uv_bin = shutil.which("uv")
    if uv_bin is None:
        raise RuntimeError("uv executable not found on PATH")
    with tempfile.TemporaryDirectory(prefix="corsi-release-preflight-") as tmp:
        scratch = Path(tmp)
        dist_dir = scratch / "dist"
        wheel_path, sdist_path = build_distributions(uv_bin, dist_dir)
        audit_wheel(wheel_path)
        rebuilt_wheel = rebuild_wheel_from_sdist(uv_bin, sdist_path, scratch)
        smoke_test_installed_wheel(uv_bin, rebuilt_wheel, scratch / "isolated")
        logger.info(
            "Release preflight passed: wheel=%s sdist=%s rebuilt_from_sdist=%s",
            wheel_path.name,
            sdist_path.name,
            rebuilt_wheel.name,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
