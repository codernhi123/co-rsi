# Mind2Web 离线逐步动作预测

[English](README.en.md)

本例通过 [Recipe](recipe.yaml) 直接绑定 Mind2Web。每一步独立预测，使用标注的历史动作。无需浏览器、Docker、模型或 API 密钥。只用官方 Train 自划开发集和内部验证集。三个官方 Test 均不进入本流程。

## 准备和运行

在仓库根目录执行。已安装依赖并备有本地分片时，只需最后一条命令。下载地址固定到 [osunlp/Mind2Web 的 Train](https://huggingface.co/datasets/osunlp/Mind2Web/tree/17ece8eb89862368edc0cc806acee6fca5163474/data/train)。

```bash
uv sync --frozen
source .venv/bin/activate
mkdir -p .cache/mind2web
base=https://huggingface.co/datasets/osunlp/Mind2Web/resolve/17ece8eb89862368edc0cc806acee6fca5163474/data/train
curl -fL "$base/train_10.json" -o .cache/mind2web/train_10.json
python -m examples.mind2web.run
```

默认读取完整分片 10，约 27 MiB，共 9 条轨迹、49 步。每次运行在数据目录内创建独立目录，先校验原始分片 SHA-256，再写入私有 `train.jsonl`，调用 `corsi prepare` 和显式 `evaluate --split val`。默认应看到 `status=scored`、13/13 步、2/2 条轨迹。可用 `python -m examples.mind2web.summarize <输出中的output路径> internal-val` 只读复核归档。

跨领域可复用分片 10。跨网站要求同一领域至少有两个网站，可从分片 0 精确读取前两条完整轨迹，额外约 7.2 MiB。读取的字节范围有独立摘要，下载端若不支持 Range，命令会失败。

```bash
python -m examples.mind2web.run --mode cross_domain
curl -fL --range 0-7522509 --max-filesize 7522510 "$base/train_0.json" -o .cache/mind2web/train_0.prefix
python -m examples.mind2web.run --mode cross_website --include-prefix
```

可用 `--directory DIR --shards 0 10` 指定本地目录和完整 Train 分片编号。只打开显式选择的文件，禁止把前缀和完整分片 0 混用。若直接使用原始 Recipe，先执行 `python -m corsi.adapters.benchmark.mind2web.data .cache/mind2web` 生成默认输入。数据、答案和运行归档均应留在本地。

## 内部划分与可见输入

按 `seed`（默认 42）、父组和子组的 SHA-256 排序。在有至少两个子组的父组中，取前五分之一向下取整、至少一个子组作验证，其余用于开发。单子组留在开发集。没有可用验证组时拒绝准备。轨迹不拆分，跨集合公开输入重复会报错。

| 模式 | 父组 | 留出单位 |
| --- | --- | --- |
| `cross_task` | 网站 | 忽略大小写并规范空白后的任务指令 |
| `cross_website` | 领域 | 整个网站 |
| `cross_domain` | 全部 | 整个领域 |

三种模式是独立实验，划分可能重叠。只在同一份固定划分内比较，不能合并为官方泛化成绩。

[示例候选](seed/run.py) 是词汇重合度最高的元素加固定 CLICK，仅用于检查流程。可编辑资源只有 `run.py`。本地命令以当前用户身份运行，只运行可信代码。每步的 `public_input.prompt` 第一行说明输出格式，其后是一个 JSON 对象。包含任务、最多 5 个已发生的动作，以及当前页面的候选编号与 HTML 摘要。每个属性和文本最多保留 120 字符。元素按清洗后 DOM 顺序从 1 编号，正负候选合并，不公布原始标注、正负顺序、当前或未来动作。所有候选均保留，大页面可能需要较长上下文。一次返回一个 JSON 对象，例如 `{"element":3,"op":"TYPE","value":"London"}`。

## 分数和适用范围

按 [Mind2Web 多选评分实现](https://github.com/OSU-NLP-Group/Mind2Web/blob/33bd95caeee7bba22dd08ecc935845e15c5e5dc7/src/action_prediction/metric.py) 核算最终选择。此处省去 MindAct 的 DeBERTa 排序和分轮淘汰，未读取跨划分的排名文件。结果只代表当前候选与 JSON 输出协议。

- 元素准确率衡量是否选中任一正候选。操作 F1 对操作名和第一行值按空白分词后做区分大小写的集合 F1。CLICK 的参考值为空。有效候选选错仍独立计算 F1。
- 单步成功要求元素正确且操作 F1 为 1。无正候选、无效 JSON 或无效编号的已完成预测三项均为零。有效编号配无效操作时仍可得元素分。
- CORSI 主指标 `step_sr` 是逐步微平均。汇总脚本的 `macro` 先在每条轨迹内取均值，再对轨迹等权平均。`trajectory_sr` 要求整条轨迹全部步骤成功，按轨迹和重复号分别计算。
- 从同一运行、同一快照、同一评估的完整划分读取。若执行失败、证据不完整或有未判分步骤，查看 `steps` 与 `trajectories` 的实际覆盖，汇总为 `no-score`，不把替代分当作已判分成绩。没有已提交报告时无法汇总。启动器在输出 `no-score` 摘要后以状态码 1 退出。归档末尾若有未写完的记录，汇总只读取此前已提交的内容，并标记 `complete_read=false` 和 `warning`。

数据来自 Deng 等人的 [Mind2Web](https://arxiv.org/abs/2306.06070)，按 [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/) 授权。官方代码为 MIT。遵守[上游研究用途与分发说明](https://github.com/OSU-NLP-Group/Mind2Web)，不要在线再分发解压后的数据。
