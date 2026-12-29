# CO-RSI 版本分支与打包发布流程

本文覆盖两种出包模式：**模式 A（日常开发验证出包）**提供不改版本的离线快检短路径；**模式 B（正式发版本出包）**定义从 `develop` 准入、切出 `release/vX.Y.x` 维护分支、完成静态门禁与**发包前干净环境真实验证**，到打标上传、后续补丁修补与发后在线复核的标准操作流程（SOP）。L1–L6 验收明细见 [post-build-verification.md](post-build-verification.md)。

## 0. 场景分流与日常开发验证出包（模式 A）

| 维度 | 模式 A：日常开发验证出包 | 模式 B：正式发版本出包 |
| --- | --- | --- |
| 适用场景 | 开发自检、PR 验证、修复回归 | 发布 `vX.Y.Z` 或 `vX.Y.ZrcN` |
| 分支与版本 | 当前开发分支 / 临时 worktree，保持 `.dev` 与 `mode = "develop"` | 独立 `release/vX.Y.x` worktree，冻结正式号 / `rc` 与 `mode = "release"` |
| 门禁与验证 | 离线快检，按需抽跑 1–2 个受影响真实场景 | 全量门禁 + `--mode release --online` 多版本装包 + 同一份包跑 L6 并发冒烟 |
| 打标与发布 | 不改 `CHANGELOG.md`、不打 Tag、不上传 | 更新 `CHANGELOG.md`、RC 演练、打 annotated tag、先传 Release 再传 PyPI |

模式 A 执行步骤（按需止步于步骤 2 或步骤 3）：

1. **保持开发状态**：留在当前开发分支或临时 worktree，维持 `.dev` 版本号与 `mode = "develop"`，不改 `CHANGELOG.md`。
2. **运行离线快检**：执行 `make preflight`（等价于依赖模式检查、案例清单检查与离线 `scripts/release_preflight.py`）；若需保留候选包供后续冒烟，先执行 `scripts/build_example_archives.py --output-dir dist/examples --version "$VERSION"`，再运行 `scripts/release_preflight.py --dist-dir dist`。
3. **按需抽跑真实闭环**：若改动涉及运行时、CLI 或案例，基于上一步产出的同一份产物运行 `.agents/skills/corsi-release/scripts/real_smoke_helper.py probe --dist-dir dist`，仅挑受影响的 1–2 个场景执行 `run`；涉及 Linux 兼容性时按需在 Docker 容器内安装同一份 Wheel 复测。
4. **清理收尾**：验证通过后删除本地临时 `dist/` 产物，代码改动按常规 PR 合入 `develop`。

## 1. 分支职责

| 分支 | 版本与依赖模式 | 职责与准入规则 |
| --- | --- | --- |
| `develop` | `X.Y.Z.dev0` + `mode = "develop"` | 日常开发主干；所有发版阻塞缺陷须先合入此处，`dependency_mode.py` 强制保持 `.dev` 版本 |
| `release/vX.Y.x` | `X.Y.Z`（或 `X.Y.ZrcN`）+ `mode = "release"` | Minor 维护分支，承接 `X.Y.0` 及后续 `X.Y.1`、`X.Y.2` 补丁发布；只接受发版修补与 `cherry-pick` |
| `main` | 已发布稳定版本 | 仅保留通过验收并正式发布的版本快照与对应 tag |

## 2. 发版前准入（在 `develop`）

1. 确认所有发版阻塞项已合入 `develop`，本地工作区干净。
2. 核对 `pyproject.toml`、`uv.lock`、支持矩阵与文档中的版本承诺一致。
3. 清理历史构建残留（尤其是旧版 `dist/*.whl`、`dist/*.tar.gz` 与 `dist/examples`）。
4. 确认目标发版仓库的远端分支、Release 权限及 PyPI/TestPyPI Token 就绪（不要将 Token 写入仓库或日志）。

## 3. 创建版本分支与版本冻结

推荐基于探测确认的官方发布远端最新 `develop` 通过独立 worktree 切出版本分支，避免污染日常开发目录（先执行 `git remote -v` 确认远端名，不默认假定为 `upstream`；下文以 `<remote>` 占位）：

```sh
git remote -v
git fetch <remote> develop
BASE_SHA=$(git rev-parse <remote>/develop)
echo "Frozen base commit: $BASE_SHA"
git worktree add -b release/v0.1.x .worktrees/release-v0.1.x "$BASE_SHA"
cd .worktrees/release-v0.1.x
```

