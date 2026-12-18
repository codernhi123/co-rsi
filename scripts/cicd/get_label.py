#!/usr/bin/env python3
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""阶段三（汇总打标）：通过 LabelAggregator 汇总 OBS 产物、评论 PR 汇总表并更新 CI 标签。

主要流程：
1. LabelAggregator.download_all 从 OBS 拉取已启用检查项的产物目录；
2. evaluate_all 按 CHECK_SPECS（JSON / pytest-html / ruff.md 存在性 / N/A）逐项判定状态；
3. render_comment_html 与 publish_pr_result 发表 11 行汇总表，并把 ci-running 更新为 ci-successful 或 ci-failed。

环境变量：
- 必填：PR_ID、REPO_OWNER、REPO_NAME、OBS_BUCKET、OBS_ENDPOINT，以及 GITCODE_TOKEN（非 --dry-run 时）、
        OBS_AK / OBS_SK（非 --skip-download 时）
- 可选：GITCODE_API_BASE、ENABLED_CHECKS、BLACKLIST_DOC_URL、LABEL_RUNNING/SUCCESS/FAILED

输出产物：PR 汇总评论表格 + ci-successful 或 ci-failed 标签；存在任一 FAILED 时返回退出码 1。
示例：python scripts/cicd/get_label.py
"""

from __future__ import annotations

import argparse
import html as html_lib
import json
import os
import re
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import common

LOG = common.LOG
OUT_LOG = common.OUT_LOG

DEFAULT_ENABLED_CHECKS = (
    "codecheck",
    "blacklist",
    "anti_poison",
    "sca",
    "ut",
    "st",
    "ruff_codecheck",
    "issue_linked",
    "pr_size",
)

FAILED_HTML_PATTERN = re.compile(r"""<span\s+class=["']failed["']>\s*(\d+)\s*(?:Failed|Failure)[,：;]?\s*</span>""")
ERROR_HTML_PATTERN = re.compile(r"""<span\s+class=["']error["']>\s*(\d+)\s*(?:Error|Errors)[,：;]?\s*</span>""")
LOOSE_HTML_PATTERN = re.compile(r"(\d+)\s*(?:Failed|Failure|Error|Errors)")

_PASS_VALUES = {"0", "pass", "passed", "success", "succeeded", "ok", "true"}
_NA_VALUES = {"na", "n/a", "skip", "skipped"}
_STATUS_KEYS = ("status", "result", "passed", "success", "state", "code")
_URL_KEYS = ("url", "report_url", "log_url", "link", "detail_url", "href")


# ---- 1. 检查项清单定义 ----


@dataclass(frozen=True)
class CheckSpec:
    """单个流水线检查项的 OBS 目录与校验模式定义。"""

    key: str
    display_name: str
    obs_type: str
    mode: str  # "json" | "pytest_html" | "md_absence" | "na"
    json_candidates: tuple[str, ...] = ()
    html_file: str | None = None
    report_file: str | None = None
    default_url_env: str | None = None


@dataclass(frozen=True)
class CheckOutcome:
    """单个检查项评估后的最终行数据。"""

    key: str
    display_name: str
    status: str  # "SUCCESS" | "FAILED" | "NA"
    url: str | None = None
    detail: str = ""


# 固定按 PR 机器人评论表格的 11 行顺序排列。
CHECK_SPECS: tuple[CheckSpec, ...] = (
    CheckSpec(
        key="codecheck",
        display_name="静态检查",
        obs_type="codecheck",
        mode="json",  # 读取 codecheck.json
        json_candidates=("codecheck.json", "codecheck_result.json"),
    ),
    CheckSpec(
        key="blacklist",
        display_name="禁用词扫描",
        obs_type="blacklist",
        mode="json",  # 读取 blacklist.json
        json_candidates=("blacklist.json", "blacklist_result.json"),
        default_url_env="BLACKLIST_DOC_URL",
    ),
    CheckSpec(
        key="anti_poison",
        display_name="防投毒检查",
        obs_type="anti_poison",
        mode="json",  # 读取 anti_poison.json
        json_candidates=("anti_poison.json", "anti_poison_result.json"),
    ),
    CheckSpec(
        key="sca",
        display_name="开源合规检查",
        obs_type="sca",
        mode="json",  # 读取 sca.json
        json_candidates=("sca.json", "sca_result.json"),
    ),
    CheckSpec(
        key="secret_scan",
        display_name="密钥泄露扫描",
        obs_type="secret_scan",
        mode="na",  # 占位行，默认展示 N/A
    ),
    CheckSpec(
        key="ut",
        display_name="UT测试",
        obs_type="ut",
        mode="pytest_html",  # 联合校验 ut_result.json 与 unit_test_report.html
        json_candidates=("ut_result.json", "ut.json"),
        html_file="unit_test_report.html",
    ),
    CheckSpec(
        key="st",
        display_name="ST测试",
        obs_type="replay-st",
        mode="pytest_html",  # 联合校验 st_result.json 与 st_report.html
        json_candidates=("st_result.json", "st.json"),
        html_file="st_report.html",
    ),
    CheckSpec(
        key="build",
        display_name="build 编译包",
        obs_type="build",
        mode="na",  # 占位行，默认展示 N/A
    ),
    CheckSpec(
        key="ruff_codecheck",
        display_name="ruff codecheck",
        obs_type="ruff_codecheck",
        mode="md_absence",  # 不存在 ruff_codecheck.md 即视为通过
        json_candidates=("ruff_codecheck.json", "ruff_codecheck_result.json"),
        report_file="ruff_codecheck.md",
    ),
    CheckSpec(
        key="issue_linked",
        display_name="issue关联检查",
        obs_type="issue_linked",
        mode="json",  # 读取 issue_linked.json
        json_candidates=("issue_linked.json", "issue_linked_result.json"),
    ),
    CheckSpec(
        key="pr_size",
        display_name="pr size检查",
        obs_type="pr_size",
        mode="json",  # 读取 pr_size.json
        json_candidates=("pr_size.json", "pr_size_result.json"),
    ),
)

_SPEC_BY_KEY = {spec.key: spec for spec in CHECK_SPECS}


# ---- 2. 产物解析辅助函数 ----


def _resolve_enabled_checks(raw: str | None) -> frozenset[str]:
    if not raw or not raw.strip():
        return frozenset(DEFAULT_ENABLED_CHECKS)
    tokens = {item.strip() for item in raw.split(",") if item.strip()}
    unknown = tokens - set(_SPEC_BY_KEY)
    if unknown:
        raise ValueError(f"Unknown ENABLED_CHECKS entries: {', '.join(sorted(unknown))}")
    return frozenset(tokens)


def _locate_artifact(base_dir: Path, filename: str, pr_id: int) -> Path | None:
    """支持直接在 base_dir 或 <pr_id>/ 子目录下定位产物文件。"""
    direct = base_dir / filename
    if direct.is_file():
        return direct
    nested = base_dir / str(pr_id) / filename
    if nested.is_file():
        return nested
    return None


def _read_json_payload(
    base_dir: Path,
    candidates: Sequence[str],
    pr_id: int,
) -> tuple[dict[str, Any] | None, str | None]:
    for name in candidates:
        path = _locate_artifact(base_dir, name, pr_id)
        if path is None:
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            return None, f"Invalid JSON in {name}: {exc}"
        if not isinstance(payload, dict):
            return None, f"Expected JSON object in {name}"
        return payload, None
    return None, None


def _interpret_status(payload: dict[str, Any]) -> bool | None:
    """解析 JSON 状态字段：通过返回 True，失败返回 False，N/A 返回 None。"""
    for key in _STATUS_KEYS:
        if key not in payload:
            continue
        value = payload[key]
        if isinstance(value, bool):
            return value
        normalized = str(value).strip().lower()
        if normalized in _PASS_VALUES:
            return True
        if normalized in _NA_VALUES:
            return None
        return False
    return False


def _default_url(spec: CheckSpec) -> str | None:
    if spec.default_url_env:
        val = os.environ.get(spec.default_url_env, "").strip()
        return val or None
    return None


def _extract_url(payload: dict[str, Any] | None, fallback: str | None = None) -> str | None:
    if payload:
        for key in _URL_KEYS:
            val = payload.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return fallback


def _html_reports_clean(html_path: Path) -> tuple[bool, str]:
    """按 pytest-html 精确与宽松失败/错误计数正则校验报告是否全通过。"""
    try:
        text = html_path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return False, f"Failed to read {html_path.name}: {exc}"

    failed_counts = [int(m.group(1)) for m in FAILED_HTML_PATTERN.finditer(text)]
    error_counts = [int(m.group(1)) for m in ERROR_HTML_PATTERN.finditer(text)]
    loose_counts = [int(m.group(1)) for m in LOOSE_HTML_PATTERN.finditer(text)]
    non_zero = [n for n in (*failed_counts, *error_counts, *loose_counts) if n != 0]
    if non_zero:
        return False, f"Non-zero failure/error counts in {html_path.name}: {non_zero}"
    return True, ""


# ---- 3. 结果汇总与打标器 ----


class LabelAggregator:
    """汇总各阶段 OBS 产物、生成 11 行 HTML 评审表并更新 PR 终态标签。"""

    def __init__(
        self,
        repo: common.RepoContext,
        obs_client: common.ObsClient,
        enabled_checks: frozenset[str],
    ) -> None:
        self.repo = repo
        self.obs_client = obs_client
        self.enabled_checks = enabled_checks

    @classmethod
    def from_env(
        cls,
        *,
        pr_id_override: int | None = None,
        require_token: bool = True,
        require_obs_credentials: bool = True,
    ) -> LabelAggregator:
        """从环境变量构造汇总器与 OBS 客户端。"""
        repo = common.RepoContext.from_env(pr_id_override=pr_id_override, require_token=require_token)
        obs_client = common.ObsClient.from_env(require_credentials=require_obs_credentials)
        enabled_checks = _resolve_enabled_checks(os.environ.get("ENABLED_CHECKS"))
        return cls(repo, obs_client, enabled_checks)

    def _evaluate_json_check(self, spec: CheckSpec, check_dir: Path) -> CheckOutcome:
        fallback_url = _default_url(spec)
        payload, error = _read_json_payload(check_dir, spec.json_candidates, self.repo.pr_id)
        if error:
            return CheckOutcome(spec.key, spec.display_name, "FAILED", fallback_url, error)
        if payload is None:
            return CheckOutcome(spec.key, spec.display_name, "FAILED", fallback_url, "Missing result JSON")
        url = _extract_url(payload, fallback_url)
        passed = _interpret_status(payload)
        if passed is None:
            return CheckOutcome(spec.key, spec.display_name, "NA", url, "Reported N/A")
        return CheckOutcome(spec.key, spec.display_name, "SUCCESS" if passed else "FAILED", url)

    def _evaluate_pytest_html_check(self, spec: CheckSpec, check_dir: Path) -> CheckOutcome:
        if spec.html_file is None:
            raise ValueError(f"CheckSpec {spec.key} requires html_file")
        default_url = self.obs_client.public_url(self.repo, spec.obs_type, spec.html_file)
        payload, error = _read_json_payload(check_dir, spec.json_candidates, self.repo.pr_id)
        url = _extract_url(payload, default_url)
        if error:
            return CheckOutcome(spec.key, spec.display_name, "FAILED", url, error)
        if payload is None:
            return CheckOutcome(spec.key, spec.display_name, "FAILED", url, "Missing result JSON")
        passed = _interpret_status(payload)
        if passed is None:
            return CheckOutcome(spec.key, spec.display_name, "NA", url, "Reported N/A")
        if not passed:
            return CheckOutcome(spec.key, spec.display_name, "FAILED", url, "JSON status != 0")

        html_path = _locate_artifact(check_dir, spec.html_file, self.repo.pr_id)
        if html_path is None:
            return CheckOutcome(spec.key, spec.display_name, "FAILED", url, f"Missing {spec.html_file}")
        html_ok, html_detail = _html_reports_clean(html_path)
        return CheckOutcome(spec.key, spec.display_name, "SUCCESS" if html_ok else "FAILED", url, html_detail)

    def _evaluate_md_absence_check(self, spec: CheckSpec, check_dir: Path) -> CheckOutcome:
        if spec.report_file is None:
            raise ValueError(f"CheckSpec {spec.key} requires report_file")
        report_path = _locate_artifact(check_dir, spec.report_file, self.repo.pr_id)
        if report_path is not None:
            report_url = self.obs_client.public_url(self.repo, spec.obs_type, spec.report_file)
            return CheckOutcome(spec.key, spec.display_name, "FAILED", report_url, f"Found {spec.report_file}")

        payload, error = _read_json_payload(check_dir, spec.json_candidates, self.repo.pr_id)
        if error:
            return CheckOutcome(spec.key, spec.display_name, "FAILED", None, error)
        if payload is not None:
            url = _extract_url(payload, None)
            if _interpret_status(payload) is False:
                return CheckOutcome(spec.key, spec.display_name, "FAILED", url, "JSON status != 0")
            return CheckOutcome(spec.key, spec.display_name, "SUCCESS", url)
        return CheckOutcome(spec.key, spec.display_name, "SUCCESS", None)

    def evaluate_all(self, artifact_root: Path) -> list[CheckOutcome]:
        """按 CHECK_SPECS 顺序逐一评估全部 11 项门禁状态。"""
        outcomes: list[CheckOutcome] = []
        for spec in CHECK_SPECS:
            if spec.key not in self.enabled_checks or spec.mode == "na":
                outcomes.append(CheckOutcome(spec.key, spec.display_name, "NA"))
                continue
            check_dir = artifact_root / self.repo.name / spec.obs_type / str(self.repo.pr_id)
            if spec.mode == "json":
                outcomes.append(self._evaluate_json_check(spec, check_dir))
            elif spec.mode == "pytest_html":
                outcomes.append(self._evaluate_pytest_html_check(spec, check_dir))
            elif spec.mode == "md_absence":
                outcomes.append(self._evaluate_md_absence_check(spec, check_dir))
            else:
                outcomes.append(CheckOutcome(spec.key, spec.display_name, "NA"))
        return outcomes

    def download_all(self, artifact_root: Path) -> None:
        """从 OBS 下载所有已启用检查项的产物前缀。"""
        for spec in CHECK_SPECS:
            if spec.key not in self.enabled_checks or spec.mode == "na":
                continue
            dst = artifact_root / self.repo.name / spec.obs_type / str(self.repo.pr_id)
            if not self.obs_client.download_prefix(self.repo, spec.obs_type, dst):
                LOG.info("OBS prefix missing/empty for %s (evaluated by check mode=%s)", spec.key, spec.mode)

    @staticmethod
    def render_comment_html(outcomes: Sequence[CheckOutcome]) -> str:
        """渲染用于 GitCode PR 评论展示的 11 行 HTML 汇总表格。"""
        rows = [
            '<table style="border-collapse: collapse">',
            "    <tr>",
            "        <th>任务名称</th>",
            "        <th>结果</th>",
            "        <th>日志操作</th>",
            "    </tr>",
        ]
        for item in outcomes:
            if item.status == "SUCCESS":
                result_cell = "&#9989;SUCCESS"
            elif item.status == "FAILED":
                result_cell = "&#10060;FAILED"
            else:
                result_cell = "N/A"
            if item.status == "NA" or not item.url:
                link_cell = "N/A"
            else:
                escaped_url = html_lib.escape(item.url, quote=True)
                link_cell = f'<a href="{escaped_url}">点此跳转</a>'
            rows.extend(
                [
                    "    <tr>",
                    f"        <th>{html_lib.escape(item.display_name)}</th>",
                    f"        <th>{result_cell}</th>",
                    f"        <th>{link_cell}</th>",
                    "    </tr>",
                ]
            )
        rows.append("</table>")
        return "\n".join(rows)

    def publish_pr_result(
        self,
        outcomes: Sequence[CheckOutcome],
        passed: bool,
        *,
        dry_run: bool,
    ) -> None:
        """发表 PR 评论汇总表，并将 ci-running 替换为 ci-successful 或 ci-failed。"""
        label_running = os.environ.get("LABEL_RUNNING", common.LABEL_RUNNING).strip() or common.LABEL_RUNNING
        label_success = os.environ.get("LABEL_SUCCESS", common.LABEL_SUCCESS).strip() or common.LABEL_SUCCESS
        label_failed = os.environ.get("LABEL_FAILED", common.LABEL_FAILED).strip() or common.LABEL_FAILED

        comment_body = self.render_comment_html(outcomes)
        target_label = label_success if passed else label_failed
        opposite_label = label_failed if passed else label_success
        labels_to_remove = (label_running, opposite_label)

        if dry_run:
            OUT_LOG.info("[dry-run] Target label: %s (remove: %s)", target_label, ", ".join(labels_to_remove))
            OUT_LOG.info("%s", comment_body)
            return

        client = common.GitCodeClient(self.repo)
        client.post_pr_comment(comment_body)
        current_labels = client.get_pr_label_names()
        for stale in labels_to_remove:
            if stale in current_labels:
                client.delete_pr_label(stale)
        if target_label not in current_labels:
            client.add_pr_labels([target_label])

    def run(
        self,
        *,
        local_dir: Path | None = None,
        skip_download: bool = False,
        dry_run: bool = False,
    ) -> int:
        """执行下载、评估、日志打印与 PR 评论打标，返回退出码 0/1。"""
        if local_dir is not None:
            local_dir.mkdir(parents=True, exist_ok=True)
            if not skip_download:
                self.download_all(local_dir)
            outcomes = self.evaluate_all(local_dir)
        else:
            with tempfile.TemporaryDirectory(prefix="corsi-label-") as tmp:
                artifact_root = Path(tmp)
                if not skip_download:
                    self.download_all(artifact_root)
                outcomes = self.evaluate_all(artifact_root)

        passed = not any(item.status == "FAILED" for item in outcomes)
        for item in outcomes:
            note = f" ({item.detail})" if item.detail else ""
            LOG.info("%-15s %-8s%s", item.key, item.status, note)
        self.publish_pr_result(outcomes, passed, dry_run=dry_run)
        return 0 if passed else 1


# ---- 4. 主入口 ----


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pr-id", type=int, help="覆盖 PR_ID 环境变量")
    parser.add_argument("--local-dir", type=Path, help="本地产物根目录（按 OBS 目录层级组织）")
    parser.add_argument("--skip-download", action="store_true", help="跳过 obsutil 下载，仅评估 --local-dir")
    parser.add_argument("--dry-run", action="store_true", help="仅打印汇总表与标签计划，不写 GitCode")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """脚本主入口。"""
    common.configure_cli_logging()
    args = _build_parser().parse_args(argv)
    try:
        aggregator = LabelAggregator.from_env(
            pr_id_override=args.pr_id,
            require_token=not args.dry_run,
            require_obs_credentials=not args.skip_download,
        )
        return aggregator.run(
            local_dir=args.local_dir,
            skip_download=args.skip_download,
            dry_run=args.dry_run,
        )
    except (ValueError, RuntimeError, OSError) as exc:
        LOG.error("get_label failed: %s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
