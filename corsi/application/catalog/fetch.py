# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Fetch, verify, and safely unpack official standalone examples."""

from __future__ import annotations

import hashlib
import io
import json
import os
import posixpath
import shutil
import tarfile
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from corsi import __version__
from corsi.application.catalog.catalog import get_example, load_catalog

_HTTP_SCHEMES = frozenset({"http", "https"})
_ARCHIVE_READ_LIMIT = 128 * 1024 * 1024


def default_base_url(version: str) -> str:
    """Return the default release archive base URL, respecting CORSI_EXAMPLE_BASE_URL."""
    override = os.environ.get("CORSI_EXAMPLE_BASE_URL", "").strip()
    if override:
        return override.rstrip("/")
    catalog = load_catalog()
    repo = str(catalog.get("release_repository") or "https://gitcode.com/openJiuwen/co-rsi").rstrip("/")
    return f"{repo}/releases/download/v{version}"


def parse_sha256sums(text: str) -> dict[str, str]:
    """Parse `<sha256>  <filename>` entries from SHA256SUMS text."""
    digests: dict[str, str] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        parts = stripped.split()
        if len(parts) < 2:
            continue
        digest_hex, filename = parts[0].lower(), parts[-1].lstrip("*")
        digests[Path(filename).name] = digest_hex
    return digests


def _safe_member_parts(member_name: str, *, expected_prefix: str) -> tuple[str, ...]:
    normalized = member_name.strip()
    if not normalized or normalized == ".":
        return ()
    if "\\" in normalized or normalized.startswith("/"):
        raise ValueError(f"Unsafe archive member path: {member_name!r}")
    clean = posixpath.normpath(normalized)
    raw_parts = tuple(part for part in clean.split("/") if part and part != ".")
    if not raw_parts:
        return ()
    if any(part == ".." for part in raw_parts):
        raise ValueError(f"Path traversal in archive member: {member_name!r}")
    if raw_parts[0] == expected_prefix:
        raw_parts = raw_parts[1:]
    return raw_parts


def safe_extract_tar_gz(archive_bytes: bytes, staging_dir: Path, *, expected_prefix: str) -> None:
    """Validate and extract gzip tar archive strictly inside `staging_dir`."""
    root = staging_dir.resolve()
    root.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:gz") as archive:
        for member in archive.getmembers():
            is_special = member.issym() or member.islnk() or member.isdev() or member.isfifo()
            if is_special:
                raise ValueError(f"Forbidden link or special archive entry: {member.name!r}")
            if not (member.isreg() or member.isdir()):
                raise ValueError(f"Unsupported archive entry type for {member.name!r}")
            parts = _safe_member_parts(member.name, expected_prefix=expected_prefix)
            if not parts:
                continue
            target = (root.joinpath(*parts)).resolve()
            if target != root and not target.is_relative_to(root):
                raise ValueError(f"Archive member escapes destination: {member.name!r}")
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            extracted = archive.extractfile(member)
            if extracted is None:
                raise ValueError(f"Unreadable file entry in archive: {member.name!r}")
            target.parent.mkdir(parents=True, exist_ok=True)
            with extracted:
                target.write_bytes(extracted.read())
            if member.mode & 0o111:
                os.chmod(target, 0o755)


def _fetch_http_bytes(url: str) -> bytes:
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in _HTTP_SCHEMES or not parsed.netloc:
        raise ValueError(f"Unsupported example fetch URL (expected http/https): {url!r}")
    request = urllib.request.Request(url, headers={"User-Agent": f"corsi/{__version__}"})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:  # noqa: S310
            data = response.read(_ARCHIVE_READ_LIMIT + 1)
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Failed to download {url}: {exc}") from exc
    if len(data) > _ARCHIVE_READ_LIMIT:
        raise ValueError(f"Downloaded example archive exceeds size limit ({_ARCHIVE_READ_LIMIT} bytes): {url}")
    return data


def _digest_from_local_metadata(directory: Path, archive_name: str, example_name: str) -> str | None:
    sums_path = directory / "SHA256SUMS.txt"
    if sums_path.is_file():
        digest = parse_sha256sums(sums_path.read_text(encoding="utf-8")).get(archive_name)
        if digest:
            return digest
    manifest_path = directory / "examples-manifest.json"
    if manifest_path.is_file():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        entry = (manifest.get("examples") or {}).get(example_name) or {}
        if isinstance(entry.get("sha256"), str):
            return entry["sha256"].lower()
    return None


def _digest_from_http_metadata(base_url: str, archive_name: str, example_name: str) -> str | None:
    base = base_url.rstrip("/")
    try:
        sums_raw = _fetch_http_bytes(f"{base}/SHA256SUMS.txt").decode("utf-8")
        digest = parse_sha256sums(sums_raw).get(archive_name)
        if digest:
            return digest
    except (RuntimeError, UnicodeDecodeError):
        pass
    try:
        manifest_raw = _fetch_http_bytes(f"{base}/examples-manifest.json").decode("utf-8")
        manifest = json.loads(manifest_raw)
        entry = (manifest.get("examples") or {}).get(example_name) or {}
        if isinstance(entry.get("sha256"), str):
            return entry["sha256"].lower()
    except (RuntimeError, UnicodeDecodeError, json.JSONDecodeError):
        pass
    return None


