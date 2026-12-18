#!/usr/bin/env python3
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""阶段一（初始化）：通过 PrLabelInitializer 清理旧结果标签、添加 ci-running 并评论启动提示。

主要流程：
1. PrLabelInitializer.from_env 读取 PR 上下文、标签名配置及 COMMENT 开关；
2. apply 删除旧 ci-successful / ci-failed 标签，添加 ci-running，并发表启动通知。

环境变量：
- 必填：PR_ID、REPO_OWNER、REPO_NAME、GITCODE_TOKEN
- 可选：GITCODE_API_BASE、LABEL_RUNNING、LABEL_SUCCESS、LABEL_FAILED、POST_RUNNING_COMMENT

输出产物：无 OBS 产物；仅更新 PR 标签并发表启动评论。
示例：python scripts/cicd/create_label.py
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Sequence

import common

LOG = common.LOG


# ---- 1. 标签初始化器 ----


class PrLabelInitializer:
    """负责在流水线启动时清理历史结果标签、挂载 ci-running 并评论通知。"""

    def __init__(
        self,
        repo: common.RepoContext,
        *,
        label_running: str = common.LABEL_RUNNING,
        label_success: str = common.LABEL_SUCCESS,
        label_failed: str = common.LABEL_FAILED,
        post_comment: bool = True,
    ) -> None:
        self.repo = repo
        self.label_running = label_running
        self.label_success = label_success
        self.label_failed = label_failed
        self.post_comment = post_comment

    @classmethod
    def from_env(cls, *, pr_id_override: int | None = None, dry_run: bool = False) -> PrLabelInitializer:
        """从环境变量组装 PR 上下文与标签初始化配置。"""
        repo = common.RepoContext.from_env(pr_id_override=pr_id_override, require_token=not dry_run)
        return cls(
            repo,
            label_running=os.environ.get("LABEL_RUNNING", common.LABEL_RUNNING).strip() or common.LABEL_RUNNING,
            label_success=os.environ.get("LABEL_SUCCESS", common.LABEL_SUCCESS).strip() or common.LABEL_SUCCESS,
            label_failed=os.environ.get("LABEL_FAILED", common.LABEL_FAILED).strip() or common.LABEL_FAILED,
            post_comment=common.parse_bool_env("POST_RUNNING_COMMENT", True),
        )

    def apply(self, *, dry_run: bool = False) -> None:
        """执行标签切换与流水线启动评论（支持 dry-run 预演）。"""
        notice = f"The pipeline(pipeline number:{self.repo.pr_id}) is running. Please wait a moment..."
        if dry_run:
            LOG.info("[dry-run] remove=(%s, %s) add=%s", self.label_success, self.label_failed, self.label_running)
            if self.post_comment:
                common.OUT_LOG.info("%s", notice)
            return

        client = common.GitCodeClient(self.repo)
        current = client.get_pr_label_names()
        for stale in (self.label_success, self.label_failed):
            if stale in current:
                client.delete_pr_label(stale)
        if self.label_running not in current:
            client.add_pr_labels([self.label_running])
        if self.post_comment:
            client.post_pr_comment(notice)
        LOG.info("Marked %s PR !%s with %s", self.repo.full_name, self.repo.pr_id, self.label_running)


# ---- 2. 主入口 ----


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pr-id", type=int, help="覆盖 PR_ID 环境变量")
    parser.add_argument("--dry-run", action="store_true", help="仅打印计划操作，不调用 GitCode 写接口")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """脚本主入口。"""
    common.configure_cli_logging()
    args = _build_parser().parse_args(argv)
    try:
        initializer = PrLabelInitializer.from_env(pr_id_override=args.pr_id, dry_run=args.dry_run)
        initializer.apply(dry_run=args.dry_run)
        return 0
    except (ValueError, RuntimeError) as exc:
        LOG.error("create_label failed: %s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
