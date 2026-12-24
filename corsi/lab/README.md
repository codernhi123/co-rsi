# RSI Lab 网页端

RSI Lab 是 CO-RSI 的独立网页界面，用于选择模板、配置和启动实验、查看归档、比较结果及恢复运行。默认在本机使用。实验操作见[网页端指南](../../docs/zh/how-to/setup/run-in-browser.md)，安装环境见[仓库首页](../../README.zh.md#安装)。

## Agent 首页与专业工作台

独立版启用助手时，打开服务地址进入 Co-RSI Agent。描述目标或选取案例，核对助手返回的模板、范围、预算及配置，再明确确认启动。案例提供需求起点，不承诺当前工作区有对应模板或算力。规划助手默认为基于 openJiuwen 的 LiteAgent，与实验的 Target 和 Worker 独立选择。

设计决策：在同一前端增加首页而非另开服务，沿用本地单用户工作区、会话版本校验和实验控制。首页以蓝紫环展示方案和进度，尊重减少动态效果偏好；工作台按需加载详细记录。只读取服务端状态，不用动画推算进度，不把停止描述为暂停。服务中断后先刷新状态，不自动重放启动操作。

`#/agent` 打开助手，`#/new` 手动配置，`#/runs` 查看实验统计与记录。旧链接 `#/lab` 和 `#/` 也打开实验记录。启动后从助手进入当前实验详情，返回可继续查看同一任务。`--no-agent` 保留手动工作台默认入口。两种视图共用实验归档，不需要迁移历史数据。

## 快速启动

完成源码安装后，从仓库根目录运行：

```sh
uv run corsi-lab
```

在浏览器打开 <http://127.0.0.1:8080>。服务默认绑定当前项目目录。只用手动表单和已有记录浏览可以使用 `uv run corsi-lab --no-agent`；运行实验还需 Docker、模型设置和案例所需资源。

例如输入「用 SearchQA 的 LiteAgent 模板优化一轮，训练、验证、测试各取 8 题」。有疑问时继续对话，或在方案预览中检查 YAML。点击确认按钮才会提交当前版本。运行中可问「现在进展怎么样了」，也可输入「停止实验」或「恢复运行」，可执行时会要求再次确认。`#/agent/<任务 ID>` 可重新连接当前工作区的助手任务，页面刷新后取回最新状态，不在浏览器持久化对话正文。

已激活 Python 环境时，可用 `python -m corsi.lab.server --no-agent`。安装 wheel 后，可用 `corsi-lab --root /absolute/path/to/co-rsi --no-agent` 连接一份 CO-RSI 平台 checkout。

## 选择工作区和端口

```sh
uv run corsi-lab --root /absolute/path/to/co-rsi --port 8080 --no-agent
```

Windows 使用对应的绝对路径，例如 `C:\projects\co-rsi`。服务绑定一个工作区；需要切换时，退出 Web 服务后用新的 `--root` 重新启动。

| 参数 | 默认值 | 用途 |
| --- | --- | --- |
| `--root` | 当前目录 | CO-RSI 平台 checkout 及其 `local_runs/` |
| `--port` | `8080` | 浏览器访问端口 |
| `--agent-port` | `8081` | 持久化 Agent 服务端口 |
| `--no-agent` | 不设置时启用 Agent 接入 | 只使用手动表单和记录浏览 |

服务只监听本地回环地址，面向单用户可信机器；这不是已配置多用户权限的公网部署入口。

## 启用独立实验助手

Web 服务默认启动或连接独立 Agent 服务。首页和工作台共用[环境配置](http://127.0.0.1:8080/#/settings)：

1. **模型管理**：保存一个连接（名称、服务地址、模型名和密钥），三个角色默认共用。
2. **[Harness 管理](http://127.0.0.1:8080/#/settings/harness)**：LiteAgent 预接入。其他后端即使本机已安装，也要点击「接入 Harness」，检测后确认接入。规划检查本机 SDK 或 CLI，实验检查对应的本地镜像标签；不是模型连通性或整套实验的验收。内置底座可直接选模板，实际启动仍需 Docker。接入和模型保存相互独立。
3. **角色配置**：为规划助手、Target、Worker 分配已接入且可用的后端。模型按本次指定、角色默认、Harness 默认、共享默认的顺序选择，外部 CLI 使用自身认证。

打开页面、检测和保存设置不调用模型。发送需求或点击匹配的案例可能产生规划费用；只有核对并确认方案后才启动实验。接入记录保存在工作区 `local_runs/.rsi_lab/harnesses.json`，不含模型密钥。若需断开，先更换引用该后端的默认角色。断开不卸载环境，不删除历史或终止实验，旧方案需重新核对。

- **LiteAgent**：默认使用「模型管理」中配置的 Chat Completions 服务，需支持工具调用。每次规划最多 8 轮模型调用。通过系统提示引导按需读取 `corsi-experiment`、`corsi-adapter` 及技能参考文档、查询模板、核对字段（闲聊或无关提问不触发技能读取）。规划期间通过 SSE 实时流式推送思考、自然语言回复与内联技能/工具步骤，完成后自动折叠轨迹摘要（不暴露密钥与工具原始入参）。
- **JiuwenSwarm**：可选 SDK 后端。默认检测 Agent 服务所在 Python；也可在启动服务前把 `CORSI_SWARM_PYTHON` 设为已有兼容环境的 Python 绝对路径。该环境需支持 `jiuwenswarm.channels.process_cli`、PyYAML、python-dotenv 和 filelock。没有现成环境时，可明确确认由 `uv` 在用户目录 `~/.corsi/runtimes/workswarm-0.2.9b1` 安装候选 SDK。安装会联网下载依赖，成功后仍需接入。若 SDK 已经加载过，更换版本后请重启两个服务。Target / Worker 另需对应实验镜像，按页面提示构建。
- **Codex**：可选本机 CLI，需支持 `exec --json`、`exec resume`。`--agent-command` 指定兼容命令，接入后可作为默认值。生成数据集适配代码仍走 CLI，不交给只读规划工具。

在输入框左下角点击当前助手名（如 **LiteAgent**），选择已接入的 **JiuwenSwarm**，或在同一面板切换模型连接。此选择只用于本次对话的规划，不改变实验模型。已发送的对话请点「新建对话并切换」。要修改后续对话的默认助手，进入「环境配置 → 角色配置」并保存。

审查方案时，点击环上的 Target 或 Worker 可单独修改本次实验，生成新版预览；设置页改动后需重新核对。切换 Target 需要同一任务下有唯一匹配的模板，Worker 受方法和算子约束。冻结评测不运行 Worker，产物模板不切换 Target Agent，专用 Runner 沿用自己的环境约束。隔离运行按模型名路由，不同连接需使用不同且符合 Broker 规则的模型名。

```sh
uv run corsi-lab
```

密钥以本地文件形式保存在工作区的 `local_runs/.rsi_lab/model-connections/`，不是加密保险库。不要共享该目录；为恢复已有运行，连接更新或删除后仍会保留旧版本运行环境。未使用多连接设置时，沿用 Lab 的 `model.env`、仓库 `.env`，规划还可读取启动进程环境。不要把密钥放到需求或模型名中。

也可单独启动 Agent：

```sh
uv run corsi-lab-agent --root /absolute/path/to/co-rsi --port 8081
```

Web 启动终端需要保持运行。按 `Ctrl+C` 退出 Web 服务后，Agent 服务继续运行，可在 Web 重启后重新连接。停止空闲 Agent：

```sh
uv run corsi-lab-agent --root /absolute/path/to/co-rsi --port 8081 --stop
```

有执行中任务时，先等待完成或取消。实验容器的状态由原实验控制接口管理。

## 继承插件记录

启动时把 `--root` 指向旧插件 `config.yaml` 中的 `platform_root`。记录位于该目录的 `local_runs/`，包括 `.rsi_lab/jobs.json`、容器归档镜像和缓存，不在插件安装目录内。沿用原目录即可读取，无需导入或转换。

切换前停止原 WorkSwarm Gateway 或禁用旧插件并重启 Gateway。旧版本尚未执行工作区进程锁，不能依靠新服务检测旧版本的并发访问。升级后的插件与独立版对同一工作区互斥，第二个进程返回 `WORKSPACE_BUSY`。容器中原实验可以继续运行；浏览器记录、Docker 实际状态和归档终态按原契约分别展示。

Docker 不可达时保留已有归档，执行状态可为 unknown；只有摘要镜像时不能承诺完整快照导出或恢复。原生 WorkSwarm 助手会话仍由 WorkSwarm 管理，独立助手新建自己的会话，不转换宿主聊天历史。

## 源码和发布

| 路径 | 职责 |
| --- | --- |
| `static/` | 两端唯一的页面、样式、字体及交互源码 |
| `tools/` | 两端共用的 API 路由、配置、实验管理及归档读取 |
| `server.py`、`http.py` | 本地 HTTP 与静态资源入口 |
| `agent_service.py`、`agent_client.py` | 持久任务、规划后端绑定与进度回执 |
| `harnesses.py`、`swarm_environment.py` | 接入目录、工作区注册、角色检测及可选 SDK 隔离安装 |
| `planner.py`、`swarm_planner.py` | LiteAgent 只读工具、模型连接、JiuwenSwarm 适配与结构化结果 |
| `../../plugins/rsi-lab/` | 宿主入口、WebSocket 桥和原生 Agent 适配 |

插件源码中的同名 Python 文件是兼容入口，禁止在这些文件复制业务逻辑。运行原部署入口，会把共享页面及业务代码组装为可独立安装的完整插件包，并保留目标实例配置：

```powershell
python plugins/rsi-lab/deploy.py --destination local_runs/plugin-release/rsi-lab
```

该目录可作为插件发布产物交接；本命令不上传插件市场。升级已安装实例加 `--upgrade`，然后重启 Gateway。

## Agent 持久化与恢复

任务状态保存在 `local_runs/.rsi_lab/agent-service/tasks.sqlite3`，认证令牌保存在同目录 `token`。相同任务目录、动作和请求内容复用同一任务。服务端保留请求和 `agent-session.json`；内置规划器修订时使用最近对话和上一版有效方案，Codex 续接原 CLI 会话。升级旧版时先停止空闲的旧 Agent 服务，再重启 Web。

页面刷新或 Web 服务重启后，实验助手可重新附着原任务。Agent 服务异常退出后，未确认完成的请求标记 interrupted，不自动重放；应核对原执行进程后新建任务。数据集接入的复制、检查和启用流程仍由 Lab Web 进程执行，Web 进程中断后不自动恢复整条接入流水线，应核对暂存目录后新建接入任务。

## 验证

Windows 使用 UTF-8 测试环境，临时路径保持较短：

```powershell
$env:PYTHONPATH = 'src;.'
$env:PYTHONUTF8 = '1'
python -m pytest tests/unit_tests/plugins/rsi_lab/ tests/system_tests/plugins/rsi_lab/
node --test tests/plugins/rsi_lab/rsi_lab_frontend.cjs
```

独立服务测试启动真实本机 HTTP、LiteAgent 内核和本地模型协议替身，不调用外部模型。
