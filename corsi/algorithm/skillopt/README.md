# SkillOpt

以 [Microsoft SkillOpt 固定提交 79124b37](https://github.com/microsoft/SkillOpt/tree/79124b37e9a6371e13b753f8bcd7adb1e493ade1) 的默认 patch 训练路径为参照，在冻结 Target 模型下演进 Skill。分别保存当前训练版本 current 与 Validation 最佳版本 best，最终交付 best。Test 由框架最终审计入口执行。

## 使用

将 [recipe.yaml](recipe.yaml) 合入完整 Recipe（或在 [examples/searchqa/recipe.yaml](../../../examples/searchqa/recipe.yaml) 基础上设置 `orchestrator.preset: skillopt` 与 `scope.editable: [skill]`）；Scope 仅开放 `skills/**`，需要至少一个已有 UTF-8 Skill、非空 Train/Validation，Target 必须实际加载 Skill。准备模型、数据、Docker 与 Broker，设置 MODEL_NAME、WORKER_MODEL_NAME、OPENAI_API_KEY、OPENAI_BASE_URL 后运行：

```sh
corsi doctor --config my-skillopt-recipe.yaml --components
corsi run --config my-skillopt-recipe.yaml --output local_runs/searchqa/skillopt --audit-final
```

结束后用以下命令查看报告：

```sh
corsi report --output local_runs/searchqa/skillopt --format json
```

运行成功时，报告的 `selected_version` 非空，其对应的 Validation 评估 `complete: true`；启用最终审计时，还应确认 Test 评估完整。尝试记录中的 no_change 或 rejected_gate 表示提案未被采用，不等于运行失败；出现失败记录时检查对应阶段原因。运行结束不保证分数提升。

示例使用 Train32/Validation16/Test32、两轮、每批8题，属于小规模迁移配置。SearchQA 显式开启 `benchmark.config.train_reference_feedback: true`，通过声明的 Train 反馈提供参考答案；该选项默认 false。Validation/Test 不提供参考答案，Target 不能读取私有判分文件。

## 与原版对齐的机制

- epoch 从1编号，按 `seed + epoch * 1000` 洗牌遍历 Train。反思批次种子为 `seed + epoch * 1000 + batch_index + 1`。先分离成功/失败，各自洗牌再切反思小批次；成功组使用批次种子加1。
- 保留原版失败/成功分析、分层合并、最终合并、排序、慢更新、元经验的完整提示词，见 [prompt_templates.py](prompt_templates.py) 和 [MIT许可](prompts/LICENSE)。仅附加多文件路径和 JSON 传输约束。
- minibatch 提案裁至当步预算，同来源分层合并、失败优先，再排序至预算内。元经验传入反思、合并、排序，生成新元经验时提供旧元经验。
- epoch 内步骤缓冲记录接受/拒绝情况、训练失败模式及被拒编辑的 Validation 前后分数；新 epoch 清空。不提供 Validation 逐题内容或 Test 反馈。
- 快速修改必须严格提升完整 Validation，同分拒绝。默认 cosine 调度的第一步已进入衰减区间，沿用上游 one-indexed 公式。
- 第二个完整 epoch 起，按 `seed + epoch * 2000` 洗牌抽取相同 Train 任务，对比前一 epoch 结束版本与本 epoch 最后快速更新版本。保留全部 mixed 配对，生成受保护慢指导与优化者元经验。
- 默认 `slow_update_gate_with_selection: false`：慢指导无条件注入 current，不覆盖 best。true 时慢候选先通过严格 Validation。
- 结束时对尚未验证的最终慢版本做 Validation，与历史最佳比较；同分保留较早最佳。预算或取消阻止终评时，交付已验证最佳。

## 参数

所有方法参数放在 `orchestrator.config`。反思、修改和过滤绑定见配方；严格 Gate 由编排固定，按慢更新配置决定是否调用。

| 参数 | 默认值 | 含义 |
| --- | --- | --- |
| `num_epochs` / `batch_size` | 4 / 40 | epoch 数与训练批大小 |
| `reflection_minibatch_size` / `merge_batch_size` | 8 / 8 | 反思小批次与合并宽度 |
| `edit_budget` / `min_edit_budget` | 4 / 2 | 初始/最低编辑预算；未指定最低值时不超过初始值 |
| `lr_scheduler` | cosine | constant、linear、cosine、autonomous（沿用上游999上限） |
| `seed` / `success_threshold` | 42 / 0 | 随机种子；正常评分且主指标严格超过阈值才算成功 |
| `loop.max_attempts` | null | 快速批次上限（统一通过 `loop.max_attempts` 控制） |
| `use_slow_update` / `use_meta_skill` | true / true | 独立控制 Target 慢指导与优化者元经验 |
| `slow_update_gate_with_selection` | false | 慢指导是否先过严格 Validation |
| `slow_update_samples` | 20 | 跨 epoch 配对训练题数 |
| `max_evidence_chars` | null | 默认完整证据，可显式设置字符上限 |

最后一个允许的快速批次若完成整个 epoch，仍执行该 epoch 的慢阶段；部分 epoch 不执行。快速补丁支持 append、insert_after、replace、delete，只有 append 可新建文件，匹配必须唯一，不能创建或修改 SLOW_UPDATE 区域。完整校验后才写入；空、非法或不变补丁不做候选 Validation。Worker 执行失败按受管失败处理。

## 适配边界与兼容性

- 使用多文件 Skill 快照代替单个 best_skill.md；至少需要一个已有 Skill。
- 原版无条件慢更新会沿用旧 current 分数缓存；CO-RSI 下一次 Gate 重评真实父本，保持报告与快照身份一致。这可能增加评测调用并改变该步决策。
- 只读取 Benchmark 声明的 Train 反馈与 Harness 提供的轨迹，不读取任意私有判分文件。
- 保留 CO-RSI 受管失败语义和原子补丁校验，不复制上游静默吞掉模型异常或部分应用非法补丁的行为。
- 覆盖默认 patch 路径，未集成 rewrite、full_rewrite_minibatch、skill-aware appendix、其他配对筛选及自主学习率控制器等扩展模式。

阶段使用稳定调用键，轮末保存 current、best、Validation 引用、前一 epoch 结束版本、步骤缓冲与元经验。分支复制两种版本及所需评估，来源离线也可继续；方法配置、Scope、评分条件必须不变。

此次对齐改变默认调度、慢更新及状态结构。已有显式编辑预算和证据上限仍有效；需要固定预算和双阶段严格准入时设置 `lr_scheduler: constant`、`slow_update_gate_with_selection: true`。旧 `skillopt_fast` 策略和两个专属类已删除，旧配置会被拒绝，不自动映射到新方法。旧归档可继续查看，进行中的旧实现运行使用其原环境恢复，不自动转换状态；新实验使用新输出目录。

此前真实小样本结果对应此前实现，不能视为此次对齐版本的复现成绩。论文实验比较还需对齐初始 Skill、任务成员、模型、Harness、预算与完整评测协议。