在版本分支内完成以下冻结修改并单独提交（如 `chore(release): prepare v0.1.0`）：

1. **同步版本与依赖模式**：推荐使用辅助脚本一次性校验 PEP 440（拒绝 `v` 前缀）、更新 `corsi/__init__.py` 与 `pyproject.toml` 的 `[tool.corsi.dependencies].mode` 并触发双向检查（不改动 `uv.lock`）：
   ```sh
   uv run --no-sync python .agents/skills/corsi-release/scripts/set_version.py --root . --version 0.1.0
   ```
   （也可手动编辑 `corsi/__init__.py` 的 `__version__` 与 `pyproject.toml` 的 `mode = "release"`。）
2. **`CHANGELOG.md`**：补齐发布日期、最终亮点、破坏性变化及已知限制（需与实际 `corsi/algorithm/`、`corsi/application/catalog/catalog.yaml` 统计口径一致）。
3. **`README.md` / `README.zh.md` / `docs/zh/reference/support-matrix.md` / `docs/en/reference/support-matrix.md`**：核对版本号、算法/案例计数、环境变量名与 CLI 命令示例无漂移。
4. **锁文件校验与语义 diff**：运行 `uv lock --check` 并检查 `git diff uv.lock`；确认仅存在预期版本或依赖变化，无意外全量升级或锁格式降级。

## 4. 代码门禁与发包前真实验证（上传 PyPI 前必过）

仓库当前不依赖 `.gitcode/workflows/` 或 `.github/workflows/` 托管 CI，发版放行以以下本地门禁与真实产物验证为准：

### 4.1 静态、文档与回归测试门禁

```sh
# 1. 版本与双模式依赖检查（同时硬拦 declared_mode 与目标 --mode 不一致）
uv run --no-sync python scripts/dependency_mode.py --check --mode release

# 2. 架构、文档引用与 Skill 规范检查（硬门禁）
uv run --no-sync python scripts/agent_lint/check.py
uv run --no-sync python scripts/verify_docs.py --check

# 2b. 柔性文档漂移人工复核清单（只读，恒退出 0；逐项结合上下文排查 env_vars / inline_cli / legacy_paths）
uv run --no-sync python .agents/skills/corsi-doc-writing/scripts/audit_doc_drift.py

# 3. 全量单元测试与离线回放测试（含发版验收与文档一致性）
uv run --all-extras pytest -n 2 --dist=worksteal tests/unit_tests/
uv run --all-extras pytest -m replay_e2e tests/system_tests/
uv run --no-sync python scripts/verify_cassettes.py --check
```

### 4.2 构建唯一待发产物并执行干净环境并行真实验证

清理旧产物，先生成案例归档，再由 `scripts/release_preflight.py` 构建并原地校验本次待上传的**同一份** Wheel 与 sdist（同时输出 `SHA-256` 指纹）：

```sh
rm -rf dist/*.whl dist/*.tar.gz dist/examples

# 1. 动态读取 catalog.yaml 生成全部已注册官方案例归档、SHA256SUMS.txt 与 examples-manifest.json
VERSION=$(uv run --no-sync python -c "import corsi; print(corsi.__version__)")
uv run --no-sync python scripts/build_example_archives.py --output-dir dist/examples --version "$VERSION"

# 2. 发版前完整并行真实验证（构建至 dist/、记录 HEAD/pyproject/uv.lock 构建前后防漂移校验、
#    strict twine、L1 边界/零 Dockerfile 与零运行时根资产/许可证/sdist 含 containers/liteagent.Dockerfile、
#    并行干净无缓存装 sdist/wheel/多 Python 版本 + uv pip check + 标准 python -m pip install/check、
#    16 个 CLI、6 GA 预设、动态发现的 GA 案例拉取与防篡改、workspace 真实执行与 Lab 非空态、密钥零泄露、
#    test_swebench_wheel.py，并将非秘密证据清单写入源码目录外 EVIDENCE_ROOT）
uv run --no-sync python scripts/release_preflight.py \
  --mode release \
  --online \
  --python-versions 3.11,3.12,3.13 \
  --dist-dir dist \
  --evidence-dir /tmp/corsi-release-evidence
```

补充说明：

- **镜像源与依赖来源如实记录**：若构建或在线装包使用了国内镜像或私有代理（非直连 `pypi.org`），必须在验收回执中明确标注实际索引来源，不得冒称已验证官方 `pypi.org`。

