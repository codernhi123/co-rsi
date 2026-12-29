# Framework OCI Container Definitions

Default Co-RSI execution uses zero-image host ACP or lightweight OS sandboxes (`os_light`: Linux `bwrap + seccomp` / macOS Seatbelt) and does **not** require building any container image.

## Directory Boundary

`containers/` holds **only** framework-level `*.Dockerfile` definitions and this `README.md`.
Example-specific images and scripts belong in `examples/<case>/docker/`.

## Building the Optional LiteAgent Sandbox Image

Use `containers/liteagent.Dockerfile` when running `corsi liteagent-acp` inside an OCI container sandbox (`runc` / `runsc` / `RemoteBrokerBackend` / Podman / nerdctl / Buildah / Kubernetes), or as a locked base image for downstream examples.

The build context is always the **repository root**:

```sh
# Docker / Podman / nerdctl / Buildah
docker build -f containers/liteagent.Dockerfile -t corsi-liteagent:latest .
podman build -f containers/liteagent.Dockerfile -t corsi-liteagent:latest .
nerdctl build -f containers/liteagent.Dockerfile -t corsi-liteagent:latest .
```

For cross-architecture builds or private mirrors/proxies, pass standard OCI flags:

```sh
docker build --platform linux/amd64 \
  --build-arg UV_DEFAULT_INDEX=https://pypi.tuna.tsinghua.edu.cn/simple \
  --build-arg HTTPS_PROXY=http://127.0.0.1:7890 \
  -f containers/liteagent.Dockerfile -t corsi-liteagent:latest .
```
