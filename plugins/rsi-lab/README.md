# RSI Lab WorkSwarm 适配器

本目录为已有 WorkSwarm 环境提供可选的 RSI Lab 插件。默认使用方式见[独立网页版快速上手](../../README.zh.md#快速上手)；实验操作见[网页端指南](../../docs/zh/how-to/setup/run-in-browser.md)。

页面与业务 API 统一在 [独立 RSI Lab 应用](../../corsi/lab/README.md)维护。本目录提供 WorkSwarm 宿主适配及插件部署，`deploy.py` 从共享源码组装完整发布包；不要直接复制源码目录作为安装包。独立版也可连接原 `platform_root` 读取已有记录，切换服务前须停止旧 Gateway。

## 安装和连接

从 CO-RSI 仓库根目录执行部署命令，默认安装到 `~/.jiuwenswarm/application_plugins/rsi-lab`。命名实例将 `--destination` 指向该实例实际使用的插件目录。部署脚本会组装共享源码，不要直接复制本目录安装。

```sh
uv run python plugins/rsi-lab/deploy.py
```

更新时加 `--upgrade`，已有版本会自动备份并保留实例配置。安装或升级完成后，重新启动 WorkSwarm，点击侧栏 **CO-RSI**。连接时填 CO-RSI 项目根目录的绝对路径，也可提前设置 Gateway 的 `CO_RSI_ROOT` 或插件 `config.yaml` 的 `platform_root`。

连接成功后，在 WorkSwarm 选择模板、启动运行和读取报告。 [网页与 WorkSwarm 使用指南](../../docs/zh/how-to/setup/run-in-browser.md#可选通过-workswarm-插件接入)

## 升级与维护

本机默认桌面页面（`127.0.0.1:5173`）的沙箱通过相同主机的 Gateway `19000` 通信，避免桌面 Web 代理拒绝 `Origin: null`。非默认本机 Gateway 端口可在已安装插件的 `frontend/dist/index.html` 的 `<head>` 添加 `<meta name="rsi-lab-gateway-port" content="19004">`，再重新加载插件页。无需放宽宿主的 Origin 检查或 iframe 沙箱权限。

升级后保留实例所用的 `platform_root` 和 `artifact_runtime_root`，重新启动 WorkSwarm 以加载新版 Gateway。插件通过宿主 WebSocket 访问 Gateway 内的 Python 服务。打包时将离线字体嵌入 `frontend/dist/fonts.css`，使隔离页面可以加载字体。许可位于 `frontend/dist/fonts/`，维护源码和许可位于 `corsi/lab/static/fonts/`。

打开「对话历史」可按项目或最近更新时间查找会话。插件按 Gateway 连接身份登记成功连接的项目，未提供身份时仅列出当前工作区。助手规划与审批记录会在刷新后恢复。启动、停止和续跑均需用户点击确认卡。拒绝提案不会停止已有实验。

部署默认写入 `~/.jiuwenswarm/application_plugins/rsi-lab`，升级自动备份旧包并保留已安装实例的 `config.yaml`。复制新文件后须重新加载宿主后端；页面刷新不能替换 Gateway 内已经导入的 Python 代码。更新后用脚本客户端 list/detail 核对实际 Gateway，而不只检查磁盘文件。

Gateway 重启后会重新识别已有实验和确定的执行容器。保留 Broker 的状态卷与认证卷可继续使用原运行的隔离任务记录。检查论文进程时，若 Gateway 重启后无法确认原宿主 CLI 已退出，先核对该进程状态再恢复。同步失败时页面保留上次成功数据，并显示失败原因和最后成功时间。

## 外部脚本启动与已有容器接管

实验助手和数据集导入通过 `ApplicationPluginServices` 注入的 Agent 客户端创建原生项目与持久化会话，因此任务可在 WorkSwarm 桌面「任务」中找到。修订复用原项目和会话。对话、审批和取消仍走桌面公开 Gateway 通道，插件不读写 Jiuwen 的会话数据库，也不复制宿主任务服务。Node 适配器仅负责这一公开对话通道。SDK 服务不可用时明确报错。

框架负责准备完整 Recipe；插件不在 prepare 后补写 GEPA population 等执行配置。

脚本使用 `tools/rsi_lab_cli.cjs` 请求已加载 RSI Lab 的本机 WorkSwarm Gateway，需要 Node.js 22.4 或更新版本。多个脚本可并发访问同一 Gateway；同一运行工作区使用一个 Gateway 写入实例。`.rsi_lab/jobs.json` 是内部实现，外部脚本不得读改写或依赖其字段，也不要直接导入核心函数启动后台线程。

从 Co-RSI 根目录执行，`--root` 填平台在 Gateway 所在机器上的绝对路径。默认端口 19000，可用 `--port` 指定。新实验先预演，再按已确认的模型预算实际执行：

```sh
node plugins/rsi-lab/tools/rsi_lab_cli.cjs --root /absolute/co-rsi start --name demo --experiment examples/searchqa/recipe.yaml
node plugins/rsi-lab/tools/rsi_lab_cli.cjs --root /absolute/co-rsi start --name demo --experiment examples/searchqa/recipe.yaml --execute --confirm
```

可传 `--image IMAGE`、`--env-file PATH`、`--steps prepare,init,run`。实际启动返回表示 Gateway 已接收后台任务；脚本退出后流水线继续，终态通过查询获得。

对已经在插件外启动的容器，显式接管一次。`--run-dir` 是容器内包含 `archive.jsonl` 或正式准备身份的 Co-RSI 运行目录，不是 Experiment 的上级输出目录：

```sh
node plugins/rsi-lab/tools/rsi_lab_cli.cjs --root /absolute/co-rsi adopt --name imported-demo --container my-existing-container --run-dir /custom/experiment/run
node plugins/rsi-lab/tools/rsi_lab_cli.cjs --root /absolute/co-rsi list
node plugins/rsi-lab/tools/rsi_lab_cli.cjs --root /absolute/co-rsi detail --name imported-demo
node plugins/rsi-lab/tools/rsi_lab_cli.cjs --root /absolute/co-rsi stop --name imported-demo
```

接管核验正式目录并固定完整容器 ID，无需 `corsi-` 前缀或 `/work` 挂载；不会重启容器或调用模型。重复同绑定请求幂等，名称或容器已有其他绑定时返回冲突。同名重建的容器不会被原绑定控制。旧手工登记兼容读取；如要改成接管绑定，先核实并通过原记录的删除流程处理，勿手工迁移内部字段。

执行状态以 Docker 实际观测为准，业务完成与执行退出分别显示。停止先返回 stopping，确认退出后才是 stopped。Docker 不可达时为 unknown，归档同步错误单独报告。删除接管记录只处理原容器和插件镜像副本，保留外部卷及宿主源目录。

相同操作也可经本地 Gateway 的 `plugin.rsi_lab.http` 请求：`POST /api/adopt` 的 body 为 `{root, name, container, run_dir}`，返回 `{success, name, container_id, execution, adopted}`；adopted=false 表示已有同绑定。启动复用 `POST /api/start`，查看使用 `GET /api/runs`、`GET /api/run`，停止使用 `POST /api/stop`。这些是 Gateway 内的路由，不是独立 HTTP 服务。

客户端 stdout 输出单个 JSON，成功退出 0，失败退出非零。`--timeout` 接受 1 到 2147483647 的整数毫秒值，默认 180000。离线明确失败；超时或断连不自动重试变更，应先查询状态再决定重试。

## CANNBench 源码优化

产物模板中的 CANNBench 使用通用产物算子，通过两个独立 WorkSwarm 会话诊断和实施。任务说明、知识入口和完整知识包冻结到只读文件，仅保留正式模式；检查和性能准入由任务函数执行；Agent 可提交受管普通用例和 A/B 探针，实现通过编译及最终源码公开用例正确性验证后才可交付。先按[运行镜像说明](../../examples/cannbench/docker/README.md)构建当前版本的 `corsi-cannbench-runtime:local`。Lab 从 `examples/cannbench/docker/.env.rsi-lab` 读取数据、源码、知识包、模型配置和评分入口的挂载路径，验证机密码从环境或本地 `examples/cannbench/docker/credentials.env` 读取。公开评分与阶段进度显示在实验详情，选中源码可从实验页导出。

## 验证入口

从仓库根目录 在已有 Python 环境中执行 `python -m pytest tests/unit_tests/plugins/rsi_lab/test_rsi_lab.py tests/unit_tests/run/test_experiment_config.py`，以及 `node --test tests/frontend/unit/rsi_lab_frontend.cjs`。前者检查固定记录和控制状态，后者执行发布脚本的表单、调用展示和宿主桥接行为。

真实 Docker 验收使用 `CORSI_LAB_TEST_IMAGE=<已构建的框架镜像> python -m pytest tests/system_tests/plugins/rsi_lab/test_rsi_lab_docker.py`。测试在临时目录安装确定性组件，通过 Lab 请求入口运行 A/B 并发、中断、恢复和冷 Gateway 读取，再独立执行 CLI report 核对结果及用量；不读取真实凭据或调用模型。宿主页面和真实适配器的实际验收记录见仓库的 RSI Lab feature 文档。


## 可选运行镜像

默认采用零镜像宿主 ACP 执行路径，无需预先构建各 Harness 运行镜像。仅在需要隔离容器内运行内置 `liteagent` 时，在 Co-RSI 仓库根目录构建可选瘦身镜像：

```sh
docker build --platform linux/amd64 --target liteagent -f containers/liteagent.Dockerfile -t corsi-liteagent:latest .
```

## 产物模板维护

### 注册新产物任务

在 Co-RSI 的 `examples/<id>/` 下提供一个可运行的 Recipe，添加 `rsi-lab-artifact.yaml`，并将模板加入 `corsi/application/catalog/catalog.yaml` 的 `artifacts`。Gateway 从 `platform_root` 发现模板，也可通过插件的 `artifact_runtime_root` 指向另一份 Co-RSI checkout。同名模板使用 `platform_root` 下的声明。

| 声明字段 | 含义 |
| --- | --- |
| `title`、`description` | 页面上的名称和说明。 |
| `recipe` | 场景目录内的 YAML 文件，默认 `recipe.yaml`。 |
| `relative_paths` | 除 `target.source` 外需要解析的 Recipe 点分字段名。相对路径以 Recipe 目录为基准，目标资源应位于当前 checkout 内。 |
| `run_paths` | 从 Recipe 字段名到运行目录内相对路径的映射，适合缓存等每次运行独立写入的目录。 |
| `recipe_environment` | 从 Recipe 字段名到非密钥环境变量名的映射，用于配置模型名和 API 地址。 |
| `environment_fallbacks`、`required_environment` | 声明凭据或服务配置的回退来源及必填变量。密钥字段使用 Recipe 的 `*_env` 引用。 |
| `runtime_image` | 可选的本地 Linux 镜像名，默认 `corsi-artifact-runtime:local`。镜像提供 `/opt/rsi-agents/bin/python3` 和场景所需依赖。 |
| `docker_images` | 可选的本地子容器镜像列表。仅用于明确需要调用 Docker 的受信任场景。启用时执行容器可以访问本机 Docker daemon。 |

模板内声明 Worker、Target、Scope、评估与算子，核心运行器通过 `corsi prepare/run` 加载。浏览器提交模板标识和配置覆盖，服务器根据注册模板组装 Recipe。产物模板的声明和配方见 [论文修订案例](../../examples/paper_refinement/README.md)。

产物镜像基于已安装的 `corsi-cannbench-runtime:local`。在 Co-RSI 仓库根目录构建。

```bash
docker build -t corsi-artifact-runtime:local -f plugins/rsi-lab/docker/artifact-runtime.Dockerfile .
docker build -t paper-tex:min examples/paper_refinement/docker
```

论文可通过同一凭据文件的 `CORSI_JUDGE_MODEL`、`CORSI_JUDGE_BASE_URL`、`CORSI_JUDGE_API_KEY` 设置独立裁判。未填写时使用当前 Worker 配置。编译在单独的断网容器中执行。


### CANN 并行优化

新建实验选择 CANNBench 任务和“多父本并行优化”方法，可以分别填写探索并行数与测评并行数（默认4/4），新运行使用4GB内存容器。探索数决定父本、方向及实现Agent数量；测评数决定批量评分并发。已有外部运行通过接管功能读取原容器归档，列表及详情持续刷新，无需再次启动。升级插件后刷新页面；已加载旧后端的Gateway需要重新加载插件或重启后读取新方法。

### 从实验历史创建分支

在运行详情选择「历史分支」，在同一轮下查看候选状态、已有评分和轮末点。选中一个历史点后，填写新运行名并预览。覆盖配置填写 Recipe 的 JSON 对象，预览显示起始轮、继承项、重建项、补评项和预估复制字节。点击「创建分支」保存到 `local_runs/<新运行名>`，可从分支详情启动运行。历史列表、选择校验和导入由 CLI 使用的同一框架模块处理。

容器来源需要可读取的完整正式归档。只有摘要镜像时，Lab 会尝试从原容器读取归档、快照及产物。可用框架与后端由 Lab 宿主环境决定。

## 游戏实验与回放

内置俄罗斯方块、狼人杀、坦克竞技场和合作厨房模板。按[统一游戏任务](../../docs/zh/how-to/configure/games.md)准备运行镜像；详情页“最佳版本对局”只读取已提交的回放，不因打开页面启动游戏。播放器来自插件静态资源，回放 HTML 只提取 JSON 数据，在独立沙箱 iframe 中展示。切换实验时废弃旧请求，关闭播放器端口。
