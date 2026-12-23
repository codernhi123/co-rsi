# Six-direction Tetris group optimization

`recipe.yaml` binds the generic group method to the task-owned Tetris evaluator,
six direction files, and wrappers around the original parent planners. Rank is minimized first;
survival ticks are maximized when ranks tie. Failed or rejected proposals retain
their role's parent version.

The plugin uses the existing training runtime with the standard RSI Lab Python
entry point. Build the local wrapper before starting through RSI Lab:

```powershell
docker build --network none -f examples/tetris_group/docker/Dockerfile -t corsi-tetris-group:local .
```

The base image `corsi-runtime-base:local` must already contain the Jiuwen
Process CLI backend under `/opt/corsi-backends/jiuwenswarm`, Node.js and PyTorch.
The task layer copies the task code and adds no dependencies or credentials. RSI Lab mounts the selected
checkout read-only and supplies credentials through its existing environment flow.

Select the registered Tetris task and generic group method in RSI Lab. Set the
round count and total wall-clock limit for the intended run; model and credential
values come from the platform's local environment file. The wall-clock limit must cover the selected round count, per-role deadlines and evaluations.


The `corsi-game/1` interface uses `act(observation, actionSpace)` and `{action: ...}`.
Choose `{index: i}` from `actionSpace.actions`. The model calls `benchmark_practice` and
the trainer uses the shared Python client. Both use the role's session budget and frozen
opponents. In an exported directory, inspect `python context/probe.py --describe`
and run `python context/probe.py --output <directory>` for a manual check. Each role
has a fresh private Worker and readonly history. Save training code and weights
in the role's owned directory.

Dataset sizes, final Test, independent showcase and token reporting follow the
[shared game contract](../../docs/zh/how-to/configure/games.md). Seed policies, optimization goals
and training helpers live under `seed/`.
The engine and formal rules live under `corsi/adapters/benchmark/games/tetris`. The Recipe
captures both roots in the initial snapshot.

The six initial policies come from the first-round parents of the historical arena run. Each role can edit its own directory under `seed/agents/`. Its goal is bound by `seed/context/task.json`: expectimax searches future pieces, monte-carlo samples rollouts, tactics selects placement modes, adaptive responds to opponents, distillation learns from a teacher, and self-play learns from local games.

Inside the managed task container, run `python -m examples.tetris_group.run --platform /opt/corsi --root /work/experiment --export /out --model-env /model.env` with a fresh run directory. The launcher freezes this checkout and its official recipe, sets the model and role-history directory in the frozen copy, and runs doctor, prepare, run and report. The run archive stays under `--root`; `--export` receives the effective recipe and plan status. Supply MODEL_NAME, OPENAI_BASE_URL and OPENAI_API_KEY in the mounted environment file.
