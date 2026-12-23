// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import vm from 'node:vm';

// Only exchange JSON text and integer results across this context boundary.
const context = vm.createContext({}, {
  codeGeneration: { strings: false, wasm: false },
  microtaskMode: 'afterEvaluate',
});
const runDecision = new vm.Script(`
  {
    const input = JSON.parse(__input);
    let index;
    try {
      const reply = __act ? __act(input.snapshot, {type:'discrete', actions:input.actions}) : __decide(input.snapshot, input.actions);
      index = __act ? reply?.action?.index : reply;
    } catch {
      index = 'policy_error';
    }
    index === 'policy_error' || (typeof index === 'number' && Number.isSafeInteger(index))
      ? index : null;
  }
`);
new vm.Script(`
  {
    Object.defineProperties(globalThis, {
      __input: { value: undefined, writable: true, configurable: false },
      __act: { value: undefined, writable: true, configurable: false },
      __decide: { value: undefined, writable: true, configurable: false },
    });
    let seed = 0x13d2bb42;
    Math.random = () => {
      seed = (Math.imul(1664525, seed) + 1013904223) >>> 0;
      return seed / 0x100000000;
    };
  }
`).runInContext(context);

process.on('disconnect', () => process.exit(0));
process.on('message', async ({ source, input, timeout }) => {
  try {
    if (source !== undefined) {
      const policy = new vm.SourceTextModule(source, { context });
      await policy.link(() => { throw new Error('Policy imports are unavailable'); });
      await policy.evaluate({ timeout });
      if (typeof policy.namespace.act !== 'function' && typeof policy.namespace.decide !== 'function') {
        process.send({ error: 'missing_entry' });
        return;
      }
      context.__act = policy.namespace.act;
      context.__decide = policy.namespace.decide;
      process.send({ ready: true });
      return;
    }
    context.__input = input;
    const index = runDecision.runInContext(context, { timeout });
    if (index === 'policy_error') process.send({ error: 'policy_error' });
    else process.send({ index: Number.isSafeInteger(index) ? index : null });
  } catch {
    process.send({ error: source !== undefined ? 'initialization_error' : 'policy_timeout' });
  }
});
