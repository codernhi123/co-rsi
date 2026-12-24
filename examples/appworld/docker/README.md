# AppWorld Docker 运行环境

在仓库根目录构建框架镜像，再添加独立 AppWorld 解释器和官方数据：

```bash
docker build --target liteagent -f corsi/substrate/container/runtime/Dockerfile -t corsi-runtime-base:local .
docker build -f examples/appworld/docker/Dockerfile -t corsi-appworld-runtime:local .
```

已有兼容框架镜像时可以传 `--build-arg BASE_IMAGE=<本地镜像>`。镜像须提供
`/opt/corsi-env/bin/python`、`uv` 和 CO-RSI 的依赖。AppWorld 固定为 `0.1.3.post1`，
使用 `/opt/appworld-venv/bin/python`，官方数据位于 `/opt/appworld/data`。
模型凭据通过运行时的私有 env 文件引用，不加入构建上下文或镜像。

从 WorkSwarm RSI Lab 启动单轮演进，先预演，再执行：

```bash
node plugins/rsi-lab/tools/rsi_lab_cli.cjs --root /absolute/co-rsi start \
  --name appworld-smoke --experiment examples/appworld/evolution.yaml \
  --image corsi-appworld-runtime:local --env-file /private/model.env
node plugins/rsi-lab/tools/rsi_lab_cli.cjs --root /absolute/co-rsi start \
  --name appworld-smoke --experiment examples/appworld/evolution.yaml \
  --image corsi-appworld-runtime:local --env-file /private/model.env --execute --confirm
node plugins/rsi-lab/tools/rsi_lab_cli.cjs --root /absolute/co-rsi detail --name appworld-smoke
```

需要 WorkSwarm 已启动并加载 RSI Lab；非默认 Gateway 端口使用 `--port`。
env 文件使用 `OPENAI_API_KEY`、`OPENAI_BASE_URL`、`MODEL_NAME`、`WORKER_MODEL_NAME`，
最后一项可以与 Target 选用相同模型。实验本身和 AppWorld 环境均在 WorkSwarm 管理的
Linux 执行容器内运行，无须把 Docker socket 暴露给候选 Agent。

[演进配置](../../examples/appworld/evolution.yaml)固定 Train、Validation、Test 各一道，
GEPA 最多一轮，并关闭满分训练题跳过。冒烟使用 `improvement_or_equal` 初筛，
使同分候选也能进入完整验证；这不表示演进已经取得收益。
AppWorld 业务工具、评分通道固定，只演进系统提示词。
Target 每次输出上限为 4096，Worker 为 16384，整轮 Token 软上限为 1500000。
Worker 需要为结构化诊断与修改保留输出空间；达到输出上限的不完整响应会作为失败记录。

接口、评分与运行身份说明见 [AppWorld 案例](../../examples/appworld/README.md)。
