# WebArena-Verified · Shopping Admin

[English](README.en.md)

[experiment.yaml](experiment.yaml) 沿用 [AppWorld](../appworld/experiment.yaml) 的评估配方，通过宿主机 Chromium 操作已部署的专用 Shopping Admin。示例只指定 [ServiceNow v1.2.3 的公开演示 107](https://github.com/ServiceNow/webarena-verified/tree/v1.2.3/examples/agent_logs/demo/107)。示例评估不能代表全量成绩。

## 与已有交互 Benchmark 的关系

- `evaluation.benchmark.use: webarena_verified` 只负责选题、环境和判分。每次执行由 CORSI Target 调用 `start → finish → close`，异常时仍清理。启动前核对准备阶段的任务和起始页，随后重置站点。Agent 通过 `interactive_env` 获得 `browser` 和 `submit` 两个工具，评分器从 `env_artifacts` 读取封存的提交和网络记录。
- `target.backend` 由 Harness 注册表选择。此版本只有 `liteagent` 声明了宿主机 `interactive_env` 支持。示例使用标准 `resources`，可像 [ALFWorld](../alfworld/tsi.yaml) 一样通过 `target.seed` 提供 Prompt 或 Skill。该入口不允许替换 `agent.yaml` 或写入子 Agent 配置。

## 安装与离线验证

从仓库根目录执行，使用 Python 3.12。官方评分器固定 Pydantic 2.12.0，单独安装。Playwright 安装到运行 CORSI 的虚拟环境。后续用该环境的可执行文件，避免重新同步时移除额外依赖。

```bash
uv sync --locked --group dev
uv pip install --python .venv/bin/python playwright==1.60.0
.venv/bin/python -m playwright install --only-shell chromium
uv venv --python 3.12 .venvs/webarena
uv pip install --python .venvs/webarena/bin/python -r corsi/adapters/benchmark/webarena_verified/requirements.txt
.venv/bin/python -m pytest -q tests/unit_tests/adapters/benchmark/webarena_verified tests/system_tests/adapters/benchmark/webarena_verified
```

UT 使用合成数据。ST 标为 `live_env`，需要本地 Chromium 和独立评分器，缺依赖时查看 pytest 的跳过原因。回环服务模拟页面、重置和模型，真实运行 LiteAgent、Playwright 和官方评估器。浏览器用合成题验证查询、写入与导航。另用公开演示 107 在回环站点验证 CLI 评估和恢复，模拟模型故意不提交，预期官方判 0，恢复不重复调用模型或重置服务。该结果仅用于检查流程，不代表真实站点成绩。无需真实模型、站点或 Docker。

仅检查配置装配时，创建一份临时配方和空凭据文件，避免读取或覆盖真实凭据。以下命令只运行预检和准备，空文件无法用于登录。

```bash
(
  export OPENAI_BASE_URL=http://127.0.0.1:1/v1 OPENAI_API_KEY=offline MODEL_NAME=offline
  mkdir -p .cache
  stage=$(mktemp -d .cache/webarena-prepare.XXXXXXXX)
  touch "$stage/empty-auth"
  sed -e "s|../../.venvs/webarena/bin/python|$PWD/.venvs/webarena/bin/python|" \
      -e "s|../../.venvs/webarena-admin.txt|./empty-auth|" \
      examples/webarena_verified/experiment.yaml > "$stage/check.yaml"
  .venv/bin/corsi doctor --config "$stage/check.yaml" --components &&
    .venv/bin/corsi prepare --offline --config "$stage/check.yaml" --output "$stage/run"
)
```

## 连接已有站点

单题示例给执行、判分和整次评估分别预留 960、60 和 1080 秒，阶段上限为 1200 秒。增加题数或重复次数时，请删除示例里的 `evaluation.total_timeout` 和 `loop.stage_timeout` 以启用自动计算，或同时调整这两个上限。显式任务列表的默认预算为 `题数 × 重复次数 × (执行秒数 + 判分秒数) + 60`。框架保留用户显式设置的上限。

在 YAML 的 `evaluation.benchmark.config` 中填写以下配置。相对文件路径以 YAML 所在目录为准。

| 字段 | 要求 |
| --- | --- |
| `task_ids` | 显式列出互不重复的整数 ID，按列表顺序评估。只接收官方 non-hard 中仅涉及 Shopping Admin、单起始 URL 的任务。 |
| `site_url` | [官方 Shopping Admin](https://github.com/ServiceNow/webarena-verified/blob/v1.2.3/docs/environments/shopping_admin.md) 的管理路径，例如 `http://localhost:7780/admin`。Magento 的外部地址应与配置一致。 |
| `reset_url` | 操作者提供的独立 HTTP 服务，示例端口 17881 仅示意。每次执行前将这一个专用测试站点恢复到同一个干净快照。 |
| `auth_file` | 宿主机私有文本文件，内容为站点测试账号的单行 `username:password`，权限建议 0600。只将路径写入配置。 |
| `webarena_python` | 安装了官方包的 Python 可执行文件。 |
| `max_steps` | 正整数。每次 browser 尝试消耗一步。最后一步仍可获取观察，此后仅可提交一次，submit 不计步。 |
| `reset_snapshot` | 可选，指定快照 ID 时启用严格回执检查，需重置服务配合。 |
| `reset_after` | 默认 `false`。显式设为 `true` 后，启动重置成功的任务在清理时再次调用重置服务，需确认有权执行额外恢复。 |

**重置服务需要另行提供。** 适配器向指定地址 POST JSON，例如 `{"site_url":"http://localhost:7780/admin"}`。服务应限定允许恢复的站点，恢复数据库和应用状态并等待就绪，随后返回 HTTP 2xx 和 `{"success":true,"site_url":"http://localhost:7780/admin"}`。超时、拒绝、站点不匹配均中止此次执行。官方 v1.2.3 控制服务的 `/restart` 只重启进程，`/init` 设置站点配置并清理缓存。直接把它们当作数据回滚会污染后续评测。[控制路由](https://github.com/ServiceNow/webarena-verified/blob/v1.2.3/packages/environment_control/environment_control/server/app.py) · [站点实现](https://github.com/ServiceNow/webarena-verified/blob/v1.2.3/packages/environment_control/environment_control/ops/sites/shopping_admin.py)

启用 `reset_snapshot` 后，请求额外包含 `snapshot_id` 和每次新生成的 `request_id`。服务必须原样返回这两个字段和 `site_url`，并同时给出 `success: true`、`ready: true`。默认兼容原协议。回执无法独立证明数据库已还原，接真实站点前需用获准的可逆状态变更核实快照恢复。

示例设置 `loop.scheduling.parallelism: 1`。同一站点要求独占。相同临时目录下的本机进程按规范化地址加锁，竞争时立即失败。跨主机或不同地址别名须由站点管理方协调。重置超时、取消或回执无法匹配时，临时目录保留 `corsi-shopping-<站点摘要>.pending` 与请求 ID，阻止对该地址重复重置。查看异常中的路径，先由服务方查明请求结果、确认无在途操作并验明站点状态，再移除对应标记。禁止盲目重试。

### 浏览器动作与证据

- 首次加载管理页和执行浏览器操作后，分别最多等待 8 秒和 4 秒让 Magento 的通用、表单和表格加载遮罩消失。超时后保留当前页面供模型使用 `wait` 或 `observe`，执行总时限仍然生效。
- 本地 LiteAgent 交互任务遇到可重试的 HTTP 429 时，模型网关按 2、4、8、16 秒退避，最多重试 4 次。首次请求、等待和重试共享同一次模型调用的超时预算。剩余时间不足以完成等待时直接返回 429，网关关闭时立即中断等待。每次请求都占用 `max_calls`，受任务时限约束。只重发被拒绝的模型请求，不重做浏览器操作。拒绝请求缺失的用量回执仍记为缺失，仅在同一请求随后成功并取得有效用量时允许继续评测。交互式 LiteAgent 要求被拒绝的请求和成功重试均带有相同的有效端点摘要，缺失或格式错误时不能据此恢复。
- 对于通过 Chat Completions 网关发送的新请求，可在 `agent-outputs/` 的 `trusted_model_gateway.records[].request_audit.upstream_endpoint_sha256` 核对上游路由。摘要按实际请求的协议、小写主机名、显式端口和完整路径（含 `/chat/completions`）拼接后以 UTF-8 编码计算 SHA-256，不包含用户信息、查询串或密钥。结合可信配置计算相同摘要可验证网关选用的地址。供应商内部转发不可见，旧归档缺少该字段时无法回溯验证。

- 重置前已超时的任务不会发请求或留下标记。发起后即使服务返回 `success: false`，也可能已经部分恢复，此时保留 `.pending`，按上文核实后再复用。受管执行在开始重置前登记 Chromium 进程组，确认浏览器退出后才进行可选的任务后重置。
- 仅操作主页面，不支持新窗口。无法取消选中的单选项、给复选框填值或提交格式错误的答案时，工具会返回可纠正的错误。文档跳转期间只重试读取，不重放写操作。最后一步仍允许该步的页面请求，进入冻结后拦截新请求。清理 HAR 时仅按方法、URL、拦截错误码和记录次数排除主动拦截的请求，无法归因的失败写入仍然阻止判分。

- 通过独立请求上下文登录，仅向配置的管理入口及同源规范化尾斜杠路径发送登录头。浏览器接收会话状态后开始录制。当前支持同源单页。视口内控件每页最多 150 个，按 `total_controls` 用 `observe` 的 `offset` 翻页。支持横纵滚动、点击、悬停、填写、勾选、原生下拉、按键、返回和等待。
- 普通 `click` 不接受原生确认。确实需要确认写操作时使用 `click_confirm`，只接受当次点击触发的第一个原生 confirm。页面内的自定义弹窗仍通过可见元素操作。
- `submit` 提交官方 `task_type`、`status`、`retrieved_data`、`error_details`。提交或耗尽步骤时立即关闭录制上下文，不等待后台轮询静默。普通最终文本不参与评分。保留评分所需的请求、响应与 Magento 消息 Cookie。排除官方忽略的静态后缀、被拦截的跨源流量和未完成的同源读取。失败的写请求、真实网络错误或空证据会中止判分。

## 评估和恢复

仅在专用站点、快照恢复服务和模型均已获准使用后执行。模型读取 `OPENAI_BASE_URL`、`OPENAI_API_KEY`、`MODEL_NAME`。以下第一条命令会重置站点、请求模型并可能改变站点数据。第二条用于恢复同一次评估，第三条只读已归档的评估结果。新录制规则使用 `shopping-admin-v4`。恢复 v1、v2、v3 运行时请使用对应旧版本，不能混用归档。

```bash
.venv/bin/corsi evaluate --config examples/webarena_verified/experiment.yaml --output runs/webarena-demo
.venv/bin/corsi evaluate --resume --output runs/webarena-demo
.venv/bin/python examples/webarena_verified/verdicts.py runs/webarena-demo
```

官方 Full 812 包含 Hard 258。适配器先核验官方 non-hard 清单及 ID，再从固定摘要的数据文件取出指定任务。所有选中项只进入 CORSI 的 Test 评估入口，无 Train/Val 划分。完整选中行保存在 `preparation/private/`，Target 只接收题面、起始地址和执行设置。单题离线评分使用官方 1.2.3 的 `TaskSubset`、`WebArenaVerifiedDataReader` 和 `WebArenaVerifiedEvaluator`。升级官方包时须重新核验数据、清单、源代码摘要及内部 API。

- `target-outputs/` 封存任务和快照身份、重复序号、终止原因、提交和 HAR。原始 HAR 上限 64 MiB。归档保留判分所需的请求头、Magento 消息 Cookie、URL 和结构化正文，过滤已知密码、令牌、`form_key` 等字段，丢弃 HTML、非对象 JSON 和重复的参数副本。URL 和 `Referer` 中的 64 位小写十六进制 Magento 密钥替换为等长全零值，以保留判分所需的路径格式。业务字段、自由文本和消息仍可能含敏感数据，请按私有运行归档保管。
- 单次读取证据超时，或评分超时且已确认子进程退出时，可按 `evaluation.recovery.max_retries` 重试离线评分，复用已封存的提交和 HAR，不重复操作站点。示例默认重试 0 次。评分预算包含证据读取、子进程清理和回执时间。总时限耗尽时取消，清理结果不确定时中止。
- `grading-evidence/` 保存官方版本、摘要、各检查状态和最终判定。正常结束或步数耗尽后仍未提交时将空响应交给官方评估器。官方 `success` 计 1，`failure` 计 0，包括回答正确但缺少必要网络事件的情形。
- 若归档尾部不完整，`verdicts.py` 会向标准错误输出警告，仅展示此前已提交的评估记录。这些记录不能证明整次运行已完成。
- 重置或浏览器异常、缺失或损坏的证据、身份不匹配、官方 `error` 会中止或产生无有效判分项。CORSI 的全计划汇总可能含 `failure_score=0` 占位。请通过 `verdicts.py` 同时检查 `complete`、`valid`、`coverage`、`no_verdict_count` 和 `judged_mean_score`，只把 `status=graded` 的零分计为真实失败。
