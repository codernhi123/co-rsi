// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
// Task harness code receives JSON only, without imports, process, filesystem or timers.
import vm from 'node:vm';
import {readFileSync} from 'node:fs';
const req = JSON.parse(readFileSync(0, 'utf8'));
const context = vm.createContext({}, {codeGeneration: {strings: false, wasm: false}});
const source = new vm.SourceTextModule(req.source, {context});
await source.link(() => {throw new Error('Imports are disabled');});
await source.evaluate({timeout: 100});
context.payload = JSON.stringify(req.input);
context.fn = source.namespace[req.method];
if (typeof context.fn !== 'function') throw new Error('Missing harness export');
const out = vm.runInContext('JSON.stringify(fn(JSON.parse(payload)))', context, {timeout: 100});
if (typeof out !== 'string' || out.length > 131072) throw new Error('Invalid harness output');
process.stdout.write(out);
