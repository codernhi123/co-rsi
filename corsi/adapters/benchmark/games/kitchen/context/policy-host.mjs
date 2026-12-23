// A policy gets JSON text only. Node permissions additionally deny filesystem,
// networking, subprocesses and workers; vm alone is not an OS sandbox.
import vm from 'node:vm';
import readline from 'node:readline';


const context = vm.createContext(Object.create(null), {
  codeGeneration: { strings: false, wasm: false }, microtaskMode: 'afterEvaluate',
});
const decision = new vm.Script(`
  __response = JSON.stringify(__gameAct(JSON.parse(__input), JSON.parse(__space)));
  if (typeof __response !== 'string' || __response.length > 65536)
    throw new Error('Invalid response size');
  __response;
`);
let initialized = false;
let usedMs = 0;
let assignInput;
const lines = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });
for await (const line of lines) {
  let result;
  try {
    const request = JSON.parse(line);
    if (!initialized) {
      if (typeof request.source !== 'string' || Buffer.byteLength(request.source) > 4194304)
        throw new Error('Invalid source');
      const seed = request.seed >>> 0;
      new vm.Script(`
        let __rng = ${seed};
        Math.random = () => {
          __rng = (Math.imul(1664525, __rng) + 1013904223) >>> 0;
          return __rng / 4294967296;
        };
        Object.defineProperty(globalThis, 'Date', {value: undefined});
        Object.defineProperty(globalThis, 'console', {value: undefined});
        let __input, __response, __space;
      `).runInContext(context, {timeout: 200});
      // Host-only fixed code assigns a primitive to the existing lexical slot.
      // No host object/function is exposed and no policy setter can intercept it.
      assignInput = vm.compileFunction('__input = value;', ['value'], {parsingContext: context});
      const start = (process.cpuUsage().user + process.cpuUsage().system) / 1000;
      const policy = new vm.SourceTextModule(request.source + '\n;if(typeof act !== "function") throw new Error("Missing act"); globalThis.__gameAct = act;', {context});
      await policy.link(() => { throw new Error('Policy imports are unavailable'); });
      await policy.evaluate({timeout: 2000});
      new vm.Script(`__space = ${JSON.stringify(JSON.stringify(request.action_space || {type:'structured',commands:['go','turn','aim','fire','wait','skill','bomb']}))};`)
        .runInContext(context, {timeout: 200});
      usedMs += (process.cpuUsage().user + process.cpuUsage().system) / 1000 - start;
      initialized = true;
      result = {ready: true};
    } else {
      if (usedMs >= 43000) throw new Error('Seat budget exhausted');
      assignInput(JSON.stringify(request.observation));
      const start = (process.cpuUsage().user + process.cpuUsage().system) / 1000;
      const output = decision.runInContext(context, {timeout: 200});
      usedMs += (process.cpuUsage().user + process.cpuUsage().system) / 1000 - start;
      if (usedMs > 43000 || Buffer.byteLength(output) > 65536)
        throw new Error('Seat budget or response exceeded');
      const action = JSON.parse(output);
      if (action === null || typeof action !== 'object' || Array.isArray(action))
        throw new Error('Expected action object');
      result = {action: Object.hasOwn(action, 'action') ? action.action : action};
    }
  } catch (error) {
    result = {error: error?.code === 'ERR_SCRIPT_EXECUTION_TIMEOUT' ? 'policy_timeout' : 'policy_error'};
  }
  process.stdout.write(JSON.stringify({...result, used_ms: usedMs}) + '\n');
  if (result.error) break;
}
