"""One bounded collection session shared by task grading and artifact comparison."""

import hashlib
import time

from corsi.substrate.process.supervision import ExecutionUncertain

from .checks import digest
from .evidence import collect
from .render import convert_evidence, render_pptx


def collect_artifacts(specs, read, *, renderer_image, deadline, archive):
    rendered = {}

    def render(data):
        if not renderer_image:
            raise KeyError("Renderer not configured")
        key = hashlib.sha256(data).hexdigest()
        if key not in rendered:
            try:
                rendered[key] = render_pptx(
                    data, image=renderer_image, timeout=deadline - time.monotonic(), archive=archive
                )
            except ExecutionUncertain:
                raise
            except (RuntimeError, TimeoutError) as exc:
                raise OSError("Rendering failed") from exc
        return rendered[key]

    converted = {}

    def convert(data, fmt, selector):
        if not renderer_image:
            raise KeyError("Office converter not configured")
        key = digest([hashlib.sha256(data).hexdigest(), fmt, selector])
        if key not in converted:
            try:
                converted[key] = convert_evidence(
                    data, fmt, selector, image=renderer_image, timeout=deadline - time.monotonic(), archive=archive
                )
            except ExecutionUncertain:
                raise
            except (RuntimeError, TimeoutError) as exc:
                raise OSError("Office conversion failed") from exc
        return converted[key]

    evidence = collect(specs, read, render=render, convert=convert)
    derived = [page["artifact"] for item in rendered.values() for page in item["pages"].values()]
    derived.extend(
        ref for item in converted.values() for ref in item["metadata"].get("artifacts", [item["metadata"]["artifact"]])
    )
    return evidence, derived
