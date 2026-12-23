"""Run the pinned upstream PPTVerifier in its separate Python environment."""

import importlib.metadata
import json
import os
import sys
import types
from pathlib import Path


def identity():
    return dict(
        python=sys.version, packages={d.metadata["Name"]: d.version for d in importlib.metadata.distributions()}
    )


def main(request_path):
    request = json.loads(Path(request_path).read_text())
    output = Path(request["output"])
    calls = []

    def save(value):
        output.write_text(json.dumps(dict(value, calls=calls), ensure_ascii=False, allow_nan=False))

    try:
        # Import the unmodified verifier without eagerly importing GUI/agent orchestration.
        package = types.ModuleType("ppteval")
        package.__path__ = [str(Path(request["source"]) / "ppteval")]
        sys.modules["ppteval"] = package
        os.environ.pop("CLIENT_ID", None)
        os.environ["RUBRIC_DEFAULT_LLM"] = request["model"]
        os.environ["RUBRIC_LLM_TOOL_MODEL_NAME"] = request["model"]
        os.environ["RUBRIC_VLM_TOOL_MODEL_NAME"] = request["model"]
        import rubric.utils.llm_client as client

        original = client.completion

        def metered(*args, **kwargs):
            item = dict(model=kwargs.get("model", ""), usage=None, complete=False)
            calls.append(item)
            save(dict(status="running"))
            kwargs.setdefault("timeout", request["model_timeout"])
            kwargs.setdefault("num_retries", 0)
            try:
                response = original(*args, **kwargs)
                usage = getattr(response, "usage", None)
                item["usage"] = (
                    usage.model_dump() if hasattr(usage, "model_dump") else usage if isinstance(usage, dict) else None
                )
                item["complete"] = item["usage"] is not None
                save(dict(status="running"))
                return response
            except Exception as exc:
                item["error_type"] = type(exc).__name__
                save(dict(status="running"))
                raise

        client.completion = metered
        from ppteval.verify.ppt.verifier import PPTVerifier

        verifier = PPTVerifier(request["rubric"])
        score, reason = verifier.verify(
            request["original"],
            request["candidate"],
            include_reason=False,
            conversion_mode="libreoffice+poppler",
            compute_strategy="default",
            non_critical_weight=0.3,
        )
        nodes = [
            dict(name=n.name, critical=n.is_critical, leaf=n.is_leaf, score=n.score, reason=vars(n)["_reason"])
            for n in verifier.rubric_tree.get_all_nodes()
        ]
        failures = []
        for node in nodes:
            detail = node["reason"]
            if node["leaf"] and isinstance(detail, str):
                if detail.lower().startswith(("error ", "error:", "error checking", "could not verify")):
                    failures.append(node)
        status = "error" if failures or any("error_type" in c for c in calls) else "ok"
        save(dict(status=status, score=score, reason=reason, nodes=nodes, infrastructure_nodes=failures))
    except Exception as exc:
        save(dict(status="error", error_type=type(exc).__name__))


if __name__ == "__main__":
    if sys.argv[1] == "identity":
        json.dump(identity(), sys.stdout, sort_keys=True)
        sys.stdout.writelines(["\n"])
    else:
        main(sys.argv[1])
