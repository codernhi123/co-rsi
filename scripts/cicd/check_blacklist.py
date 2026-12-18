#!/usr/bin/env python3
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""阶段二（禁用词扫描）：通过 BlacklistCheck 扫描 PR 新增行，命中时脱敏上报并上传 blacklist.json。

主要流程：
1. BlacklistCheck.load_terms 从 BLACKLIST_FILE 或 BLACKLIST_OBS_URI 加载外部禁用词表；
2. collect_added_lines 按 --diff-file -> PR_BASE_SHA -> GitCode API 优先级采集新增代码行；
3. scan_lines 不区分大小写匹配，仅输出「文件:行号 (rule #序号)」，绝不在日志或 JSON 中回显原词。

环境变量：
- 必填：PR_ID、REPO_OWNER、REPO_NAME，以及 BLACKLIST_FILE 或 BLACKLIST_OBS_URI（访问 OBS 时需 OBS_*）
- 可选：GITCODE_TOKEN（未提供 --diff-file 与基线 SHA 时读取 PR diff）、BLACKLIST_DOC_URL

输出产物：obs://<OBS_BUCKET>/<REPO_NAME>/blacklist/<PR_ID>/blacklist.json
示例：python scripts/cicd/check_blacklist.py
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterable, Sequence
from pathlib import Path

import common

_DIFF_FILE_RE = re.compile(r"^\+\+\+ (?:b/)?(.+)$")
_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


# ---- 1. 禁用词检查器 ----


class BlacklistCheck(common.BaseCheck):
    """用外部禁用词表扫描 PR 新增代码行，确保敏感词条不进仓也不出现在日志中。"""

    obs_type = "blacklist"
    result_filename = "blacklist.json"
    require_gitcode_token = False
    description = __doc__

    @staticmethod
    def configure_parser(parser: argparse.ArgumentParser) -> None:
        parser.add_argument("--diff-file", type=Path, help="可选统一 diff 文件路径（替代 git 或 API 拉取）")

    @staticmethod
    def needs_obs_client(args: argparse.Namespace) -> bool:
        del args
        return bool(os.environ.get("BLACKLIST_OBS_URI", "").strip())

    @staticmethod
    def _read_terms_file(path: Path) -> list[str]:
        terms: list[str] = []
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if line and not line.startswith("#"):
                terms.append(line)
        return terms

    def load_terms(self, obs_client: common.ObsClient | None) -> list[str]:
        """按本地文件优先、OBS URI 次之的顺序加载外部禁用词列表。"""
        file_override = os.environ.get("BLACKLIST_FILE", "").strip()
        obs_uri = os.environ.get("BLACKLIST_OBS_URI", "").strip()
        if file_override:
            return self._read_terms_file(Path(file_override))
        if obs_uri:
            client = obs_client or common.ObsClient.from_env(require_credentials=True)
            with tempfile.TemporaryDirectory(prefix="corsi-blacklist-") as tmp:
                dst = Path(tmp) / "blacklist.txt"
                client.download_uri(obs_uri, dst)
                return self._read_terms_file(dst)
        raise ValueError("Set BLACKLIST_FILE or BLACKLIST_OBS_URI environment variable")

    @staticmethod
    def iter_added_lines(diff_text: str) -> Iterable[tuple[str, int, str]]:
        """解析统一 diff 文本，产出每条新增行的 (路径, 行号, 行内容)。"""
        current_file = "<unknown>"
        line_no = 0
        for raw in diff_text.splitlines():
            if raw.startswith("+++ "):
                match = _DIFF_FILE_RE.match(raw)
                if match and match.group(1) != "/dev/null":
                    current_file = match.group(1)
                continue
            if raw.startswith("--- ") or raw.startswith("diff --git "):
                continue
            hunk = _HUNK_RE.match(raw)
            if hunk:
                line_no = int(hunk.group(1)) - 1
                continue
            if raw.startswith("+"):
                line_no += 1
                yield current_file, line_no, raw[1:]
            elif not raw.startswith("-"):
                line_no += 1

    def collect_added_lines(
        self,
        args: argparse.Namespace,
        repo: common.RepoContext,
    ) -> list[tuple[str, int, str]]:
        """按 --diff-file -> PR_BASE_SHA/DIFF_BASE -> GitCode API 顺序采集 PR 新增行。"""
        if args.diff_file is not None:
            text = args.diff_file.read_text(encoding="utf-8", errors="replace")
            return list(self.iter_added_lines(text))

        base_ref = os.environ.get("PR_BASE_SHA", "").strip() or os.environ.get("DIFF_BASE", "").strip()
        if base_ref:
            git_bin = shutil.which("git")
            if not git_bin:
                raise FileNotFoundError("git executable not found on PATH")
            proc = subprocess.run(
                [git_bin, "diff", "--no-color", "--unified=0", f"{base_ref}...HEAD"],
                capture_output=True,
                text=True,
                check=True,
            )
            return list(self.iter_added_lines(proc.stdout))

        if repo.token:
            entries: list[tuple[str, int, str]] = []
            for item in common.GitCodeClient(repo).list_pr_files():
                filename = str(item.get("filename") or "<unknown>")
                patch = item.get("patch")
                if isinstance(patch, dict):
                    patch = patch.get("diff") or patch.get("content")
                if isinstance(patch, str) and patch:
                    entries.extend(self.iter_added_lines(f"+++ b/{filename}\n{patch}"))
            return entries

        raise ValueError("Provide --diff-file, PR_BASE_SHA/DIFF_BASE, or GITCODE_TOKEN to scan PR diff")

    @staticmethod
    def scan_lines(added_lines: Sequence[tuple[str, int, str]], terms: Sequence[str]) -> list[str]:
        """扫描新增行并返回脱敏命中位置列表（仅记录 rule 序号，绝不记录原词）。"""
        lowered_terms = [(idx + 1, term.casefold()) for idx, term in enumerate(terms)]
        findings: list[str] = []
        for path, lineno, content in added_lines:
            folded = content.casefold()
            for rule_idx, term in lowered_terms:
                if term in folded:
                    findings.append(f"{path}:{lineno} (rule #{rule_idx})")
        return findings

    def execute(
        self,
        repo: common.RepoContext,
        args: argparse.Namespace,
        obs_client: common.ObsClient | None,
    ) -> common.CheckResult:
        terms = self.load_terms(obs_client)
        added_lines = self.collect_added_lines(args, repo)
        findings = self.scan_lines(added_lines, terms)
        passed = len(findings) == 0

        doc_url = os.environ.get("BLACKLIST_DOC_URL", "").strip()
        payload: dict[str, object] = {
            "scanned_lines": len(added_lines),
            "hits": len(findings),
            "locations": findings[:50],
        }
        if doc_url:
            payload["url"] = doc_url

        summary = (
            f"{len(added_lines)} added lines scanned"
            if passed
            else f"{len(findings)} matches ({', '.join(findings[:10])})"
        )
        return common.CheckResult(passed=passed, summary=summary, payload=payload)


# ---- 2. 主入口 ----


def main(argv: Sequence[str] | None = None) -> int:
    """脚本主入口。"""
    return BlacklistCheck().run(argv)


if __name__ == "__main__":
    sys.exit(main())
