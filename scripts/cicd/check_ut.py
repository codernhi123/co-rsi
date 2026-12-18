#!/usr/bin/env python3
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""阶段二（UT 门禁）：通过 UtCheck 剥离敏感凭证后执行 UT 并上传 unit_test_report.html 与 ut_result.json。

主要流程：
1. 在执行测试前先向 OBS 预置失败状态（{"status": "1"}），防止进程意外中断残留旧通过状态；
2. 剥离 OBS_AK、OBS_SK 与 GITCODE_TOKEN，调用 select_ut.py --ci-run（或指定 --targets / --all）运行 UT；
3. 如 select_ut.py 返回 77（仅文档/豁免变更），写入 UT skipped HTML 并判为通过；
4. 可选校验 JUnit XML（--check-xml 或 XML_SWITCH=true），最终同步 HTML 报告与 ut_result.json。

环境变量：
- 必填：PR_ID、REPO_OWNER、REPO_NAME（未传 --skip-upload 时另需 OBS_BUCKET/OBS_ENDPOINT/OBS_AK/OBS_SK）
- 可选：PR_BASE_SHA、XML_SWITCH（"true" 时校验 JUnit XML）

输出产物：obs://<OBS_BUCKET>/<REPO_NAME>/ut/<PR_ID>/{ut_result.json, unit_test_report.html}
示例：python scripts/cicd/check_ut.py
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from xml.etree import ElementTree

try:
    import common
except ModuleNotFoundError:
    from scripts.cicd import common

LOG = common.LOG

DEFAULT_ROOT = Path(__file__).resolve().parents[2]
OBS_TYPE = "ut"
RESULT_FILENAME = "ut_result.json"
HTML_FILENAME = "unit_test_report.html"
NO_TESTS_EXIT_CODE = 77


# ---- 1. UT 检查器 ----


