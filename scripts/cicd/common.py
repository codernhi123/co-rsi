#!/usr/bin/env python3
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""CI/CD 公共基础库：提供上下文解析、OBS 客户端、GitCode 客户端、APIG 签名与检查基类。

核心结构：
1. 环境配置与日志工具：require_env、parse_*_env 与状态归一化工具，杜绝仓内硬编码。
2. RepoContext / ObsContext：基于不可变 dataclass 的仓库与 OBS 环境上下文。
3. ObsClient：封装 obsutil 按需安装、配置、JSON/文件上传与前缀下载。
4. GitCodeClient：封装 GitCode v5 API（PR 元数据、Issue、改动文件、评论与标签）。
5. ApigV11Client：封装 openLiBing APIG V11-HMAC-SHA256 签名与 JSON 请求。
6. CheckResult / BaseCheck：阶段一与阶段二检查脚本的模板方法基类。
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import logging
import math
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener, urlopen

LOG = logging.getLogger(__name__)
OUT_LOG = logging.getLogger(f"{__name__}.stdout")

DEFAULT_GITCODE_API_BASE = "https://api.gitcode.com/api/v5"
OBSUTIL_URL = "https://obs-community.obs.cn-north-1.myhuaweicloud.com/obsutil/current/obsutil_linux_amd64.tar.gz"

LABEL_RUNNING = "ci-running"
LABEL_SUCCESS = "ci-successful"
LABEL_FAILED = "ci-failed"

_EMPTY_BODY_SHA256 = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
_UNRESERVED_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_.~")


# ---- 1. 环境配置与日志工具 ----


def configure_cli_logging() -> None:
    """初始化标准错误日志与面向协议输出的标准输出日志。"""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    if not OUT_LOG.handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(logging.Formatter("%(message)s"))
        OUT_LOG.addHandler(handler)
    OUT_LOG.setLevel(logging.INFO)
    OUT_LOG.propagate = False


def require_env(name: str, *, allow_empty: bool = False) -> str:
    """读取必填环境变量，缺失或为空白时抛出 ValueError。"""
    value = os.environ.get(name, "").strip()
    if not value and not allow_empty:
        raise ValueError(f"Required environment variable {name} is missing or empty")
    return value


def parse_bool_env(name: str, default: bool = False) -> bool:
    """解析布尔类型环境变量（未设置时返回 default）。"""
    raw = os.environ.get(name, "").strip().lower()
    return raw in {"1", "true", "yes", "on"} if raw else default


def parse_int_env(name: str, default: int) -> int:
    """解析正整数环境变量（未设置时返回 default）。"""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    if not raw.isdigit() or int(raw) <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return int(raw)


def parse_float_env(name: str, default: float) -> float:
    """解析正浮点数环境变量（未设置时返回 default）。"""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    value = float(raw)
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be positive")
    return value


def normalize_status_flag(passed: bool) -> str:
    """返回 get_label 约定的状态字符串（通过为 "0"，失败为 "1"）。"""
    return "0" if passed else "1"


def sanitized_env(*strip_keys: str, extra: dict[str, str] | None = None) -> dict[str, str]:
    """基于当前环境变量构造子进程环境，剥离敏感键并合并额外变量。"""
    env = dict(os.environ)
    for key in strip_keys:
        env.pop(key, None)
    if extra:
        env.update(extra)
    return env


# ---- 2. 上下文模型 ----


