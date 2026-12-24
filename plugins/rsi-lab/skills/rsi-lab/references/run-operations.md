# 实验运行操作

本文件说明 RSI Lab 的创建、启动、停止和恢复流程。页面 API 经宿主转发；对话工具按各自 schema 调用。

## 环境与参数

先调用 `rsi_lab_catalog` 读取 experiments、operators、scenarios、recipes 和 health。模板与已注册组件以返回结果为准。缺少 Docker、镜像或所选模型凭据时，按 health 的原因处理；已有可读运行仍可查看，外部容器刷新需要 Docker 可用。

启动前明确以下参数，并核对最终生成配置；未覆盖的值继承模板。

| 参数 | 核对内容 |
| --- | --- |
| 模型与后端 | 分别核对被测 Target 和优化 Worker 的职责、模型与凭据来源；按所选 benchmark 支持的后端使用 |
| 输出上限 | 优先满足任务与稳定运行；仍无法确定时可采用已核实的模型/API 最大输出长度，再受上下文、适配器及用户预算约束 |
| 题数与尝试次数 | 核对 train/val/test、repetitions、max_attempts；首次验证使用授权的小规模配置 |
| 总预算与时限 | 分别设置单次输出上限与总预算；总预算计入 baseline、候选评估、Worker 和最终留出；执行规模按用户授权确定 |
| 并发 | 页面创建配置支持 max_operator_calls 与 max_active_workers 正整数，写入 loop.concurrency；工具 schema 尚未暴露这两个参数 |

框架预算是软限制，在途调用可能超额。模型价格或用量未知时说明完整性。参数改变后新建运行，原运行恢复保留累计用量和截止时间。

默认使用零镜像宿主 ACP 执行路径；仅在显式配置 image 或插件设置 image 时切换容器模式。容器挂载当前仓库源码，镜像仍须具备对应依赖。模型配置可保存在 `local_runs/.rsi_lab/model.env` 并只读挂载；报告环境文件路径与变量名。

## 创建与启动

创建配置与启动容器是两个动作。先核对配置和 dry run 命令，再执行授权范围内的运行。

1. 调用 `rsi_lab_run action=create_experiment`，传 platform_root、name、base。base 使用目录返回的路径，如 `examples/searchqa/recipe.yaml`；operators 只覆盖所选阶段，counts 可指定 train/val/test，max_attempts 和 token_limit 按需要填写。返回配置位于 `local_runs/.rsi_lab/configs/generated/<name>.yaml`。
2. 调用 `action=start`，传 run_name、experiment 和 `dry_run=true`。experiment 使用生成或目录返回的配置标识；核对 commands 的实际步骤、镜像、目录和模型环境文件。dry run 不启动实验流水线，但可能探测镜像解释器及建立缓存目录。
3. 用户授权已覆盖模型调用与预算后，以相同参数传 `dry_run=false, confirm=true`。缺少授权范围时先说明预计调用范围并询问。
4. start 返回启动结果；使用 monitor detail 查看实验进度与终态。

Harness 先用 `corsi prepare --config FILE --output /work/experiment` 固定数据和配置，再用 `corsi run --resume --output /work/experiment --audit-final`。论文在宿主用 `corsi prepare --recipe FILE --output DIR` 准备，再用 `corsi run --resume --output DIR --audit-final`。两种流程默认请求最终 Test，启动预算须计入这部分调用。需要排除最终 Test 时，选择符合预算的执行入口。

已有独立 Recipe 布局从运行根的 `input/recipe.yaml` 读取配方，框架运行目录仍为原 `run/`。Recipe 身份写入前中断时，可在原环境用 `corsi prepare --recipe FILE --resume --output DIR` 恢复准备。Experiment 恢复使用冻结配置。

Harness 数据缓存位于 `local_runs/.rsi_lab/dataset-cache`。是否下载由数据配置和缓存决定，离线缺缓存时报错。算子拒绝候选或跳过完美 minibatch 可以是正常结果，按 reason 和失败类型解释。

## 外部接管

新实验通过 `action=start` 或脚本客户端 `tools/rsi_lab_cli.cjs start` 请求同一个 Gateway 启动。已有外部容器通过 `action=adopt` 或客户端 adopt 接管，必填 name、container、run_dir；run_dir 是容器内包含正式 CO-RSI 归档或准备身份的绝对路径。`POST /api/adopt` 提供同一能力。接管不会启动模型或重启容器，无需 confirm。

插件核验目录并固定完整容器 ID；重复同绑定请求幂等，不接受调用者提供运行状态。容器无需指定前缀或 `/work` 挂载。同名替换容器需要另行核实并接管，不能沿用原绑定控制。外部脚本不读改写 `.rsi_lab/jobs.json`，也不直接导入核心函数启动后台线程；同一状态目录由单个 Gateway 写入。

接管后通过原 monitor list/detail 查询，stop 停止。归档同步失败不等于容器已退出；Docker 不可达时执行状态为 unknown。删除接管记录保留外部卷与宿主源目录。恢复仍要求可验证的原框架入口，不能为任意命令猜测恢复方式。

## 停止与恢复

停止和实验完成是不同状态。`action=stop` 发起后台停止后，继续读取 detail.execution；stopping 表示停止仍在进行，stopped 表示已确认停止。Docker 不可用或停止失败时保留错误与目录，确认退出后再继续。

恢复保留原配置、代码身份、数据、累计用量和截止时间，由框架判断哪些结果可复用。恢复前核对原启动入口与正式运行目录。

- 页面使用 `POST /api/resume`，传 name，先 dry_run，再在授权内传 confirm。`resume_available` 表示存在候选入口；提交后由框架检查身份与期限。
- 对话工具没有 resume 动作。对已知由 Lab 启动的本地运行，可使用 start、原 run_name/experiment/image/env_file 与 `steps=["run"]`。执行前确认 detail.execution 不为 running、stopping 或 unknown，并核对原 job。
- 外部容器恢复需要原容器仍在、已退出且启动命令可识别为框架 run。仅剩卷或镜像副本时只能读取。
- Gateway 重启后重新读取 detail 核对执行状态。

## 页面与对话工具的入口差异

下表是页面 API 的操作说明，用于理解界面或已可用的宿主 API 调用。

| 页面 API | 输入与结果 |
| --- | --- |
| `GET /api/run` | name，强制刷新可加 refresh=true；返回详情及 sync |
| `GET /api/events` | name、stream=archive/observations、limit=1..1000，可加 call_id/execution_id；cursor 是上次返回对象的 JSON 字符串 |
| `POST /api/experiment` | 创建参数另支持 max_operator_calls、max_active_workers；实际配置须核对返回文件 |
| `POST /api/resume` | name、dry_run、confirm；缺原入口返回 RESUME_ENTRY_UNKNOWN，执行未退出返回 RUN_BUSY |
| `POST /api/delete` | name，先 dry_run 查看范围；确认后 confirm=true；volume=false 可保留容器卷 |

删除只在用户明确要求时执行。先确认执行已结束，再核对将删除的本地目录、容器及卷；本地材料与容器卷分别核对保留范围。对话工具没有 delete 动作，通过页面执行删除。

## 核对实现

操作与工具返回不一致时，定位 `corsi/lab/tools/rsi_lab_run_tool.py`、`rsi_lab_monitor_tool.py` 的实际 schema，页面路由查 `rsi_lab_api.py`，命令与控制流程查 `rsi_lab_core.py`（插件包内对应 `plugins/rsi-lab/tools/`）。
