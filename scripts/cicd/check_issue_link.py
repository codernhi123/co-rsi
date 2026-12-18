#!/usr/bin/env python3
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""阶段一（门禁检查）：通过 IssueLinkCheck 校验 PR 是否关联 Issue，并上传 issue_linked.json 到 OBS。

主要流程：
1. IssueLinkCheck 调用 GitCode API 查询 PR 已关联的 Issue 列表；
2. 如开启 REQUIRE_BODY_ISSUE_REF，额外校验 PR 正文中存在 Fixes/Closes/Resolves/Refs #<id>；
3. 由 BaseCheck 基类生成 issue_linked.json 上传至 OBS，并返回 0（通过）或 1（失败）。

环境变量：
- 必填：PR_ID、REPO_OWNER、REPO_NAME、GITCODE_TOKEN（未传 --skip-upload 时另需 OBS_*）
- 可选：GITCODE_API_BASE、REQUIRE_BODY_ISSUE_REF

输出产物：obs://<OBS_BUCKET>/<REPO_NAME>/issue_linked/<PR_ID>/issue_linked.json
示例：python scripts/cicd/check_issue_link.py
"""

from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Sequence

import common

_BODY_ISSUE_RE = re.compile(r"\b(?:Fixes|Closes|Resolves|Refs?)\s+#([1-9][0-9]*)\b", re.IGNORECASE)


# ---- 1. Issue 关联检查器 ----


class IssueLinkCheck(common.BaseCheck):
    """校验 PR 关联了至少一个 Issue，并可选检查正文 Issue 引用标记。"""

    obs_type = "issue_linked"
    result_filename = "issue_linked.json"
    require_gitcode_token = True
    description = __doc__

    @staticmethod
    def _extract_body_refs(client: common.GitCodeClient) -> list[str]:
        body = str(client.get_pr().get("body") or "")
        return sorted(set(_BODY_ISSUE_RE.findall(body)))

    def execute(
        self,
        repo: common.RepoContext,
        args: argparse.Namespace,
        obs_client: common.ObsClient | None,
    ) -> common.CheckResult:
        del args, obs_client
        require_body_ref = common.parse_bool_env("REQUIRE_BODY_ISSUE_REF", False)
        client = common.GitCodeClient(repo)
        linked = client.list_pr_issues()
        issue_numbers = sorted(
            {str(item.get("number") or item.get("id")) for item in linked if item.get("number") or item.get("id")}
        )
        body_refs = self._extract_body_refs(client) if require_body_ref else []

        passed = bool(issue_numbers) and (not require_body_ref or bool(body_refs))
        if not issue_numbers:
            message = "PR has no linked issue"
        elif require_body_ref and not body_refs:
            message = "PR body is missing Fixes/Refs #<issue>"
        else:
            message = f"Linked issues: {', '.join(issue_numbers)}"

        return common.CheckResult(
            passed=passed,
            summary=message,
            payload={"issues": issue_numbers, "body_refs": body_refs, "message": message},
        )


# ---- 2. 主入口 ----


def main(argv: Sequence[str] | None = None) -> int:
    """脚本主入口。"""
    return IssueLinkCheck().run(argv)


if __name__ == "__main__":
    sys.exit(main())
