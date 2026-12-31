# Run SearchQA experiments in the browser

For a quick start, launch SearchQA from the [repository quickstart](../../../../README.md). This page walks through evaluating a baseline, running evolution, and comparing results in the standalone RSI Lab web interface. WorkSwarm is optional.

Screenshots below show the shared RSI Lab interface used by both entry points; some connection labels originate from the plugin view. Demo archives use offline samples and a local model stub; real SearchQA results should be read from Hard and F1 in the actual report.

## Start RSI Lab and confirm connection

After [installing from source](install.md#install-from-source), run from the repository root:

```sh
uv run corsi-lab
```

Open <http://127.0.0.1:8080>. The standalone Agent opens the built-in workspace. Open **New experiment** and confirm SearchQA templates appear. To use a specific checkout, stop the service and pass its absolute path.

```sh
uv run corsi-lab --root /absolute/path/to/co-rsi
```

On Windows WSL2, pass the native WSL2 Linux absolute path (avoid `/mnt/<drive>`). Pass `--port 8082` if the web port is occupied. The web service listens only on localhost and the terminal must stay open.

Click the Co-RSI logo in the upper left to return to the Agent home page. Active experiments keep running. Open **Conversation history** to revisit a saved chat or start a separate discussion under an existing experiment. Deleting the experiment leaves its chats in recent history. Reusing the name creates a separate experiment. Resuming an external CLI from a different discussion still requires billing confirmation.

Standalone Lab registers its startup directory. **Experiment records** defaults to **All projects** and includes the built-in workspace and experiments under each Lab project's `local_runs/`. Each project shows up to 200 recent records. Filter by project to distinguish identical names. Opening a record uses its original workspace for logs and controls. Choose runs from one project for comparison. Explicit `--root` and desktop plugin sessions stay within their workspace. Existing archives remain in place. The list skips symbolic links to run directories or archive files. To include runs stored in another project, start Lab once from that project’s directory to register it.

Agent replies support Markdown tables. Scroll horizontally within a wide table to see the remaining columns.

The built-in workspace includes local templates for Kitchen Coop, Tank Arena, Tetris and Werewolf. CO-RSI installs Node.js 24 with the Python package. Configure a model connection and check the game card. A full checkout also offers optional Docker templates.

If the runtime is missing, run `uv sync --locked` in the checkout or `python -m pip install --upgrade corsi` in the Lab environment and recheck. To override the runtime, set `CORSI_NODE` to the absolute path of an executable named `node` before launching Lab. An invalid override fails preflight. Without an override, games use the installed runtime first and fall back to PATH.

SWE-Bench requires Docker for official grading even when the agent runs locally. A successful basic check does not guarantee cached images. The official grader downloads missing instance images on demand. Recipes specifying `local_images` require preinstalled images.

Browsing local records does not require a model call. SearchQA runs over zero-image unified ACP by default; if you want containerized LiteAgent isolation, optionally build the `liteagent` image:

```sh
docker build -f containers/liteagent.Dockerfile -t corsi-liteagent:latest .
```

Open **Model settings** and save the answering model connection. Lab ignores an old `model.env` for new experiments. Resuming a run uses its recorded credential file. The planner, Target and Worker share the default connection unless you assign separate ones. During plan review, select an editable Target or Worker on the loop to change it for this experiment only. Review the revised plan before confirming. Keep the same answering model and data splits for both baseline and evolution. The default SearchQA smoke sample ships with the framework. See [SearchQA setup](../../../../examples/searchqa/README.md) for dataset, image, and Worker settings.

In a source checkout, Lab fills in the Broker’s default reasoning effort for containerized Targets and Workers when generating a plan. If policies conflict, check the template’s `reasoning_effort`, call limits and image. Standalone workspaces on native Windows require WSL2 to run the host CLI. You can also use Docker from a source checkout.

Check both coverage and accuracy in the final evaluation. Lab reports a failure at 0% coverage because no answers were graded. Check the execution records, generate a new draft from the template and review it before launching. At 100% coverage and 0% accuracy, all answers were graded.

## Select the SearchQA template

Under **Scenario and template**, select **searchqa → Harness → LiteAgent**, then select the task template. The template fills in the initial Harness, dataset source, splits, and scoring protocol. Under **Method template**, keep **Follow task template / manual configuration**.

| Run | Task template | Settings |
| --- | --- | --- |
| Baseline | `examples/searchqa/recipe.yaml` | Name `searchqa-baseline`, Train/Validation/Test `32/16/32`, maximum attempts `0` |
| Evolution | `examples/searchqa/recipe.yaml` | Name `searchqa-evolution`, Train/Validation/Test `32/16/32`, maximum attempts `1` |

A baseline with zero attempts evaluates the initial version on final Test. Evolution tries one candidate modification and evaluates the selected version on final Test. Use distinct run names and optionally set a Token budget to cap spend.

![Shared template selection interface](../../images/workswarm/workswarm-template.png)

Confirm `recipe.yaml` is selected on the right and check `agent:liteagent` and `scoring:skillopt_hard_f1` above it.

## Launch both runs and track progress

**Rounds** shows the current round and the planned total. For example, `3 / 3` means the third planned round has started. The algorithm may plan fewer rounds than the configured attempt cap based on training set size, batch size and epochs. A run may stop early if it exhausts its budget. When the total is unknown, only the current round appears.

Fill in the baseline settings, verify the image and run name, confirm real model calls, then click **Generate and run** (or click **Generate config only** to inspect the YAML first). Generated Harness configs are saved under `local_runs/.rsi_lab/configs/generated/`.

Open **Experiment records**, filter by name, and open the run detail view. Status labels distinguish **Preparing**, **Running**, and **Finished**. Stages and calls show live progress; final scores become readable once the complete **TEST** card appears. After the baseline finishes, return to **New experiment** to launch the evolution run with the settings above.

## Read the selected version and report

Read the detail page in this order:

1. Check the run status beside the title, then verify Test completion in the **TEST** card and **Evaluations** list. When sync fails, the page shows the last successful refresh timestamp.
2. Check **Selected version** below the title, then open **Attempts** to inspect candidate diffs and round verdicts. When the selected version matches a candidate, final Test evaluated that candidate.

![Shared results interface](../../images/workswarm/workswarm-result.png)

**TOKENS** next to **TEST** shows cumulative known usage; a "partial" badge indicates incomplete metering.

For host-side details, open `local_runs/<name>/experiment/README.md` and the adjacent `changes.md`.

## Compare both results and continue

Return to **Experiment records**, click **Compare experiments**, select both baseline and evolution runs, and click **Start comparison**. If a score is missing, open the run detail to confirm Test completed. Before interpreting Hard score and actual Tokens, verify both runs share the same initial version, Test tasks, scoring protocol, and answering model.

Offline demo runs show 0% baseline and 100% selected version on a single task after editing `prompts/system.md`. Formal experiments may also retain the initial version; report clearly when final Test still corresponds to the initial Harness.

Interrupted runs show a **Resume** button on the detail page when an original execution entry is supported, reusing committed results. Use a new run name whenever you change the template, method, split size, or budget.

When the assistant is enabled, choose **Co-RSI Agent** on a run's detail page to monitor that run. Use the detail button in Agent to switch back. For a checkpoint branch, queries and controls target the branch by name. The original planning conversation stays with its original task.

When the detail page or assistant offers **View recovery options**, check the reason before continuing.

| Condition | Next step |
| --- | --- |
| A fatal evaluation failure was archived | Resuming in place would reuse the failed report. Preview the latest committed round and the starting round. Create a branch, confirm the old task has exited, then choose **Resume** on the branch. |
| No checkpoint, changed inputs or implementation, or exhausted budget or time | When the template is available, create a draft from the original configuration. Review the YAML, model, inputs and budget. The current template may differ from the frozen configuration. |
| Unconfirmed termination or unverifiable archive | Check the process, container and logs, then reload artifacts. Keep the original directory and locks intact. |

Recovery options show the latest committed round when available. Choose **Preview** to check configuration, snapshots and historical evaluations before creating the branch. You can also select another round or candidate. Previewing, branching and drafting leave the experiment stopped. Confirming a run may incur model charges. Windows checkpoint previews and branch creation require Docker Desktop and the local runtime image.

## Adjust templates and runs

Method comparisons and frozen transfers are grouped by research question under task templates. Selecting a research recipe carries over its task, method, budget, and edit scope. Switching methods on a general template uses product defaults and computes editable paths for the selected Harness. [SearchQA variants and paired baselines](../../../../examples/searchqa/README.md#方法变体与配对基线)

- Use **Advanced options · Edit YAML** to inspect or adjust the generated config before launch.
- **New experiment** also supports importing YAML, picking a method template, and narrowing editable scope. Empty concurrency limits inherit the template; check archived config details for effective values.
- After clicking **Stop**, wait for **Stopping** to transition to **Stopped**. Return to the detail page to click **Resume**; if resume is unavailable, follow the displayed reason. [Execution and recovery](../../explanation/execution-and-recovery.md)
- In standalone Lab, Agent Home and the New Experiment assistant share a conversation. Revise the plan in the same input. After launch, enter `进度` to read the run record. Start a new chat on Agent Home to plan another experiment. If the floating assistant cannot restore the session, choose **重试加载会话** to retry or **新建对话** to start a new chat. Existing experiments are preserved.
- Save a tool-capable Chat Completions connection in Environment Settings. Automatic selection prefers a connected and ready JiuwenSwarm and falls back to LiteAgent. It follows registration changes until you send the first message. The home page and floating assistant share the selected planner, connection and model name. Start a new conversation to change the planner for an existing session. The template's Target and Worker stay unchanged.
- To register JiuwenSwarm, open the Harness catalog in Environment Settings. Enter the managed environment directory or the root of an existing Python virtual environment on the Lab host, using an absolute path or a path starting with `~/`. Leave it blank to check the Lab process PATH. Recheck for `jiuwenswarm-app` and `jiuwenswarm-acp`, then connect or save the registration. Rechecking alone does not persist changes.
- The SearchQA shortcut on Agent Home previews one GEPA epoch (`num_epochs: 1`), at most two rounds on the bundled sample. The safety cap stays at `max_attempts: 100`. The original recipe keeps its own settings. Check the YAML and budget before confirming execution.

## Run paper refinement

After preparing the host CLI and TeX image, select **Artifact** and the paper template on **New experiment**. Fill in the paper Worker endpoint and model, save the connection under **Model settings**, choose editable sections and maximum attempts, and click **Generate and run**. Paper details provide selected snapshots, scores, and ZIP export. [Paper environment and scoring](../../../../examples/paper_refinement/README.md)

## Existing records and service ownership

Point `--root` to the original platform checkout to reuse its `local_runs/`, including Lab registration and archived container mirrors. No record conversion is required. A registration or summary-only mirror may not contain every historical artifact.

Only one Lab service should manage a workspace. Stop the old WorkSwarm Gateway before switching to the standalone service. To keep Gateway running, browse an independent copy of the records instead. Original experiment containers can continue running. If Docker is unavailable, archived results remain readable while execution status may be unknown.

**Experiment records** lists up to 200 recent runs per project. Search by name, benchmark or strategy, then select a status to filter the results. Select it again to clear the filter. Expand a row for configuration and trends. **Filters and display** includes refresh settings and a separate workspace snapshot covering up to 400 runs. When the assistant is enabled, switch between **Agent chat** and **Experiment details** beside the run name to stay on the same experiment.

The theme button shows the theme you can switch to. Your choice survives a reload if the browser allows local storage.

Round counts, scores and usage load after the initial list. Score labels identify the test or validation split. Older runs with an unnamed score and no primary metric show the raw value.

## Manage web and interactive assistant

Both the manual workbench (`#/lab`) and the interactive ACP assistant (`#/agent`) are served by a single `corsi-lab` process — no separate `corsi-lab-agent` daemon is required:

```sh
uv run corsi-lab
```

Web listens on port `8080` and manages the read-only ACP planning subprocess lifecycle inside `AcpPlannerDriver` (closing active sessions cleanly on cancel, `SIGINT`, or `SIGTERM`, and supporting `--no-agent` and `--agent-command`). Save a Chat Completions endpoint with tool support under **Model settings** for the built-in LiteAgent, or switch to an external ACP command in `#/agent`. Planning itself makes model calls; review the recipe and budget before confirming the experiment. See [service configuration](../../../../corsi/lab/README.md).

## Optional: connect via the WorkSwarm plugin

If you already run WorkSwarm, install the plugin from the repository root to reuse the same experiment UI inside WorkSwarm:

```sh
uv run python plugins/rsi-lab/deploy.py
```

The command assembles shared sources into a complete plugin under `~/.jiuwenswarm/application_plugins/rsi-lab` by default. Pass `--upgrade` to update an existing install or `--destination` for a named instance; do not copy the source directory directly. See [plugin installation](../../../../plugins/rsi-lab/README.md).

Restart WorkSwarm, open **CO-RSI** in the sidebar, and connect the absolute platform checkout path (or pre-configure `platform_root` in the plugin `config.yaml`). Only one service should manage a workspace: stop the standalone Web service before connecting the plugin, and stop the old Gateway before switching back.

Both entries share templates, experiment controls, and reports, and share the `/api/experiment-assistant` API contract, but assistant sessions are separate: the plugin uses WorkSwarm native sessions (and shows the floating bee shortcut on `#/new`), while the standalone app uses the in-process `AcpPlannerDriver` (and hides the floating bee on `#/new`).
