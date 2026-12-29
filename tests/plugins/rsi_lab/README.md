# RSI Lab 核心回归

默认测试检查插件适配层与宿主边界（`host-bridge.js`、`rsi_lab_native.cjs` 与 `rsi_lab_cli.cjs`），不调用真实模型；CO-RSI 工作台前端单测与浏览器冒烟位于 `tests/frontend/{unit,browser}/`（源码位于 `corsi/lab/frontend/`，仅构建产物随 `corsi/lab/static/` 进入 wheel/Docker 分发）。新增测试优先覆盖真实入口的行为变化；相同规则的格式变体和极端规模无需各建案例。

```sh
PYTHONPATH=src:. python -m pytest tests/plugins/rsi_lab/ -q
node --test tests/plugins/rsi_lab/unit/host_bridge.test.mjs tests/plugins/rsi_lab/unit/rsi_lab_native.test.mjs tests/plugins/rsi_lab/rsi_lab_cli.cjs
node --test tests/frontend/unit/rsi_lab_frontend.cjs tests/frontend/unit/format.test.mjs tests/frontend/unit/store.test.mjs tests/frontend/unit/model_settings.test.mjs
npm run test:browser
```

| 保留范围 | 目的 |
| --- | --- |
| 创建、预览、保存与启动 | 使用所选模板、编辑范围与预算，沿用正式框架入口 |
| 接管、状态、停止和恢复 | 同一容器身份贯穿查询与控制，停止得到确认后才报告结束 |
| 归档、用量、对比和同步 | 展示正式结果，保留未知信息及最后成功副本 |
| 原生任务方案确认 | 审阅后启动、修改使旧确认失效、复用原任务 |
| SDK 原生会话与配方归属 | 创建持久项目/会话、复用 ID、失败不发聊天、准备后的 Recipe 保持不变 |
| 部署与模块隔离 | 保留实例配置、安装可重复、页面和对话共享本安装的核心 |
| CLI 和发布前端脚本 | 请求实际 Gateway 协议，显式启动确认，失败退出可观察 |

精简掉归档超大规模压力、相同事件的多组尾部组合、特定模型底座的重复 Scope 校验、旧 Runner 接口变体、单独格式拼接案例及重复的冻结迁移页面测试。范围和算法细节由所属框架测试覆盖。

真实 Docker 验收按需执行，默认跳过，不读取真实凭据：

```sh
CORSI_LAB_ADOPT_TEST_IMAGE=python:3.12-slim PYTHONPATH=src:. python -m pytest tests/unit_tests/plugins/rsi_lab/test_external_run_control.py -k real_docker
CORSI_LAB_TEST_IMAGE=<已构建的框架镜像> PYTHONPATH=src:. python -m pytest tests/unit_tests/plugins/rsi_lab/test_rsi_lab_docker.py
```

Windows 本地测试采用短临时目录；需要复制完整框架的数据集/Scope 集成优先在 Linux 容器执行，避免操作系统路径长度限制。
