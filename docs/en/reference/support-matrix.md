# Co-RSI v0.1.0 Support Matrix & FAQ

Co-RSI `v0.1.0` defines release commitments orthogonally across **Maturity (`GA` / `Experimental`) × Distribution (`Built-in` / `Fetch`) × Dependencies (`Core` / `Optional`)**.

## 1. 3D Capability Support Matrix

| Capability / Component | Maturity | Distribution | Dependencies | Platform & Release Notes |
| :--- | :--- | :--- | :--- | :--- |
| **Core CLI workflow** (`doctor`, `init`, `plan`, `prepare`, `evaluate`, `run`, `report`) | **GA** | Built-in | Core | Unified `--config` entrypoint and JSON/text output; works in empty dirs |
| **Optional LiteAgent OCI image** (`containers/liteagent.Dockerfile`) | **GA** | Built-in template | Optional + OCI CLI | Built on demand via `docker`/`podman`/`nerdctl`; default zero-image ACP needs no image |
| **Standalone workbench** (`corsi-lab`) | **GA** | Built-in | Core | Runs in any workspace directory (including empty dirs) with bundled static UI and `/api/experiment-assistant` ACP planner |
| **Built-in `init` scaffold** (`SearchQA smoke` + `LiteAgent` + `GEPA`) | **GA** | Built-in | Core | `corsi init --dir <dir>` creates an offline-ready starter workspace with zero example archive dependency |
| **GA examples** (`hello_world`, `searchqa`, `aime`, `workspace_quickstart`) | **GA** | Fetch (Git) | Core | All 31 official examples are fetched on demand via `corsi example fetch` using Git sparse checkout |
| **Core QA benchmarks** (`hotpotqa`, `nq`, `triviaqa`, `musique`) | **GA** | Built-in | Core | Shared JSONL contract and EM/F1 metrics |
| **GA algorithms** (`gepa`, `ace`, `ahe`, `opro`, `rrsi`, `skillopt`) | **GA** | Built-in | Core | 15-line `orchestrator.preset` assembly with pre-run compatibility checks |
| **Agent Harness (GA)**: `liteagent` | **GA** | Built-in | Core | Native support on Linux x86_64 and Apple Silicon |
| **Agent Harness (GA)**: `jiuwenswarm` | **GA** | Built-in + Setup | Core | Pinned `linux/amd64` + Python 3.12 (cross-arch emulation warning on Apple Silicon) |
| **Experimental algorithms** (`adas`, `arbor`, `autosaddler`, `darwinx`, `dgm`, `dynamic_cheatsheet`, `evo_harness`, `evoprompt`, `harness2`, `hgm`, `hyperagents`, `memevolve`, `meta_harness`, `miprov2`, `model_harness_rsi`, `modular_rsi`, `skilladam`, `textgrad`, `wallace`) | Experimental | Built-in | Core / Optional | Included in package for research exploration |
| **Experimental harnesses** (`codex`, `dsh`, `pi`, `claude`, `appworld`, `*-source`) | Experimental | Built-in + Host setup | Optional | Install extras on demand; `*-source` builds use host toolchains + `os_light` (`bwrap` / `sandbox-exec`) |
| **Experimental commands & orchestrators** (`hotfix`, `meta-agent`, `artifact_group`, `tree_exploration`, `composite`) | Experimental | Built-in | Core | Marked `[Experimental]` in `--help` |
| **Domain & judge benchmarks** (`configured`, `hybrid`, `humanevalplus`, `ppteval`, etc.) | Experimental | Built-in / Recipe | Core / Optional | Configurable item judges, hybrid checks, code execution, and PPT visual grading |
| **Domain standalone examples** (`alfworld`, `appworld`, `cannbench`, `harbor`, `jev_model_rsi`, `paper_refinement`, `polyglot`, `spreadsheetbench`, `swebench`, `tau_bench`, `terminal_bench`, games) | Experimental | Fetch (Git) | Optional | The package includes four local game templates (optional `corsi[games]` extra or host `node` for Node.js 24). Official SWE-Bench grading requires Docker. |

## 2. OS, Architecture & Python Support

| Dimension | GA Scope | Boundaries |
| :--- | :--- | :--- |
| **Linux x86_64** | Full native GA support | `LiteAgent`, `JiuwenSwarm`, `Workspace` all run natively |
| **macOS Apple Silicon (`arm64`)** | Native `LiteAgent`, `Workspace`, `corsi-lab` | `JiuwenSwarm` (`linux/amd64`) runs via Docker emulation with cross-arch warnings |
| **Windows WSL2 (Ubuntu)** | Ubuntu WSL2 + Docker Desktop (Linux containers) | Place workspaces on native WSL2 filesystem (`~/`); pure native Windows is unsupported |
| **Python versions** | `3.11`, `3.12`, `3.13` | Python `3.12` recommended |

## 3. Mirrors, Proxy & Cross-Architecture FAQ

- **Q1: How do I speed up building the optional `liteagent` OCI image behind a mirror or proxy?**
  Pass standard `--build-arg` flags such as `UV_DEFAULT_INDEX`, `UV_INDEX_URL`, `PIP_INDEX_URL`, and `HTTP_PROXY`/`HTTPS_PROXY` to `docker build -f containers/liteagent.Dockerfile -t corsi-liteagent:latest .` (or `podman` / `nerdctl`). Default zero-image ACP runs require no image build.
- **Q2: Why does `jiuwenswarm` request `linux/amd64` on Apple Silicon?**
  `JiuwenSwarm` pins `linux/amd64` + Python 3.12 runtime artifacts. Use `liteagent` or `workspace_quickstart` for native `arm64` execution, or enable Rosetta/QEMU emulation in Docker Desktop for `jiuwenswarm`.
- **Q3: Does editing docs or UI copy rebuild container images?**
  No. Default zero-image ACP runs trigger no image builds at all; explicit `containers/liteagent.Dockerfile` builds copy `pyproject.toml` and `uv.lock` before source files to reuse OCI layer caching.
- **Q4: How can I use `corsi example fetch` offline or with a mirror?**
  Pass `--source /path/to/local-repo-or-dir` to copy offline with required-file and overwrite checks, or `--source github` / any Git URL to switch remotes.
