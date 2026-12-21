# Hello World Harness 自检

五份固定运行时配置使用同一道题「请仅输出 Hello World」。Benchmark 持有私有答案，去除首尾空白后严格等于 `Hello World` 得 1 分，其他回答得 0 分。每次运行只评估一个内置 Test 任务，只需 Target 模型设置。`--offline` 可照常访问配置的模型服务。

## 选择运行时

选择要自检的 Harness，并使用对应配方。

| 后端 | 配方 | Broker 模型接口 |
| --- | --- | --- |
| `codex` | [codex.yaml](codex.yaml) | Responses |
| `dsh` | [dsh.yaml](dsh.yaml) | Messages |
| `pi` | [pi.yaml](pi.yaml) | Chat Completions |
| `claude` | [claude.yaml](claude.yaml) | Messages |
| `jiuwenswarm` | [jiuwenswarm.yaml](jiuwenswarm.yaml) | Chat Completions SSE |

在命令目录的 `.env` 中填写对应接口的 `OPENAI_BASE_URL`、`OPENAI_API_KEY` 和 `MODEL_NAME`。Messages 服务地址填 API 根。启动本机 Docker 后，从仓库根目录执行以下命令，并将 `codex` 替换为所选后端。安装 wheel 后可在仓外执行相同命令，将 `uv run corsi` 换成 `corsi`。

```sh
uv run corsi doctor --experiment builtin:hello_world/codex.yaml
uv run corsi evaluate --config builtin:hello_world/codex.yaml --output runs/codex
```

在 `runs/codex/README.md` 查看 Test 结果。重复执行使用新目录，恢复使用 `corsi evaluate --resume --output runs/codex`。

需要评测修改过的内核时，参见[内核源码实验](../../docs/zh/how-to/setup/install.md#内核源码实验)。
