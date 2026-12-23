# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Host-side Docker endpoint selection and diagnostic behavior."""

import csv
import hashlib
import hmac
import json
import shutil
import subprocess

import pytest

from corsi.substrate.sandbox import local_broker
from tests.support.paths import git_executable


@pytest.fixture
def docker_source(tmp_path):
    required = {
        ".dockerignore",
        "README.md",
        "LICENSE",
        "Third_Party_Open_Source_Software_Notice.txt",
        "corsi/application/catalog/catalog.yaml",
        "corsi/substrate/container/runtime/Dockerfile",
        "corsi/adapters/benchmark/searchqa/assets/source.json",
        "corsi/adapters/benchmark/registry.py",
        "corsi/lab/static/app.js",
        "corsi/lab/__init__.py",
        "pyproject.toml",
        "corsi/__init__.py",
        "corsi/application/verify_experiment_pair.py",
        "corsi/adapters/benchmark/reference_scores.py",
        "uv.lock",
    }
    for name in required:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(name, encoding="utf-8")
    return tmp_path, required


@pytest.mark.parametrize(("target", "use_cache"), [("framework", True), ("jiuwenswarm", True)])
def test_automatic_docker_build_receives_only_runtime_sources(
    docker_source,
    monkeypatch,
    target,
    use_cache,
):
    root, required = docker_source
    cache = root / "local source cache"
    monkeypatch.delenv("CORSI_JIUWENSWARM_SOURCE_CACHE", raising=False)
    if use_cache:
        (cache / "jiuwenswarm").mkdir(parents=True)
        monkeypatch.setenv("CORSI_JIUWENSWARM_SOURCE_CACHE", str(cache))
    public_example = "corsi/.env.example"
    for name in (
        public_example,
        "docs/zh/how-to/configure/search-strategies.md",
        "experiments/experiment.yaml",
        "plugins/rsi-lab/frontend/dist/fonts/jetbrainsmono-OFL.txt",
        "tests/test_corsi.py",
        "tools/unrelated.py",
        "corsi/.env",
        "corsi/nested/.env.production",
        "corsi/recipe.local.yaml",
        "corsi/grading.ssh.yaml",
        "corsi/.paper_cache/paper.pdf",
        "corsi/.cache/data.json",
        "corsi/__pycache__/code.pyc",
        "corsi/code.pyc",
    ):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(name, encoding="utf-8")
    digest = local_broker.source_digest(root)
    architecture = "amd64" if target == "jiuwenswarm" else "arm64"
    ref = f"corsi-runtime/{target}:{digest[:32]}-linux-{architecture}"
    ready = {
        "Id": "image-id",
        "Os": "linux",
        "Architecture": architecture,
        "Config": {"Labels": {"org.corsi.source": digest, "org.opencontainers.image.version": "0.0.1"}},
    }
    inspections = iter([None, ready])

    def inspect_image(image):
        if target == "jiuwenswarm" and image == f"corsi-runtime/jiuwenswarm:{digest[:32]}-linux-arm64":
            return None
        assert image == ref
        return next(inspections)

    def build(command, **_kwargs):
        context = command[-1]
        assert context != root
        assert command[command.index("--file") + 1] == context / "corsi/substrate/container/runtime/Dockerfile"
        if target == "jiuwenswarm" and use_cache:
            assert command[command.index("--build-context") + 1] == f"jiuwenswarm-source-cache={cache}"
        else:
            assert "--build-context" not in command
        sent = {path.relative_to(context).as_posix() for path in context.rglob("*") if path.is_file()}
        assert sent == required | {public_example}
        for name in sent:
            assert (context / name).read_bytes() == (root / name).read_bytes()

    monkeypatch.setattr(local_broker, "inspect_image", inspect_image)
    monkeypatch.setattr(local_broker, "version", lambda _: "0.0.1")
    monkeypatch.setattr(local_broker, "docker", lambda *args: None)
    monkeypatch.setattr(local_broker, "run_supervised", build)
    assert local_broker.image(target, "linux/arm64", root, digest, lambda: False, False, probe=False) == "image-id"


