# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Handle Playwright's desktop RPC frames with a newly deployed Lab package."""

import importlib.util
import json
import os
import sys
from pathlib import Path


def load(path):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main():
    folder = Path(sys.argv[1]).resolve()
    package = folder / "plugin"
    os.environ["CORSI_HOME"] = str(folder / "home")
    load(Path(__file__).resolve().parents[3] / "plugins/rsi-lab/deploy.py").install(package)
    api = load(package / "tools/rsi_lab_api.py")
    core = api.load_core()
    assistant = api.load_experiment_assistant()
    owner = "workswarm:browser"
    core.models.owner.set(owner)
    for key, title in (("a", "查看评测进度"), ("b", "检查预算设置")):
        root = folder / key
        (root / "examples").mkdir(parents=True)
        (root / "corsi").mkdir()
        assert api.dispatch("GET", "/api/bootstrap", dict(light="1"), default_root=str(root))["success"]
        job = key * 32
        directory = assistant._directory(core, root, job)
        directory.mkdir(parents=True)
        preview = "name: demo\n"
        state = dict(
            id=job,
            owner=owner,
            revision=1,
            status="review",
            message="请核对方案",
            history=[
                dict(role="user", text=title),
                dict(role="assistant", text="请核对方案", steps=[dict(label="核对模板", status="done")]),
            ],
            preview=preview,
            form=dict(name="demo"),
            summary=dict(dataset="SearchQA", max_attempts=1),
            draft_sha256=core.models.assistant_service.write_draft(directory, preview, None),
        )
        assistant._save(core, directory, state, offer="start")
    print("ready", flush=True)
    for line in sys.stdin:
        frame = json.loads(line)
        if frame["method"] == "plugin.rsi_lab.meta":
            payload = dict(success=True, default_root=str(root), capabilities={"assistant": True})
        else:
            assert frame["method"] == "plugin.rsi_lab.http"
            request = frame["params"]
            assert request["method"] == "GET" or request["path"].endswith("/reject")
            payload = api.dispatch(default_root=str(root), **request)
        print(json.dumps(dict(type="res", id=frame["id"], ok=True, payload=payload)), flush=True)


if __name__ == "__main__":
    main()