class UtCheck:
    """运行 CI 单元测试并保证产物统一以 ut_result.json + unit_test_report.html 落库。"""

    def __init__(self, root: Path = DEFAULT_ROOT) -> None:
        self.root = root.resolve()

    @staticmethod
    def _unlink_if_exists(path: Path | None) -> None:
        if path is not None and path.is_file():
            path.unlink()

    @staticmethod
    def _validate_junit_xml(xml_path: Path) -> bool:
        if not xml_path.is_file():
            LOG.error("Missing JUnit XML report: %s", xml_path)
            return False
        try:
            suites = list(ElementTree.parse(xml_path).iter("testsuite"))
        except ElementTree.ParseError as exc:
            LOG.error("Invalid JUnit XML %s: %s", xml_path, exc)
            return False
        if not suites:
            LOG.error("No <testsuite> element in %s", xml_path)
            return False
        for suite in suites:
            for key in ("failures", "errors"):
                if int(suite.get(key, 0)) > 0:
                    return False
        return True

    def _build_command(self, args: argparse.Namespace) -> list[str]:
        html_path: Path = args.html
        xml_path: Path = args.junitxml
        html_path.parent.mkdir(parents=True, exist_ok=True)
        xml_path.parent.mkdir(parents=True, exist_ok=True)

        pytest_opts = [
            "-o",
            "addopts=-ra",
            f"--html={html_path}",
            "--self-contained-html",
            f"--junitxml={xml_path}",
            f"--timeout={args.timeout}",
        ]
        if args.workers > 0:
            pytest_opts = ["-n", str(args.workers), "--dist=worksteal", *pytest_opts]

        if args.targets or args.all:
            targets = args.targets or ["tests/unit_tests"]
            return [sys.executable, "-m", "pytest", "-v", *pytest_opts, "--", *targets]

        cmd = [sys.executable, str(self.root / "scripts" / "select_ut.py"), "--ci-run"]
        base_ref = args.base or os.environ.get("PR_BASE_SHA", "").strip()
        if base_ref:
            cmd.extend(["--base", base_ref])
        if args.head:
            cmd.extend(["--head", args.head])
        return [*cmd, "--", "--cov=src/corsi", "--cov=library", *pytest_opts]

    def execute(self, args: argparse.Namespace) -> int:
        """执行 UT 流程并在 finally 中确保回传状态与 HTML 报告。"""
        try:
            repo = common.RepoContext.from_env(pr_id_override=args.pr_id, require_token=False)
            obs_client = None if args.skip_upload else common.ObsClient.from_env(require_credentials=True)
        except ValueError as exc:
            LOG.error("UtCheck config failed: %s", exc)
            return 1

        if obs_client is not None and not args.skip_upload:
            try:
                obs_client.upload_json(repo, OBS_TYPE, RESULT_FILENAME, {"status": "1"})
            except (ValueError, RuntimeError, OSError, subprocess.CalledProcessError) as exc:
                LOG.error("Failed to initialize UT status on OBS: %s", exc)
                return 1

        self._unlink_if_exists(args.html)
        self._unlink_if_exists(args.junitxml)

        child_env = common.sanitized_env(
            "OBS_AK",
            "OBS_SK",
            "GITCODE_TOKEN",
            "PYTEST_ADDOPTS",
            extra={"PYTHONPATH": f"{self.root / 'src'}:{self.root}"},
        )
        rc = 1
        try:
            cmd = self._build_command(args)
            rc = subprocess.run(cmd, cwd=self.root, env=child_env, check=False).returncode
            if rc == NO_TESTS_EXIT_CODE and not (args.targets or args.all):
                args.html.parent.mkdir(parents=True, exist_ok=True)
                args.html.write_text(
                    "<title>UT skipped</title><h1>UT skipped</h1>No UT targets selected.\n",
                    encoding="utf-8",
                )
                rc = 0
            if rc == 0 and not args.html.is_file():
                LOG.error("Missing UT HTML report: %s", args.html)
                rc = 1
            if args.check_xml or common.parse_bool_env("XML_SWITCH", False):
                if not self._validate_junit_xml(args.junitxml):
                    rc = rc or 1
        finally:
            rc = common.ObsClient.publish_test_artifacts(
                obs_client,
                repo,
                OBS_TYPE,
                html_path=args.html,
                result_filename=RESULT_FILENAME,
                passed=(rc == 0),
                local_dir=args.local_dir,
                skip_upload=args.skip_upload,
            )
        LOG.info("ut check %s (rc=%d)", "PASSED" if rc == 0 else "FAILED", rc)
        return rc

    @classmethod
    def run(cls, argv: Sequence[str] | None = None) -> int:
        """解析 CLI 参数并执行 UtCheck。"""
        common.configure_cli_logging()
        args = _build_parser().parse_args(argv)
        return cls(root=args.root).execute(args)


# ---- 2. 主入口 ----


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT, help="仓库根目录")
    parser.add_argument("--pr-id", type=int, help="覆盖 PR_ID 环境变量")
    parser.add_argument("--local-dir", type=Path, help="可选本地镜像根目录（按 OBS 目录层级写入）")
    parser.add_argument("--skip-upload", action="store_true", help="仅写本地产物，不调用 obsutil 上传")
    parser.add_argument("--html", type=Path, default=Path("outputs") / HTML_FILENAME, help="pytest HTML 报告路径")
    parser.add_argument("--junitxml", type=Path, default=Path("outputs/unit_test_result.xml"), help="JUnit XML 路径")
    parser.add_argument("--base", help="Git 基线引用（覆盖 PR_BASE_SHA）")
    parser.add_argument("--head", default="HEAD", help="Git 目标引用（默认 HEAD）")
    parser.add_argument("--all", action="store_true", help="直接全量运行 tests/unit_tests（跳过 select_ut.py）")
    parser.add_argument("--targets", nargs="*", default=(), help="显式指定 pytest 目标（便于单测或定向复现）")
    parser.add_argument("--workers", type=int, default=2, help="xdist 并发进程数（传 0 关闭 -n 参数）")
    parser.add_argument("--timeout", type=int, default=60, help="单测超时时间（秒）")
    parser.add_argument("--check-xml", action="store_true", help="强制校验 JUnit XML 中 failures/errors 为 0")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """脚本主入口。"""
    return UtCheck.run(argv)


if __name__ == "__main__":
    sys.exit(main())