@dataclass(frozen=True)
class RepoContext:
    """目标仓库与 PR 上下文。"""

    pr_id: int
    owner: str
    name: str
    api_base: str
    token: str

    @property
    def full_name(self) -> str:
        return f"{self.owner}/{self.name}"

    @classmethod
    def from_env(cls, *, pr_id_override: int | None = None, require_token: bool = True) -> RepoContext:
        """从 PR_ID、REPO_OWNER/REPO_NAME（或 REPO）、GITCODE_API_BASE、GITCODE_TOKEN 构建上下文。"""
        pr_raw = str(pr_id_override or os.environ.get("PR_ID") or "").strip()
        if not pr_raw.isdigit() or int(pr_raw) <= 0:
            raise ValueError("PR_ID environment variable (or --pr-id) must be a positive integer")

        owner = os.environ.get("REPO_OWNER", "").strip()
        name = os.environ.get("REPO_NAME", "").strip()
        repo_slug = os.environ.get("REPO", "").strip().strip("/")
        if repo_slug and "/" in repo_slug:
            slug_owner, slug_name = repo_slug.split("/", 1)
            owner = owner or slug_owner
            name = name or slug_name
        elif repo_slug and not name:
            name = repo_slug

        if not owner:
            raise ValueError("REPO_OWNER (or owner/repo in REPO) environment variable is required")
        if not name:
            raise ValueError("REPO_NAME (or REPO) environment variable is required")

        api_base = (os.environ.get("GITCODE_API_BASE") or DEFAULT_GITCODE_API_BASE).strip().rstrip("/")
        token = os.environ.get("GITCODE_TOKEN", "").strip()
        if require_token and not token:
            raise ValueError("GITCODE_TOKEN environment variable is required")

        return cls(pr_id=int(pr_raw), owner=owner, name=name, api_base=api_base, token=token)


@dataclass(frozen=True)
class ObsContext:
    """OBS 桶、终端节点与访问凭证。"""

    bucket: str
    endpoint: str
    ak: str
    sk: str

    @classmethod
    def from_env(cls, *, require_credentials: bool = False) -> ObsContext:
        """从 OBS_BUCKET、OBS_ENDPOINT、OBS_AK、OBS_SK 构建 OBS 上下文。"""
        bucket = require_env("OBS_BUCKET")
        endpoint = require_env("OBS_ENDPOINT")
        ak = os.environ.get("OBS_AK", "").strip()
        sk = os.environ.get("OBS_SK", "").strip()
        if require_credentials and (not ak or not sk):
            raise ValueError("OBS_AK and OBS_SK environment variables are required")
        return cls(bucket=bucket, endpoint=endpoint, ak=ak, sk=sk)


# ---- 3. OBS 客户端 ----


