---
name: corsi-test
description: 在 CO-RSI 编写或审查 Python 或前端/JavaScript 测试、诊断慢用例和偶发失败，或按代码变更选择 UT/ST/FE 测试时使用。
---

# corsi-test

按[全仓测试规范](../../../docs/testing.md)判断验证边界和断言质量，从[测试导航](../../../tests/README.md)定位实际节点与命令。

**选测。** PR CI 执行选中 UT 与最小核心 `replay_e2e` 冒烟；其余受影响 ST 按 `scripts/select_st.py --plan` 在本地运行（含未入 CI 的 `replay_e2e` 与 `live_env` 容器、Node.js 或跨组件恢复边界）。前端与 JavaScript 测试是一等公民独立验证层（全本地执行、不纳入 PR CI），变更后通过 `make lint`、`make test`（纯前端单测/冒烟亦可直接 `npm test` / `npm run test:browser`）与 `scripts/select_fe.py --preview` 运行，严禁在 Python UT 中用 `skipif` 包装 `node --test`。交付时说明实际用例、结果和环境导致的跳过或阻塞。

**维护选例。** 改动动态入口、资源或关联 UT/ST/FE 时，预览来源和组内用例各自触发的候选；调整 `scripts/ut_selection.json`、`scripts/st_selection.json` 或 `scripts/fe_selection.json` 后运行对应 `--check-rules`，按提示复核动态绑定及对应断言，说明保留理由或收窄范围。

**编写或审查。** 遵循 `unit` / `replay_e2e` / `live_env` 分层：纯算法与安全不变量放 UT；跨边界模型交互优先复用 `tests/support/replay/` + `tests/cassettes/` 写为离线 `replay_e2e`，新增或更新盒带须通过 `scripts/verify_cassettes.py --check`，禁止为内部接线拼装高密度 mock/SimpleNamespace 镜像单测，也不再新增手写 SSE/HTTP 假桩。开发时补足缺口；只读检视时报告触发场景、断言位置和遗漏的行为。

**诊断。** 按[可靠性与耗时诊断](references/test-reliability.md)区分准备、执行和清理开销，或重现失败所依赖的资源与调度条件。修复后核对原断言仍然有效，并报告同一范围的复测结果。