@pytest.mark.parametrize(
    "name",
    [
        "README.md",
        "LICENSE",
        "Third_Party_Open_Source_Software_Notice.txt",
        "corsi/adapters/benchmark/searchqa/assets/source.json",
        "corsi/adapters/benchmark/registry.py",
        "corsi/lab/static/app.js",
    ],
)
def test_docker_build_digest_includes_runtime_inputs_and_licenses(docker_source, name):
    root, _ = docker_source
    original = local_broker.source_digest(root)
    (root / name).write_text("changed build input", encoding="utf-8")
    assert local_broker.source_digest(root) != original


def test_docker_build_source_respects_checkout_ignore_rules(docker_source):
    root, required = docker_source
    git = git_executable()
    subprocess.run([git, "init", "--quiet", str(root)], check=True)
    (root / ".git" / "info" / "exclude").write_text("corsi/lab/local-report.txt\n", encoding="utf-8")
    original = local_broker.source_digest(root)
    (root / "corsi/lab/local-report.txt").write_text("local output", encoding="utf-8")
    assert local_broker.source_digest(root) == original
    assert {path.as_posix() for path in local_broker.source_inputs(root)} == required


@pytest.mark.parametrize("missing", ["LICENSE", "uv.lock", "corsi/substrate/container/runtime/Dockerfile", "corsi"])
def test_broker_reports_missing_source_input_before_preparing_image(docker_source, monkeypatch, missing):
    root, _ = docker_source
    monkeypatch.setattr(local_broker, "SOURCE", root)
    monkeypatch.setattr(local_broker, "engine", lambda: ("engine", "linux/arm64", "/dev/socket"))
    monkeypatch.setenv("CORSI_RUNTIME_DIR", str(root / "broker"))
    monkeypatch.setattr(local_broker, "image", lambda *_, **__: pytest.fail("Image preparation started"))
    path = root / missing
    if path.is_dir():
        shutil.rmtree(path)
    else:
        path.unlink()
    with pytest.raises(RuntimeError, match="Required CO-RSI Docker build input") as error:
        local_broker.prepare([], set(), {}, probe=True)
    assert str(error.value).endswith(f": {missing}")


def test_broker_distinguishes_installed_wheel_from_source_checkout(tmp_path, monkeypatch):
    site_packages = tmp_path / "site-packages"
    installed = site_packages / "corsi/substrate/sandbox"
    installed.mkdir(parents=True)
    (installed / "local_broker.py").touch()
    monkeypatch.setattr(local_broker, "SOURCE", site_packages)
    assert local_broker.source_root() is None

    checkout = tmp_path / "checkout"
    (checkout / "corsi").mkdir(parents=True)
    for name in ("pyproject.toml", "uv.lock", ".dockerignore"):
        (checkout / name).write_text("", encoding="utf-8")
    monkeypatch.setattr(local_broker, "SOURCE", checkout)
    assert local_broker.source_root() == checkout


def test_broker_socket_depends_on_daemon_not_host_transport(monkeypatch):
    monkeypatch.setenv("DOCKER_HOST", "ssh://unused")
    monkeypatch.setenv("DOCKER_CONTEXT", "selected")
    for platform, endpoint, operating_system, mount in (
        ("darwin", "unix:///Users/person/.docker/run/docker.sock", "Docker Desktop", "/var/run/docker.sock"),
        ("linux", "unix:///home/person/.docker/desktop/docker.sock", "Docker Desktop", "/var/run/docker.sock"),
        ("linux", "unix:///run/user/1000/docker.sock", "Ubuntu", "/run/user/1000/docker.sock"),
    ):
        monkeypatch.setattr(local_broker.sys, "platform", platform)
        calls = []

        def docker(*args, _ep=endpoint, _os=operating_system, _calls=calls):
            _calls.append(args[0])
            if args[0] == "context":
                return _ep
            return json.dumps(
                dict(
                    ID="same-engine",
                    OSType="linux",
                    Architecture="aarch64",
                    OperatingSystem=_os,
                )
            )

        monkeypatch.setattr(local_broker, "docker", docker)
        assert local_broker.engine() == ("same-engine", "linux/arm64", mount)
        assert calls == ["context", "info"]


