# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Read and compare committed run results."""


def command(args):
    from corsi.report.publication import batch_index, root_path, summarize
    from corsi.report.reporting import read_report

    directory = args.output
    if args.index:
        result = batch_index(directory)
        return result, 1 if result.get("unreadable") else 0
    if args.refresh:
        result = summarize(directory)
        return dict(result, model_calls=0), 1 if result["report_error"] else 0
    if args.compare:
        from corsi.report.catalog import compare
        from corsi.report.publication import _snapshot

        baseline, candidate = root_path(args.compare), root_path(directory)
        reports = {path: _snapshot(path)[0] for path in (baseline, candidate)}
        result = compare(baseline, candidate, reports)
        return result, 0 if result["passed"] else 1
    if (directory / "reports/experiment.json").is_file():
        directory = directory / "run"
    return read_report(directory), 0
