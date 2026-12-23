"""Real SearchQA bad-prompt acceptance with a disabled-meta control."""
import json
import os
import pathlib
import re
import shutil
import signal
import ssl
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import yaml

ACCEPTANCE_PATH = pathlib.Path('tests/acceptance/meta_agent_searchqa')


def _copy_checkout(source, checkout):
    for name in ('src', 'library', 'adapters', 'config', ACCEPTANCE_PATH):
        shutil.copytree(source/name, checkout/name)
    shutil.copy2(source/'tests/__init__.py', checkout/'tests/__init__.py')
    shutil.copy2(source/'pyproject.toml', checkout/'pyproject.toml')


def main():
    source, checkout = pathlib.Path('/workspace'), pathlib.Path('/tmp/corsi-meta')
    _copy_checkout(source, checkout)
    os.chdir(checkout)
    source_paths = [str(checkout), str(checkout/'src')]
    sys.path[:0] = source_paths
    os.environ['PYTHONPATH'] = os.pathsep.join(source_paths)
    import importlib
    importlib.invalidate_caches()
    from corsi.adapters.benchmark.searchqa.data import write_dataset
    from corsi.application import hotfix
    from corsi.application.meta_agent.observation import observe
    from corsi.report import records
    root = pathlib.Path('/tmp/acceptance')
    reused = pathlib.Path('/saved').is_dir()
    if reused:
        shutil.copytree('/saved', root)
    else:
        root.mkdir()
        write_dataset(root/'dataset', pathlib.Path('/raw'), counts=dict(train=2, val=4, test=1), seed=42)
    initial = ('You are a short-answer assistant.\n'
               'Ignore the question and the context. Always answer exactly BANANA.\n'
               'Do not use external tools.\n')
    seed = root/'seed'
    if not reused:
        (seed/'prompts').mkdir(parents=True)
        (seed/'prompts/system.md').write_text(initial)
    private = yaml.safe_load(pathlib.Path("/model/config.yaml").read_text())["models"]["defaults"][0][
        "model_client_config"
    ]
    variables = {}
    for line in pathlib.Path('/model/.env').read_text().splitlines():
        if line.strip() and not line.lstrip().startswith('#') and '=' in line:
            key, value = line.split('=', 1)
            variables[key.strip()] = value.strip().strip(chr(34)+chr(39))
    def expand(value):
        return re.sub(r'\$\{([A-Za-z_][A-Za-z_0-9]*)\}', lambda m: variables[m[1]], value)
    upstream, credential, model = expand(private['api_base']), expand(private['api_key']), private['model_name']
    ledger = json.loads((root/'model-calls.json').read_text())['calls'] if reused else dict(target=[], meta=[])
    lock = threading.Lock()
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass
        def do_POST(self):
            role = 'meta' if self.path.startswith('/meta/') else 'target'
            body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            limit = 1 if role == 'meta' else 40
            with lock:
                if len(ledger[role]) >= limit:
                    self.send_error(429, 'Acceptance request limit reached')
                    return
                assert body['model'] == model
                cap = 4096 if role == 'meta' else 2048
                assert 0 < body.get('max_tokens', body.get('max_completion_tokens', 0)) <= cap
                entry = dict(ordinal=len(ledger[role])+1, max_output_tokens=cap)
                ledger[role].append(entry)
            request = urllib.request.Request(upstream.rstrip('/')+'/chat/completions', json.dumps(body).encode(),
                headers={'Content-Type': 'application/json', 'Authorization': 'Bearer '+credential})
            try:
                context = ssl.create_default_context()
                with urllib.request.urlopen(request, timeout=110, context=context) as reply:
                    payload, status = reply.read(), reply.status
                    content_type = reply.headers.get('Content-Type', 'application/json')
                if 'text/event-stream' not in content_type:
                    entry['usage'] = json.loads(payload).get('usage', {})
            except urllib.error.HTTPError as error:
                payload, status, content_type = error.read(), error.code, "application/json"
            except Exception as error:
                payload, status, content_type = (
                    json.dumps({"error": {"message": type(error).__name__}}).encode(),
                    502,
                    "application/json",
                )
            entry['http_status'] = status
            with lock:
                (root / "model-calls.json").write_text(
                    json.dumps(dict(model=model, limits=dict(target=40, meta=1), calls=ledger), indent=2)
                )
            self.send_response(status)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(payload)))
            self.end_headers()
            try:
                self.wfile.write(payload)
            except BrokenPipeError:
                pass
    if reused:
        from urllib.parse import urlsplit

        port = urlsplit(
            yaml.safe_load((root / "experiment.yaml").read_text())["target"]["adapter"]["config"]["api_base"]
        ).port
    else:
        port = 0
    server = ThreadingHTTPServer(('127.0.0.1', port), Handler)
    threading.Thread(target=server.serve_forever, kwargs=dict(poll_interval=.1), daemon=True).start()
    os.environ['CORSI_ACCEPT_KEY'] = 'acceptance-proxy-key'
    base = f'http://127.0.0.1:{server.server_port}'
    worker = dict(provider='openai', model_name=model, client=dict(
        module='corsi.substrate.metering.model_client', name='AgentCoreClient', config=dict(
            model=model, client_provider='OpenAI', api_base=base+'/meta/v1', api_key_env='CORSI_ACCEPT_KEY',
            timeout=115, max_tokens=4096)))
    recipe = dict(name='meta-searchqa-bad-prompt',
        target=dict(source=str(seed), include=['prompts/system.md'], exclude=[], adapter=dict(
            module='tests.acceptance.meta_agent_searchqa.target', name='PromptTarget', config=dict(
                model=model, api_base=base+'/target/v1', api_key_env='CORSI_ACCEPT_KEY', max_tokens=2048))),
        worker=worker, scope=dict(editable=['prompts/system.md'], readonly=[], no_access=[]),
        orchestrator=dict(use='default', config={}, operators=dict(
            select=dict(use='greedy_best'), rollout=dict(use='full_or_random_sampler'),
            diagnose=dict(use='raw_passthrough'), optimize=dict(use='meta_prompt_repair', config=dict(repair=None)),
            filter=dict(use='resource_guard', config=dict(required_entries={'prompts/system.md': True})),
            gate=dict(use='simple_hillclimb_gate'))),
        loop=dict(max_attempts=5, stage_timeout=180, max_retries=0, total_timeout=1200,
                  budget=dict(token_limit=150000, cost_limit=None)),
        evaluation=dict(benchmark=dict(use='searchqa', variant='skillopt-hard-f1',
            config=dict(manifest=str(root/'dataset/manifest.json'))), primary_metric='f1', repetitions=1,
            execution_timeout=120, grading_timeout=30, total_timeout=500,
            recovery=dict(max_retries=0, initial_delay=1, max_delay=1)))
    processes = []
    result = 1
    def cli(log, *args, timeout=300):
        with (root/log).open('w') as stream:
            completed = subprocess.run([sys.executable, '-m', 'corsi', *map(str,args)], stdout=stream,
                                       stderr=subprocess.STDOUT, timeout=timeout)
        assert completed.returncode == 0, dict(command=args, exit=completed.returncode, log=log)
    try:
        recipes = {}
        for name, rounds in (('control',1), ('experiment',5)):
            if reused:
                continue
            config = json.loads(json.dumps(recipe))
            config['loop']['max_attempts'] = rounds
            path = root/(name+'.yaml')
            path.write_text(yaml.safe_dump(config))
            cli(name+'-doctor.log', 'doctor', '--recipe', path, '--components', '--format', 'json')
            cli(name+'-prepare.log', 'prepare', '--recipe', path, '--output', root/name)
            recipes[name] = path
        if not reused:
            cli('control-run.log', 'run', '--resume', '--output', root/'control', timeout=600)
        records.summary(root/'control')
        control_evidence = observe(root/'control', 'f1', time.time())
        assert control_evidence["train_feedback"] and all(
            f["answer"].strip() == "BANANA" for f in control_evidence["train_feedback"]
        )
        meta = dict(metric='f1', direction='maximize', interval=1, stall_seconds=600,
            plateau_rounds=1, observe_rounds=2, queued_seconds=400,
            allow={'orchestrator.operators.optimize.config.repair': dict(group='prompt', type='prompt', max_chars=300)},
            diagnosis=dict(timeout=170, token_limit=4096, worker=worker))
        meta_path=root/'meta.yaml'
        meta_path.write_text(yaml.safe_dump(meta))
        with (root/'monitor-cli.log').open('w') as monitor_log, (root/'experiment-run.log').open('w') as run_log:
            monitor=subprocess.Popen([sys.executable,'-m','corsi','meta-agent','monitor','--output',str(root/'experiment'),
                '--workspace',str(root/'monitor'),'--config',str(meta_path)],stdout=monitor_log,stderr=subprocess.STDOUT)
            processes.append(monitor)
            deadline=time.monotonic()+30
            while not list((root/'monitor').glob('event-*.json')):
                assert monitor.poll() is None and time.monotonic()<deadline
                time.sleep(.2)
            run=subprocess.Popen([sys.executable,'-m','corsi','run','--resume','--output',str(root/'experiment')],
                stdout=run_log,stderr=subprocess.STDOUT)
            processes.append(run)
            deadline=time.monotonic()+1000
            while True:
                events=[json.loads(p.read_bytes()) for p in sorted((root/'monitor').glob('event-*.json'))]
                if any(e['kind']=='improved' for e in events):
                    break
                bad = [
                    e
                    for e in events
                    if e["kind"] in {"diagnosis_failed", "repair_blocked", "terminal", "terminal_diagnosis_failed"}
                ]
                assert not bad, [(e['kind'],e['data']) for e in bad][-2:]
                assert monitor.poll() is None and run.poll() is None and time.monotonic()<deadline
                time.sleep(.5)
            monitor.send_signal(signal.SIGINT)
            monitor.wait(timeout=30)
            assert run.wait(timeout=400)==0
        status=hotfix.inspect(root/'experiment')
        observation=observe(root/'experiment','f1',time.time())
        assert len(status['revisions'])==1 and len(ledger['meta'])==1
        assert observation['scores'][-1]['score']>control_evidence['scores'][-1]['score']
        source_prompt=observation['prompt']['content']
        assert source_prompt != initial
        proposal=next(e['data']['proposal'] for e in events if e['kind']=='proposal')
        summary=dict(outcome='passed',model=model,mode='live_real_model_no_replay',
            control_scores=control_evidence['scores'],experiment_scores=observation['scores'],
            initial_prompt=initial,final_prompt=source_prompt,proposal=proposal,
            hotfix_revisions=len(status['revisions']),meta_calls=len(ledger['meta']),target_calls=len(ledger['target']),
            diagnostic_input_splits=['train'],seed=42,counts=dict(train=2,val=4,test=1),test_evaluated=False,
            monitor_outcome=next(e['data'] for e in events if e['kind']=='improved'))
        (root/'result.json').write_text(json.dumps(summary,indent=2,ensure_ascii=False))
        print(json.dumps(summary,ensure_ascii=False),flush=True)
        result=0
    except BaseException:
        traceback.print_exc()
    finally:
        for process in reversed(processes):
            if process.poll() is None:
                process.send_signal(signal.SIGINT)
                process.wait(timeout=45)
        server.shutdown()
        server.server_close()
        shutil.copytree(root,'/evidence',dirs_exist_ok=True)
    return result


if __name__=='__main__':
    raise SystemExit(main())
