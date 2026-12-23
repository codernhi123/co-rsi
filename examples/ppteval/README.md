# PPT-Eval 原生评估接入

调用微软官方 `PPTVerifier`、`ai-rubric==0.2.5` 和任务JSON中的评分函数，不重新实现评分规则。初始核对版本为`660dc96a74db087f43270a45ec488c442176a636`。仅加载评估模块，跳过上游包顶层的GUI/Agent编排初始化；上游verifier、diff与rubric源码不修改。上游来源见[官方仓库](https://github.com/microsoft/ppteval)。

## 环境和资料

在仓库根目录建立独立环境；不往CO-RSI主环境安装整套上游依赖：

```bash
uv venv .cache/ppteval-venv --python python3.12
uv pip install --python .cache/ppteval-venv/bin/python -r examples/ppteval/requirements.lock
.venv/bin/python examples/ppteval/fetch_source.py --output .cache/ppteval-source --tasks 3-002 3-003 3-006 --download-pptx
```

所需原始文件来自`https://archive.org/download/16_20210929/3.pptx`，保存到`.cache/ppteval-source/data/files/PowerPoint/3.pptx`。脚本下载失败时不能拿测试夹具冒充原文件。当前环境Internet Archive连接超时，官方原始案例尚未验收。

视觉任务还需要本地已构建的`corsi-office-judge:20261210-v3`。CO-RSI在受限容器中渲染全部页面，产生只来自原始PPTX及候选PPTX的截图ZIP，再由官方verifier读取。候选不能自带截图替代渲染。使用LibreOffice而非官方Online规范化，不能将结果无条件混入官方榜单。

## 评估已有候选

```bash
PYTHONPATH=. .venv/bin/python examples/ppteval/evaluate_files.py   --source .cache/ppteval-source   --python .cache/ppteval-venv/bin/python   --task 3-002 --candidate /absolute/path/candidate.pptx   --run-dir local_runs/ppt-eval-case-001
```

视觉／语义任务另传`--model openai/<模型名>`及`--model-env /absolute/path/model.env`，环境文件采用`OPENAI_BASE_URL`、`OPENAI_API_KEY`。默认不生成额外父节点解释，保留官方叶节点理由，避免无关模型调用；评分聚合仍使用官方default、non_critical_weight=0.3。模型和渲染器变化会形成新的评估条件。

正式Recipe中通过`evaluation.benchmark`引用`module=corsi.adapters.benchmark.ppteval.benchmark,name=PPTEvalBenchmark`，config包含source、python、task_ids、renderer_image、split及可选model。Target获取公开original_pptx引用及prompt，发布名为pptx的已归档候选。返回official_score和official_success，后者仅指官方分数恰为1。Gate另行配置，不把部分分直接当晋升许可。

## 测试夹具和当前证据

`tests/fixtures/ppteval/make_fixtures.py`只生成小型集成夹具。使用它们时必须声明dataset_kind=fixture/file_overrides，命令行对应`--fixture-original`，报告不会标成official。当前测试使用官方3-002、3-003、3-006的rubric，但没有运行官方3.pptx。

6个规则评分：3-002未修改/正确/错误为0/1/0；3-003未修改/正确/位置错误为0/1/0.5。3个视觉案例因当前模型服务调用超时未完成，记录error及未知用量，不作错误产物计分。直接urllib图片请求40秒亦超时，网络／服务端原因未定位。完整记录在`local_runs/judge-ppteval-20261210/`。

正式Recipe归档/resume测试通过；最后一组相关回归21项通过（含18项既有组合评估回归），见`.cache/validation/ppteval-final.xml`。需先配置外部源码和独立环境，否则相关系统测试明确skip。测试运行会自行生成夹具，不依赖现成的local_runs文件。

失败边界：转换、模型传输、上游异常及明显错误叶节点形成评估错误报告；保留上游原始结果和已知/未知用量，不把基础设施失败报成official_success。恢复重读正式结果不重复评分。运行时身份包括上游源码摘要、rubric、原文件、Python依赖、适配源码、模型端点和渲染镜像；不自动迁移旧冻结运行。