def test_remote_and_non_linux_engine_are_diagnosed_separately(monkeypatch):
    monkeypatch.setattr(local_broker.sys, "platform", "linux")
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    monkeypatch.setenv("DOCKER_HOST", "ssh://engine")
    monkeypatch.setattr(local_broker, "docker", lambda *_: pytest.fail("must not contact remote Engine"))
    with pytest.raises(RuntimeError, match="remote Engine"):
        local_broker.engine()

    monkeypatch.setenv("DOCKER_HOST", "npipe:////./pipe/docker_engine")
    with pytest.raises(RuntimeError, match="local Unix socket"):
        local_broker.engine()

    monkeypatch.setenv("DOCKER_HOST", "unix:///var/run/docker.sock")
    monkeypatch.setattr(
        local_broker,
        "docker",
        lambda *_: json.dumps(
            dict(
                ID="windows-engine",
                OSType="windows",
                Architecture="x86_64",
            )
        ),
    )
    with pytest.raises(RuntimeError, match="Switch Docker Desktop to Linux containers"):
        local_broker.engine()


def test_native_windows_is_rejected_with_wsl2_guidance(tmp_path, monkeypatch):
    monkeypatch.setattr(local_broker.sys, "platform", "win32")
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    monkeypatch.setattr(local_broker, "docker", lambda *_: pytest.fail("must not contact Windows Engine"))

    for endpoint in ("npipe:////./pipe/docker_engine", "npipe:////./pipe/dockerDesktopLinuxEngine"):
        monkeypatch.setenv("DOCKER_HOST", endpoint)
        with pytest.raises(RuntimeError, match=r"WSL2 \+ Docker"):
            local_broker.engine()
    with pytest.raises(RuntimeError, match=r"WSL2 \+ Docker"):
        local_broker.runtime_dir(probe=True)
    with pytest.raises(RuntimeError, match=r"WSL2 \+ Docker"):
        local_broker.check_private(tmp_path, directory=True)


def test_broker_mount_preserves_native_path_and_readonly():
    path = r"C:\Users\本地 用户\路径,含逗号"
    mount = local_broker.bind_mount(path, "/run/corsi-broker", readonly=True)
    assert next(csv.reader([mount])) == [
        "type=bind",
        "source=" + path,
        "target=/run/corsi-broker",
        "readonly",
    ]


def test_artifact_store_uses_the_engine_path_and_readonly_mount(tmp_path):
    directory = tmp_path.resolve()
    name = "CORSI_FIXTURE_ARTIFACTS"
    mount, spec, env, entry = local_broker.artifact_mount_args({name: str(directory)})
    assert (mount, env, entry) == ("--mount", "-e", f"{name}={directory}")
    assert next(csv.reader([spec])) == [
        "type=bind",
        f"source={directory}",
        f"target={directory}",
        "readonly",
    ]


def test_waiting_broker_lock_can_cancel_without_affecting_owner(tmp_path):
    with local_broker.locked(tmp_path, lambda: False):
        waiting = iter([False, True])
        with pytest.raises(InterruptedError, match="cancelled"):
            with local_broker.locked(tmp_path, lambda: next(waiting)):
                pytest.fail("contender obtained held lock")
    with local_broker.locked(tmp_path, lambda: False):
        assert (tmp_path / "prepare.lock").exists()


