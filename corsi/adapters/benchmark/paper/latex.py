# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Reproducible LaTeX build in a fixed docker image (D-08), \
cached by source content hash + image digest.

The container runs with no network, no capabilities and no shell escape; \
the source tree is copied into a
scratch directory so the caller's files are never written. Guardrail and benchmark share one cache.
"""

import hashlib
import json
import os
import re
import shlex
import shutil
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path

from corsi.substrate.process.command import run

LOG_TAIL_CHARS = 4000
_UNDEF_REF = re.compile(r"LaTeX Warning: Reference [`']([^']+)' on page \d+ undefined")
_UNDEF_CITE = re.compile(
    r"(?:LaTeX|Package natbib) Warning: Citation [`']([^']+)' on page \d+ undefined"
)
_PAGES = re.compile(r"Output written on \S+ \((\d+) pages?")
_ERROR = re.compile(r"^! .*$", re.M)


@dataclass
class BuildResult:
    ok: bool
    key: str
    log_tail: str
    pages: int | None = None
    pdf_path: str | None = None
    errors: list = field(default_factory=list)
    undefined_refs: list = field(default_factory=list)
    undefined_citations: list = field(default_factory=list)
    chktex_warnings: list = field(default_factory=list)
    timed_out: bool = False
    cached: bool = False


def tree_hash(source_dir: Path) -> str:
    h = hashlib.sha256()
    for p in sorted(source_dir.rglob("*")):
        if p.is_file():
            h.update(p.relative_to(source_dir).as_posix().encode() + b"\0")
            h.update(hashlib.sha256(p.read_bytes()).digest())
    return h.hexdigest()


def image_digest(image: str, *, runner=run) -> str:
    r = runner(["docker", "image", "inspect", "--format", "{{.Id}}", image], timeout=30)
    if r["code"] != 0 or not r["stdout"].strip():
        raise RuntimeError(f"docker image {image!r} is not available; build or pull the LaTeX compiler image first")
    return r["stdout"].strip()


def parse_log(log: str) -> dict:
    pages = _PAGES.search(log)
    return {
        "pages": int(pages.group(1)) if pages else None,
        "errors": sorted(set(_ERROR.findall(log)))[:20],
        "undefined_refs": sorted(set(_UNDEF_REF.findall(log))),
        "undefined_citations": sorted(
            {k.strip() for m in _UNDEF_CITE.findall(log) for k in m.split(",")}
        ),
    }


def docker_user(*, runner=run) -> str:
    """Return the container user who owns the bind mount.

    Rootful Docker uses the caller's UID. Rootless Docker maps container UID 0
    to the unprivileged host user. Both modes drop capabilities.
    """
    if os.name == "nt":
        return "0:0"  # Docker Desktop maps the Windows bind mount through its Linux VM.
    r = runner(["docker", "info", "--format", "{{json .SecurityOptions}}"], timeout=30)
    if r["code"] == 0 and "rootless" in r["stdout"]:
        return "0:0"
    return f"{os.getuid()}:{os.getgid()}"


def docker_argv(image: str, work: Path, main: str, user: str | None = None) -> list:
    source = shlex.quote(f"./{main}")
    script = (
        f"latexmk -pdf -interaction=nonstopmode -halt-on-error -no-shell-escape {source} > "
        "/dev/null 2>&1; "
        f"code=$?; chktex -q -n1 -n8 {source} > chktex.txt 2>&1; exit $code"
    )
    host_run_dir = os.environ.get("CORSI_DOCKER_BIND_ROOT")
    mount_path = work
    if host_run_dir:
        relative = work.resolve().relative_to("/work")
        mount_path = Path(host_run_dir) / relative
    return [
        "docker",
        "run",
        "--rm",
        "--network",
        "none",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--pids-limit",
        "256",
        "--memory",
        "2g",
        "--user",
        user or docker_user(),
        "-e",
        "HOME=/tmp",
        "--mount",
        f"type=bind,source={mount_path},target=/work",
        "-w",
        "/work",
        image,
        "sh",
        "-c",
        script,
    ]


def build(
    source_dir: Path,
    *,
    image: str,
    timeout: float,
    cache_dir: Path,
    main: str = "main.tex",
    runner=run,
) -> BuildResult:
    """Compile ``source_dir/main`` (read only) and return the cached or fresh result."""
    source_dir, cache_dir = Path(source_dir), Path(cache_dir)
    key = hashlib.sha256(
        f"{tree_hash(source_dir)}|{image_digest(image, runner=runner)}|{main}".encode()
    ).hexdigest()
    entry = cache_dir / "build" / key
    if (entry / "result.json").exists():
        data = json.loads((entry / "result.json").read_text(encoding="utf-8"))
        return BuildResult(**{**data, "cached": True})

    stem = Path(main).stem
    cache_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="paper-tex-", dir=cache_dir) as tmp:
        work = Path(tmp) / "work"
        shutil.copytree(source_dir, work)
        r = runner(docker_argv(image, work, main, docker_user(runner=runner)), timeout=timeout)
        log_path = work / f"{stem}.log"
        log = log_path.read_text(encoding="utf-8", errors="replace") if log_path.exists() else ""
        chk = work / "chktex.txt"
        warnings = (
            [ln for ln in chk.read_text(errors="replace").splitlines() if ln.strip()][:50]
            if chk.exists()
            else []
        )
        parsed = parse_log(log)
        pdf = work / f"{stem}.pdf"
        ok = r["code"] == 0 and not r["timed_out"] and pdf.exists()
        entry.mkdir(parents=True, exist_ok=True)
        pdf_path = None
        if ok:
            shutil.copy2(pdf, entry / "main.pdf")
            pdf_path = str(entry / "main.pdf")
        result = BuildResult(
            ok=ok,
            key=key,
            log_tail=(log or r["stdout"] + r["stderr"])[-LOG_TAIL_CHARS:],
            pdf_path=pdf_path,
            chktex_warnings=warnings,
            timed_out=r["timed_out"],
            **parsed,
        )
    if not result.timed_out:  # a timeout may be load dependent; do not pin it in the cache
        (entry / "result.json").write_text(
            json.dumps({**asdict(result), "cached": False}), encoding="utf-8"
        )
    return result