- 日常开发验证短路径见第 0 节（模式 A）；发版前可通过 `make release-check RELEASE_ARGS="--online --python-versions 3.11,3.12,3.13 --dist-dir dist"` 一键串联放行门禁（如启用容器隔离，另行按需通过标准 OCI 命令构建 `containers/liteagent.Dockerfile`）。
- 完成自动化并行轨后，按 [post-build-verification.md](post-build-verification.md) 的 L6 与 [real-smoke-scenarios.md](real-smoke-scenarios.md) 先运行 `.agents/skills/corsi-release/scripts/real_smoke_helper.py probe --dist-dir dist`，经用户交互选配场景、并发度与凭据后执行 `real_smoke_helper.py run`（消费同一份 `dist/*.whl` 与 `dist/examples/`，不重新打包），并将 `SHA-256`、`summary.json` 与 `receipt.md` 结果记入验收回执（未勾选场景标 `SKIPPED`）。
- 核对 `dist/examples/` 覆盖 `catalog.yaml` 中全部 `fetch` 案例对应的 `corsi-example-*-${VERSION}.tar.gz`、`SHA256SUMS.txt` 与 `examples-manifest.json`，且 `dist/` 下仅存在本次版本的 1 个 `.whl` 与 1 个 `.tar.gz`。

## 5. RC 演练、打标与发布顺序

以上发包前门禁与真实验证**全部通过并留存回执后**，才允许打标并执行外部发布。首版或涉及打包结构变更的版本，强烈建议先走一次 RC（`v0.1.0rc1`）演练，再打正式 tag `v0.1.0`。

### 打标

```sh
# RC 示例
git tag -a v0.1.0rc1 -m "Release v0.1.0rc1"

# 正式版（RC 验证通过后）
git tag -a v0.1.0 -m "Release v0.1.0"
```

### 严格发布顺序（避免 `corsi example fetch` 404）

1. **推送版本分支与 tag**（需用户确认）：`git push upstream release/v0.1.x && git push upstream v0.1.0`。
2. **发布 GitCode Release（以及可选同步 GitHub Release）**：在 `openJiuwen/co-rsi`（及镜像仓 `openJiuwen-ai/co-rsi`）创建对应 tag 的 Release（RC 勾选预发布），上传 `dist/examples/` 下的全部 `.tar.gz`、`SHA256SUMS.txt` 与 `examples-manifest.json`，并附上 `CHANGELOG.md` 对应章节。
3. **验证 Release 下载直链**：在无登录态环境拉取 `SHA256SUMS.txt`、`examples-manifest.json` 和至少 1 个 GA 案例归档，确认 HTTP 200 且 SHA-256 匹配。
4. **发布 Python 包**：RC 上传至 TestPyPI；正式版上传至 PyPI（`uv publish` 或 `twine upload dist/*.whl dist/*.tar.gz`，必须上传第 4 步已验证且 `SHA-256` 一致的同一份文件，禁止重新打包）。
5. **发后轻量在线复核**：按 [post-build-verification.md](post-build-verification.md) 的“发包后轻量在线复核”章节确认 TestPyPI/PyPI 直装与默认 GitCode Release `corsi example fetch` 正常。

## 6. 发布后收尾、补丁修补与回滚边界

1. **合入 `main`**：将 `release/vX.Y.x` 合入 `main` 并推送，保持 `main` 与最新正式 tag 对应。
2. **回合 `develop` 并推进版本**：切出 `release/vX.Y.x` 后，发版分支上的必要修复通过 `cherry-pick` 回合 `develop`（避免整分支 merge 把正式版本号或 `mode = "release"` 带回 `develop`）；同时将 `develop` 上 `corsi/__init__.py` 推进到下一 minor 开发版本（如 `"0.2.0.dev0"`），并保持 `pyproject.toml` 的 `[tool.corsi.dependencies].mode = "develop"`（`scripts/dependency_mode.py --check` 会双向校验）。
3. **后续补丁（bugfix）流程**：先在 `develop` 修复并合入，再 `cherry-pick` 到 `release/vX.Y.x`，在维护分支上将 `corsi/__init__.py` 递增至 `X.Y.(Z+1)` 并更新 `CHANGELOG.md`，重新执行第 4、5 节完整门禁、打标 `vX.Y.(Z+1)` 与发布。
4. **回滚策略**：PyPI 禁止覆盖已上传的同一版本文件。若上线后发现阻断缺陷，先在 PyPI yank 问题版本并下线/标注对应 Release 说明，再按上述补丁流程在 `release/vX.Y.x` 上发布 `vX.Y.(Z+1)`。
