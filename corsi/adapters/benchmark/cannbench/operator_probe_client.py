# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Agent-facing synchronous numeric probe client. No host, credentials or commands."""

import argparse
import json
import os
import sys
import time
import uuid
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    selector = parser.add_mutually_exclusive_group(required=True)
    selector.add_argument("--case", help="Public numeric case ID")
    selector.add_argument("--experiment", help="ID of the A/B pair staged in PROBE EXPERIMENTS")
    selector.add_argument(
        "--public-suite", action="store_true", help="Compile and verify all public cases without performance"
    )
    selector.add_argument(
        "--checkpoint", action="store_true", help="Save current source without a probe or formal submission"
    )
    parser.add_argument("--purpose", default="", help="Optional short hypothesis for this source attempt")
    parser.add_argument("--a-description", help="Actual mechanism implemented in arm A")
    parser.add_argument("--b-description", help="Actual mechanism implemented in arm B")
    parser.add_argument("--metric", default="timing")
    parser.add_argument("--tool", choices=["torch", "msprof", "msopprof"], default="torch")
    parser.add_argument("--kernel", help="Exact runtime target symbol from a timing receipt")
    parser.add_argument("--launch-count", type=int)
    parser.add_argument("--warm-up", type=int)
    parser.add_argument("--replay-mode", choices=["kernel", "application"])
    parser.add_argument("--instr-pipe")
    parser.add_argument("--parent-slot", type=int, help="Assigned parent for analysis-only probes")
    parser.add_argument("--source", help="Independent analysis source ID under PROBE EXPERIMENTS")
    parser.add_argument("--steps", default="{}", help='JSON {"stage":["exact_kernel_name"]}')
    args = parser.parse_args()
    root = Path(__file__).parent
    token = uuid.uuid4().hex
    if args.checkpoint:
        request = dict(kind="checkpoint")
    elif args.parent_slot is not None or args.source is not None:
        if args.parent_slot is None or args.parent_slot < 0:
            parser.error("Analysis probes require --parent-slot and --case")
        if not args.case or args.a_description or args.b_description:
            parser.error("Analysis probes require --parent-slot and --case")
        request = dict(
            kind="analysis_case",
            parent_slot=args.parent_slot,
            case_id=args.case,
            metric_group=args.metric,
            steps=json.loads(args.steps),
        )
        if args.source is not None:
            request["source"] = args.source
    elif args.public_suite:
        has_description = args.a_description or args.b_description
        if args.metric != "timing" or args.steps != "{}" or has_description:
            parser.error("Public validation uses the fixed complete suite")
        request = dict(kind="public_correctness")
    elif args.experiment:
        if args.metric != "timing" or args.steps != "{}":
            parser.error("A/B experiments use the fixed official public suite")
        if not args.a_description or not args.b_description:
            parser.error("--experiment requires --a-description and --b-description")
        request = dict(
            kind="experiment",
            experiment=args.experiment,
            descriptions={"A": args.a_description, "B": args.b_description},
        )
    else:
        if args.a_description is not None or args.b_description is not None:
            parser.error("Arm descriptions require --experiment")
        request = dict(case_id=args.case, metric_group=args.metric, steps=json.loads(args.steps))
    options = dict(
        tool=args.tool,
        kernel=args.kernel,
        launch_count=args.launch_count,
        warm_up=args.warm_up,
        replay_mode=args.replay_mode,
        instr_pipe=args.instr_pipe,
    )
    native = {k: v for k, v in options.items() if v is not None}
    if args.public_suite or args.experiment:
        if args.tool != "torch" or len(native) > 1:
            parser.error("Native options require a selected public case")
    elif args.tool != "torch" or len(native) > 1:
        request.update(native)
    temporary = root / (token + ".tmp")
    if args.purpose:
        request["purpose"] = args.purpose
    temporary.write_text(json.dumps(request))
    os.replace(temporary, root / (token + ".request.json"))
    response = root / (token + ".response.json")
    deadline = float((root / "deadline").read_text())
    while not response.exists():
        if time.time() >= deadline:
            return "Platform probe stage deadline expired"
        time.sleep(0.05)
    json.dump(json.loads(response.read_text()), sys.stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
