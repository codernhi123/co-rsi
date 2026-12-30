# Supported components

Choose an evolution strategy, task benchmark, and execution backend as needed, then start from the matching recipe or example. The sections below list the supported components, their purpose, runtime requirements, and entry points.

RSI Lab supports both a [standalone browser interface](../../../corsi/lab/README.md) and a [WorkSwarm plugin](../../../plugins/rsi-lab/README.md). Both share the UI pages and business APIs and use the same experiment record format; only one Lab service manages a workspace at a time. The standalone assistant runs in-process via `AcpPlannerDriver` (defaulting to the built-in LiteAgent ACP server without requiring openJiuwen, with optional external ACP commands), while the experiment execution backend is still selected by the recipe.

## Available harnesses

A Target executes the evaluated candidate, while a Worker analyzes feedback or edits the candidate. Fixed-kernel Targets support evolving peripheral resources such as prompts and skills; source Targets evolve kernel source code.

| Harness | Target | Worker | Source Target | Runtime requirements and entry point |
| --- | --- | --- | --- | --- |
| LiteAgent | `liteagent` | `liteagent` | — | Python 3.11–3.13, OpenAI-compatible model endpoint; isolated execution requires Docker and Broker. [SearchQA example](../../../examples/searchqa/README.md) |
| ALFWorld Agent | `alfworld` | — | — | LiteAgent resources with the `alfworld_step` tool, paired with the `alfworld` Benchmark. [ALFWorld example](../../../examples/alfworld/README.md) |
| AppWorld Agent | `appworld` | — | — | LiteAgent interactive loop, Linux/WSL, dedicated AppWorld environment; supports outer Docker, using an isolated host process per task. [Setup and validation scope](../../../examples/appworld/README.md) |
| JiuwenSwarm | `jiuwenswarm` | `jiuwenswarm` | `jiuwenswarm-source` | Backend requires Linux x86_64 and Python 3.12; prepare an isolated environment or container per execution mode. [Environment and source setup](../how-to/setup/install.md#jiuwenswarm-source-and-worker) |
| Codex | `codex` | `codex` | `codex-source` | Broker, Linux Task image, and streaming Responses endpoint; source mode also requires a Rust build environment. [Source setup](../how-to/setup/install.md#codex-kernel-source-experiments) |
| DeepSeek Harness RC | `dsh` | `dsh` | `dsh-source` | Broker, Messages endpoint, and matching runtime image; source mode also requires a Node build environment. [Configuration entry](../how-to/setup/install.md#dsh-kernel-source-experiments) |
| Pi Coding Agent | `pi` | `pi` | `pi-source` | Broker, Chat Completions endpoint, and matching runtime image; source mode also requires a Node build environment. [Configuration entry](../how-to/setup/install.md#pi-kernel-source-experiments) |
| Claude Code | `claude` | `claude` | — | Broker, Anthropic Messages endpoint, and matching runtime image. [Hello World self-check](../../../examples/hello_world/README.md) |
| Sandbox Agent | `sandbox_agent` | — | — | Runs your agent command via `target.runtime.agent_argv` in a sandbox image and returns workspace artifacts. [Image and command setup](../../../examples/workbuddy_office/README.en.md) |

## Available benchmarks

A Benchmark prepares tasks and scores outputs. Confirm the data format, scoring protocol, and domain runtime requirements when choosing one.

| Benchmark | Tasks and scoring | Data or runtime requirements | Entry point |
| --- | --- | --- | --- |
| Hello World (`hello_world`) | Exact match after trimming leading and trailing whitespace | Built-in single Test task | [Backend self-check](../../../examples/hello_world/README.md) |
| Local Command (`local_command`) | Scoped pure-Python workspace command validation and test scoring | Pure Python only, no container required | [Workspace Quickstart](../../../examples/workspace_quickstart/README.md) |
| SpreadsheetBench Verified 400 (`spreadsheetbench`) | Exact match over the specified workbook regions | Local Docker with pinned Python and wheels | [Single Skill TSI](../../../examples/spreadsheetbench/README.md) · [Custom task lists](../../../examples/task-lists.md) |
| Aider Polyglot (`polyglot`) | Six languages, one submission per exercise | Local Docker toolchain and JiuwenSwarm Broker | [Single Skill TSI](../../../examples/polyglot/README.md) · [Custom task lists](../../../examples/task-lists.md) |
| ALFWorld (`alfworld`) | Goal completion by independent episode replay | Isolated TextWorld environment and pinned game archive | [Single Skill TSI](../../../examples/alfworld/README.md) · [Custom task lists](../../../examples/task-lists.md) |
| WebArena-Verified (`webarena_verified`) | Interactive Shopping Admin environment with offline official response and HAR evaluation | Dedicated site, reset endpoint, Playwright and isolated evaluator | [Single-site evaluation](../../../examples/webarena_verified/README.en.md) |
| ScienceWorld (`scienceworld`) | Multi-step science experiments with independent replay and mean final score (0–100) | Separate Python environment with `scienceworld==1.2.3` and a bundled JVM | [LiteAgent example](../../../examples/scienceworld/README.en.md) |
| AppWorld (`appworld`) | Multi-turn code interaction with apps; official task completion and assertion pass rates | `appworld==0.1.3.post1`, official data, and dedicated `appworld` Target; supports Linux and outer Docker, with execution state scored by a separate official scoring process | [AppWorld example](../../../examples/appworld/README.md) |
| Configured (`configured`) | Declarative rule/model/multimodal artifact checks (`quality_lower_bound`, `coverage`, `judgment_ready`, `required_pass`) | Check manifest JSON; judge model config required for `llm`/`vlm`/`agent` checks | [Configured implementation](../../../corsi/adapters/benchmark/configured/benchmark.py) |
| Hybrid (`hybrid`) | Composes native evaluation with frozen `configured` checks (`effective_hybrid_progress`, `official_plus_progress`, `mechanism_purity`) | Native Benchmark config plus frozen check manifest JSON | [Hybrid reward guide](../how-to/configure/hybrid-reward.md) |
| Harbor (`harbor`) | Two-stage sandbox execution (`sandbox_image` + `sandbox_artifacts`) with offline Stage B verifier scoring | Harbor task package and Docker or a supported `SandboxBackend` | [Harbor example](../../../examples/harbor/README.md) |
| SearchQA (`searchqa`) | `skillopt-hard-f1` or `text-em-f1` | `skillopt2000` or compatible JSONL | [SearchQA example](../../../examples/searchqa/README.md) |
| `jev` (HarnessJevBench and DataJevBench) | Choice accuracy, probability distance, API validity rate, and latency | JEV choice manifest and matching model | [JEV recipe](../../../examples/jev_model_rsi/README.md) |
| AIME (`aime`) | Integer-answer scoring for math problems | Pinned AIME problem pool or matching cache | [AIME example](../../../examples/aime/README.md) |
| HotpotQA (`hotpotqa`) | Multi-hop QA, answer EM/F1 | HotpotQA JSONL | [Experiment configuration](experiment-config.md) |
| MBPP (`mbpp`) | Python function synthesis with private tests | Original MBPP and a local Docker image | [MBPP](../../../examples/mbpp/README.en.md) |
| MBPP+ | Paired evaluation of frozen solutions | EvalPlus 0.3.1, Docker | [MBPP+](../../../examples/mbpp/README.en.md) |
| GPQA (`gpqa`) | Four-way science questions, Diamond held out | Pinned GPQA archive | [GPQA](../../../examples/gpqa/README.en.md) |
| SWE-bench (`swebench`) | Repository repair, official patch scoring | Pinned Lite instances, a pinned Verified dataset with local splits, or a local manifest with digests. Linux and Docker | [Recipes](../../../examples/swebench/README.md) · [Verified single-Skill TSI](../../../examples/swebench/VERIFIED.md) |
| Terminal-Bench 2.0 (`terminal_bench_2`) | Terminal tasks with binary rewards from Harbor's verifier | Pinned task manifest, a trusted Harbor bridge, and Docker or a supported sandbox | [Single-Skill TSI](../../../examples/terminal_bench/README.md) |
| τ³-bench (`tau_bench`) | Multi-turn conversation and tool use (Airline, Retail, Telecom, Banking Knowledge) with official `EvaluationType.ALL` reward scoring | Pinned Sierra v1.0.1 source and data, isolated Python 3.12 environment, and dedicated `TauTarget`; one isolated subprocess per trial with external metering | [τ³-bench base tasks](../../../examples/tau_bench/README.en.md) |
| MuSiQue (`musique`) | MuSiQue-Ans, max EM/F1 across answer aliases | MuSiQue-Ans JSONL | [Experiment configuration](experiment-config.md) |
| Natural Questions (`nq`), TriviaQA (`triviaqa`) | Context QA, text EM/F1 | MRQA v2 format JSONL | [Experiment configuration](experiment-config.md) |
| CANNBench (`cannbench`, mode `operator-split` or `fixed-operator`) | Official compilation, correctness, and performance measurement | Official CANNBench measurement environment. Stage-named tools support Codex and Pi under isolated UIDs | [CANNBench example](../../../examples/cannbench/README.md) |
| Paper (`paper`) | Section-level and full-paper Judge | Frozen manuscript, evidence, and Judge configuration | [Paper refinement example](../../../examples/paper_refinement/README.md) |
| WorkBuddy-Bench Office (`workbuddy_office`) | Composite scoring by default; `variant: rule` for rules only. Run all 50 tasks or select `task_ids` in `eval50` | Docker; separate Python environment and model endpoint for composite scoring | [Evaluation, evolution and replay](../../../examples/workbuddy_office/README.en.md) |
| PersonaMem-v2 (`personamem`) | 16-turn BM25 history retrieval and read-gated four-choice personalized memory evaluation (`reward`) | PersonaMem-v2 JSON dataset and `PersonaMemTarget` workspace (`policy.md`) | [PersonaMem implementation](../../../corsi/adapters/benchmark/personamem/benchmark.py) |
| Cooperative Kitchen (`kitchen`) | Four-seat team score, completion rate, and fault count; choose `team` or `self-play` | Cooperative Kitchen strategy workspace | [Kitchen example](../../../examples/kitchen_coop/README.md) |
| Tank Arena (`tank`) | Match rank, score, and strategy fault count | Tank battle workspace | [Tank example](../../../examples/tank_arena/README.md) |
| Multi-agent Tetris (`tetris`) | Match rank and survival duration | Tetris battle workspace | [Tetris example](../../../examples/tetris_group/README.md) |
| Werewolf (`werewolf`) | Balanced win rate across both factions | Werewolf game and role environment | [Werewolf example](../../../examples/werewolf_arena/README.md) |

## Feature support summary

The 32 built-in orchestrators and 25 algorithm directories are maintained exclusively in [Built-in orchestrators and algorithms](orchestrator-catalog.md), the 99 stage operator names live in [Operator catalog](operator-catalog.md), and Harness/algorithm compatibility tiers are listed in the [Support matrix](support-matrix.md). The table below summarizes cross-component capabilities.

| Capability | Support scope | Guide |
| --- | --- | --- |
| Grader-Prior Self-Reward and three-mode hybrid scoring (`reward`) | Expand a native binary Benchmark into `official`, `self` (`configured`), or `hybrid` evaluation with `hybrid_coplay_diagnose` and `hybrid_coplay_gate` | [Hybrid reward guide](../how-to/configure/hybrid-reward.md) |
| Inter-round hotfix (`corsi hotfix`) | Adjust next-round operators, shared/role Workers, rounds, and resource limits for `default`, `multi_candidate`, `tree_exploration`, `artifact_group`, GEPA, ACE, AHE, RRSI, and OPRO | [Hotfix guide](../how-to/operations/hotfix-config.md) |
| Local prompt repair (`meta_prompt_repair`) | Optional Optimize strategy consuming Meta Agent hotfix proposals protected by digests and unique-match checks | [Meta Agent guide](../how-to/operations/monitor-with-meta-agent.md) |
| Model RSI | Supports `JevBatchServingTarget`, `HybridJevAgentTarget`, and `LocalCausalChatTarget`; Trainers load by module/class, with portable JEV on CPU | [Model RSI guide](../how-to/configure/model-rsi.md) |

## Official examples and integrations

Examples provide task materials and run configurations; specific setup steps are maintained in their respective guides.

| Example or integration | Purpose | Runtime requirements | Entry point |
| --- | --- | --- | --- |
| JEV model evolution | Verify model training, weight lineage, and admission on CPU | Python, loopback network | [JEV example](../../../examples/jev_model_rsi/README.md) |
| LiteAgent and JEV joint evolution | Verify three-stage Harness, model, and Harness handoff and admission | Docker, LiteAgent Task image, CPU, host loopback network | [Joint example](../../../examples/jev_model_rsi/README.md#liteagent-与-jev-联合演进) |
| SearchQA Harness | Evaluate and evolve a Harness | LiteAgent or JiuwenSwarm, model endpoint, dataset, and Docker | [SearchQA](../../../examples/searchqa/README.md) |
| AIME Harness | Evaluate and evolve a math-solving Harness | LiteAgent or JiuwenSwarm, model endpoint, pinned AIME problem pool, and Docker | [AIME](../../../examples/aime/README.md) |
| MBPP Harness | Python function synthesis with private tests | LiteAgent, model endpoint and Docker | [MBPP](../../../examples/mbpp/README.en.md) |
| GPQA Harness | Four-way science questions, Diamond held out | LiteAgent, model endpoint and Docker | [GPQA](../../../examples/gpqa/README.en.md) |
| Paper refinement | Revise and review a paper based on evidence | LaTeX draft, evidence directory, TeX container, editing model, and judge model | [Paper refinement](../../../examples/paper_refinement/README.md) |
| CANNBench operators | Evaluate or evolve Ascend C projects | Operator project, verification data, Ascend verification host, and supported build environment; SSH submission requires matching dependencies | [CANNBench](../../../examples/cannbench/README.md) |
| Multi-agent Tetris optimization | Six-direction strategies, fixed holdout seeds, and best-version replay | Node, game runtime image, and optimizer model | [Unified game tasks](../how-to/configure/games.md) |
| Tank Arena | Four-direction strategies, private practice, and competitive ranking | Node, Linux UID/Landlock, game image, and optimizer model | [Tank Arena](../../../examples/tank_arena/README.md) |
| Cooperative Kitchen | Four-role independent strategies or four-seat shared strategies, native private practice, and cooperative score | Node, Linux UID/Landlock, game image, and optimizer model | [Cooperative Kitchen](../../../examples/kitchen_coop/README.md) |
| Werewolf group optimization | Optimize Harnesses for multiple players | Matching backend, model endpoint, and example runtime environment | [Werewolf](../../../examples/werewolf_arena/README.md) |
| Standalone RSI Lab web interface | Configure, launch, compare, and resume experiments in a browser | Python environment; Docker and example resources for execution; local Codex CLI for the assistant | [Browser guide](../how-to/setup/run-in-browser.md) |
| WorkSwarm RSI Lab (optional) | Configure, launch, and resume runs inside WorkSwarm | WorkSwarm, RSI Lab, platform source checkout, Docker, and selected example environment | [Browser and WorkSwarm guide](../how-to/setup/run-in-browser.md#optional-connect-via-the-workswarm-plugin) |

See [Official examples](../../../examples/README.md) for scenario configurations and comparison conditions, and [Evaluation and comparison](../explanation/evaluation-and-comparison.md) for result verification. Refer to the selected configuration and its guide for exact backend versions, platform support, and resource requirements.