class ObsClient:
    """封装 obsutil 工具调用，负责检查产物上传与前缀下载。"""

    def __init__(self, obs: ObsContext) -> None:
        self.obs = obs

    @classmethod
    def from_env(cls, *, require_credentials: bool = True) -> ObsClient:
        """从环境变量直接构造已绑定 ObsContext 的客户端。"""
        return cls(ObsContext.from_env(require_credentials=require_credentials))

    def prefix(self, repo: RepoContext, obs_type: str) -> str:
        """生成 PR 产物 OBS 路径前缀：obs://{bucket}/{repo}/{obs_type}/{pr_id}/。"""
        return f"obs://{self.obs.bucket}/{repo.name}/{obs_type}/{repo.pr_id}/"

    def public_url(self, repo: RepoContext, obs_type: str, filename: str) -> str:
        """生成用于 PR 汇总表跳转的 HTTPS 产物链接。"""
        return f"https://{self.obs.bucket}.{self.obs.endpoint}/{repo.name}/{obs_type}/{repo.pr_id}/{filename}"

    @staticmethod
    def write_local_file(
        repo: RepoContext,
        obs_type: str,
        local_file: Path,
        *,
        local_dir: Path,
    ) -> Path:
        """将本地产物（如 HTML/MD 报告）复制到本地 OBS 镜像目录。"""
        target = local_dir / repo.name / obs_type / str(repo.pr_id) / local_file.name
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.resolve() != local_file.resolve():
            shutil.copy2(local_file, target)
        return target

    @staticmethod
    def delete_local_file(
        repo: RepoContext,
        obs_type: str,
        filename: str,
        *,
        local_dir: Path,
    ) -> None:
        """删除本地 OBS 镜像目录中的残留产物文件（若存在）。"""
        target = local_dir / repo.name / obs_type / str(repo.pr_id) / filename
        if target.is_file():
            target.unlink()

    @staticmethod
    def write_local_json(
        repo: RepoContext,
        obs_type: str,
        filename: str,
        payload: dict[str, Any],
        *,
        local_dir: Path | None = None,
    ) -> Path:
        """仅在本地写入 JSON 产物（供 --skip-upload 调试模式使用）。"""
        encoded = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
        if local_dir is not None:
            target = local_dir / repo.name / obs_type / str(repo.pr_id) / filename
            target.parent.mkdir(parents=True, exist_ok=True)
        else:
            target = Path.cwd() / filename
        target.write_text(encoded, encoding="utf-8")
        return target

    @staticmethod
    def _ensure_obsutil(work_dir: Path) -> str:
        existing = shutil.which("obsutil")
        if existing:
            return existing
        local_bin = Path.home() / ".local/bin"
        candidate = local_bin / "obsutil"
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)

        tar_path = work_dir / "obs.tar.gz"
        with urlopen(OBSUTIL_URL, timeout=60) as response:  # noqa: S310 - HTTPS download from fixed official OBS URL
            tar_path.write_bytes(response.read())
        with tarfile.open(tar_path, "r:gz") as archive:
            members = [
                member
                for member in archive.getmembers()
                if re.fullmatch(r"(?:\./)?obsutil_[^/]+/obsutil", member.name)
            ]
            if len(members) != 1:
                raise RuntimeError(f"Expected 1 obsutil binary in tarball, found {len(members)}")
            extracted = archive.extractfile(members[0])
            if extracted is None:
                raise RuntimeError("Failed to extract obsutil binary from tarball")
            local_bin.mkdir(parents=True, exist_ok=True)
            candidate.write_bytes(extracted.read())
            candidate.chmod(0o755)
        return str(candidate)

    def _with_configured_obsutil(self) -> tuple[str, tempfile.TemporaryDirectory[str]]:
        if not self.obs.ak or not self.obs.sk:
            raise ValueError("OBS_AK and OBS_SK environment variables are required")
        tmp = tempfile.TemporaryDirectory(prefix="corsi-obs-")
        obsutil_bin = self._ensure_obsutil(Path(tmp.name))
        subprocess.run(
            [obsutil_bin, "config", "-i", self.obs.ak, "-k", self.obs.sk, "-e", self.obs.endpoint],
            check=True,
            capture_output=True,
            text=True,
        )
        return obsutil_bin, tmp

    def upload_file(self, repo: RepoContext, obs_type: str, local_file: Path) -> None:
        """上传单个本地文件到对应 PR 的 OBS 前缀目录。"""
        obsutil_bin, tmp = self._with_configured_obsutil()
        try:
            subprocess.run(
                [obsutil_bin, "cp", str(local_file), self.prefix(repo, obs_type), "-f"],
                check=True,
                capture_output=True,
                text=True,
            )
        finally:
            tmp.cleanup()

    def delete_file(self, repo: RepoContext, obs_type: str, filename: str) -> None:
        """从 OBS 删除残留产物文件（用于检查前清理旧失败报告，忽略缺失）。"""
        obsutil_bin, tmp = self._with_configured_obsutil()
        try:
            subprocess.run(
                [obsutil_bin, "rm", f"{self.prefix(repo, obs_type)}{filename}", "-f"],
                check=False,
                capture_output=True,
                text=True,
            )
        finally:
            tmp.cleanup()

    def publish_file(
        self,
        repo: RepoContext,
        obs_type: str,
        local_file: Path,
        *,
        local_dir: Path | None = None,
        skip_upload: bool = False,
    ) -> None:
        """同步本地文件到镜像目录，并在未跳过上传时上传至 OBS。"""
        if local_dir is not None:
            self.write_local_file(repo, obs_type, local_file, local_dir=local_dir)
        if not skip_upload:
            self.upload_file(repo, obs_type, local_file)

    @classmethod
    def publish_test_artifacts(
        cls,
        obs_client: ObsClient | None,
        repo: RepoContext,
        obs_type: str,
        *,
        html_path: Path,
        result_filename: str,
        passed: bool,
        local_dir: Path | None,
        skip_upload: bool,
    ) -> int:
        """统一同步测试 HTML 报告与结果 JSON（用于 UT/ST 门禁收尾），返回最终退出码。"""
        payload: dict[str, object] = {"status": normalize_status_flag(passed)}
        rc = 0 if passed else 1
        try:
            if html_path.is_file():
                if obs_client is not None:
                    obs_client.publish_file(
                        repo,
                        obs_type,
                        html_path,
                        local_dir=local_dir,
                        skip_upload=skip_upload,
                    )
                elif local_dir is not None:
                    cls.write_local_file(repo, obs_type, html_path, local_dir=local_dir)
            if obs_client is not None:
                obs_client.upload_json(
                    repo,
                    obs_type,
                    result_filename,
                    payload,
                    local_dir=local_dir,
                    skip_upload=skip_upload,
                )
            elif local_dir is not None:
                cls.write_local_json(
                    repo,
                    obs_type,
                    result_filename,
                    payload,
                    local_dir=local_dir,
                )
        except (ValueError, RuntimeError, OSError, subprocess.CalledProcessError) as exc:
            LOG.error("Failed to publish %s artifacts: %s", obs_type, exc)
            return rc or 1
        return rc

    def upload_json(
        self,
        repo: RepoContext,
        obs_type: str,
        filename: str,
        payload: dict[str, Any],
        *,
        local_dir: Path | None = None,
        skip_upload: bool = False,
    ) -> Path:
        """序列化 JSON 并上传至 OBS（传入 skip_upload=True 时仅写本地文件）。"""
        if skip_upload or local_dir is not None:
            target = self.write_local_json(repo, obs_type, filename, payload, local_dir=local_dir)
            if not skip_upload:
                self.upload_file(repo, obs_type, target)
            return target

        encoded = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
        with tempfile.TemporaryDirectory(prefix="corsi-json-") as tmp:
            target = Path(tmp) / filename
            target.write_text(encoded, encoding="utf-8")
            self.upload_file(repo, obs_type, target)
        return Path(filename)

    def download_prefix(self, repo: RepoContext, obs_type: str, target_dir: Path) -> bool:
        """下载某个检查类型前缀下的全部 OBS 产物到 target_dir，成功返回 True。"""
        obsutil_bin, tmp = self._with_configured_obsutil()
        try:
            target_dir.mkdir(parents=True, exist_ok=True)
            proc = subprocess.run(
                [obsutil_bin, "cp", self.prefix(repo, obs_type), str(target_dir), "-r", "-f"],
                check=False,
                capture_output=True,
                text=True,
            )
            return proc.returncode == 0
        finally:
            tmp.cleanup()

    def download_uri(self, obs_uri: str, dst_file: Path) -> None:
        """下载单个指定 OBS URI（如外置禁用词表）到本地目标路径。"""
        obsutil_bin, tmp = self._with_configured_obsutil()
        try:
            dst_file.parent.mkdir(parents=True, exist_ok=True)
            subprocess.run(
                [obsutil_bin, "cp", obs_uri, str(dst_file), "-f"],
                check=True,
                capture_output=True,
                text=True,
            )
        finally:
            tmp.cleanup()


