# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Generic CANNBench task assembly, handoff, official scoring and recovery."""

import json
import os
import sys

import pytest

from examples.cannbench.optimize_operator import build_recipe, export_product, prepare_seed
from tests.unit_tests.adapters.benchmark.cannbench.product_inputs import inputs
from tests.unit_tests.examples.cannbench.knowledge_files import resources

pytestmark = pytest.mark.replay_e2e


@pytest.mark.skipif(os.name != "posix", reason="Product execution requires POSIX")
@pytest.mark.usefixtures("local_component_checks")
def test_generic_loop_accepts_rejects_and_resumes_without_replaying_diagnosis(tmp_path):

    backend = "codex"
    from corsi.kernel.assembly import create_run, resume_run
    from corsi.report.reporting import read_report

    dataset, source, _ = inputs(tmp_path)
    (dataset / "tasks/level1/exp/cases.yaml").write_text("cases: [{case_id: 1}]")
    kernel = source / "csrc/ops/exp/op_kernel/kernel.cpp"
    kernel.parent.mkdir(parents=True)
    kernel.write_text("control kernel")
    bundle = resources(tmp_path / "bundle")
    seed = prepare_seed(source, tmp_path / "seed", dataset_root=dataset, operator="level1/exp", knowledge_dir=bundle)
    calls = tmp_path / "calls.jsonl"
    agent = tmp_path / "agent"
    agent.write_text(f"""#!{sys.executable}
import json,re,sys,subprocess
from pathlib import Path
assert sys.argv[1]=='exec'
prompt=sys.stdin.read()
w=Path(re.search(r'WORKSPACE: (.+)',prompt)[1])
assert (w/'context/CANNBOT.md').is_file()
assert (w/'context/knowledge/ROUTING.md').is_file()
role='diagnose' if ('Platform diagnosis rules:' in prompt or 'Source is read-only.' in prompt) else 'optimize'
if role=='diagnose':
 (w/'.diagnosis/REPORT.md').write_text('Change project/cann_bench/__init__.py VALUE by one; preserve the interface.')
else:
 assert 'Change project/cann_bench/__init__.py' in prompt
 source=w/'project/cann_bench/__init__.py'
 value=int(source.read_text().split('=')[1])
 source.write_text('VALUE = '+str(value+1)+'\\n')
 probe=re.search(r'python (\\S+/probe\\.py) --public-suite',prompt)[1]
 receipt=json.loads(subprocess.check_output([sys.executable,probe,'--public-suite'],text=True))
 assert receipt['complete'] and receipt['correctness_status']=='passed',receipt
 (w/'project/DELIVERY.md').write_text('Final source validated; formal performance pending.')
print(json.dumps(dict(type='turn.completed')))
with Path({str(calls)!r}).open('a') as stream:stream.write(json.dumps(dict(role=role))+'\\n')
""")
    agent.chmod(0o755)
    grader = tmp_path / "grade.py"
    grader.write_text("""import argparse,json
from pathlib import Path
p=argparse.ArgumentParser();p.add_argument('--source-dir');p.add_argument('--reports-dir');a,_=p.parse_known_args()
v=int((Path(a.source_dir)/'cann_bench/__init__.py').read_text().split('=')[1]);r=Path(a.reports_dir);r.mkdir(parents=True,exist_ok=True)
d=dict(overall_score={1:50,2:60,3:40}[v],total_cases=1,passed_cases=1,failed_cases=0,result_stage='final',contains_performance=True,
 operators=[dict(operator='Exp',rel_path='level1/exp',cases=[dict(case_id='level1/exp_1',status='success',elapsed_us=v*2,accuracy=dict(passed=True),op_times=dict(device_kernels=dict(kernel=v*2)))])])
(r/'cann_final_eval_test.json').write_text(json.dumps(d))
print('[staged_eval] stage 2/3: correctness')
""")
    measurement_calls = tmp_path / "measurement-calls.jsonl"
    with grader.open("a") as stream:
        stream.write(f"\nwith open({str(measurement_calls)!r}, 'a') as stream: stream.write(str(v) + '\\n')\n")
    script = tmp_path / "scripts/run_evaluation.sh"
    script.parent.mkdir()
    script.write_text(f'#!/bin/sh\nexec {sys.executable} {grader} "$@"\n')
    attempts = 2
    selected_backend = {} if backend == "workswarm" else {"agent_backend": backend}
    recipe = build_recipe(
        dataset,
        seed,
        operator="level1/exp",
        max_attempts=attempts,
        agent_timeout=120,
        agent_command=str(agent),
        profiling={"enabled": False},
        **selected_backend,
        evaluation=dict(command=f"bash {script} --source-dir {{project}} --reports-dir {{reports}}", timeout=45),
    )
    directory = tmp_path / "run"

    def interrupt(point):
        if point == "diagnose:committed":
            raise KeyboardInterrupt

    with create_run(recipe, run_dir=directory) as run:
        run._kernel.checkpoint = interrupt
        with pytest.raises(KeyboardInterrupt):
            run.run()
    assert [json.loads(x)["role"] for x in calls.read_text().splitlines()] == ["diagnose"]
    with resume_run(directory) as run:
        result = run.run()
    assert result["reason"] == "attempt_limit"
    events = [json.loads(x)["event"] for x in (directory / "archive.jsonl").read_text().splitlines()]
    prefix = []
    assert [e["status"] for e in events if e["kind"] == "attempt_finished"] == prefix + [
        "promoted",
        "rejected_gate",
    ]
    assert (
        len(
            [
                e
                for e in events
                if (
                    e["kind"] == "call_result"
                    and (e.get("metadata") or {}).get("stage") == "optimize"
                    and e["status"] == "completed"
                )
            ]
        )
        == attempts
    )
    export_product(directory, result["selected_version"], tmp_path / "selected")
    assert (tmp_path / "selected/cann_bench/__init__.py").read_text() == "VALUE = 2\n"
    report = read_report(directory)
    assert report["benchmark"]["variant"] == "fixed-operator"
    assert report["benchmark"]["fixed_operator"] == "level1/exp"
    assert report["benchmark"]["suite_policy"] == "shared-public-suite"
    assert report["benchmark"]["primary_metric"] == "score"
    before = calls.read_text()
    measurements_before_resume = measurement_calls.read_text()
    with resume_run(directory) as run:
        assert run.run() == result
    assert calls.read_text() == before
    assert measurement_calls.read_text() == measurements_before_resume
    # Baseline; correctness probe + paired parent/candidate Validation per attempt.
    # Train reuses source-matched results; accepting scores adds no measurements.
    assert [int(v) for v in measurement_calls.read_text().splitlines()] == [1, 2, 1, 2, 3, 2, 3]
    assert read_report(directory)["benchmark"] == report["benchmark"]
