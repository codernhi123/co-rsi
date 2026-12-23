"""CANNBench verifier protocols and their packaged execution resources."""

from pathlib import Path


def measurement_sources():
    from corsi.adapters.shared import project_bundle
    from corsi.adapters.worker.agentic import workspace

    measurements = Path(__file__).parent
    root = measurements.parent
    platform = (
        "benchmark",
        "device_selection",
        "feedback",
        "tools",
        "operator_probe",
        "operator_probe_client",
        "analysis_probe",
    )
    sources = [root / f"{name}.py" for name in platform]
    sources.extend(sorted(measurements.glob("*.py")))
    sources.extend(
        (
            measurements / "scripts" / "run_kernel_experiment.py",
            measurements / "scripts" / "run_profiled_evaluation.py",
        )
    )
    sources.extend((Path(project_bundle.__file__), Path(workspace.__file__)))
    execution = root.parent.parent / "target" / "cannbench"
    sources.extend(execution / f"{name}.py" for name in ("execution", "client", "remote_job", "product", "cannforge"))
    sources.append(execution / "detached.py")
    sources.append(root.parent.parent / "shared" / "remote_task.py")
    from corsi.adapters.shared import receipt_inbox

    sources.append(Path(receipt_inbox.__file__))
    return tuple(sources)
