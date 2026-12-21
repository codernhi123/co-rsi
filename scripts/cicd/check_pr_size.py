#!/usr/bin/env python3
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""阶段一（门禁检查）：通过 PrSizeCheck 校验 PR 改动规模是否在阈值内，并上传 pr_size.json 到 OBS。

主要流程：
1. PrSizeCheck 获取 PR 改动文件列表，排除 lock 文件及 docs/**、.agents/agent-docs/**；
2. 汇总有效文件数与增删总行数，对比 PR_MAX_FILES 与 PR_MAX_LINES；
3. 由 BaseCheck 基类生成 pr_size.json 上传至 OBS，并返回 0（通过）或 1（超限/失败）。

环境变量：
- 必填：PR_ID、REPO_OWNER、REPO_NAME、GITCODE_TOKEN（未传 --skip-upload 时另需 OBS_*）
- 可选：GITCODE_API_BASE、PR_MAX_FILES（默认 50）、PR_MAX_LINES（默认 2000）、PR_SIZE_IGNORE_GLOBS

输出产物：obs://<OBS_BUCKET>/<REPO_NAME>/pr_size/<PR_ID>/pr_size.json
示例：python scripts/cicd/check_pr_size.py
"""

from __future__ import annotations

import argparse
import fnmatch
import os
import sys
from collections.abc import Sequence
from pathlib import PurePosixPath

import common

DEFAULT_MAX_FILES = 50
DEFAULT_MAX_LINES = 2000
DEFAULT_IGNORE_GLOBS = (
    "uv.lock,package-lock.json,pnpm-lock.yaml,yarn.lock,Cargo.lock,docs/**,.agents/agent-docs/**"
)


# ---- 1. PR 规模检查器 ----


class PrSizeCheck(common.BaseCheck):
    """统计 PR 变更文件数与代码行数，默认排除 lock 文件及 docs/、.agents/agent-docs/ 后校验阈值。"""

    obs_type = "pr_size"
    result_filename = "pr_size.json"
    require_gitcode_token = True
    description = __doc__

    @staticmethod
    def _normalize_rel_path(value: str) -> str:
        normalized = value.replace("\\", "/").lstrip("/")
        while normalized.startswith("./"):
            normalized = normalized[2:]
        return normalized

    @classmethod
    def _is_ignored(cls, filename: str, patterns: Sequence[str]) -> bool:
        normalized = cls._normalize_rel_path(filename)
        if not normalized:
            return False
        posix = PurePosixPath(normalized)
        for pattern in patterns:
            pat = cls._normalize_rel_path(pattern.strip())
            if not pat:
                continue
            if pat.endswith("/**") or pat.endswith("/"):
                prefix = pat.removesuffix("/**").rstrip("/")
                if prefix and (normalized == prefix or normalized.startswith(f"{prefix}/")):
                    return True
            elif "/" in pat:
                if fnmatch.fnmatchcase(normalized, pat):
                    return True
            elif posix.match(pat):
                return True
        return False

    def execute(
        self,
        repo: common.RepoContext,
        args: argparse.Namespace,
        obs_client: common.ObsClient | None,
    ) -> common.CheckResult:
        del args, obs_client
        max_files = common.parse_int_env("PR_MAX_FILES", DEFAULT_MAX_FILES)
        max_lines = common.parse_int_env("PR_MAX_LINES", DEFAULT_MAX_LINES)
        raw_ignores = os.environ.get("PR_SIZE_IGNORE_GLOBS", DEFAULT_IGNORE_GLOBS)
        ignore_globs = [item.strip() for item in raw_ignores.split(",") if item.strip()]

        files = common.GitCodeClient(repo).list_pr_files()
        counted = [item for item in files if not self._is_ignored(str(item.get("filename") or ""), ignore_globs)]

        file_count = len(counted)
        additions = sum(int(item.get("additions") or 0) for item in counted)
        deletions = sum(int(item.get("deletions") or 0) for item in counted)
        total_lines = additions + deletions
        passed = file_count <= max_files and total_lines <= max_lines
        message = (
            f"files={file_count}/{max_files}, lines={total_lines}/{max_lines} "
            f"(+{additions}/-{deletions}, ignored={len(files) - file_count})"
        )
        return common.CheckResult(
            passed=passed,
            summary=message,
            payload={
                "files": file_count,
                "additions": additions,
                "deletions": deletions,
                "lines": total_lines,
                "max_files": max_files,
                "max_lines": max_lines,
                "message": message,
            },
        )


# ---- 2. 主入口 ----


def main(argv: Sequence[str] | None = None) -> int:
    """脚本主入口。"""
    return PrSizeCheck().run(argv)


if __name__ == "__main__":
    sys.exit(main())
