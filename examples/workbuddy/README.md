# WorkBuddy Office官方评分与奖励诊断

[English](README.en.md)

## 先试用通用诊断

在安装了CoRSI的仓库根目录执行以下命令。无需Docker、模型或WorkBuddy数据。

~~~bash
python -m corsi.adapters.benchmark.judge.quality examples/workbuddy/pairs.jsonl
~~~

每行对应同一任务、同一份交付物的一次配对。task_id和candidate_id组成唯一键。每次只比较一个冻结样本集、一种参考口径和一个候选裁判版本。重复执行要有独立的candidate_id。reference是参考分，reward是候选裁判分，均在[0,1]。status默认graded。missing表示确认缺交，unavailable表示评分不可用，这两种记录都省略分数。

- coverage是可评估次数（含缺交）占全部记录的比例。delivery_rate、mean和pass_rate以可评估次数为分母，缺交按零分。满分定义为1。WorkBuddy另有严格的success，按所有检查实际通过计算。
- saturation是已评分交付物中的满分比例。distinct、MAE、满分保留率和全局Spearman也仅看已配对交付物。并列使用平均秩。分母为空或序列恒定时，相应比率或相关系数为null。
- within_task仅比较同一任务中参考分不同的无序对。discriminability是候选分不并列的比例，correct_fraction是全部可比较对中正序的比例，decided_accuracy是非并列对中正序的比例。大样本应按任务分批，配对成本为各任务样本量平方之和的量级。
- false_full表示候选满分但参考未满，missed_full表示参考满分但候选未满。disagreements提供逐份追查的键和分数。两者是待核查的分歧，单凭分数无法确定哪一方判错。

示例的三份已交付样本中有一份候选满分与参考不符。另外一次缺交、一次不可用，参考平均分为0.375，通过率为25%。

## 回放已有交付物

仅支持[当前清单](../../corsi/adapters/benchmark/workbuddy/dataset.py)中的10个单XLSX开发任务。不会运行Agent、观察生成时的其他文件变化或自动选择封存测试集。准备Python 3.12、Docker、[Office v1.0数据包](https://huggingface.co/datasets/tencent/workbuddy-bench)和已验证的本地镜像。归档SHA-256须为89d4480b483ca2e0555ba96cc7d73c16c78802b17cd822044d5f7f27ab0558bf。镜像需包括Bash、Python、pytest、openpyxl、pandas、PyYAML及任务验证依赖。默认用当前非root用户运行。仅使用无根Docker时设置WORKBUDDY_ROOTLESS=1，并通过DOCKER_HOST指定本地Unix套接字。验证容器禁网、只读挂载输入和测试，不自动拉取镜像。

**正式自演进效果评估统一使用workbuddy**，执行Rule、官方LLM Rubric和finalize_score。运行示例前先按下文配置插件及模型端点。仅在快速回归或消融时将use设为workbuddy_rule，并删除judge。两种口径分组报告。缺少judge会在评分前报错。

将镜像ID、数据包路径、渠道任务的实际文件和已知自评分填入下列命令。镜像必须由使用者信任，ID只固定版本。配置中的相对路径按配置文件所在目录解析。

~~~bash
export IMAGE_ID="$(docker image inspect "$OFFICE_IMAGE" --format '{{.Id}}')"
mkdir -p blobs
SHA="$(sha256sum "$XLSX" | cut -d' ' -f1)"
cp "$XLSX" "blobs/$SHA"
cat > office.json <<EOF
{"use":"workbuddy","config":{"judge":{"model":"GLM-5.3","parallelism":3,"timeout":250,"retries":2},"archive":"$ARCHIVE","image":"$IMAGE_ID","tasks":["channel-period-compare-L4-017"]}}
EOF
cat > samples.jsonl <<EOF
{"task_id":"channel-period-compare-L4-017","candidate_id":"run-1","sha256":"$SHA","reward":$SELF_SCORE}
{"task_id":"channel-period-compare-L4-017","candidate_id":"run-2","missing":true}
EOF
python -m examples.workbuddy.replay office.json samples.jsonl blobs > paired.jsonl &&
python -m corsi.adapters.benchmark.judge.quality paired.jsonl
~~~

仅在已确认缺交时写missing。文件缺失、摘要不符、容器故障或模型调用失败会中止回放，不能当作低分。回放在临时目录中使用PreparationContext与ScoringContext，先校验整批文件，再评分。正式运行使用SandboxAgent时配置handoff_mode为bundle、collect_paths为["output"]，并在Benchmark中启用include_inputs（默认关闭）。工作区通过public_bundle交付，Target返回sandbox_manifest和sandbox_bundle。自定义Target仍可提供命名产物deliverable。splits默认均为train，也可为每项显式指定train、val或test。修改标签不能使已看过的开发数据成为独立测试集。

## 正式评估的官方LLM Rubric配置

在隔离的受信任环境安装WorkBuddy-Bench及其依赖（验证版本a4ef69ca0615a40b442c8f162361ab504b51bc4f），在该独立虚拟环境中从本仓库运行 pip install -e ".[workbuddy]"，将WORKBUDDY_JUDGE_PYTHON设为该环境Python的绝对路径。子进程从已校验的数据包加载官方模块，主进程无需配置PYTHONPATH。独立进程隔离依赖，不提供文件系统或网络沙箱。

正式评估使用workbuddy，必须配置judge。通过受控环境提供WORKBUDDY_JUDGE_BASE_URL（HTTPS且含/v1）和WORKBUDDY_JUDGE_API_KEY。端点须支持OpenAI兼容的chat/completions及本适配器的解码参数。模型会收到任务指令、Rule回执和提取的交付物证据，仅对获准外发的数据启用。密钥不写入配置、报告或缓存。

~~~json
{"judge":{"model":"GLM-5.3","parallelism":3,"timeout":250,"retries":2}}
~~~

可选WORKBUDDY_JUDGE_CACHE指向受控的私有目录。仅缓存成功判定。键覆盖任务、文件摘要、条目、模型与端点、解码设置和官方提示，忽略Rule耗时、超时、重试和并行度。实际发送的提示不变。缓存命中不重复计费。若同名模型更新，请使用新缓存目录。裁判不可用时不回退到Rule。

workbuddy_rule的reward为官方测试通过比例。workbuddy在同一次容器执行后调用官方模板、逐项判定和finalize_score，输出rule、rubric和综合reward。权重来自每道题，例如渠道为85%与15%，订阅为80%与20%。两个入口均报告success，跨任务分别取success和reward的均值得到通过率与平均得分。缺交经官方回执确认后计零，不调用模型。

## 验证范围

77份历史开发集交付物的Rule复算逐份一致。以Rule为参考，原GPS满分64份，参考满分20份，满分分歧44份。同题可比较的229对中，正序11对、并列208对、逆序10对。历史增强版三个计数分别为62、148、19。全局Spearman从0.2555变为0.2538。样本按文件去重，不能直接推断Agent运行通过率。

另对渠道和订阅两题、三组各两次执行核对167项历史Rubric和一份缺交。初始、原GPS、增强GPS的综合均分依次为44.96、94.78、92.87（百分制）。历史结果用于验证评分迁移，重新调用模型可能波动。仓库仅附合成样本，实际复算需要对应数据、归档交付物及配对分数。
