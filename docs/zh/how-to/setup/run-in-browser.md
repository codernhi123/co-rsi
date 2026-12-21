# 在网页中完成 SearchQA 实验

首次使用请按[首页快速上手](../../../../README.zh.md#快速上手)启动 SearchQA 实验。本页介绍评测、演进与结果比较。

在 CO-RSI 页面先运行初始 LiteAgent Harness，再运行一次候选演进。最后将两条记录放在一起，确认选中了哪个版本，以及它在相同 Test 条件下的成绩。

以下截图展示两种入口共享的 RSI Lab 页面，部分连接提示来自原插件界面。演示归档由离线小样本和本地模型替身生成；正式 SearchQA 成绩以实际报告中的 Hard 和 F1 为准。

## 启动网页端并确认连接

完成[源码安装](install.md#从源码安装)后，从仓库根目录执行：

```sh
uv run corsi-lab --no-agent
```

浏览器打开 <http://127.0.0.1:8080>。顶部显示「Lab 服务就绪」，项目根目录默认为启动命令所在目录。先进入「新建实验」，确认能选到 SearchQA 模板。当前服务绑定一个工作区；需要使用另一份 CO-RSI checkout 时，退出服务后显式指定它的绝对路径：

```sh
uv run corsi-lab --root /absolute/path/to/co-rsi --no-agent
```

在 Windows WSL2 中同样填写 WSL2 内的 Linux 绝对路径（避免使用 `/mnt/<盘符>`）。端口被占用时，可加 `--port 8082`，然后打开相应端口的地址。Web 服务只监听本机，启动终端需要保持运行。

首次使用 SearchQA 模板时，在 CO-RSI 源码根目录构建运行镜像：

```sh
docker buildx build --platform linux/amd64 --target framework -f containers/agents/Dockerfile -t corsi-corsi:latest --load .
```

打开「模型设置」，填写连接名称、服务地址、密钥和模型名，点击「保存设置」。可为规划助手、Target 和 Worker 选择不同连接，未指定时共用默认连接。两次运行使用同一个答题模型。首次运行还需访问案例题库。 [镜像、题库和 Worker 模型配置](../../../../examples/searchqa_harness/README.md#模型与运行环境)

## 选择 SearchQA 模板

在「场景与模板」选择 **searchqa → Harness → LiteAgent**，再选「任务模板」。模板带入初始 Harness、数据来源、题目划分和评分协议。在「方法模板」选「沿用任务模板 / 手动配置」，阶段算子与可编辑范围也沿用模板。

| 运行 | 任务模板 | 本例设置 |
| --- | --- | --- |
| 基线 | `examples/searchqa_harness/searchqa.yaml` | 实验名 `searchqa-baseline`，Train/Validation/Test 填 `32/16/32`，最大尝试填 `0`。 |
| 演进 | `examples/searchqa_harness/searchqa.yaml` | 实验名 `searchqa-evolution`，Train/Validation/Test 同样填 `32/16/32`，最大尝试填 `1`。 |

基线的最大尝试为零，最终 Test 评测初始版本。演进尝试一次修改，最终 Test 评测选中版本。两次运行使用各自的实验名。需要限制支出时可填写 Token 预算，并在结果页确认最终 Test 已完成。

![任务模板选择页面](../../images/workswarm/workswarm-template.png)

在右侧「任务模板」确认选中了 `searchqa.yaml`，并核对上方的 `agent:liteagent` 和 `scoring:skillopt_hard_f1`。

## 启动两次运行并跟踪进度

先填写基线，核对镜像和实验名，勾选「确认调用真实模型」，再点击「生成并运行」。也可以先点「只生成配置」检查保存的 YAML。生成的 Harness 配置位于项目的 `local_runs/.rsi_lab/configs/generated/`。

进入「实验记录」，按实验名筛选并点开本次运行。条目出现后，可以用状态区分「准备中」「运行中」和「已结束」。详情中的阶段和调用用于观察当前进度。出现完整的 **TEST** 卡片后，才有可读的最终评分。基线结束后，回到「新建实验」，按上表调整演进参数并启动第二次运行。

![实验记录与运行入口](../../images/workswarm/workswarm-runs.png)

在「实验记录」点 `searchqa-evolution` 进入本次演进详情。基线条目仍可单独打开。

## 查看选中版本和报告

进入详情后按下面的顺序读结果。

1. 看标题旁的运行状态，再看 **TEST** 卡片和「评测」列表中的 Test 完成状态。同步失败时，页面会显示最后一次成功刷新时间。
2. 看标题下方的「选中版本」，再到「尝试」查看候选和该轮的结论。选中版本与候选一致时，最终 Test 测的是这个候选。

![演进详情中的选中版本和 Test](../../images/workswarm/workswarm-result.png)

标题下的「选中版本」是本次最终评测对象。**TEST** 旁的 **TOKENS** 显示累计已知用量，带「部分」时计量尚不完整。

如果页面信息不足，用详情页的运行名称在已连接的项目中打开 `local_runs/<实验名>/experiment/README.md`。报告提供评分和用量，旁边的 `changes.md` 显示实际改动。

## 比较两份结果并继续

回到「实验记录」，点击「对比实验」，选中基线与演进两条记录，再点击「开始对比」。如果某条记录缺少成绩，点实验名回到详情确认 Test 是否完成。两次运行的 Test 都完成后，确认它们使用同一初始版本、同一组测试题、同一评分协议和同一答题模型，再比较「Test 成绩」中的 Hard 和「实际 Token」。需要核对这些条件时，请查看两份报告。 [核对 SearchQA 的对照条件](../../../../examples/searchqa_harness/README.md#固定数据和配置)

离线示例的基线和选中版本在同一题上分别得到 0% 和 100%。选中版本来自第一次尝试，并修改了 `prompts/system.md`。可以据此说明这份记录中采用了哪个候选，以及它在固定题目上的表现。正式实验也可能保留初始版本，这时报告应明确最终 Test 仍对应初始 Harness。

回看结果时，从「实验记录」重新打开原条目。中断的运行在详情页出现「恢复」按钮后，可以沿原配置继续，已提交的结果会被复用。调整模板、方法、题量或预算后，使用新的实验名启动，原报告仍可回看。

## 调整模板和运行

方法比较与冻结迁移在任务模板中按研究问题分组。选中研究配方后，页面带入该配方的任务、方法、预算和编辑范围。保留这些设置即可直接运行该 YAML。在通用模板上切换方法时，页面采用产品默认策略，并按当前 Harness 的资源计算可编辑范围。 [SearchQA 变体与配对基线](../../../../examples/searchqa_harness/README.md#方法变体与配对基线)

- 「高级选项 · 编辑 YAML」可以在启动前核对或调整生成的配置。 [SearchQA 的训练和尝试模式](../../../../examples/searchqa_harness/README.md#固定数据和配置)
- 「新建实验」还可导入 YAML、选择方法模板或收窄可编辑范围。算子并发上限和活跃 Worker 上限留空时继承模板。实际值见详情中的归档配置。
- 点击「停止」后，等待「停止中」变成「已停止」。想继续时，回到详情页点击「恢复」。如果页面提示无法恢复，按详情给出的原因排查。 [中断后的恢复条件](../../explanation/execution-and-recovery.md#中断发生在哪一步)
- 移除 `--no-agent` 重新启动后，默认进入 Co-RSI Agent。点「模型设置」保存支持工具调用的 Chat Completions 服务信息，内置 LiteAgent 即可规划，无需 Codex。新对话可在输入框旁选择规划连接或切换到已安装的 JiuwenSwarm、Codex。发送需求即会调用规划模型。审查时可点击环上标有「调整」的 Target 或 Worker 修改本次实验，核对新方案和预算后再确认运行。只有选择 Codex CLI 或让助手生成数据集适配代码时才需要配置 Codex CLI。

## 运行论文修订

准备宿主 CLI 和 TeX 镜像后，在「新建实验」选择 **Artifact** 和论文模板。填写论文 Worker 的模型与 API 地址，在「模型设置」保存连接。选定可编辑章节和最大尝试次数后，点击「生成并运行」。论文详情提供选中快照、评分与 ZIP 导出。 [论文环境及评分说明](../../../../examples/paper_refinement/README.md#44-运行)


## 继续查看旧实验

启动时将 `--root` 指向原平台的 CO-RSI 根目录。Lab 从该目录的 `local_runs/` 读取原实验，包括登记、容器归档镜像和正式记录，无需重新导入。只有登记或摘要镜像时，部分历史产物可能不可用。

同一工作区只由一个 Lab 服务管理。从旧 WorkSwarm 插件切换时，先停止原 Gateway 或禁用插件后重启 Gateway；原实验容器可以继续运行。需要保留原 Gateway 时，使用独立的记录副本进行浏览，不让两个服务写同一个目录。

首次打开列表会先显示记录，再后台加载评分和用量；概览只读取首屏需要的摘要。Docker 不可达时，保留已有归档并显示执行状态待确认，不能把它等同实验失败。

## 管理 Web 与助手服务

手动表单和历史记录浏览可以一直使用 `--no-agent`。需要助手时，从仓库根目录运行 `uv run corsi-lab`，默认启动或连接 `8081` 上的 Agent 服务。

按 `Ctrl+C` 停止 Web 服务后，独立 Agent 服务继续保留，可在 Web 重启时重新连接。无需保留空闲 Agent 时执行：

```sh
uv run corsi-lab-agent --root /absolute/path/to/co-rsi --port 8081 --stop
```

有执行中任务时需先等待完成或取消。更多说明见 [RSI Lab 服务配置](../../../../apps/rsi_lab/README.md)。

## 可选：通过 WorkSwarm 插件接入

如需在已有的 WorkSwarm 宿主中使用同一套实验页面，从 CO-RSI 仓库根目录部署插件：

```sh
uv run python plugins/rsi-lab/deploy.py
```

部署脚本从共享页面和业务源码组装插件，默认安装到 `~/.jiuwenswarm/application_plugins/rsi-lab`。已有安装加 `--upgrade`；命名实例用 `--destination` 指向该实例实际的插件目录；不要直接复制插件源码目录作为发布包。完整参数见[插件说明](../../../../plugins/rsi-lab/README.md#安装和连接)。

启动或重启 WorkSwarm 后从侧栏进入 **CO-RSI**，输入平台根目录的绝对路径并点击「连接」（也可在插件 `config.yaml` 中预设 `platform_root`）。同一个工作区只由一个服务管理：独立网页版正在使用该目录时，先停止独立 Web 服务再连接插件。

插件与独立网页版共用实验页面与业务 API，但实验助手会话不互通：插件使用 WorkSwarm 原生项目与持久会话，独立网页版使用本机 Agent 服务。
