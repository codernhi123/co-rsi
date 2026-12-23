"""Evaluate an existing candidate PPTX through the CO-RSI native adapter."""
import argparse,json,os,hashlib
from pathlib import Path
from corsi.adapters.benchmark.ppteval.benchmark import PPTEvalBenchmark
from corsi.substrate.preparation import PreparationContext,ScoringContext
from corsi.contracts.benchmark import Task,AdapterError
p=argparse.ArgumentParser();p.add_argument('--source',required=True);p.add_argument('--python',required=True);p.add_argument('--task',required=True);p.add_argument('--candidate',required=True);p.add_argument('--run-dir',required=True);p.add_argument('--image',default='corsi-office-judge:20261210-v3');p.add_argument('--model');p.add_argument('--model-env');p.add_argument('--fixture-original');p.add_argument('--timeout',type=float,default=180);a=p.parse_args()
if a.model_env:
 from corsi.adapters.benchmark.paper.judge.calibration.common import load_env_file
 load_env_file(a.model_env)
root=Path(a.run_dir).resolve();root.mkdir(parents=True,exist_ok=False)
model=dict(name=a.model,base_url_env='OPENAI_BASE_URL',api_key_env='OPENAI_API_KEY') if a.model else None
config=PPTEvalBenchmark.resolve_config(dict(source=a.source,python=a.python,task_ids=[a.task],renderer_image=a.image,model=model,dataset_kind='fixture' if a.fixture_original else 'official',file_overrides={a.task:a.fixture_original} if a.fixture_original else {}),base_dir=Path.cwd())
prepared=PPTEvalBenchmark.prepare(config,PreparationContext(root,'ppt-eval','prepare',None));(root/'prepared.json').write_text(json.dumps(prepared,indent=2))
benchmark=PPTEvalBenchmark.create(prepared,ScoringContext(prepared,config,directory=root,run_id='ppt-eval',root_id='candidate'));task=Task(**prepared['tasks'][0])
raw=Path(a.candidate).read_bytes();path=root/'target-outputs/candidate.pptx';path.parent.mkdir();path.write_bytes(raw);ref=dict(path='target-outputs/candidate.pptx',sha256=hashlib.sha256(raw).hexdigest());os.environ['CORSI_EXECUTION_ID']='ppt-eval-standalone'
try:
 result=benchmark.grade(task,dict(task_id=task.task_id,content_id=task.content_id,repetition=0,status='completed',snapshot_id='candidate',artifacts=[ref],result_artifacts={'pptx':ref}),timeout=a.timeout)
 (root/'result.json').write_text(json.dumps(result,ensure_ascii=False,indent=2));print(json.dumps(result['scores']));print('dataset_kind:',config['dataset_kind'])
except AdapterError as e:
 (root/'failure.json').write_text(json.dumps(e.facts,ensure_ascii=False,indent=2));raise SystemExit('Evaluation unavailable; see failure.json. No successful score reported.')