# ---- 4. GitCode v5 API 客户端 ----


class _NoRedirect(HTTPRedirectHandler):
    """禁止自动跟随 HTTP 重定向，避免 Authorization 凭证泄露。"""

    @staticmethod
    def redirect_request(req, fp, code, msg, headers, newurl):  # noqa: ANN001
        return None


class GitCodeClient:
    """精简 GitCode API v5 客户端，负责 PR 详情、关联 Issue、改动文件、评论与标签操作。"""

    def __init__(self, repo: RepoContext) -> None:
        if not repo.token:
            raise ValueError("GITCODE_TOKEN environment variable is required")
        self.repo = repo

    def request(self, method: str, rel_path: str, payload: Any | None = None) -> Any:
        url = f"{self.repo.api_base}/{rel_path.lstrip('/')}"
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {
            "Authorization": f"Bearer {self.repo.token}",
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": "ci-runner",
        }
        req = Request(url, data=data, headers=headers, method=method)
        try:
            with build_opener(_NoRedirect()).open(req, timeout=30) as response:
                body = response.read()
            return json.loads(body.decode("utf-8")) if body else None
        except HTTPError as exc:
            # 脱敏后再抛出错误信息，避免日志暴露 GITCODE_TOKEN。
            detail = exc.read().decode("utf-8", errors="replace").replace(self.repo.token, "<redacted>")[:500]
            raise RuntimeError(f"GitCode {method} {rel_path} failed HTTP {exc.code}: {detail}") from exc
        except URLError as exc:
            raise RuntimeError(f"GitCode {method} {rel_path} network error: {exc.reason}") from exc

    def _pr_path(self, suffix: str = "") -> str:
        return f"repos/{self.repo.owner}/{self.repo.name}/pulls/{self.repo.pr_id}{suffix}"

    def _pages(self, rel_path: str) -> list[dict[str, Any]]:
        separator = "&" if "?" in rel_path else "?"
        page = 1
        items: list[dict[str, Any]] = []
        while True:
            batch = self.request("GET", f"{rel_path}{separator}page={page}&per_page=100")
            if not isinstance(batch, list):
                raise RuntimeError(f"Unexpected list response from {rel_path}")
            items.extend(entry for entry in batch if isinstance(entry, dict))
            if len(batch) < 100:
                return items
            page += 1

    def get_pr(self) -> dict[str, Any]:
        """获取 PR 元数据。"""
        data = self.request("GET", self._pr_path())
        return data if isinstance(data, dict) else {}

    def list_pr_issues(self) -> list[dict[str, Any]]:
        """分页列出 PR 关联的全部 Issue。"""
        return self._pages(self._pr_path("/issues"))

    def list_pr_files(self) -> list[dict[str, Any]]:
        """分页列出 PR 涉及的全部改动文件。"""
        return self._pages(self._pr_path("/files"))

    def post_pr_comment(self, body: str) -> Any:
        """在 PR 下发表一条评论。"""
        return self.request("POST", self._pr_path("/comments"), {"body": body})

    def get_pr_label_names(self) -> set[str]:
        """获取当前 PR 已挂载的标签名称集合。"""
        detail = self.get_pr()
        return {
            item["name"]
            for item in (detail.get("labels") or [])
            if isinstance(item, dict) and isinstance(item.get("name"), str)
        }

    def add_pr_labels(self, labels: Sequence[str]) -> Any:
        """为 PR 追加标签列表。"""
        if not labels:
            return None
        return self.request("POST", self._pr_path("/labels"), list(labels))

    def delete_pr_label(self, label: str) -> None:
        """从 PR 移除指定标签，若原本不存在则静默忽略 404。"""
        encoded = quote(label, safe="")
        try:
            self.request("DELETE", self._pr_path(f"/labels/{encoded}"))
        except RuntimeError as exc:
            if "HTTP 404" not in str(exc):
                raise