def test_broker_prepare_lock_is_released_on_process_exit(tmp_path):
    import subprocess
    import sys

    subprocess.run(
        [
            sys.executable,
            "-c",
            "import os, sys; from filelock import lock_descriptor;"
            "f = open(sys.argv[1], 'ab');"
            "os._exit(0 if lock_descriptor(f.fileno(), blocking=False) else 1)",
            str(tmp_path / "prepare.lock"),
        ],
        check=True,
        timeout=10,
    )
    with local_broker.locked(tmp_path, lambda: False):
        assert (tmp_path / "prepare.lock").is_file()


@pytest.mark.parametrize(("unsafe", "probe"), [("directory", True), ("link", False)])
def test_existing_broker_rejects_unsafe_credentials(tmp_path, monkeypatch, unsafe, probe):
    import os

    if os.name != "posix":
        pytest.skip("POSIX credential modes and links")
    root = tmp_path / "broker 私有目录"
    root.mkdir(mode=0o700)
    monkeypatch.setenv("CORSI_RUNTIME_DIR", str(root))
    key = "test-identity"
    (root / "identity.key").write_text(key, encoding="utf-8")
    (root / "identity.key").chmod(0o600)
    identity = hmac.new(key.encode(), json.dumps(["engine", "image", {}, {}]).encode(), hashlib.sha256).hexdigest()
    credentials = root / identity
    credentials.mkdir(mode=0o700)
    for name in ("auth", "policy.json"):
        (credentials / name).touch(mode=0o600)
    if unsafe == "directory":
        credentials.chmod(0o755)
    elif unsafe == "link":
        (credentials / "auth").unlink()
        (credentials / "auth").symlink_to(root / "identity.key")
    else:
        (credentials / unsafe).chmod(0o644)
    monkeypatch.setattr(local_broker, "engine", lambda: ("engine", "linux/arm64", "/dev/socket"))
    monkeypatch.setattr(local_broker, "source_root", lambda: None)
    monkeypatch.setattr(local_broker, "image", lambda *_args, **_kwargs: "image")
    monkeypatch.setattr(
        local_broker,
        "owned_container",
        lambda *_: {
            "Image": "image",
            "State": {"Status": "running" if probe else "created", "Running": probe},
            "NetworkSettings": {"Ports": {"8081/tcp": [{"HostIp": "127.0.0.1", "HostPort": "8080"}]}},
        },
    )
    monkeypatch.setattr(local_broker, "BrokerClient", lambda *_: pytest.fail("Unsafe credential read"))
    monkeypatch.setattr(local_broker, "docker", lambda *_: pytest.fail("Unsafe Broker start"))
    pinned = None if probe else dict(engine="engine", broker_image="image", images={}, source=None, identity=identity)
    with pytest.raises(RuntimeError, match="must be private"):
        local_broker.prepare([], set(), {}, pinned=pinned, probe=probe)
    assert (root / "prepare.lock").exists() is not probe


def test_probe_rejects_dangling_identity_key(tmp_path, monkeypatch):
    root = tmp_path / "broker"
    root.mkdir(mode=0o700)
    (root / "identity.key").symlink_to(root / "missing")
    monkeypatch.setenv("CORSI_RUNTIME_DIR", str(root))
    monkeypatch.setattr(local_broker, "engine", lambda: ("engine", "linux/arm64", "/dev/socket"))
    monkeypatch.setattr(local_broker, "source_root", lambda: None)
    monkeypatch.setattr(local_broker, "image", lambda *_args, **_kwargs: "image")
    with pytest.raises(RuntimeError, match="must be private"):
        local_broker.prepare([], set(), {}, probe=True)
    assert not (root / "prepare.lock").exists()