def _load_archive_and_digest(
    *,
    example_name: str,
    archive_name: str,
    version: str,
    source: str | None,
    expected_sha256: str | None,
) -> tuple[bytes, str, str]:
    provided_sha = expected_sha256.strip().lower() if expected_sha256 else None
    source_value = source.strip() if source else default_base_url(version)
    parsed = urllib.parse.urlsplit(source_value)
    if parsed.scheme in _HTTP_SCHEMES:
        base_url = source_value.rstrip("/")
        archive_url = source_value if source_value.endswith(".tar.gz") else f"{base_url}/{archive_name}"
        manifest_base = source_value.rsplit("/", 1)[0] if source_value.endswith(".tar.gz") else base_url
        digest = provided_sha or _digest_from_http_metadata(manifest_base, archive_name, example_name)
        if not digest:
            raise ValueError(f"Missing SHA-256 checksum for {archive_name} under {manifest_base}")
        return _fetch_http_bytes(archive_url), digest, archive_url

    local_source = Path(source_value).expanduser().resolve()
    if local_source.is_file():
        digest = provided_sha or _digest_from_local_metadata(local_source.parent, local_source.name, example_name)
        if not digest:
            raise ValueError(f"Missing SHA-256 checksum for archive file: {local_source}")
        return local_source.read_bytes(), digest, str(local_source)
    if local_source.is_dir():
        archive_file = local_source / archive_name
        if not archive_file.is_file():
            raise FileNotFoundError(f"Missing archive {archive_name} in source directory {local_source}")
        digest = provided_sha or _digest_from_local_metadata(local_source, archive_name, example_name)
        if not digest:
            raise ValueError(f"Missing SHA-256 checksum for {archive_name} in {local_source}")
        return archive_file.read_bytes(), digest, str(archive_file)
    raise FileNotFoundError(f"Example archive source does not exist: {source_value}")


def _verify_required_files(staging_dir: Path, required_files: list[str], *, name: str) -> None:
    missing = [rel for rel in required_files if not (staging_dir / rel).is_file()]
    if missing:
        raise ValueError(f"Fetched example {name!r} is incomplete; missing required files: {missing}")


def _ensure_dest_writable(dest: Path, *, force: bool) -> None:
    if not dest.exists():
        return
    if dest.is_file() or any(dest.iterdir()):
        if not force:
            raise FileExistsError(
                f"Destination already exists and is non-empty: {dest} (pass --force to overwrite)"
            )


def _promote_staging_dir(staging_dir: Path, dest: Path, *, force: bool) -> None:
    if dest.exists():
        if dest.is_file() or dest.is_symlink():
            dest.unlink()
        elif force:
            shutil.rmtree(dest)
        else:
            dest.rmdir()
    shutil.move(str(staging_dir), str(dest))


def fetch_example(
    name: str,
    *,
    dest: Path,
    version: str | None = None,
    source: str | None = None,
    force: bool = False,
    expected_sha256: str | None = None,
) -> dict:
    """Download/load, SHA-256 verify, and safely materialize an official example into `dest`."""
    entry = get_example(name)
    resolved_dest = Path(dest).expanduser().resolve()
    _ensure_dest_writable(resolved_dest, force=force)
    ver = version or __version__
    required_files = list(entry.get("required_files") or [])

    resolved_dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=resolved_dest.parent, prefix=f".{name}-stage-") as tmp_root:
        staging_dir = Path(tmp_root) / "content"
        archive_template = str(entry.get("archive") or f"corsi-example-{name}-{{version}}.tar.gz")
        archive_name = archive_template.format(version=ver)
        archive_bytes, expected_digest, resolved_source = _load_archive_and_digest(
            example_name=name,
            archive_name=archive_name,
            version=ver,
            source=source,
            expected_sha256=expected_sha256,
        )
        actual_sha256 = hashlib.sha256(archive_bytes).hexdigest().lower()
        if actual_sha256 != expected_digest.lower():
            raise ValueError(
                f"SHA-256 mismatch for {archive_name}: expected {expected_digest.lower()}, got {actual_sha256}"
            )
        safe_extract_tar_gz(archive_bytes, staging_dir, expected_prefix=name)
        _verify_required_files(staging_dir, required_files, name=name)
        _promote_staging_dir(staging_dir, resolved_dest, force=force)
        return {
            "name": name,
            "version": ver,
            "distribution": "fetch",
            "maturity": entry.get("maturity"),
            "destination": str(resolved_dest),
            "sha256": actual_sha256,
            "source": resolved_source,
            "required_files_verified": True,
        }