# ---- 5. openLiBing APIG V11-HMAC-SHA256 客户端 ----


def _url_encode_v11(value: str) -> str:
    encoded = []
    for byte in value.encode("utf-8"):
        char = chr(byte)
        encoded.append(char if char in _UNRESERVED_CHARS else f"%{byte:02X}")
    return "".join(encoded)


def _canonical_uri(pathname: str) -> str:
    segments = [_url_encode_v11(seg) for seg in (pathname or "").split("/")]
    uri = "/".join(segments)
    if not uri.endswith("/"):
        uri += "/"
    return uri


def _canonical_query(query: str) -> str:
    parsed = parse_qs(query, keep_blank_values=True)
    pairs = []
    for key in sorted(parsed):
        encoded_key = _url_encode_v11(key)
        for val in sorted(parsed[key]):
            pairs.append(f"{encoded_key}={_url_encode_v11(val)}")
    return "&".join(pairs)


def _hkdf_sha256_hex(access_key: str, secret_key: str, credential_scope: str) -> str:
    """按 openlibing/huaweicloud-oidc-sdk-nodejs signer-v11.js 规范派生 32 字节密钥。"""
    salt = access_key.encode("utf-8")
    ikm = secret_key.encode("utf-8")
    info = credential_scope.encode("utf-8")
    prk = hmac.new(salt, ikm, hashlib.sha256).digest()
    okm = bytearray()
    prev = b""
    length = 32
    rounds = math.ceil((length + 32) / 32)
    for counter in range(1, rounds + 1):
        prev = hmac.new(prk, prev + info + bytes([counter]), hashlib.sha256).digest()
        okm.extend(prev)
    return bytes(okm[:length]).hex().lower()


