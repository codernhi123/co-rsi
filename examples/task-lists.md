# 单 Skill 实验题单 / Single-Skill task lists

从仓库根目录运行。先按各实验 README 准备缓存或游戏包。工具只读本地数据，不调用模型或评分器。用原始实验模板为每次选题指定新目录。不要把缓存或导出目录放进求解工作区。

Run from the repository root after preparing the offline inputs. Start with the original Experiment template and choose a fresh output directory outside the agent workspace. Generating lists never runs the model or grades a task.

| Benchmark | 数据源 / source | 参考题单 / reference | CO-RSI Train / Val / Test |
|---|---|---|---|
| [SpreadsheetBench](spreadsheetbench/README.md) | Verified 400 | SkillOpt / SkillAdam | 80 / 40 / 280 |
| [ALFWorld](alfworld/README.md) | json_2.1.1 | SkillOpt / SkillAdam | 39 / 18 / 134 |
| [ALFWorld](alfworld/README.md) | native train / valid_seen / valid_unseen | 官方分区，每个环境须可解 | 3553 / 140 / 134 |
| [Aider Polyglot](polyglot/README.md) | 225 exercises | DGM small / medium | 10 / 49 / 166 |

### 来源记录 / Provenance

`selection.json` 分别记录数据版本（`revision`）、分区依据（`list_source`、`list_revision`）和论文对照（`reference_source`、`reference_method`）。ALFWorld 的 `native` 使用官方包摘要，另记兼容已有 ID 的 SkillOpt 版本。表格和编程的 `native` 使用完整题库，仍按 SkillOpt 和 DGM 清单划分。三者均不导出论文参考组。

SkillAdam 预设按[表格配置](https://github.com/ruc-datalab/SkillAdam/blob/b6c9640f7a9e0d5e3a500c25bc4e6369eeca78f1/skilladam/data/profiles/spreadsheetbench_main_results.json)和[家务配置](https://github.com/ruc-datalab/SkillAdam/blob/b6c9640f7a9e0d5e3a500c25bc4e6369eeca78f1/skilladam/data/profiles/alfworld_main_results.json)的分组规则，将本地 SkillOpt 训练和验证清单合成参考优化池。工具不下载这两份配置。实际选题仍保留独立验证集。

The report separates dataset, split and reference sources. Native ALFWorld uses the archive digest and records the published ID mapping separately. Native SpreadsheetBench and Polyglot retain SkillOpt and DGM partitions. SkillAdam reference groups are derived locally by joining Train and Val. The linked profiles are citations, not runtime inputs.

## 生成与复用 / Generate and replay

在已安装项目依赖的环境设置 `CORSI_SHEET_CACHE` 和 `CORSI_POLYGLOT_CACHE`，都指向包含各自版本子目录的缓存根目录。以下命令只生成实验输入。Set both cache variables to their respective cache roots. Use a new output path for each command.

```bash
export PYTHONPATH="$PWD/src:$PWD"
lists_dir="$(mktemp -d)"
python -m corsi.adapters.benchmark.task_lists --config examples/spreadsheetbench/tsi.yaml \
  --cache "$CORSI_SHEET_CACHE" --preset skillopt --counts 20 10 30 --seed 42 --stratify --output "$lists_dir/sheet"
python -m corsi.adapters.benchmark.task_lists --config examples/spreadsheetbench/tsi.yaml \
  --cache "$CORSI_SHEET_CACHE" --ids "$lists_dir/sheet/members.csv" --seed 42 --output "$lists_dir/replay"
cmp "$lists_dir/sheet/members.json" "$lists_dir/replay/members.json"
python -m corsi.adapters.benchmark.task_lists --config examples/alfworld/tsi.yaml \
  --preset native --fractions 0.01 0.05 0.1 --stratify --output "$lists_dir/alf"
python -m corsi.adapters.benchmark.task_lists --config examples/polyglot/jiuwenswarm-skill.yaml \
  --cache "$CORSI_POLYGLOT_CACHE" --preset dgm --categories python --counts 2 1 1 --output "$lists_dir/code"
```

将配方 README 中的 `--config` 改为生成的 `experiment.yaml`。例如按对应 README 设置好运行环境后，可以离线准备工作簿任务。Use the generated YAML with the existing CLI. Example after configuring the environment described in the SpreadsheetBench README:

```bash
python -m corsi prepare --config "$lists_dir/sheet/experiment.yaml" --offline \
  --dataset-cache "$CORSI_SHEET_CACHE" --output "$lists_dir/sheet-prepared"
```

- 不指定抽样参数时使用所选题池全部任务，保留顺序。按 `--counts` 指定每组题量，或按 `--fractions` 指定每组保留比例并向上取整。两者均按 Train、Val、Test 顺序传三个数。种子默认 42，抽样按 SHA-256 排序。Full pools keep their order. Counts or fractions apply within each split, with fractions rounded up.
- `--categories` 可选表格操作类型、家务任务类型或编程语言，取值见 `catalog.json`。`--stratify` 按类别占比用最大余数法分配名额。Polyglot 可用 `--exercises` 选练习名，或用 `--group-exercises` 只在最高优先级分区保留同名练习（Train、Val、Test 依次优先），不会移动封存题。Filter or stratify by category. To avoid cross-language duplicates, keep each exercise name in its highest-priority split before sampling. On the full pinned Polyglot pool this leaves 10/47/97 tasks, not the default 10/49/166.
- `--ids` 接受 `members.json` 的三个有序字符串数组或 `members.csv` 的 `split,id` 两列。必须提供非空的 train、val、test。不能混用导入与筛选。跨组、重复、未知、超量或空分区均报错。Imported IDs must belong to their original pools. The tool rejects invalid lists before writing output.
- `selection.json` 记录来源、筛选条件、种子、题量及摘要。用同一数据版本、预设和种子重载。生成的 YAML 包含有序 ID，独立于导入文件；换题须重新准备。保留原有两轮设置，单道训练题会运行两个 epoch。Reuse the same revision, preset and seed. The generated recipe embeds IDs and adjusts epoch scheduling for two attempts.

## 可比性 / Comparison limits

`reference.json` 只用于对照论文分组。SkillAdam 合并前两组作优化，DGM 两组共享一题。生成的演进实验始终保留独立 Val 和 Test，不将合并池或有交集的分组直接送入选版。ALFWorld 原生版保留已发布 ID，额外环境用分区加游戏内容摘要标识。独立的 valid_train 不纳入这三个分区。题量相同不能证明选题一致。

Reference lists describe the paper's groupings. SkillAdam optimizes over the union of training and selection tasks. The two DGM lists overlap. CO-RSI uses disjoint lists for evolution and preserves the held-out test partition. Native ALFWorld adds solvable training and seen-validation games only. No paper score equivalence is implied, and evaluating all tasks together would include training items.
