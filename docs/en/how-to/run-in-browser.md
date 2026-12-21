# Run an experiment in the browser

Use the standalone RSI Lab web interface to evaluate a baseline, run evolution and compare results. WorkSwarm is optional.

## Start RSI Lab

After [installing from source](install.md#install-from-source), run from the repository root:

```sh
uv run corsi-lab --no-agent
```

Open <http://127.0.0.1:8080>. The page connects to the checkout where the service was started. Keep the terminal running. To select an existing workspace, restart with its absolute checkout path:

```sh
uv run corsi-lab --root /absolute/path/to/co-rsi --no-agent
```

On Windows WSL2, pass the native WSL2 Linux absolute path (avoid `/mnt/<drive>`). Set `--port 8082` if the Web port is occupied. The service listens only on the local machine.

## Prepare the runtime

Browsing local records does not require a model call. To run SearchQA, start Docker and build the framework image from the connected checkout:

```sh
docker buildx build --platform linux/amd64 --target framework -f containers/agents/Dockerfile -t corsi-corsi:latest --load .
```

Open **Model settings** and save the answering model connection. The planner, Target and Worker share the default connection unless you assign separate ones. During plan review, select an editable Target or Worker on the loop to change it for this experiment only. Review the revised plan before confirming. Keep the same answering model and data splits for the baseline and evolution. See [SearchQA setup](../../../examples/searchqa_harness/README.md) for dataset and Worker settings.

## Launch a baseline and evolution

Select **searchqa → Harness → LiteAgent**, task template `examples/searchqa_harness/searchqa.yaml`, and keep the template method.

| Run | Name | Train/Validation/Test | Maximum attempts |
| --- | --- | --- | --- |
| Baseline | `searchqa-baseline` | `32/16/32` | `0` |
| Evolution | `searchqa-evolution` | `32/16/32` | `1` |

Check the image, budget and configuration. You can generate the YAML first for review. Confirm real model calls, then select **Generate and run**. Open each run under **Experiment records** to follow stages and evaluations.

![Shared template selection interface](../images/workswarm/workswarm-template.png)

The screenshots illustrate the shared interface; some connection labels come from the plugin version.

## Read and compare results

Check final Test completion before comparing scores. Inspect the selected version, attempt decisions and actual changes. Partial Token usage is not a complete bill. Use **Compare experiments** to select both runs and compare their Test scores under the same model and scoring conditions.

![Shared results interface](../images/workswarm/workswarm-result.png)

For host-side reports, open `local_runs/<name>/experiment/README.md` where available, then follow `changes.md`. An interrupted run can resume when the detail page confirms a supported original execution entry. Use a new name when changing the template, method or budget.

## Existing records and service ownership

Point `--root` to the original platform checkout to reuse its `local_runs/`, including Lab registration and archived container mirrors. No record conversion is required. A registration or summary-only mirror may not contain every historical artifact.

Only one Lab service should manage a workspace. Stop the old WorkSwarm Gateway before switching to the standalone service. To keep Gateway running, browse an independent copy of the records instead. Original experiment containers can continue running. If Docker is unavailable, archived results remain readable while execution status may be unknown.

Records appear before scoring and usage enrichment completes. The overview reads summaries only for visible entries; repeated requests reuse derived caches.

## Enable and stop the assistant

Manual forms and record browsing work with `--no-agent`. For natural-language planning, restart without that flag:

```sh
uv run corsi-lab
```

Web uses port `8080`; the persistent Agent service uses `8081`. Configure a Chat Completions endpoint with tool support in Lab for the default LiteAgent. A new conversation may override the planner model or use an installed JiuwenSwarm or Codex backend. Only the Codex backend and dataset adapter generation require Codex CLI setup. Planning itself makes model calls; review the plan and budget before confirming the experiment.

Stopping Web with `Ctrl+C` leaves the Agent service available for reconnection. Stop an idle Agent explicitly:

```sh
uv run corsi-lab-agent --root /absolute/path/to/co-rsi --port 8081 --stop
```

Wait for active tasks to finish or cancel them first. See [service configuration](../../../apps/rsi_lab/README.md) and the [optional WorkSwarm adapter](run-in-workswarm.md).