class ApigV11Client:
    """封装 Huawei Cloud / openLiBing APIG V11-HMAC-SHA256 签名与 HTTP JSON 调用。"""

    def __init__(
        self,
        *,
        ak: str,
        sk: str,
        region: str,
        security_token: str = "",
        timeout: int = 30,
    ) -> None:
        self.ak = ak
        self.sk = sk
        self.region = region
        self.security_token = security_token
        self.timeout = timeout

    @classmethod
    def from_openlibing_env(cls, *, timeout: int = 30) -> ApigV11Client:
        """从 OPENLIBING_* 环境变量构造签名客户端。"""
        return cls(
            ak=require_env("OPENLIBING_AK"),
            sk=require_env("OPENLIBING_SK"),
            region=require_env("OPENLIBING_REGION"),
            security_token=os.environ.get("OPENLIBING_SECURITY_TOKEN", "").strip(),
            timeout=timeout,
        )

    def sign_headers(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        body: str = "",
        sdk_date: str | None = None,
    ) -> dict[str, str]:
        """生成带 V11-HMAC-SHA256 Authorization 的完整请求头。"""
        parsed = urlsplit(url)
        all_headers: dict[str, str] = {"Content-Type": "application/json"}
        if headers:
            lower_custom = {k.lower() for k in headers}
            if "content-type" in lower_custom:
                all_headers.pop("Content-Type", None)
            all_headers.update(headers)
        if self.security_token:
            all_headers["X-Security-Token"] = self.security_token

        lower_keys = {k.lower(): k for k in all_headers}
        if "x-sdk-date" not in lower_keys:
            all_headers["x-sdk-date"] = sdk_date or datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        if "host" not in lower_keys:
            all_headers["host"] = parsed.netloc

        normalized = {k.lower(): str(v).strip() for k, v in all_headers.items()}
        signed_headers = sorted(normalized)
        canonical_headers = "".join(f"{name}:{normalized[name]}\n" for name in signed_headers)
        payload_hash = hashlib.sha256(body.encode("utf-8")).hexdigest() if body else _EMPTY_BODY_SHA256

        canonical_request = "\n".join(
            [
                method.upper(),
                _canonical_uri(parsed.path),
                _canonical_query(parsed.query),
                canonical_headers,
                ";".join(signed_headers),
                payload_hash,
            ]
        )
        canonical_hash = hashlib.sha256(canonical_request.encode("utf-8")).hexdigest()
        timestamp = normalized["x-sdk-date"]
        scope = f"{timestamp[:8]}/{self.region}/apic"
        string_to_sign = "\n".join(["V11-HMAC-SHA256", timestamp, scope, canonical_hash])

        derived_secret = _hkdf_sha256_hex(self.ak, self.sk, scope)
        signature = hmac.new(derived_secret.encode("utf-8"), string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()

        result = dict(all_headers)
        result["Authorization"] = (
            f"V11-HMAC-SHA256 Credential={self.ak}/{scope}, "
            f"SignedHeaders={';'.join(signed_headers)}, "
            f"Signature={signature}"
        )
        return result

    def request_json(
        self,
        method: str,
        url: str,
        *,
        payload: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """发送带 V11 签名的请求并解析响应中的 JSON 对象。"""
        body = json.dumps(payload, ensure_ascii=False) if payload is not None else ""
        req_headers = self.sign_headers(method, url, headers=headers, body=body)
        data = body.encode("utf-8") if method.upper() not in {"GET", "HEAD"} else None
        req = Request(url, data=data, headers=req_headers, method=method.upper())
        try:
            with build_opener(_NoRedirect()).open(req, timeout=self.timeout) as response:
                raw = response.read().decode("utf-8", errors="replace")
        except HTTPError as exc:
            err_text = exc.read().decode("utf-8", errors="replace")[:500]
            raise RuntimeError(f"APIG {method} {url} failed HTTP {exc.code}: {err_text}") from exc
        except URLError as exc:
            raise RuntimeError(f"APIG {method} {url} network error: {exc.reason}") from exc

        try:
            decoded = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"APIG {method} {url} returned non-JSON body: {raw[:200]}") from exc
        if not isinstance(decoded, dict):
            raise RuntimeError(f"APIG {method} {url} returned unexpected JSON type")
        return decoded


# ---- 6. 门禁检查模板基类 ----


@dataclass(frozen=True)
class CheckResult:
    """单个检查执行后的标准化结果，由 BaseCheck 统一写入 status 字段并上报 OBS。"""

    passed: bool
    summary: str
    payload: dict[str, Any]


class BaseCheck:
    """阶段一、二 OBS 门禁检查脚本的模板基类。"""

    obs_type: str = ""
    result_filename: str = ""
    require_gitcode_token: bool = False
    description: str = ""

    @staticmethod
    def configure_parser(parser: argparse.ArgumentParser) -> None:
        """子类可覆盖此方法追加专属命令行参数。"""
        del parser

    @staticmethod
    def needs_obs_client(args: argparse.Namespace) -> bool:
        """仅当执行期也需从 OBS 拉取外部数据时覆盖返回 True。"""
        del args
        return False

    def build_parser(self) -> argparse.ArgumentParser:
        """构造包含公共 OBS/PR 参数的 CLI 解析器。"""
        parser = argparse.ArgumentParser(description=self.description)
        parser.add_argument("--pr-id", type=int, help="覆盖 PR_ID 环境变量")
        parser.add_argument("--local-dir", type=Path, help="可选本地镜像根目录（按 OBS 目录层级写入）")
        parser.add_argument("--skip-upload", action="store_true", help="仅写本地结果，不调用 obsutil 上传")
        self.configure_parser(parser)
        return parser

    def execute(
        self,
        repo: RepoContext,
        args: argparse.Namespace,
        obs_client: ObsClient | None,
    ) -> CheckResult:
        """执行具体检查逻辑并返回 CheckResult（子类必须实现）。"""
        raise NotImplementedError(f"{type(self).__name__} must implement execute()")

    def run(self, argv: Sequence[str] | None = None) -> int:
        """统一执行参数解析、上下文装配、检查执行、结果上传与退出码返回。"""
        configure_cli_logging()
        args = self.build_parser().parse_args(argv)
        try:
            repo = RepoContext.from_env(pr_id_override=args.pr_id, require_token=self.require_gitcode_token)
            need_obs = (not args.skip_upload) or self.needs_obs_client(args)
            obs_client = ObsClient.from_env(require_credentials=True) if need_obs else None

            result = self.execute(repo, args, obs_client)
            full_payload: dict[str, Any] = {
                "status": normalize_status_flag(result.passed),
                **result.payload,
            }
            if obs_client is not None:
                obs_client.upload_json(
                    repo,
                    self.obs_type,
                    self.result_filename,
                    full_payload,
                    local_dir=args.local_dir,
                    skip_upload=args.skip_upload,
                )
            else:
                ObsClient.write_local_json(
                    repo,
                    self.obs_type,
                    self.result_filename,
                    full_payload,
                    local_dir=args.local_dir,
                )
            LOG.info("%s %s: %s", self.obs_type, "PASSED" if result.passed else "FAILED", result.summary)
            return 0 if result.passed else 1
        except (ValueError, RuntimeError, OSError, subprocess.CalledProcessError) as exc:
            LOG.error("%s failed: %s", type(self).__name__, exc)
            return 1
