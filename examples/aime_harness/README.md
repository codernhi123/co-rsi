# AIME Harness 示例

用 LiteAgent 或 JiuwenSwarm 解答 AIME 数学题，比较同一 Harness 的初始版本和演进选中版本在同一组 Test 题上的表现。

| Harness | 配方 | 可编辑组件 | 运行环境 |
| --- | --- | --- | --- |
| LiteAgent | [liteagent.yaml](liteagent.yaml) | Prompt、Skill、工具、运行代码和配置 | Target 与 Worker 经 Broker 使用 `corsi-corsi:latest`。 |
| JiuwenSwarm | [jiuwenswarm.yaml](jiuwenswarm.yaml) | Prompt、Skill 和配置 | Target 经 Broker 使用 `corsi-jiuwenswarm:latest`，Worker 在控制端的托管 JiuwenSwarm 环境中运行。 |

## 题目和评分

两份配方用 seed 42 固定题目成员。从 AIME 2025 取 30 道 Train，从 AIME 2026 取互不重叠的 10 道 Validation 和 20 道 Test。题面采用 `flashrsi-v1`，要求在 `\boxed{...}` 中给出 0–999 的整数。评分器读取最后一个方框，或在没有方框时读取最后一个非空行。答案与参考整数一致得 1 分。 [数据版本及校验值](../../adapters/benchmarks/aime/assets/source.json)

两份配方均执行一个 Train epoch，每批最多 20 题，最多尝试修改两次。用 `evaluate` 在 Test 上评估初始版本。用 `run --audit-final` 执行演进并在 Test 上评估选中的版本。分别保留两个输出目录。

## 运行

在仓库根目录的 `.env` 中配置 `OPENAI_BASE_URL`、`OPENAI_API_KEY`、`MODEL_NAME` 和 `WORKER_MODEL_NAME`。两次运行使用相同的答题模型。首次运行需要取得固定题库。已有缓存时，运行命令可追加 `--offline --dataset-cache <缓存目录>`。 [模型配置](../../docs/zh/how-to/setup/install.md#配置模型并检查运行环境)

LiteAgent 使用正在运行的 Docker 和已准备好的框架镜像：

```sh
uv run corsi agent plan --config builtin:aime/liteagent.yaml
uv run corsi evaluate --config builtin:aime/liteagent.yaml --output local_runs/aime-liteagent-baseline
uv run corsi run --config builtin:aime/liteagent.yaml --output local_runs/aime-liteagent-evolution --audit-final
```

JiuwenSwarm 按配方从 `/opt/corsi-backends/jiuwenswarm` 加载进程 Worker。使用 Compose 的 `corsi-jiuwenswarm` 服务获得该环境：

```sh
docker compose build corsi corsi-jiuwenswarm
docker compose run --rm corsi-jiuwenswarm evaluate --config builtin:aime/jiuwenswarm.yaml --output /work/aime-jiuwenswarm-baseline
docker compose run --rm corsi-jiuwenswarm run --config builtin:aime/jiuwenswarm.yaml --output /work/aime-jiuwenswarm-evolution --audit-final
```

安装 wheel 后也可使用两个 `builtin:aime/…` 配置。LiteAgent 将 `uv run corsi` 换成 `corsi`。运行 JiuwenSwarm 演进还需按配方准备进程 Worker 的托管环境。 [镜像安装和 JiuwenSwarm Worker 配置](../../docs/zh/how-to/setup/install.md#jiuwenswarm-源码与-worker)

在输出目录的 `README.md` 核对 Test 是否完成，在 `input/dataset/manifest.json` 核对题目成员。`changes.md` 展示选中版本的资源修改。跨 Harness 比较时同时记录两者的原生资源、Worker 和模型接口。