def test_broker_create_retains_dac_read_search_for_private_host_files(tmp_path, monkeypatch):
    root = tmp_path / "broker"
    monkeypatch.setenv("CORSI_RUNTIME_DIR", str(root))
    monkeypatch.setattr(local_broker, "engine", lambda: ("engine", "linux/amd64", "/var/run/docker.sock"))
    monkeypatch.setattr(local_broker, "source_root", lambda: None)
    monkeypatch.setattr(local_broker, "image", lambda *_args, **_kwargs: "broker-image")
    monkeypatch.setattr(local_broker, "owned_container", lambda *_: None)
    monkeypatch.setattr(local_broker, "loopback_port", lambda: 18081)
    monkeypatch.setattr(local_broker, "connect", lambda *_, **__: "http://127.0.0.1:18081")

    docker_calls = []

    def fake_docker(*args):
        docker_calls.append(args)
        if args and args[0] == "create":
            return "container-id"
        return ""

    monkeypatch.setattr(local_broker, "docker", fake_docker)
    url, secret_file, pinned = local_broker.prepare([], set(), {}, probe=False)
    assert url == "http://127.0.0.1:18081"
    assert secret_file.is_file()
    assert pinned["broker_image"] == "broker-image"

    create_calls = [call for call in docker_calls if call and call[0] == "create"]
    assert len(create_calls) == 1
    args = list(create_calls[0])
    drop_index = args.index("--cap-drop")
    assert args[drop_index : drop_index + 4] == ["--cap-drop", "ALL", "--cap-add", "DAC_READ_SEARCH"]
    assert "--read-only" in args
    assert args[args.index("--security-opt") + 1] == "no-new-privileges"


def test_preloaded_native_jiuwen_image(monkeypatch, tmp_path):
    digest = "a" * 64
    labels = {"org.corsi.source": digest, "org.opencontainers.image.version": "1"}
    info = {"Config": {"Labels": labels}, "Os": "linux", "Architecture": "arm64", "Id": "native"}

    def inspect(ref):
        assert ref == f"corsi-runtime/jiuwenswarm:{digest[:32]}-linux-arm64"
        return info

    monkeypatch.setattr(local_broker, "inspect_image", inspect)
    monkeypatch.setattr(local_broker, "version", lambda _: "1")
    assert local_broker.image("jiuwenswarm", "linux/arm64", tmp_path, digest, None, True, probe=False) == "native"
    labels["org.corsi.source"] = "stale"
    with pytest.raises(RuntimeError, match="does not match"):
        local_broker.image("jiuwenswarm", "linux/arm64", tmp_path, digest, None, True, probe=False)


@pytest.mark.parametrize("receipt", [None, '{"cleanup_confirmed":true}', '{"cleanup_confirmed":false}', "{"])
def test_only_last_controller_stops_settled_local_broker(tmp_path, monkeypatch, receipt):
    from contextlib import ExitStack

    from tests.support.sandbox_broker import SECRET, Broker, Engine, service

    runtime = tmp_path / "cache"
    runtime.mkdir(mode=0o700)
    identity = "b" * 64
    files = runtime / identity
    files.mkdir(mode=0o700)
    secret = files / "auth"
    local_broker.private_file(secret, SECRET)
    state = tmp_path / "state"
    broker = Broker(state, SECRET, {}, ["local:test"], engine=Engine())
    if receipt is not None:
        (state / "task.json").write_text(receipt)
    calls = []
    container = dict(Id="verified-id", Image="broker-image", State=dict(Running=True))

    def owned(name, key):
        assert name == "corsi-broker-" + identity[:32] and key == identity
        return container

    monkeypatch.setattr(local_broker, "owned_container", owned)
    monkeypatch.setattr(local_broker, "docker", lambda *args: calls.append(args))
    with service(broker) as url, ExitStack() as last:
        with ExitStack() as first:
            for lifetime in (first, last):
                local_broker._retain_local(lifetime, identity, url, secret, "broker-image")
        assert not calls
    expected = [("stop", "--time", "5", "verified-id")] if receipt in (None, '{"cleanup_confirmed":true}') else []
    assert calls == expected
    assert secret.is_file()
