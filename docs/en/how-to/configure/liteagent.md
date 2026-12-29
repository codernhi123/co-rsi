# Configure LiteAgent candidate resources, model roles, and artifacts

This guide explains how to declare LiteAgent evolvable resources, container resource limits, model-role routing, and execution artifact collection inside `agent.yaml` and Experiment configs.

## Applicable scenarios and non-goals

- Applicable: customizing `liteagent` Target or Worker tools, rails, sub-agents, skills, container quotas, per-role upstream models, and artifact collection.
- Not applicable: underlying sandbox backend (`os_light` / `docker` / `remote_broker`) and Egress Vault network settings are covered in [Configure sandbox backends and isolated networking](sandbox.md).

## Prerequisites

- Using the `liteagent` Harness; container execution requires Docker and either the auto-managed local Broker or an external Broker.
- Role upstreams and custom artifact limits require Broker capabilities (`model_role_upstreams_v1`, `execution_artifacts_v1`, `artifact_size_limit_v1`).

## Steps

### 1. Declare evolvable resources (Tools / Rails / Sub-agents / Skills)

LiteAgent recipes follow these resource conventions:

- **Tools (`tools/*.py`)**: select by name under `tools` in `agent.yaml`. Each module defines a literal `TOOLS` list and matching async functions (for example `web_fetch(args, invocation)`). `web_search` and `web_fetch` truncate responses at 16,000 characters and read service settings via `web_search_url_env`, `web_fetch_url_env`, and `web_api_key_env`.
- **Rails (`rails/<name>.py`)**: enable via `rails: [review]`; export a `Rail` class inheriting agent-core `AgentRail` to register tools or intercept hooks such as `after_model_call`.
- **Sub-agents (`sub_agents/<name>.md`)**: enable via `sub_agents: [evidence]`; body acts as system prompt, sharing the parent task's turn limit, deadline, and gateway call budget with tools intersected against parent permissions.
- **Skills (`skills/<name>/SKILL.md`)**: frontmatter `name` must match the directory name and include `description`.

Example sub-agent file:

```markdown
---
name: evidence
description: Check whether given evidence supports the candidate answer.
tools: []
max_turns: 1
---

Verify each listed claim. Identify which claims have direct evidence and which need additional support.
```

### 2. Configure container resources and model roles

Place container limits, request timeouts, and role overrides under `target.runtime` or `worker`:

```yaml
container_resources:
  memory_mib: 1024
  cpus: 1.5
  pids: 128
model_request_timeout: 30
gateway_binding: optimize
max_calls: 6
model_roles:
  proposer:
    reasoning_effort: low
    temperature: 0.2
    max_calls: 2
  researcher:
    upstream: research
    reasoning_effort: high
    temperature: 0.8
    model_request_timeout: 45
```

- Defaults are 2048 MiB memory, 512 PIDs, and Docker default CPUs; deployment caps are set via `CORSI_BROKER_MAX_MEMORY_MIB`, `CORSI_BROKER_MAX_CPUS`, `CORSI_BROKER_MAX_PIDS`, and `CORSI_BROKER_MAX_MODEL_REQUEST_TIMEOUT`.
- Model call limits are configured via `target.runtime.max_calls` or `worker.max_calls` (defaulting Target calls to 11); external Broker gateways enforce their advertised allowance.
- Roles declaring `upstream` resolve approved aliases from `CORSI_BROKER_ROLE_UPSTREAMS_FILE` (YAML) or legacy `CORSI_BROKER_ROLE_UPSTREAMS` (JSON):

```yaml
model_bindings:
  research:
    model_name: research-model
    base_url: https://www.example.com/v1
    api_key_env: RESEARCH_API_KEY
```

Matching delegated LiteAgent tasks select the role automatically; custom tasks can send `X-Corsi-Model-Role` or target `http://model-egress:8080/roles/<role>/v1`. Exhausted role quotas return HTTP 429 (`model_role_call_budget`); exhausted shared quotas record `budget_exhausted`.

### 3. Collect container execution artifacts

Declare `execution_artifacts` (relative to `/tmp/task`; `true` marks required artifacts, empty map collects logs only) and `max_artifact_bytes` under container `target.runtime`:

```yaml
execution_artifacts:
  results/summary.json: true
  results/debug.txt: false
max_artifact_bytes: 32 * 1024 * 1024
```

Each item retains the first 64 MiB by default, bounded by `CORSI_BROKER_MAX_ARTIFACT_BYTES`. Missing or truncated required artifacts mark evaluation evidence incomplete. Broker copies release after archive confirmation or 24 hours. Retrieve artifact bytes by looking up record ID and path via `corsi.report.reading.execution_artifact_manifests` and calling `Archive.read_artifact_range(record_id, path, offset=..., limit=...)` (up to 1 MiB per call).

## Verify success

```sh
uv run corsi doctor --config my-config.yaml --components
```

Success indicators:

- Exit code `0` with no resource or Broker capability errors.
- After running, confirm actual specs in `container_resources`, role usage in `usage_context.model_roles`, and quota rejections in `trusted_model_gateway.role_budget_rejections`.

## Troubleshooting

| Symptom | Cause | Fix |
| --- | --- | --- |
| Broker preflight rejects resource/timeout values | Requested values exceed `CORSI_BROKER_MAX_*` limits | Lower values in the config or update host deployment caps |
| Role request returns HTTP 429 | Hit `model_role_call_budget` or `budget_exhausted` | Adjust `model_roles.<role>.max_calls` and shared `max_calls` |
| Evaluation incomplete with `reason: size_limit` | Required artifact exceeded `max_artifact_bytes` | Trim output or raise `max_artifact_bytes` (requires `artifact_size_limit_v1`) |

## Related references

- [Adapters, evaluation, and model RSI contracts API](../../reference/api/adapters-and-harnesses.md)
- [Configure sandbox backends and isolated networking](sandbox.md)
