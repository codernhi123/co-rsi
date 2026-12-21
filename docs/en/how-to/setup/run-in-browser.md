# Run SearchQA experiments in the browser

For a quick start, launch SearchQA from the [repository quickstart](../../../../README.md). This page walks through evaluating a baseline, running evolution, and comparing results in the standalone RSI Lab web interface. WorkSwarm is optional.

Screenshots below show the shared RSI Lab interface used by both entry points; some connection labels originate from the plugin view. Demo archives use offline samples and a local model stub; real SearchQA results should be read from Hard and F1 in the actual report.

## Start RSI Lab and confirm connection

After [installing from source](install.md#install-from-source), run from the repository root:

```sh
uv run corsi-lab --no-agent
```

Open <http://127.0.0.1:8080>. The top bar reports that the Lab service is ready, and the project root defaults to the checkout where the service was started. Open **New experiment** and confirm SearchQA templates appear. Each service binds to one workspace; to switch checkouts, stop the service and pass its absolute path explicitly:

```sh
uv run corsi-lab --root /absolute/path/to/co-rsi --no-agent
```

On Windows WSL2, pass the native WSL2 Linux absolute path (avoid `/mnt/<drive>`). Pass `--port 8082` if the web port is occupied. The web service listens only on localhost and the terminal must stay open.

Browsing local records does not require a model call. To run SearchQA, start Docker and build the framework image from the connected checkout:

```sh
docker buildx build --platform linux/amd64 --target framework -f containers/agents/Dockerfile -t corsi-corsi:latest --load .
```

Open **Model settings** and save the answering model connection. The planner, Target and Worker share the default connection unless you assign separate ones. During plan review, select an editable Target or Worker on the loop to change it for this experiment only. Review the revised plan before confirming. Keep the same answering model and data splits for both baseline and evolution. First runs also need access to the example dataset. See [SearchQA setup](../../../../examples/searchqa_harness/README.md) for dataset, image, and Worker settings.

## Select the SearchQA template

Under **Scenario and template**, select **searchqa → Harness → LiteAgent**, then select the task template. The template fills in the initial Harness, dataset source, splits, and scoring protocol. Under **Method template**, keep **Follow task template / manual configuration**.

| Run | Task template | Settings |
| --- | --- | --- |
| Baseline | `examples/searchqa_harness/searchqa.yaml` | Name `searchqa-baseline`, Train/Validation/Test `32/16/32`, maximum attempts `0` |
| Evolution | `examples/searchqa_harness/searchqa.yaml` | Name `searchqa-evolution`, Train/Validation/Test `32/16/32`, maximum attempts `1` |

A baseline with zero attempts evaluates the initial version on final Test. Evolution tries one candidate modification and evaluates the selected version on final Test. Use distinct run names and optionally set a Token budget to cap spend.

![Shared template selection interface](../../images/workswarm/workswarm-template.png)

Confirm `searchqa.yaml` is selected on the right and check `agent:liteagent` and `scoring:skillopt_hard_f1` above it.

## Launch both runs and track progress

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

## Adjust templates and runs

Method comparisons and frozen transfers are grouped by research question under task templates. Selecting a research recipe carries over its task, method, budget, and edit scope. Switching methods on a general template uses product defaults and computes editable paths for the selected Harness. [SearchQA variants and paired baselines](../../../../examples/searchqa_harness/README.md#方法变体与配对基线)

- Use **Advanced options · Edit YAML** to inspect or adjust the generated config before launch.
- **New experiment** also supports importing YAML, picking a method template, and narrowing editable scope. Empty concurrency limits inherit the template; check archived config details for effective values.
- After clicking **Stop**, wait for **Stopping** to transition to **Stopped**. Return to the detail page to click **Resume**; if resume is unavailable, follow the displayed reason. [Execution and recovery](../../explanation/execution-and-recovery.md)
- Restarting without `--no-agent` opens Co-RSI Agent by default. Save a Chat Completions endpoint with tool support under **Model settings** to plan with the built-in LiteAgent without Codex. A new conversation may override the planner connection or switch to an installed JiuwenSwarm or Codex backend. Planning itself makes model calls. During plan review, select an editable Target or Worker on the loop to adjust this experiment only, then review the revised plan and budget before confirming. Only the Codex backend and dataset adapter generation require Codex CLI setup.

## Run paper refinement

After preparing the host CLI and TeX image, select **Artifact** and the paper template on **New experiment**. Fill in the paper Worker endpoint and model, save the connection under **Model settings**, choose editable sections and maximum attempts, and click **Generate and run**. Paper details provide selected snapshots, scores, and ZIP export. [Paper environment and scoring](../../../../examples/paper_refinement/README.md)

## Existing records and service ownership

Point `--root` to the original platform checkout to reuse its `local_runs/`, including Lab registration and archived container mirrors. No record conversion is required. A registration or summary-only mirror may not contain every historical artifact.

Only one Lab service should manage a workspace. Stop the old WorkSwarm Gateway before switching to the standalone service. To keep Gateway running, browse an independent copy of the records instead. Original experiment containers can continue running. If Docker is unavailable, archived results remain readable while execution status may be unknown.

Records appear before scoring and usage enrichment completes. The overview reads summaries only for visible entries; repeated requests reuse derived caches.

## Manage web and assistant services

Manual forms and record browsing work with `--no-agent`. For natural-language planning, restart without that flag:

```sh
uv run corsi-lab
```

Web uses port `8080`; the persistent Agent service uses `8081`. Configure a Chat Completions endpoint with tool support in Lab for the default LiteAgent. A new conversation may override the planner model or use an installed JiuwenSwarm or Codex backend. Only the Codex backend and dataset adapter generation require Codex CLI setup. Planning itself makes model calls; review the plan and budget before confirming the experiment.

Stopping Web with `Ctrl+C` leaves the Agent service running for reconnection. Stop an idle Agent explicitly:

```sh
uv run corsi-lab-agent --root /absolute/path/to/co-rsi --port 8081 --stop
```

Wait for active tasks to finish or cancel them first. See [service configuration](../../../../apps/rsi_lab/README.md).

## Optional: connect via the WorkSwarm plugin

If you already run WorkSwarm, install the plugin from the repository root to reuse the same experiment UI inside WorkSwarm:

```sh
uv run python plugins/rsi-lab/deploy.py
```

The command assembles shared sources into a complete plugin under `~/.jiuwenswarm/application_plugins/rsi-lab` by default. Pass `--upgrade` to update an existing install or `--destination` for a named instance; do not copy the source directory directly. See [plugin installation](../../../../plugins/rsi-lab/README.md).

Restart WorkSwarm, open **CO-RSI** in the sidebar, and connect the absolute platform checkout path (or pre-configure `platform_root` in the plugin `config.yaml`). Only one service should manage a workspace: stop the standalone Web service before connecting the plugin, and stop the old Gateway before switching back.

Both entries share templates, experiment controls, and reports, but assistant sessions are separate: the plugin uses WorkSwarm native sessions, while the standalone app uses the local Agent service.
