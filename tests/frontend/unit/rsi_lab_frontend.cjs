// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
/* Behavioral tests run the shipped script in a minimal DOM, without a browser. */
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

function app({ blockedStorage = false, hostRoot, missingBridge = false } = {}) {
  const elements = new Map();
  function element(id) {
    if (!elements.has(id))
      elements.set(id, {
        value: "",
        innerHTML: "",
        textContent: "",
        hidden: false,
        dataset: {},
        classList: { add() {}, remove() {}, toggle() {} },
        listeners: new Map(),
        addEventListener(name, fn) {
          this.listeners.set(name, fn);
        },
        querySelectorAll() {
          return [];
        },
        setAttribute(name, value) {
          this[name] = value;
        },
        removeAttribute(name) {
          delete this[name];
        },
        replaceChildren(...options) {
          this.options = options;
        },
        options: [],
        add(option) {
          option.index = this.options.length;
          this.options.push(option);
        },
        remove(index) {
          this.options.splice(index, 1);
          this.options.forEach((opt, idx) => {
            opt.index = idx;
          });
        },
        appendChild(child) {
          (this.options ??= []).push(child);
        },
      });
    return elements.get(id);
  }
  const sandbox = {
    __RSI_LAB_TEST__: true,
    document: {
      getElementById: element,
      documentElement: { dataset: {} },
      createElement: () => ({
        options: [],
        appendChild(child) {
          this.options.push(child);
        },
      }),
      querySelector: () => null,
      querySelectorAll: () => [],
      addEventListener() {},
      body: { classList: { remove() {} } },
    },
    window: {
      addEventListener() {},
      rsiLabHost: { defaultRoot: () => new Promise(() => {}), capabilities: { assistant: true } },
    },
    localStorage: { getItem: () => null },
    location: { search: "", hash: "#/new" },
    Option: function Option(text, value) {
      this.text = text;
      this.value = value;
    },
    URLSearchParams,
    URL,
    Intl,
    setTimeout,
    clearTimeout,
    performance,
    requestAnimationFrame() {},
    console,
  };
  if (blockedStorage)
    Object.defineProperty(sandbox, "localStorage", {
      get() {
        throw new Error("The document is sandboxed and lacks the allow-same-origin flag");
      },
    });
  if (hostRoot) sandbox.window.rsiLabHost.defaultRoot = async () => hostRoot;
  if (missingBridge) {
    delete sandbox.window.rsiLabHost;
    sandbox.location.hash = "#/agent";
    sandbox.document.head = {
      appendChild(script) {
        script.onerror();
      },
    };
  }
  const context = vm.createContext(sandbox);
  vm.runInContext(fs.readFileSync(path.join(__dirname, "../../../corsi/lab/static/app.js"), "utf8"), context);
  vm.runInContext(
    `function showSummaries(board) {
    state.overview = {total:board.length, board};
    state.runs = board.map(({name,status}) => ({name,status}));
    renderRuns();
  }`,
    context,
  );

  return { element, run: (source) => vm.runInContext(source, context) };
}

test("missing host adapter leaves a persistent retry action on the original Agent URL", async () => {
  const { run, element } = app({ missingBridge: true });
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(run("assistantEnabled()"), false);
  assert.equal(element("startupError").hidden, false);
  assert.match(element("startupErrorMessage").textContent, /host-bridge/);
  run("location.reload = () => { location.retried = location.hash; }");
  element("startupRetry").listeners.get("click")();
  assert.equal(run("location.retried"), "#/agent");
});

test("standalone startup retries transient metadata failures once and preserves real capabilities", async () => {
  const source = fs.readFileSync(path.join(__dirname, "../../../corsi/lab/static/standalone-bridge.js"), "utf8");
  for (const mode of ["network", "server", "offline"]) {
    let requests = 0;
    const window = {
      fetch: async (url) => {
        assert.equal(url, "/api/meta");
        requests++;
        if (mode === "offline" || (mode === "network" && requests === 1)) throw new TypeError("Failed to fetch");
        if (requests === 1) return { status: 503, ok: false };
        return {
          ok: true,
          status: 200,
          json: async () => ({ success: true, default_root: "/lab", capabilities: { assistant: false } }),
        };
      },
    };
    vm.runInNewContext(source, {
      window,
      document: { getElementById: () => null },
      AbortController,
      clearTimeout,
      setTimeout: (fn, ms) => (ms === 400 ? fn() : setTimeout(fn, ms)),
    });
    if (mode === "offline") await assert.rejects(window.rsiLabHost.defaultRoot(), /无法读取 Lab/);
    else {
      assert.equal(await window.rsiLabHost.defaultRoot(), "/lab");
      assert.equal(window.rsiLabHost.capabilities.assistant, false);
    }
    assert.equal(requests, 2);
  }
});

test("unified default route opens Agent Home without hijacking manual or saved Lab routes", () => {
  const { run } = app();
  run(`location.hash = ''; window.rsiLabHost.capabilities = {assistant:true}`);
  assert.equal(run("currentRoute().page"), "agent");
  run(`window.rsiLabHost.runtime = 'standalone'`);
  assert.equal(run("currentRoute().page"), "agent");
  for (const [hash, page] of [
    ["#/", "runs"],
    ["#/lab", "runs"],
    ["#/new", "new"],
    ["#/runs/run-1", "detail"],
    ["#/runs", "runs"],
    ["#/compare?run=a&run=b", "compare"],
  ]) {
    assert.equal(run(`location.hash = '${hash}'; currentRoute().page`), page);
  }
  assert.equal(run(`location.hash = '#/agent/' + 'a'.repeat(32); currentRoute().jobId`), "a".repeat(32));
  run("window.rsiLabHost.capabilities.assistant = false");
  assert.equal(run("currentRoute().page"), "runs");
  assert.equal(run(`location.hash = ''; currentRoute().page`), "runs");
});

test("the home button respects unsaved settings and works without the assistant", () => {
  const { run } = app();
  run(`
    location.hash = "#/settings";
    state.modelEditor = { isDirty: () => true };
    window.confirm = () => false;
    const clickHome = $("homeButton").listeners.get("click");
    clickHome();
  `);
  assert.equal(run("location.hash"), "#/settings");
  assert.ok(run("state.modelEditor"));
  run("state.modelEditor = null; window.rsiLabHost.capabilities.assistant = false; clickHome()");
  assert.equal(run("location.hash"), "#/runs");
});

function agent() {
  const { run } = app({ blockedStorage: true });
  run(fs.readFileSync(path.join(__dirname, "../../../corsi/lab/static/assistant-store.js"), "utf8"));
  run(fs.readFileSync(path.join(__dirname, "../../../corsi/lab/static/agent.js"), "utf8"));
  run(`
    state.root = '/project'; state.catalog = {experiments:[
      {path:'artifact:cannbench', benchmark:'cannbench', optimization_objects:['artifact'],
        preflight:{docker:true,missing_images:[],missing_environment:[]}},
    ]};
    document.documentElement = {dataset:{theme:'light'}};
    location.hash = '#/agent';
    window.createAgentView = (host, callback) => {
      act = callback;
      return {
        render(value) { host.paused = false; model = value; },
        suspend() { host.paused = true; },
        destroy() { host.destroyed = true; },
      };
    };
    history = { replaceState(a,b,url) { location.hash = url; }, pushState(a,b,url) { location.hash = url; } };
    requests = [];
    review = {id:'a'.repeat(32), status:'review', revision:1, can_revise:true, preview:'name: sample'};
    const cardFor = action => ({thread_id: review.id, proposal_id: action + '-id', status:'pending',
      action:'run_'+action, config_sha256:'a'.repeat(64), revision:1});
    review.action_proposal = cardFor('start');
    started = {...review, status:'started', run_name:'run-1', can_revise:false, action_proposal:null};
    detail = { name:'run-1', status:'running', phase:{attempts_started:2, max_attempts:3, label:'验证'},
      calls:[{stage:'gate',status:'running'}], config:{operators:{gate:'test.Gate'}},
      usage:{summary:{tokens:1000,complete:false}} };
    post = async (path, body) => {
      requests.push({path,body});
      if (body.action === 'plan') {
        started.revision = (body.revision || 0)+1;
        return {...review,revision:started.revision};
      }
      if (path === '/api/assistant/proposals') {
        started = {...started, action_proposal:cardFor(body.action)};
        return started;
      }
      started = {...started, action_proposal:null};
      return started;
    };
    api = async path => path.startsWith('/api/bootstrap?') ? state.catalog : path.startsWith('/api/run?') ? detail : started;
    window.rsiAgent.enter(state.root, '', true);
  `);
  return run;
}

const settle = () => new Promise((resolve) => setImmediate(resolve));

test("returning from runs keeps the Agent host and shows it without a page fade", async (t) => {
  const run = agent();
  t.after(() => run("window.rsiAgent.leave()"));
  run(`
    const panel = $('agentPage');
    const originalHost = panel.options[0];
    let fades = 0;
    panel.id = 'agentPage';
    panel.animate = () => { fades++; };
    document.body.classList.contains = () => false;
    window.matchMedia = () => ({ matches: false });
    window.scrollTo = () => {};
    document.querySelector = selector => selector === '[data-page="agent"]' ? panel : $('runsPage');
    document.querySelectorAll = selector => selector === '[data-page]' ? [panel, $('runsPage')] : [];
    state.runsScope = '0';
    state.runsLoading = state.overviewLoading = Promise.resolve();
    act('draft', '保留我的需求');
  `);
  for (let i = 0; i < 3; i++) {
    await run("location.hash = '#/runs'; showRoute()");
    assert.equal(run("panel.hidden"), true);
    assert.equal(run("originalHost.paused"), true);
    await run("location.hash = '#/agent'; showRoute()");
    assert.equal(run("panel.hidden"), false);
    assert.equal(run("panel.options[0] === originalHost"), true);
    assert.equal(run("originalHost.paused"), false);
    assert.equal(run("model.draft"), "保留我的需求");
    assert.equal(run("fades"), 0);
  }
  run("window.rsiAgent.leave(); state.root = '/other'; window.rsiAgent.enter(state.root, '', true)");
  assert.equal(run("originalHost.destroyed"), true);
  assert.equal(run("panel.options[0] === originalHost"), false);
  assert.equal(run("model.draft"), "");
});

test("Harness management deep link and manual experiment choices use per-role registrations", () => {
  const { run, element } = app();
  assert.equal(run(`location.hash='#/settings/harness'; currentRoute().tab`), "harness");
  run(`state.harnesses = {revision:'one',items:[
    {id:'liteagent',connected:true,ready:['planner','target','worker']},
    {id:'jiuwenswarm',connected:true,ready:['planner']},
    {id:'codex',connected:false,ready:['planner','target','worker']}
  ]}; renderAgentBackends()`);
  assert.doesNotMatch(element("agentBackend").innerHTML, /codex|workswarm/);
  assert.equal(run(`templateAvailable({backend:'jiuwenswarm'})`), false);
  assert.equal(run(`templateAvailable({backend:'liteagent',worker_backend:'codex'})`), false);
  assert.equal(run(`templateAvailable({backend:'liteagent',worker_backend:'codex',frozen_only:true})`), true);
  assert.equal(run(`state.harnesses.items[1].ready.push('target'); templateAvailable({backend:'jiuwenswarm'})`), true);
  assert.equal(run(`templateAvailable({path:'artifact:cannbench'})`), true);
});

test("an installed but disconnected planner cannot be selected until connected", async (t) => {
  const run = agent();
  t.after(() => run("window.rsiAgent.leave()"));
  run(`window.rsiLabHost.capabilities = {planners:{default:'liteagent',runtimes:[
    {id:'liteagent',available:true},{id:'jiuwenswarm',available:true}
  ]}};
  state.harnesses = {revision:'one',items:[
    {id:'liteagent',label:'LiteAgent',connected:true,ready:['planner']},
    {id:'jiuwenswarm',label:'JiuwenSwarm',connected:false,ready:['planner']}
  ]}; act('new'); act('runtime','jiuwenswarm')`);
  assert.equal(run(`model.runtime`), "liteagent");
  assert.equal(run(`model.runtimes.some(row=>row.id==='jiuwenswarm')`), false);
  run(`state.harnesses = {revision:'two',items:state.harnesses.items.map(row=>({...row,connected:true}))};
    window.rsiAgent.enter(state.root,'',true); act('runtime','jiuwenswarm'); act('send','帮我规划一轮')`);
  await settle();
  assert.equal(run("requests[0].body.planner_runtime"), "jiuwenswarm");
});

test("a harness-only change refreshes the automatic planner but respects an explicit choice", async (t) => {
  const run = agent();
  t.after(() => run("window.rsiAgent.leave()"));
  run(`
    const lite = {id:'liteagent',connected:true,ready:['planner']};
    const swarm = {id:'jiuwenswarm',connected:true,ready:['planner']};
    state.modelConfig = {roles:{}};
    function reconnect(items, backend) {
      window.rsiAgent.leave(true);
      state.harnesses = {items};
      window.rsiLabHost.capabilities.planners = {default:backend};
      window.rsiAgent.enter(state.root, '', true);
    }
    reconnect([lite], 'liteagent');
    act('draft', '保留草稿');
    reconnect([lite,swarm], 'jiuwenswarm');
  `);
  assert.equal(run("model.runtime"), "jiuwenswarm");
  assert.equal(run("model.draft"), "保留草稿");
  assert.equal(run("reconnect([lite], 'liteagent'); model.runtime"), "liteagent");
  run("reconnect([lite,swarm], 'jiuwenswarm'); act('send','规划一轮')");
  await settle();
  assert.equal(run("requests[0].body.planner_runtime"), "jiuwenswarm");
  run("act('new'); act('runtime','liteagent'); reconnect([lite,swarm], 'jiuwenswarm')");
  assert.equal(run("model.runtime"), "liteagent");
});

test("adding a Target preserves the prompt and planner; SDK alone does not authorize a Target", async (t) => {
  const run = agent();
  t.after(() => run("window.rsiAgent.leave()"));
  run(`state.harnesses = {revision:'1',items:[
    {id:'liteagent',connected:true,ready:['planner','target','worker']},
    {id:'jiuwenswarm',label:'JiuwenSwarm',connected:false,ready:['planner']}
  ]}; act('new'); act('send','优化 JiuwenSwarm 的 Harness，用 SearchQA 跑一轮')`);
  assert.equal(run("requests.length"), 0);
  assert.equal(run("model.pendingContinue.role"), "target");
  run(`act('connect-harness'); window.rsiAgent.leave(true);
    state.harnesses = {revision:'2',items:state.harnesses.items.map(r=>({...r,connected:true}))};
    location.hash='#/agent'; window.rsiAgent.enter(state.root,'',true)`);
  assert.equal(run("model.pendingContinue.connected"), false);
  run(`state.harnesses.items[1].ready.push('target'); state.harnesses={...state.harnesses,revision:'3'};
    window.rsiAgent.enter(state.root,'',true)`);
  assert.equal(run("model.pendingContinue.connected"), true);
  assert.equal(run("requests.length"), 0);
  run(`act('continue-pending')`);
  await settle();
  assert.equal(run("requests.length"), 1);
  assert.equal(run("requests[0].body.planner_runtime"), "liteagent");
  assert.equal(run("requests[0].body.prompt"), "优化 JiuwenSwarm 的 Harness，用 SearchQA 跑一轮");
});

test("standalone selects a planner once, restores events and keeps model overrides out of revisions", async (t) => {
  const run = agent();
  t.after(() => run("window.rsiAgent.leave()"));
  run(`window.rsiLabHost = {capabilities:{planners:{default:'liteagent',runtimes:[
    {id:'liteagent',available:true},{id:'jiuwenswarm',available:true},{id:'codex',available:false}
  ]}}}; state.settings = {model:'experiment'}; act('new')`);
  assert.equal(run("model.runtime"), "liteagent");
  assert.equal(run("model.defaultModel"), "experiment");
  assert.equal(run(`act('runtime','codex'); model.runtime`), "liteagent");
  run(`review.events=['读取技能 · corsi-experiment']; act('runtime','jiuwenswarm');
    act('model',' planner-only '); act('send','规划实验')`);
  await settle();
  assert.equal(run("requests[0].body.planner_runtime"), "jiuwenswarm");
  assert.equal(run("requests[0].body.planner_model"), "planner-only");
  assert.equal(run("model.runtimeLocked"), true);
  assert.equal(run("model.events[0]"), "读取技能 · corsi-experiment");
  run(`act('runtime','liteagent'); act('model','replacement'); act('send','改为两轮')`);
  await settle();
  assert.equal(run("model.runtime"), "jiuwenswarm");
  assert.equal(run("model.plannerModel"), "planner-only");
  assert.equal(run(`'planner_runtime' in requests[1].body || 'planner_model' in requests[1].body`), false);
  assert.equal(run(`act('settings'); location.hash`), "#/settings");
});

test("an idle conversation hands off without changing thread or losing the proposal", async (t) => {
  const run = agent();
  t.after(() => run("window.rsiAgent.leave()"));
  run(`window.rsiLabHost = {capabilities:{planners:{default:'liteagent',runtimes:[
    {id:'liteagent',available:true},{id:'jiuwenswarm',available:true}
  ]}}};
  started = {...review,can_switch:true,planner_runtime:"liteagent",history:[{role:"user",text:"规划实验"},
    {role:"assistant",text:"已提交"}]};
  post = async(path,body) => {
    requests.push({path,body});
    return {...started,revision:2,planner_runtime:body.planner_runtime,
      history:[...started.history,{role:"harness_switched",text:"已切换助手"}]};
  };
  window.rsiAgent.enter(state.root, started.id, true)`);
  await settle();
  assert.equal(run("model.runtimeLocked"), false);
  run(`act('runtime','jiuwenswarm')`);
  await settle();
  assert.equal(run("requests[0].path"), "/api/assistant/switch");
  assert.equal(run("requests[0].body.id"), "a".repeat(32));
  assert.equal(run("model.runtime"), "jiuwenswarm");
  assert.equal(run("model.messages.at(-1).role"), "harness_switched");
  assert.equal(run("model.proposal.proposal_id"), "start-id");
});

test("planner and experiment role overrides travel separately and require a new review", async (t) => {
  const run = agent();
  t.after(() => run("window.rsiAgent.leave()"));
  run(`window.rsiLabHost = {capabilities:{planners:{default:'liteagent',runtimes:[{id:'liteagent',available:true}]}}};
    state.modelConfig = {profiles:[{id:'main',model:'base'},{id:'aux',model:'other'}],default_id:'main',
      roles:{planner:{backend:'liteagent',profile:'main'}}};
    act('new'); act('planner-profile','aux'); act('send','试验')`);
  await settle();
  assert.equal(run("requests[0].body.planner_profile"), "aux");
  run(`post = async (path,body) => {requests.push({path,body}); return {...review,revision:2,
      action_proposal:{...cardFor('start'),proposal_id:'revised-id'}}};
    act('role',{role:'worker',backend:'liteagent',profile:'main'})`);
  await settle();
  assert.equal(run("requests[1].body.revision"), 1);
  assert.equal(run("requests[1].body.profile"), "main");
  assert.equal(run(`'planner_profile' in requests[1].body`), false);
  run(`act('start')`);
  await settle();
  assert.equal(run("requests[2].path"), "/api/assistant/proposals/revised-id/approve");
});

test("standalone streams steps, reasoning and reply into an inline live message without exposing raw JSON fences", async (t) => {
  const run = agent();
  t.after(() => run("window.rsiAgent.leave()"));
  run(`
    class MockEventSource {
      constructor(url) {
        this.url = url;
        this.listeners = new Map();
        this.closed = false;
        MockEventSource.instances.push(this);
      }
      addEventListener(name, fn) { this.listeners.set(name, fn); }
      emit(name, payload) {
        const fn = this.listeners.get(name);
        if (fn) fn({ data: JSON.stringify(payload) });
      }
      close() { this.closed = true; }
    }
    MockEventSource.instances = [];
    EventSource = MockEventSource;
    window.rsiLabHost = {
      runtime: 'standalone',
      capabilities: { planners: { default: 'liteagent', runtimes: [{ id: 'liteagent', available: true }] } },
    };
    post = async (path, body) => {
      requests.push({ path, body });
      return { id: 'a'.repeat(32), status: 'planning', revision: 1, events: ['加载技能 · corsi-experiment'] };
    };
    act('new');
    act('send', '流式规划 SearchQA');
  `);
  await settle();
  assert.equal(run("MockEventSource.instances.length"), 1);
  assert.equal(run("model.messages.at(-1).streaming"), true);
  run(`MockEventSource.instances[0].emit('state', {
    id: 'a'.repeat(32),
    status: 'planning',
    revision: 1,
    steps: [
      { id: 'skill-1', kind: 'skill', label: '加载技能 · corsi-experiment', status: 'done' },
      { id: 'runtime-1', kind: 'model', label: '初始化 LiteAgent 运行时', status: 'running' }
    ],
    stream: { reasoning: '', text: '' }
  })`);
  assert.equal(run("model.messages.at(-1).statusHint"), "");
  run(`MockEventSource.instances[0].emit('state', {
    id: 'a'.repeat(32),
    status: 'planning',
    revision: 1,
    steps: [
      { id: 'skill-1', kind: 'skill', label: '读取技能 · corsi-adapter', status: 'done' },
      { id: 'model-1', kind: 'model', label: 'LiteAgent · 第 1 次模型调用', status: 'running' }
    ],
    stream: {
      seq: 5,
      reasoning: '先确认模板参数。',
      text: '我将选用 SearchQA 模板。\\n\`\`\`json\\n{"base":"examples/search.yaml"}'
    }
  })`);
  assert.equal(run("model.messages.at(-1).streaming"), true);
  assert.equal(run("model.messages.at(-1).text"), "我将选用 SearchQA 模板。");
  assert.equal(run("model.messages.at(-1).reasoning"), "先确认模板参数。");
  assert.equal(run("model.messages.at(-1).statusHint"), "正在整理实验配置…");
  assert.equal(run("model.messages.at(-1).steps.length"), 2);

  run(`const broadcast = (revision, seq, text, messages) => window.rsiAssistantStore.commitJob(
    state.root, {id:'a'.repeat(32), revision, status:'planning', stream:{seq,text}}, 'bee', {messages}
  );
  const oldMessages = [{role:'user', text:'更早的需求'}];
  broadcast(1, 3, '旧快照', oldMessages);
  broadcast(1, 2, '旧轮询');
  MockEventSource.instances[0].emit('state', {
    id:'a'.repeat(32), status:'planning', revision:1, stream:{seq:4, text:'延迟的事件'}
  })`);
  assert.equal(run("model.messages.at(-1).text"), "我将选用 SearchQA 模板。");
  assert.equal(
    run("window.rsiAssistantStore.getConversation(state.root, 'a'.repeat(32)).at(-1).text"),
    "我将选用 SearchQA 模板。",
  );
  run("broadcast(1, 6, '最新片段', oldMessages)");
  assert.equal(run("model.messages.at(-1).text"), "最新片段");
  assert.equal(run("model.messages.at(-2).text"), "流式规划 SearchQA");

  run(`MockEventSource.instances[0].emit('done', {
    id: 'a'.repeat(32),
    status: 'review',
    revision: 1,
    can_revise: true,
    preview: 'name: sample',
    reply: '我将选用 SearchQA 模板运行 2 轮。',
    steps: [
      { id: 'skill-1', kind: 'skill', label: '读取技能 · corsi-adapter', status: 'done' },
      { id: 'model-1', kind: 'model', label: 'LiteAgent · 第 1 次模型调用', status: 'running' }
    ],
    stream: { reasoning: '先确认模板参数。', text: '我将选用 SearchQA 模板运行 2 轮。' }
  })`);
  assert.equal(run("MockEventSource.instances[0].closed"), true);
  run("broadcast(1, 7, '迟到的规划状态', oldMessages)");
  assert.equal(run("model.messages.at(-1).streaming"), false);
  assert.equal(run("model.messages.at(-1).text"), "我将选用 SearchQA 模板运行 2 轮。");
  assert.equal(run("model.messages.at(-1).steps[1].status"), "done");
  run("broadcast(2, 1, '第二次规划'); broadcast(1, 9, '第一版的旧数据', oldMessages)");
  assert.equal(run("model.messages.at(-1).text"), "第二次规划");
  assert.equal(run("model.messages.at(-1).statusHint"), "");
});

test("a missing case does not silently start a different experiment or invoke the planner", async (t) => {
  const run = agent();
  t.after(() => run("window.rsiAgent.leave()"));
  run(`act('case', 'missing:bfcl')`);
  await settle();
  assert.equal(run("model.caseChecks.length"), 1);
  assert.equal(run("model.guide"), undefined);
  assert.equal(run("model.home"), true);
  assert.equal(run("requests.length"), 0);
});

test("Agent revises by version, requires a click, suppresses duplicate starts and returns from Lab", async (t) => {
  const run = agent();
  t.after(() => run("window.rsiAgent.leave()"));
  run(`act('case', 'artifact:cannbench')`);
  await settle();
  assert.equal(run("model.guide.ready"), true);
  assert.equal(run("requests.length"), 0);
  run(`act('case-plan')`);
  await settle();
  assert.match(run("requests[0].body.prompt"), /CANNBench/);
  assert.equal(run("requests[0].body.template_path"), "artifact:cannbench");
  assert.equal(run("model.preview"), "name: sample");
  run(`act('send', '只运行一轮')`);
  await settle();
  assert.equal(run("requests[1].body.revision"), 1);
  assert.equal(run("requests[1].body.id"), "a".repeat(32));
  run(`act('send', '开始演进')`);
  assert.equal(run("requests.length"), 2);
  run(`act('start'); act('start')`);
  await settle();
  assert.equal(run("requests.length"), 3);
  assert.equal(run("requests[2].path"), "/api/assistant/proposals/start-id/approve");
  assert.equal(run("'confirm' in requests[2].body"), false);
  assert.equal(run("model.stage"), "验证");
  assert.equal(run("model.stages.length"), 1);
  assert.equal(run("model.stages[0].tone"), "active");
  assert.equal(run("model.metrics[1].label"), "已知 Token");
  assert.equal(run(`act('lab'); location.hash`), "#/runs/run-1");
  run(`window.rsiAgent.leave(); location.hash='#/agent'; window.rsiAgent.enter(state.root, '', true)`);
  await settle();
  assert.equal(run("model.runName"), "run-1");
  assert.equal(run("location.hash"), "#/agent/" + "a".repeat(32));
  assert.ok(run(`model.messages.some(item => item.text === '只运行一轮')`));
});

test("an uncertain start must be reconciled before another confirmation", async (t) => {
  const run = agent();
  t.after(() => run("window.rsiAgent.leave()"));
  run(`act('send','规划实验')`);
  await settle();
  assert.equal(run("model.canStart"), true);
  run(`post = async () => { requests.push('start'); throw Error('offline'); }; act('start')`);
  await settle();
  assert.equal(run("model.canStart"), false);
  run(`act('start'); act('refresh')`);
  await settle();
  assert.equal(run("requests.length"), 2);
  assert.equal(run("model.runName"), "run-1");
  assert.equal(run("model.canStart"), false);
});

test("a branch uses its own run in Agent, including refresh, controls and the link back to details", async (t) => {
  const run = agent();
  t.after(() => run("window.rsiAgent.leave()"));
  run(`window.rsiAgent.enter(state.root, started.id, true)`);
  await settle();
  run(`window.rsiAgent.leave();
    const branchName = "assistant-parent-r1-new";
    location.hash = agentRouteForRun(branchName);
    const reads = [];
    detail = {...detail, name:branchName, experiment_uid:"branch-generation"};
    started = {...started, run_name:branchName, experiment_uid:detail.experiment_uid, control_only:true};
    api = async path => {reads.push(path); return detail};
    window.rsiAgent.enter(state.root, currentRoute().jobId, true, currentRoute().runName)`);
  await settle();
  assert.equal(run("model.runName"), "assistant-parent-r1-new");
  assert.equal(run("model.home"), false);
  assert.equal(run("location.hash"), "#/agent/run/assistant-parent-r1-new");
  assert.equal(run("model.canStop"), true);
  run("act('stop')");
  await settle();
  assert.equal(run("requests[0].path"), "/api/assistant/proposals");
  assert.equal(run("requests[0].body.run_name"), "assistant-parent-r1-new");
  assert.equal(run("requests[0].body.experiment_uid"), "branch-generation");
  assert.equal(run("model.proposal.action"), "stop");
  run("detail={...detail,status:'stopped',resume_available:true};act('proposal',model.proposal)");
  await settle();
  run("act('resume')");
  await settle();
  assert.equal(run("requests[1].path"), "/api/assistant/proposals/stop-id/approve");
  assert.equal(run("requests[2].path"), "/api/assistant/proposals");
  assert.equal(run("requests[2].body.id"), "a".repeat(32));
  assert.equal(run("requests[2].body.action"), "resume");
  assert.equal(run("reads.every(url=>url.startsWith('/api/run?') && url.includes('name='+branchName))"), true);
  run("act('lab')");
  assert.equal(run("location.hash"), "#/runs/assistant-parent-r1-new");
  assert.equal(run("location.hash='#/agent/run/..%2Fother';currentRoute().page"), "runs");
});

test("a control-only conversation can choose a planner on its first question after reload", async (t) => {
  const run = agent();
  t.after(() => run("window.rsiAgent.leave()"));
  run(`state.harnesses = {items:[{id:'liteagent',connected:true,ready:['planner']}]};
    started = {...started,control_only:true,can_chat:true};
    window.rsiAgent.enter(state.root, started.id, true)`);
  await settle();
  assert.equal(run("model.runtimeLocked"), false);
  run(`act("model", "planner-test"); act("send", "结果如何？")`);
  await settle();
  assert.equal(run("requests[0].body.planner_runtime"), "liteagent");
  assert.equal(run("requests[0].body.planner_model"), "planner-test");
  assert.equal(run("requests[0].body.id"), "a".repeat(32));
});

test("reopening a detached conversation preserves the last answer and shows the archive notice", async (t) => {
  const run = agent();
  t.after(() => run("window.rsiAgent.leave()"));
  run(`started = {id:started.id, status:"archived", message:"原实验已移除", history:[
      {role:"user",text:"结果如何？"}, {role:"assistant",text:"最后一条答复"}
    ]};
    window.rsiAgent.enter(state.root, started.id, true)`);
  await settle();
  assert.equal(run("model.messages.map(row=>row.text).join('|')"), "结果如何？|最后一条答复|原实验已移除");
  assert.equal(run("model.canResume"), false);
});

test("an open conversation cannot follow a new experiment using the same name", async (t) => {
  const run = agent();
  t.after(() => run("window.rsiAgent.leave()"));
  run(`started.experiment_uid = "first";
    detail.calls = [{call_id:"c1", details_available:true}];
    const reads = [];
    api = async path => { reads.push(path); return path.startsWith('/api/run?') ? detail : started; };
    window.rsiAgent.enter(state.root, started.id, true)`);
  await settle();
  assert.match(run("reads.at(-1)"), /experiment_uid=first/);
  await run("act('record',{callId:'c1',part:'result',offset:0})");
  assert.match(run("reads.at(-1)"), /call-record.*experiment_uid=first/);
  await run(`api = async () => { throw Object.assign(new Error("原实验已移除"),{code:"EXPERIMENT_CHANGED"}); };
    act("monitor-refresh")`);
  assert.equal(run("model.runName"), "");
  assert.equal(run("model.canStop"), false);
  assert.match(run("model.messages.at(-1).text"), /原实验已移除/);
});

test("Agent opens a branch with its own benchmark and execution bindings without a planning session", async (t) => {
  const run = agent();
  t.after(() => run("window.rsiAgent.leave()"));
  run(`detail = {...detail,name:'branch',source_checkpoint:'round:1',config:{...detail.config,scenario:'SearchQA',method:'component',
    primary_metric:'correct',counts:{train:32,val:16,test:32},target:'liteagent',worker:'codex',
    scope:'5 条可编辑规则',backend:'liteagent'}};
    window.rsiAgent.enter(state.root, '', true, detail.name)`);
  await settle();
  assert.equal(run("model.summary.dataset"), "SearchQA");
  assert.equal(run("model.summary.target"), "liteagent");
  assert.equal(run("model.summary.worker"), "codex");
  assert.equal(run("model.summary.scope"), "5 条可编辑规则");
  assert.match(run("model.messages[0].text"), /round:1.*SearchQA.*liteagent.*codex.*5 条可编辑规则/);
  assert.equal(run('model.monitor.orbit.panels["评测基准"].intro'), "SearchQA");
  assert.equal(run('model.monitor.orbit.panels["评测基准"].fields[1][1]'), 16);
  assert.equal(run('model.monitor.orbit.panels["优化执行器"].fields[0][1]'), "codex");
  assert.equal(run('model.monitor.orbit.panels["修改范围"].fields[1][1]'), "5 条可编辑规则");
  assert.equal(run('model.monitor.orbit.panels["修改范围"].fields[2][1]'), "round:1");
  await run(`detail.config={scenario_label:'新场景'};act('monitor-refresh')`);
  assert.equal(run("model.summary.dataset"), "新场景");
  assert.equal(run("model.summary.worker"), undefined);
  assert.equal(run("requests.length"), 0);
});

test("Agent distinguishes a partial live API from missing archive data and updates the whole run on refresh", async (t) => {
  const run = agent();
  t.after(() => run("window.rsiAgent.leave()"));
  run(`detail.checkpoint_available=true;
    detail.config.scenario='SearchQA';
    detail.evaluation_progress=[{role:'parent_validation',split:'val',question_count:16,reported:true}];
    window.rsiAgent.enter(state.root,'',true,detail.name)`);
  await settle();
  assert.match(run("model.notice"), /实验结束后重启 Lab/);
  assert.equal(run('model.monitor.orbit.panels["评测基准"].fields[1].join()'), "最近验证题数,16");
  assert.equal(run("model.summary.worker"), undefined);
  await run(`detail.source_checkpoint='round:1';
    Object.assign(detail.config,{target:'one',worker:'two',scope:'scope',counts:{val:32}});
    act('monitor-refresh')`);
  assert.equal(run("model.notice"), "");
  assert.equal(run("model.summary.counts.val"), 32);
  assert.match(run("model.messages[0].text"), /round:1.*one.*two.*scope/);
});

test("Agent uses planned rounds and omits unknown or outdated limits", async (t) => {
  const run = agent();
  t.after(() => run("window.rsiAgent.leave()"));
  run(`detail.phase={attempts_started:3,max_attempts:100};
    detail.config.round_limit=3; detail.round_progress={rounds:[]};
    window.rsiAgent.enter(state.root,'',true,detail.name)`);
  await settle();
  assert.equal(run("model.metrics[0].value"), "3 / 3");
  for (const limit of [null, 2]) {
    await run(`detail.config.round_limit=${limit};act('monitor-refresh')`);
    assert.equal(run("model.metrics[0].value"), "3");
  }
});

test("Agent keeps a tournament open after its first candidate finishes", async (t) => {
  const run = agent();
  t.after(() => run("window.rsiAgent.leave()"));
  run(`detail.phase={attempts_started:1,max_attempts:100};
    detail.config.round_limit=3;
    detail.attempts=[{attempt_id:'attempt-0',status:'no_change'}];
    detail.round_progress={mode:'serial',rounds:[{round:1,committed:false,
      implementation:{total:3},branches:[{attempt_id:'attempt-0',finished:true}]}]};
    window.rsiAgent.enter(state.root,'',true,detail.name)`);
  await settle();
  assert.equal(run("model.metrics[0].value"), "1 / 3");
  assert.equal(run("model.monitor.orbit.history.tabs[0].status"), "进行中");
});

test("Agent and details track validation before gate calls and clear stale progress", async (t) => {
  const run = agent();
  t.after(() => run("window.rsiAgent.leave()"));
  run(`detail.calls=[{stage:'gate',attempt_id:'old',status:'failed',finished_at:'then'}];
    detail.round_progress={rounds:[{round:3,attempt_ids:['now']}]};
    detail.evaluation_progress=[{attempt_id:'now',role:'parent_validation',split:'val',
      evaluated_questions:9,question_count:16},{attempt_id:'old',split:'val',evaluated_questions:2,question_count:5}];
    window.rsiAgent.enter(state.root,'',true,detail.name)`);
  await settle();
  assert.equal(run("model.monitor.orbit.progress"), "父本验证 · 已评 9/16 题");
  assert.match(run("model.stage"), /父本验证 已评 9\/16 题/);
  assert.equal(run("model.stages[0].tone"), "active");
  assert.equal(run("pipelineStages(detail)[0].status"), "父本验证中");
  await run(`detail.evaluation_progress[0].role='candidate_validation';act('monitor-refresh')`);
  assert.equal(run("model.stages[0].activity"), "候选验证");
  await run(`detail.status='stopped';act('monitor-refresh')`);
  assert.equal(run("model.monitor.orbit.progress"), "");
  assert.equal(run("model.stages[0].tone"), "");
  assert.equal(run("requests.length"), 0);
});

test("detail and records navigation return to the same run even without a planning job", async (t) => {
  const run = agent();
  t.after(() => run("window.rsiAgent.leave()"));
  run(`window.scrollTo = () => {};
    document.querySelector = () => ({});
    document.body.classList.contains = () => true;
    selectRun = async name => {state.selected=name};
    loadRuns = async () => {};
    detail = {...detail, name:'branch-42'};
    location.hash=runRoute(detail.name)`);
  await run("showRoute()");
  assert.equal(run("$('agentLink').href"), "#/agent/run/branch-42");
  assert.equal(run("$('experimentContext').hidden"), false);
  assert.equal(run("$('experimentLink')['aria-current']"), "page");
  assert.equal(run("$('conversationLink').href"), "#/agent/run/branch-42");
  await run("location.hash=$('conversationLink').href;showRoute()");
  await settle();
  assert.equal(run("model.runName"), "branch-42");
  assert.equal(run("$('conversationLink')['aria-current']"), "page");
  assert.equal(run("$('experimentLink').href"), "#/runs/branch-42");
  await run("location.hash=$('experimentLink').href;showRoute()");
  assert.equal(run("state.selected"), "branch-42");
  await run("act('runs');showRoute()");
  assert.equal(run("$('experimentContext').hidden"), true);
  assert.equal(run("$('agentLink').href"), "#/agent/run/branch-42");
  await run("location.hash=$('agentLink').href;showRoute()");
  await settle();
  run("act('lab')");
  assert.equal(run("location.hash"), "#/runs/branch-42");
});

test("started native conversations keep the run and send follow-ups to the same assistant", async (t) => {
  const run = agent();
  t.after(() => run("window.rsiAgent.leave()"));
  run(`started.can_chat = true;
    post = async (path, body) => {
      requests.push({path, body});
      started = {...started, revision:body.revision + 1, history:[{role:'assistant',text:'结合验证集分析'}]};
      return {...started, status:'planning'};
    };
    window.rsiAgent.enter(state.root, started.id, true)`);
  await settle();
  run(`act('send','为什么失败了？')`);
  await settle();
  assert.equal(run("requests[0].body.id"), run("started.id"));
  assert.equal(run("requests[0].body.prompt"), "为什么失败了？");
  assert.equal(run("model.runName"), "run-1");
  assert.equal(run("model.messages.at(-1).text"), "结合验证集分析");
  run(`act('send','继续')`);
  await settle();
  assert.equal(run("requests[1].body.revision"), 2);
  for (const prompt of ["进度", "现在进度怎么样", "目前实验进度如何？", "目前一共多少题"]) {
    run(`act('send','${prompt}')`);
    await settle();
    assert.equal(run("requests.at(-1).body.prompt"), prompt);
    assert.equal(run("requests.at(-1).body.id"), run("started.id"));
  }
  run(`act('send','现在进度怎么样，为什么这么慢？')`);
  await settle();
  assert.equal(run("requests.at(-1).body.prompt"), "现在进度怎么样，为什么这么慢？");
});

test("opening an experiment record restores only its bound conversation", async (t) => {
  const run = agent();
  t.after(() => run("window.rsiAgent.leave()"));
  run(`detail.conversation = {...started, can_chat:true, history:[{role:'assistant', text:'原实验已启动'}]};
    window.rsiAgent.enter(state.root, '', true, 'run-1')`);
  await settle();
  assert.equal(run("model.canChat"), true);
  assert.equal(run("model.messages.some(entry => entry.text === '原实验已启动')"), true);
  run(`act('send','解释一下刚才的验证结果')`);
  await settle();
  assert.equal(run("requests[0].body.id"), run("started.id"));
});

test("a proposed action is bound to the reviewed revision and waits for explicit confirmation", async (t) => {
  const run = agent();
  t.after(() => run("window.rsiAgent.leave()"));
  run(`started = {...review, proposal:"start",can_chat:true};
    window.rsiAgent.enter(state.root, started.id, true)`);
  await settle();
  run(`act('proposal', {...model.proposal, proposal_id:"obsolete"})`);
  assert.equal(run("requests.length"), 0);
  run(`act('proposal', model.proposal); act('proposal', model.proposal)`);
  await settle();
  assert.equal(run("requests.length"), 1);
  assert.equal(run("requests[0].path"), "/api/assistant/proposals/start-id/approve");
  assert.equal(run("requests[0].body.id"), "a".repeat(32));
});

test("draft undo submits only the reviewed revision and digest", async (t) => {
  const run = agent();
  t.after(() => run("window.rsiAgent.leave()"));
  run(`started = {...review,can_undo:true,draft_sha256:"current", changed_lines:[2]};
    window.rsiAgent.enter(state.root, started.id, true)`);
  await settle();
  assert.equal(run("model.changedLines[0]"), 2);
  run("act('undo');act('undo')");
  await settle();
  assert.equal(run("requests.length"), 1);
  assert.equal(run("requests[0].path"), "/api/assistant/drafts/undo");
  assert.equal(run("requests[0].body.base_sha256"), "current");
  assert.equal(run("requests[0].body.revision"), 1);
});

test("a dismissed stop proposal persists the rejection and cannot issue a control request", async (t) => {
  const run = agent();
  t.after(() => run("window.rsiAgent.leave()"));
  run(`started.action_proposal=cardFor("stop"); window.rsiAgent.enter(state.root, started.id, true)`);
  await settle();
  run(`const previous = model.proposal; act('dismiss-proposal', previous); act('proposal', previous)`);
  await settle();
  run(`act('proposal', previous)`);
  assert.equal(run("model.proposal"), null);
  assert.equal(run("requests.length"), 1);
  assert.equal(run("requests[0].path"), "/api/assistant/proposals/stop-id/reject");
});

test("Agent controls use the bound run, require confirmation and do not map pause to stop", async (t) => {
  const run = agent();
  t.after(() => run("window.rsiAgent.leave()"));
  run(`window.rsiAgent.enter(state.root, started.id, true)`);
  await settle();
  run(`act('send','查询进展')`);
  await settle();
  assert.match(run("model.messages.at(-1).text"), /验证.*2 [/] 3.*1,000/);
  assert.equal(
    run("window.rsiAssistantStore.getConversation(state.root, started.id).at(-1).text"),
    run("model.messages.at(-1).text"),
  );
  run(`act('send','不要停止'); act('send','暂停'); act('resume')`);
  assert.equal(run("requests.length"), 0);
  run(`act('send','停止实验')`);
  await settle();
  assert.equal(run("requests[0].path"), "/api/assistant/proposals");
  assert.equal(run("requests[0].body.action"), "stop");
  assert.equal(run("requests[0].body.id"), "a".repeat(32));
  run(`detail = {...detail, status:'stopped', resume_available:true}; act('proposal', model.proposal)`);
  await settle();
  assert.equal(run("requests[1].path"), "/api/assistant/proposals/stop-id/approve");
  assert.equal(run("model.canResume"), true);
  run(`act('send','继续运行')`);
  await settle();
  assert.equal(run("requests[2].path"), "/api/assistant/proposals");
  assert.equal(run("requests[2].body.action"), "resume");
  run(`act('proposal', model.proposal)`);
  await settle();
  assert.equal(run("requests[3].path"), "/api/assistant/proposals/resume-id/approve");
});

test("late replies cannot rebind a different workspace or resurrect a discarded plan", async (t) => {
  const run = agent();
  t.after(() => run("window.rsiAgent.leave()"));
  run(`post = () => new Promise(resolve => { reply = resolve; }); act('send','规划实验');
    window.rsiAgent.leave(); state.root='/other'; window.rsiAgent.enter(state.root,'',true); reply(review)`);
  await settle();
  assert.equal(run("model.home"), true);
  assert.equal(run("labStorage.getItem(assistantJobKey(state.root))"), null);
  run(`api = () => new Promise(resolve => { reply = resolve; });
    window.rsiAgent.enter(state.root, review.id, true); act('new'); reply(review)`);
  await settle();
  assert.equal(run("model.status"), "idle");
});

test("sandboxed storage does not block boot, connection or the assistant panel", async () => {
  const { element, run } = app({ blockedStorage: true, hostRoot: "D:/code/co-rsi" });
  run(`
    bootConnections = [];
    showRoute = async () => {};
    animateRoute = () => {};
    connect = async () => {
      labStorage.setItem('rsiLabRoot', $('rootInput').value);
      bootConnections.push($('rootInput').value);
    };
  `);
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(element("rootInput").value, "D:/code/co-rsi");
  assert.equal(run("bootConnections.length"), 1);
  assert.equal(run("labStorage.getItem('rsiLabRoot')"), "D:/code/co-rsi");
  run("labStorage.setItem('rsiDatasetJob:D:/code/co-rsi','dataset-job')");
  assert.equal(run("labStorage.getItem('rsiDatasetJob:D:/code/co-rsi')"), "dataset-job");
  run("labStorage.removeItem('rsiDatasetJob:D:/code/co-rsi')");
  assert.equal(run("labStorage.getItem('rsiDatasetJob:D:/code/co-rsi')"), null);
  run("state.root='D:/code/co-rsi'; state.catalog={}");
  element("experimentAssistant").showModal = function () {
    this.open = true;
  };
  run(fs.readFileSync(path.join(__dirname, "../../../corsi/lab/static/experiment-assistant.js"), "utf8"));
  element("experimentBee").listeners.get("click")({ detail: 0 });
  assert.equal(element("experimentAssistant").open, true);
});

test("workspace root resolves URL > host defaultRoot > offline localStorage fallback uniformly", async () => {
  const { run } = app();
  run(`
    savedRoots = new Map([['rsiLabRoot','D:/old-preview']]);
    localStorage.getItem = key => savedRoots.get(key) || null;
    localStorage.setItem = (key,value) => savedRoots.set(key,value);
    window.rsiLabHost.defaultRoot = async () => 'D:/code/co-rsi';
  `);
  assert.equal(await run("initialWorkspaceRoot()"), "D:/code/co-rsi");
  assert.equal(run("savedRoots.get('rsiLabDefaultRoot')"), undefined);
  run("savedRoots.set('rsiLabRoot','D:/manual-project')");
  assert.equal(await run("initialWorkspaceRoot()"), "D:/code/co-rsi");
  run("window.rsiLabHost.defaultRoot = async () => 'D:/new-configured-project'");
  assert.equal(await run("initialWorkspaceRoot()"), "D:/new-configured-project");
  run("location.search='?root=D%3A%2Fexplicit-project'");
  assert.equal(await run("initialWorkspaceRoot()"), "D:/explicit-project");
  run("location.search=''; window.rsiLabHost.runtime='standalone'");
  assert.equal(await run("initialWorkspaceRoot()"), "D:/new-configured-project");
  run("window.rsiLabHost.runtime=undefined; window.rsiLabHost.defaultRoot=async()=>{throw Error('offline')}");
  assert.equal(await run("initialWorkspaceRoot()"), "D:/manual-project");
});

test("artifact operator fields expose task choices instead of a locked binding", () => {
  const { element, run } = app();
  run(`state.catalog = {stages:[{stage:'optimize',label:'优化'}], operators:[],
    experiments:[{path:'artifact:cannbench',optimization_objects:['artifact'],
      operators:{optimize:'CANNBenchMutator'},operator_choices:{optimize:['CANNBenchMutator','artifact_agent']}}]};`);
  element("baseSelect").value = "artifact:cannbench";
  run("renderOperatorFields()");
  assert.match(element("operatorFields").innerHTML, /value="artifact_agent"/);
  assert.match(element("operatorFields").innerHTML, /<option value="">CANNBenchMutator<\/option>/);
  assert.match(element("operatorFields").innerHTML, /恢复默认/);
  assert.doesNotMatch(element("operatorFields").innerHTML, / disabled/);
});

test("initial connection works without browser storage or waiting for the expensive catalog", async () => {
  const { element, run } = app({ blockedStorage: true });
  element("rootInput").value = "/platform";
  run(`
    renderedCatalog = 0;
    routeShown = 0;
    renderAgentBackends = syncSettingsToForm = renderHealth = defaultExperimentName = startTimers = () => {};
    renderExperimentSelectors = () => { renderedCatalog++; };
    showRoute = async () => { routeShown++; };
    api = async (url) => url.includes('light=1')
      ? {catalog_pending:true,settings:{},experiments:[]}
      : new Promise(resolve => { finishCatalog = resolve; });
  `);
  await run("connect({startup:true})");
  assert.equal(run("state.catalog.catalog_pending"), true);
  assert.equal(run("routeShown"), 1);
  assert.equal(run("renderedCatalog"), 0);
  run("finishCatalog({experiments:[],recent_templates:[],health:{}})");
  await run("state.catalogReady");
  assert.equal(run("renderedCatalog"), 1);
});

test("storage method failures preserve page state and removals", () => {
  const { run } = app();
  run(`
    localStorage.getItem = localStorage.setItem = localStorage.removeItem = () => { throw Error('storage denied'); };
  `);
  assert.equal(run("labStorage.getItem('missing')"), null);
  run("labStorage.setItem('task','saved-id')");
  assert.equal(run("labStorage.getItem('task')"), "saved-id");
  run("labStorage.removeItem('task')");
  assert.equal(run("labStorage.getItem('task')"), null);
});

const catalogText = fs.readFileSync(path.resolve(__dirname, "../../../corsi/application/catalog/catalog.yaml"), "utf8");
const artifactSection = catalogText.split(/\nartifacts:\s*\n/)[1] || "";
const artifactKeys = artifactSection
  .split("\n")
  .filter((line) => /^ {2}[a-z0-9_]+:/.test(line))
  .map((line) => line.trim().split(":")[0]);
const searchqaBase = "examples/searchqa/recipe.yaml";
const sampledPath = (method) => `examples/searchqa/variants/liteagent-searchqa-${method}.yaml`;

function galleryApp() {
  const { element, run } = app();
  const harness = {
    benchmark: "searchqa",
    backend: "liteagent",
    origin: "example",
    optimization_objects: ["harness"],
    counts: { train: 32, val: 16, test: 32 },
    token_limit: null,
    scoring: "skillopt-hard-f1",
  };
  const experiments = [
    { ...harness, path: "examples/searchqa_harness/other.yaml" },
    { ...harness, path: searchqaBase },
    {
      ...harness,
      path: "examples/searchqa/variants/liteagent-searchqa-ahe-full.yaml",
      official_variant: true,
      method: "ahe",
      counts: { train: "all", val: "all", test: "all" },
    },
    ...["ahe", "ace"].map((method) => ({
      ...harness,
      method,
      path: sampledPath(method),
      official_variant: true,
      max_attempts: method === "ahe" ? 4 : 8,
    })),
    ...artifactKeys.map((benchmark) => ({
      benchmark,
      path: "artifact:" + benchmark,
      optimization_objects: ["artifact"],
      max_attempts: 3,
      ...(benchmark === "cannbench" ? { runner: "cannbench-product" } : { configuration_kind: "file_recipe" }),
    })),
  ];
  run(`
    state.root = '/platform';
    state.catalog = {scale_defaults:{max_attempts:3}, method_templates:[], recent_templates:[], scope_control:true};
    document.querySelector = selector => selector.startsWith('[data-page=') ? $('page') : null;
    window.scrollTo = animateRoute = toast = () => {};
    api = async () => ({images:[]});
    const writes = [];
    post = async (url, payload) => {
      if (url === '/api/experiment' && payload.action === 'scope') {
        return {selection:{available:true, kind:'rules', rules:[]}};
      }
      writes.push({url, payload});
      if (url === '/api/start') return payload.dry_run
        ? {ready:true, commands:[]} : {job:{run_name:payload.run_name}};
      return {path:'draft.yaml', chain:[]};
    };
  `);
  run("state.catalog").experiments = experiments;
  element("imageList").options = [];
  element("optimizationObject").value = "harness";
  element("confirmRun").checked = true;
  element("galleryGuide").hidden = true;
  element("galleryNotice").hidden = true;
  // HTMLInputElement.value always returns text, including for number fields set by template defaults.
  let attempts = "";
  Object.defineProperty(element("maxAttempts"), "value", {
    get: () => attempts,
    set: (value) => {
      attempts = String(value);
    },
  });
  run("renderExperimentSelectors(); defaultExperimentName()");
  const open = (id, variant) => {
    run("location").hash = `#/new?case=${id}&variant=${variant}`;
    return run("showRoute()");
  };
  return { element, run, open, experiments };
}

test("Gallery routing preserves existing entries and rejects malformed selections", () => {
  const { run } = app();
  const route = (hash) => {
    run("location").hash = hash;
    return run("currentRoute()");
  };
  assert.deepEqual({ ...route("#/new") }, { page: "new" });
  assert.equal(route("#/new/dataset").page, "dataset");
  assert.equal(route("#/runs/previous").name, "previous");
  assert.deepEqual(
    { ...route("#/new?variant=baseline&case=searchqa-harness").gallery },
    { caseId: "searchqa-harness", variant: "baseline" },
  );
  for (const query of [
    "case=searchqa-harness",
    "variant=once",
    "case=searchqa-harness&case=tank-arena&variant=baseline",
    "case=searchqa-harness&variant=once&variant=once",
    "case=tank-arena&variant=once",
    "case=unknown&variant=once",
    "case=searchqa-harness&variant=constructor",
    "case=__proto__&variant=once",
    "case=searchqa-harness&variant=once&base=other.yaml",
    "case=searchqa-harness&variant=once&root=override",
  ]) {
    assert.equal(route("#/new?" + query).gallery?.invalid, true, query);
  }
});

test("Gallery ignores URL workspace overrides while ordinary Lab links still accept them", async () => {
  const { run } = app();
  run(`
    window.rsiLabHost.defaultRoot = async () => '/platform';
    location.search = '?root=/another-project';
    location.hash = '#/new?case=searchqa-harness&variant=baseline';
  `);
  assert.equal(await run("initialWorkspaceRoot()"), "/platform");
  run("location.hash = '#/new'");
  assert.equal(await run("initialWorkspaceRoot()"), "/another-project");
});

test("Gallery opens the sampled SearchQA baseline and one-attempt forms without writing or starting", async () => {
  const { element, run, open } = galleryApp();
  const names = new Set();
  for (const [variant, attempts] of [
    ["baseline", 0],
    ["once", 1],
  ]) {
    element("confirmRun").checked = true;
    await open("searchqa-harness", variant);
    assert.equal(element("galleryGuide").hidden, false);
    assert.equal(element("galleryNotice").hidden, true);
    assert.equal(element("confirmRun").checked, false);
    assert.equal(element("benchmarkSelect").value, "searchqa");
    assert.equal(element("harnessBase").value, "liteagent");
    const payload = run("experimentPayload()");
    assert.equal(payload.base, searchqaBase);
    assert.equal(payload.method, "");
    assert.equal(payload.training_mode, "attempts");
    assert.equal(payload.max_attempts, attempts);
    assert.equal(payload.counts_mode, "sample");
    assert.deepEqual({ ...payload.counts }, { train: 32, val: 16, test: 32 });
    names.add(payload.name);
    await run("createAndRun()");
    assert.equal(run("writes.length"), 0);
  }
  assert.equal(names.size, 2);
});

test("A confirmed Gallery run creates its recipe, checks readiness, then starts that same recipe", async () => {
  const { element, run, open } = galleryApp();
  await open("searchqa-harness", "once");
  element("confirmRun").checked = true;
  await run("createAndRun()");
  assert.deepEqual(
    Array.from(run("writes"), (write) => write.url),
    ["/api/experiment", "/api/start", "/api/start"],
  );
  const [create, check, launch] = run("writes.map(write => write.payload)");
  assert.equal(create.base, searchqaBase);
  assert.equal(create.max_attempts, 1);
  assert.equal(check.dry_run, true);
  assert.equal(launch.dry_run, false);
  assert.equal(launch.confirm, true);
  for (const request of [check, launch]) {
    assert.equal(request.experiment, "draft.yaml");
    assert.equal(request.run_name, create.name);
    assert.equal(request.root, "/platform");
  }
  assert.equal(run("location.hash"), "#/runs/" + create.name);
});

test("Gallery ignores duplicate submits and honors withdrawn consent while checking readiness", async () => {
  const { element, run, open } = galleryApp();
  await open("searchqa-harness", "baseline");
  element("confirmRun").checked = true;
  run(`
    const record = post;
    post = async (url, body) => {
      const result = await record(url, body);
      if (body.dry_run) $('confirmRun').checked = false;
      return result;
    };
  `);
  await run("Promise.all([createAndRun(), createAndRun()])");
  assert.equal(run("writes.length"), 2);
  assert.equal(run("writes[1].payload.dry_run"), true);
  assert.equal(element("runBtn").disabled, true);
  assert.equal(element("configFields").inert, false);
});

test("Gallery research variants inherit their exact sampled recipe, including its attempts and budget", async () => {
  const { element, run, open } = galleryApp();
  for (const [method, attempts] of [
    ["ahe", "4"],
    ["ace", "8"],
  ]) {
    await open("searchqa-harness", method);
    const payload = run("experimentPayload()");
    assert.equal(payload.base, sampledPath(method));
    assert.equal(payload.method, "");
    assert.equal(element("maxAttempts").value, attempts);
    assert.equal(element("counts").value, "32/16/32");
    for (const key of ["counts", "counts_mode", "training_mode", "max_attempts", "token_limit"]) {
      assert.equal(Object.hasOwn(payload, key), false, key);
    }
  }
});

test("Gallery artifact routes select the registered task instead of the first available recipe", async () => {
  const { element, run, open } = galleryApp();
  for (const [id, variant, benchmark] of [
    ["paper-refinement", "paired", "paper_refinement"],
    ["tank-arena", "group", "tank_arena"],
    ["cannbench-operator", "src", "cannbench"],
  ]) {
    await open(id, variant);
    assert.equal(element("galleryGuide").hidden, false, id);
    assert.equal(element("benchmarkSelect").value, benchmark);
    const payload = run("experimentPayload()");
    assert.equal(payload.base, "artifact:" + benchmark);
    assert.equal(payload.optimization_object, "artifact");
    assert.equal(payload.method, "");
  }
});

test("Gallery blocks a confirmed CANNBench run before writing when dependencies are missing", async () => {
  const { element, run, open, experiments } = galleryApp();
  experiments.find((row) => row.path === "artifact:cannbench").missing = ["cannbench-runtime"];
  await open("cannbench-operator", "src");
  assert.match(element("galleryDependencies").textContent, /cannbench-runtime/);
  element("confirmRun").checked = true;
  element("confirmRun").listeners.get("change")();
  await run("createAndRun()");
  assert.equal(run("writes.length"), 0);
  assert.equal(element("runBtn").disabled, true);
});

test("Gallery waits for the full catalog and skips a stale request after navigation", async () => {
  const { element, run, open } = galleryApp();
  run(`const full = state.catalog;
    state.catalog = {catalog_pending:true, experiments:[]};
    state.catalogReady = new Promise(resolve => { complete = resolve; });`);
  const old = open("searchqa-harness", "baseline");
  run("location.hash = '#/new'");
  const latest = run("showRoute()");
  assert.equal(element("baseSelect").value, "examples/searchqa_harness/other.yaml");
  run("state.catalog = full; complete(full)");
  await Promise.all([old, latest]);
  assert.equal(element("baseSelect").value, "examples/searchqa_harness/other.yaml");
  assert.equal(element("galleryGuide").hidden, true);
  assert.equal(run("writes.length"), 0);
});

test("Gallery offers to retry a failed catalog load and hides the unavailable manual entry", async () => {
  const { element, run, open } = galleryApp();
  element("galleryRetry").hidden = true;
  run("state.catalogReady = Promise.resolve(null)");
  await open("searchqa-harness", "once");
  assert.equal(element("galleryNotice").hidden, false);
  assert.equal(element("galleryRetry").hidden, false);
  assert.equal(element("galleryManual").hidden, true);
  assert.equal(run("writes.length"), 0);
});

test("Returning to the same Gallery preset keeps the draft but resets consent", async () => {
  const { element, run, open } = galleryApp();
  await open("searchqa-harness", "once");
  element("expName").value = "edited-once";
  element("configFields").listeners.get("input")({ target: { closest: () => null } });
  element("confirmRun").checked = true;
  element("confirmRun").listeners.get("change")();
  assert.equal(element("runBtn").disabled, false);
  await run("location.hash = '#/new/dataset'; showRoute()");
  await open("searchqa-harness", "once");
  assert.equal(element("expName").value, "edited-once");
  assert.equal(element("confirmRun").checked, false);
  assert.equal(element("runBtn").disabled, true);
});

test("Returning from Gallery to plain #/new restores the existing dry-run action", async () => {
  const { element, run, open } = galleryApp();
  await open("searchqa-harness", "baseline");
  run("location.hash = '#/new'");
  await run("showRoute()");
  assert.equal(element("galleryGuide").hidden, true);
  assert.equal(element("galleryNotice").hidden, true);
  element("confirmRun").checked = false;
  await run("createAndRun()");
  assert.deepEqual(
    Array.from(run("writes"), (write) => write.url),
    ["/api/experiment", "/api/start"],
  );
  assert.equal(run("writes[1].payload.dry_run"), true);
});

test("Gallery shows a notice for unknown, missing or failed templates and never selects a substitute", async () => {
  const { element, run, open, experiments } = galleryApp();
  experiments.find((row) => row.path === searchqaBase).error = "template unavailable";
  experiments.splice(
    experiments.findIndex((row) => row.path === sampledPath("ahe")),
    1,
  );
  run(`renderBaseOptions('${sampledPath("ace")}')`);
  for (const [id, variant] of [
    ["missing", "once"],
    ["tank-arena", "once"],
    ["searchqa-harness", "baseline"],
    ["searchqa-harness", "ahe"],
  ]) {
    await open(id, variant);
    assert.equal(element("galleryNotice").hidden, false, variant);
    assert.ok(element("galleryMessage").textContent);
    assert.equal(element("galleryGuide").hidden, true);
    assert.equal(element("baseSelect").value, sampledPath("ace"));
    element("confirmRun").checked = true;
    await run("createOnly()");
    await run("createAndRun()");
    assert.equal(run("writes.length"), 0);
  }
});

test("Gallery rejects catalog records with the right path but the wrong backend or benchmark", async () => {
  const { element, run, open, experiments } = galleryApp();
  experiments.find((row) => row.path === searchqaBase).backend = "jiuwenswarm";
  experiments.find((row) => row.path === sampledPath("ace")).benchmark = "aime";
  for (const variant of ["baseline", "ace"]) {
    await open("searchqa-harness", variant);
    assert.equal(element("galleryNotice").hidden, false, variant);
    assert.equal(element("galleryGuide").hidden, true, variant);
    assert.equal(element("baseSelect").value, "examples/searchqa_harness/other.yaml");
    assert.equal(run("writes.length"), 0);
  }
});

test("Gallery leaves a modified draft intact until replacement is explicitly accepted", async () => {
  const { element, run, open } = galleryApp();
  await open("searchqa-harness", "baseline");
  element("expName").value = "my-draft";
  run("state.galleryDirty = true");
  await open("searchqa-harness", "baseline");
  assert.equal(element("expName").value, "my-draft");
  await open("tank-arena", "group");
  assert.equal(element("galleryNotice").hidden, false);
  assert.equal(element("galleryGuide").hidden, true);
  assert.equal(element("baseSelect").value, searchqaBase);
  assert.equal(element("expName").value, "my-draft");
  element("confirmRun").checked = true;
  run("applyGalleryRoute(currentRoute().gallery, true)");
  assert.equal(element("baseSelect").value, "artifact:tank_arena");
  assert.equal(element("confirmRun").checked, false);
  assert.equal(element("galleryNotice").hidden, true);
});

test("archive copies render as historical records rather than live execution", () => {
  const { element, run } = app();
  element("compareToggle").setAttribute = () => {};
  run("state.runs=[{name:'imports/old',status:'archived',live:false,has_archive:true}]; renderRuns()");
  assert.match(element("runList").innerHTML, /归档副本/);
  assert.doesNotMatch(element("runList").innerHTML, /运行中/);
});

test("records appear before scoring and usage enrichment completes", async () => {
  const { run } = app();
  run(`
    state.root = '/platform'; state.page = 'runs'; state.runs = [];
    queued = []; requested = []; rendered = [];
    setTimeout = callback => { queued.push(callback); };
    renderRuns = () => rendered.push(state.runs.map(row => row.name).join(','));
    renderTicker = () => {};
    api = async url => {
      requested.push(url);
      if (url.includes('light=1')) return {runs:[{name:'historical'}], summary_pending:true};
      return new Promise(resolve => { finishSummary = resolve; });
    };
  `);
  await run("loadRuns()");
  assert.equal(run("rendered[0]"), "historical");
  assert.equal(run("state.runsSummaryPending"), true);
  run("queued.shift()()");
  assert.equal(run("requested.length"), 2);
  assert.equal(run('requested[1].includes("light=1")'), false);
  assert.equal(run("state.runs[0].name"), "historical");
  run('finishSummary({runs:[{name:"historical",tokens:123}]})');
  await run("state.runsLoading");
  assert.equal(run("state.runs[0].tokens"), 123);
  assert.equal(run("state.runsSummaryPending"), false);
});

test("overview includes every status and keeps stopped runs out of failures", () => {
  const { run } = app();
  assert.deepEqual({ ...run("overviewGroups({})") }, { running: 0, completed: 0, failed: 0, other: 0 });
  const counts = run(
    "overviewGroups({running:3,completed:4,failed:2,interrupted:1,stopped:5,archived:3,unknown:1,preparing:2})",
  );
  assert.deepEqual({ ...counts }, { running: 3, completed: 4, failed: 3, other: 11 });
});

test("a pending retained validation never substitutes for a Test score", () => {
  const { element, run } = app();
  run(`
    const row = {name:'qa<run>',status:'completed',score_pending:true,selected_version:'v1',
      config:{primary_metric:'f1',metric_definitions:{f1:{format:'percent'}}},latest:{f1:0.99}};
    showSummaries([{...row,test:{f1:0.625}}]);
  `);
  const html = element("runList").innerHTML;
  assert.match(html, /qa&lt;run&gt;/);
  assert.match(html, /Test/i);
  assert.match(html, /62\.5%/);
  run("showSummaries([{...row,test:{f1:null}}])");
  assert.match(element("runList").innerHTML, /当前保留版本待测评/);
  assert.doesNotMatch(element("runList").innerHTML, /62\.5%|99%/);
});

function runListApp() {
  const { element, run } = app();
  element("compareToggle").setAttribute = () => {};
  const visible = (status = "", order = "") => {
    run(`state.runStatus = ${JSON.stringify(status)}`);
    element("runOrder").value = order;
    run("renderRuns()");
    return Array.from(
      element("runList").innerHTML.matchAll(/class="run-row" data-name="([^"]+)"/g),
      (match) => match[1],
    );
  };
  return { element, run, visible };
}

test("record counts match search results and overview metrics enrich matching rows only", () => {
  const { run, element, visible } = runListApp();
  run(`state.runs = [{name:'qa-a',status:'running'}, {name:'qa-b',status:'interrupted'},
      {name:'other',status:'completed'}];
    state.overview = {total:400, counts:{completed:400}, board:[
      {name:'absent',config:{operators:{}},test:{unused:999}},
      {name:'qa-b',config:{operators:{},scenario:'SearchQA'},test:{score:42},evaluations:3}]};`);
  element("runFilter").value = "qa";
  visible("failed", "name");
  assert.equal(element("tickTotal").textContent, 2);
  assert.equal(element("tickFailed").textContent, 1);
  assert.equal(element("tickRunning").textContent, 1);
  assert.equal(element("tickCompleted").textContent, 0);
  assert.match(element("workspaceStats").textContent, /400.*3 次评测/);
  const html = element("runList").innerHTML;
  assert.equal(html.match(/class="run-row"/g).length, 1);
  assert.match(html, /qa-b[\s\S]+SearchQA[\s\S]+42/);
  assert.doesNotMatch(html, /qa-a|absent|999/);
  visible("running");
  assert.doesNotMatch(element("runList").innerHTML, /SearchQA|qa-b|Test · score/);
});

test("list rows use their own summary and never assign another metric to correctness", () => {
  const { run, element } = app();
  run(`state.overview={board:[{name:'demo',test:{correct:1}}]};
    state.runs=[{name:'demo',status:'running',summary:{selected_version:'v',score:0.25,
      val:{reward:0.25,correct:0.75},config:{}}}];renderRuns()`);
  assert.match(element("runList").innerHTML, /Val · 评分/);
  assert.doesNotMatch(element("runList").innerHTML, /正确率|25%|100%/);
  run(`state.runs[0].summary.config.primary_metric='correct';renderRuns()`);
  assert.match(element("runList").innerHTML, /75%[\s\S]*Val · 正确率/);
  assert.match(element("runList").innerHTML, /当前保留版本评分 75%/);
  run("updateCard('metricVal', {correct:0.75})");
  assert.match(element("metricVal").innerHTML, /正确率<\/dt><dd>75%/);
  assert.equal(run("fmtMetrics({correct:0.75})"), "正确率 75%");
  assert.equal(run("fmtMetrics({correct:0.75},{correct:{label:'raw',format:'number'}})"), "raw 0.75");
  assert.doesNotMatch(run('recentScore({config:{primary_metric:"reward"},test:{correct:1}})'), /正确率/);
});

test("theme changes reach the Agent after the document updates even with storage denied", () => {
  const root = { dataset: {} };
  const changes = [];
  let click;
  const button = {
    firstElementChild: {},
    lastElementChild: {},
    setAttribute(k, v) {
      this[k] = v;
    },
    addEventListener(k, fn) {
      click = fn;
    },
  };
  const document = {
    documentElement: root,
    getElementById: () => button,
    addEventListener(k, fn) {
      fn();
    },
  };
  const window = {
    addEventListener() {},
    rsiAgent: {
      refreshTheme() {
        changes.push([root.dataset.theme, button.lastElementChild.textContent]);
      },
    },
  };
  vm.runInNewContext(fs.readFileSync(path.join(__dirname, "../../../corsi/lab/static/theme.js"), "utf8"), {
    document,
    window,
  });
  click();
  click();
  assert.deepEqual(changes, [
    ["light", "暗色"],
    ["dark", "亮色"],
  ]);
});

test("compact records find scenarios and methods, keep unavailable summaries and show fractional scores", () => {
  const { element, run, visible } = runListApp();
  run(`state.runs=[{name:'branch',status:'failed'},{name:'raw-run',status:'archived'}];
    state.overview={board:[{name:'branch',config:{scenario:'SearchQA',method:'component',max_attempts:100,round_limit:4},
      rounds_started:4, score:null, test:{correct:0.8125}, trend:{values:[0.8125]}}]}`);
  assert.deepEqual(visible("all", "name"), ["branch", "raw-run"]);
  assert.match(element("runList").innerHTML, /81\.3%[\s\S]*Test · 正确率/);
  assert.doesNotMatch(element("runList").innerHTML, /recent-trend/);
  assert.match(element("runList").innerHTML, /4 \/ 4/);
  for (const query of ["searchqa", "Component", "BRANCH"]) {
    element("runFilter").value = query;
    assert.deepEqual(visible("all"), ["branch"]);
  }
  element("runFilter").value = "";
  element("archiveOnly").checked = true;
  assert.deepEqual(visible("all"), ["raw-run"]);
  run("resetRunFilters()");
  assert.equal(element("archiveOnly").checked, false);
});

test("run filters distinguish archive copies from runs that merely have archives", () => {
  const { element, run, visible } = runListApp();
  run(`state.runs = [
    {name:'qa-live',status:'running',live:true,has_archive:true},
    {name:'qa-old',status:'completed',execution:{source:'archive_copy'}},{name:'old',status:'archived'},
    {name:'qa-error',status:'interrupted'},{name:'paused',status:'stopped'},{name:'lost',status:'unknown'},
  ]`);
  assert.deepEqual(visible("archive").sort(), ["old", "qa-old"]);
  assert.deepEqual(visible("running"), ["qa-live"]);
  assert.deepEqual(visible("completed"), ["qa-old"]);
  assert.deepEqual(visible("failed"), ["qa-error"]);
  assert.deepEqual(visible("other").sort(), ["lost", "old", "paused"]);
  element("runFilter").value = "QA";
  assert.deepEqual(visible("archive"), ["qa-old"]);
  assert.deepEqual(visible("other"), []);
});

test("record ordering uses update times, names and known Token amounts including zero", () => {
  const { element, run, visible } = runListApp();
  run(`state.runs = [
    {name:'zulu',status:'completed',updated_ts:1,tokens:0},
    {name:'bravo',status:'completed',updated_ts:3,tokens:null},
    {name:'alpha',status:'completed',updated_ts:2,tokens:128},
  ]`);
  assert.deepEqual(visible(), ["bravo", "alpha", "zulu"]);
  assert.deepEqual(visible("all", "oldest"), ["zulu", "alpha", "bravo"]);
  assert.deepEqual(visible("all", "name"), ["alpha", "bravo", "zulu"]);
  assert.deepEqual(visible("all", "tokens"), ["alpha", "zulu", "bravo"]);
  const rows = element("runList")
    .innerHTML.split('class="run-row" data-name=')
    .slice(1)
    .map((row) => row.replace(/<[^>]*>/g, " "));
  assert.match(rows[1], /\b0\b/);
  assert.match(rows[2], /—/);
});

test("filtering does not discard or reorder escaped comparison picks", () => {
  const { element, run, visible } = runListApp();
  run(`
    state.compareMode=true; state.comparePicked=new Set(['second<x>', 'first&old']);
    state.runs=[{name:'second<x>',status:'running'},{name:'first&old',status:'completed'}];
  `);
  visible("completed");
  assert.deepEqual(Array.from(run("state.comparePicked")), ["second<x>", "first&old"]);
  const picked = element("comparePickedList").innerHTML;
  assert.match(picked, /second&lt;x&gt;[\s\S]*first&amp;old/);
  assert.doesNotMatch(picked, /second<x>/);
  assert.equal((picked.match(/<button\b/g) || []).length, 2);
  assert.equal(element("compareStart").disabled, false);
});

test("only a legacy server needs a larger overview to fill the list", async () => {
  const { run } = runListApp();
  run(`state.root='/platform'; state.page='runs';
    const requests=[];
    const rows=Array.from({length:6},(_,i)=>({name:'run'+i,status:'completed',summary:{config:{}}}));
    api=async url=>{requests.push(url);return {runs:rows,board:[]};};`);
  await run("loadRuns({light:false})");
  await run("loadOverview()");
  assert.match(run("requests[0]"), /summary=1/);
  assert.match(run("requests[1]"), /limit=5$/);
  run("rows.forEach(row=>delete row.summary)");
  await run("loadRuns({light:false})");
  assert.match(run("requests.at(-1)"), /limit=200$/);
});

test("changing the stopped-container scope starts a new request and ignores late responses", async () => {
  const { element, run } = runListApp();
  run(`
    state.root='/platform'; state.page='runs'; state.runs=[{name:'prior'}];
    const calls=[]; api=url=>new Promise(resolve=>calls.push({url,resolve}));
  `);
  element("showStopped").checked = false;
  const first = run("loadRuns({fast:false})");
  element("showStopped").checked = true;
  const second = run("loadRuns({fast:false})");
  assert.equal(run("calls.length"), 2);
  assert.match(run("calls[0].url"), /stopped=0/);
  assert.match(run("calls[1].url"), /stopped=1/);
  run("calls[1].resolve({runs:[{name:'latest',status:'stopped'}]})");
  await second;
  run("calls[0].resolve({runs:[{name:'obsolete'}],summary_pending:true})");
  await first;
  assert.equal(run("state.runs[0].name"), "latest");
  assert.equal(run("state.runsSummaryPending"), false);
  assert.doesNotMatch(element("runList").innerHTML, /obsolete/);
});

test("failed refresh keeps cached rows, selections and counts until the next successful read", async () => {
  const { element, run } = runListApp();
  run(`
    state.root = '/platform';
    state.compareMode = true;
    state.comparePicked = new Set(['prior']);
    const success = async () => ({
      total:1, counts:{completed:1}, board:[{name:'prior',status:'completed',config:{operators:{}}}],
      runs:[{name:'prior',status:'completed'}],
    });
    api = success;
  `);
  const refresh = () => run("Promise.all([loadOverview(),loadRuns()])");
  await refresh();
  run('api = async () => { throw new Error("offline"); }');
  await refresh();
  for (const id of ["overviewWarning", "runsWarning"]) {
    assert.equal(element(id).hidden, false);
    assert.match(element(id).textContent, /offline/);
  }
  for (const id of ["runList", "comparePickedList"]) assert.match(element(id).innerHTML, /prior/);
  assert.equal(String(element("tickCompleted").textContent), "1");
  run("api = success");
  await refresh();
  for (const id of ["overviewWarning", "runsWarning"]) assert.equal(element(id).hidden, true);
});

test("an older run without selected_version uses only its own validation metric", () => {
  const { element, run } = app();
  run(`
    const legacy = {name:'legacy',status:'completed',config:{primary_metric:'f1'},score:99,latest:{f1:99}};
    showSummaries([{...legacy,val:{f1:0}}]);
  `);
  assert.match(element("runList").innerHTML, /<strong>0<\/strong>[\s\S]+Val · f1/);
  run("showSummaries([legacy])");
  assert.doesNotMatch(element("runList").innerHTML, /99|Val · f1/);
});

test("a late overview cannot overwrite a new workspace generation at the same root", async () => {
  const { run, element } = app();
  run("state.root='/platform'; state.workspaceRequest=Symbol(); api=()=>new Promise(resolve=>reply=resolve)");
  const pending = run("loadOverview()");
  run(`
    state.workspaceRequest=Symbol(); state.overview={total:0,board:[]};
    reply({total:1, board:[{name:'previous-workspace',status:'running'}]});
  `);
  await pending;
  assert.equal(run("state.overview.total"), 0);
  assert.equal(element("tickTotal").textContent, "");
  assert.doesNotMatch(element("runList").innerHTML, /previous-workspace/);
});

test("API reports malformed JSON from a successful HTTP response", async () => {
  const { run } = app();
  run(`fetch = async () => ({
    ok: true, status: 200, json: async () => JSON.parse('{"broken":'),
  });`);
  await assert.rejects(run('api("/api/bootstrap")'), /无法解析 API 响应/);
});

test("API returns valid JSON and preserves server and HTTP errors", async () => {
  const { run } = app();
  run("fetch = async () => ({ok: true, status: 200, json: async () => ({success: true, count: 2})});");
  assert.equal((await run('api("/api/bootstrap")')).count, 2);
  run(`fetch = async () => ({
    ok: true, status: 200,
    json: async () => ({success: false, code: "TEMPLATE_YAML", error: "模板无法解析"}),
  });`);
  await assert.rejects(run('api("/api/experiment")'), { message: "模板无法解析", code: "TEMPLATE_YAML" });
  run(`fetch = async () => ({
    ok: false, status: 502, json: async () => JSON.parse('<html>'),
  });`);
  await assert.rejects(run('api("/api/bootstrap")'), /HTTP 502/);
});

test("zero attempts and explicit concurrency survive the shipped form collector", () => {
  const { element, run } = app();
  run(
    'state.root = "/platform"; state.catalog = {scale_defaults:{max_attempts:3}, experiments: [{path:"base.yaml",benchmark:"aime"}]};',
  );
  for (const [id, value] of Object.entries({
    baseSelect: "base.yaml",
    expName: "test",
    maxAttempts: "0",
    counts: "1/1/1",
    tokenLimit: "2048",
    maxOperatorCalls: "2",
    maxActiveWorkers: "3",
  })) {
    element(id).value = value;
  }
  const payload = run("collectForm()");
  assert.equal(payload.max_attempts, 0);
  assert.equal(payload.max_operator_calls, 2);
  assert.equal(payload.max_active_workers, 3);
  element("maxOperatorCalls").value = "0";
  assert.throws(() => run("collectForm()"), /正整数/);
});

test("same-stage calls render separately and preserve the completed result", () => {
  const { element, run } = app();
  run(`renderCalls({calls:[{call_id:"A",stage:"diagnose",status:"completed",result:{summary:"saved"},workers:[],events:[]},
    {call_id:"B",stage:"diagnose",status:"interrupted",workers:[],events:[]}]});`);
  assert.match(element("callList").innerHTML, /data-call-id="A"/);
  assert.match(element("callList").innerHTML, /data-call-id="B"/);
  assert.match(element("callList").innerHTML, /saved/);
  assert.match(element("callList").innerHTML, /执行已中断/);
  run(
    'renderPipeline({calls:[{call_id:"A",stage:"diagnose",finished_at:"done"},{call_id:"B",stage:"diagnose",status:"running"}]})',
  );
  assert.match(element("pipeline").innerHTML, /1 运行 · 1\/2 已结束/);
});

function bridgeHost({ href, gatewayPort, failure } = {}) {
  const urls = [];
  const state = {};
  class Socket {
    constructor(url) {
      urls.push(url);
      this.listeners = {};
      this.readyState = 0;
      queueMicrotask(() => {
        if (failure) {
          if (failure === "error") this.listeners.error();
          this.listeners.close();
        } else {
          this.readyState = 1;
          this.listeners.open();
        }
      });
    }
    addEventListener(name, handler) {
      this.listeners[name] = handler;
    }
    send(text) {
      const request = JSON.parse(text);
      queueMicrotask(() =>
        this.listeners.message({
          data: JSON.stringify({
            type: "res",
            id: request.id,
            ok: true,
            payload: { success: true, default_root: "D:/code/co-rsi" },
          }),
        }),
      );
    }
  }
  const sandbox = {
    URL,
    URLSearchParams,
    setTimeout,
    clearTimeout,
    WebSocket: Socket,
    console,
    window: { location: { href: href || "http://127.0.0.1:5173/api/application-plugins/rsi-lab/assets/index.html" } },
    document: { getElementById: () => state, querySelector: () => (gatewayPort ? { content: gatewayPort } : null) },
  };
  vm.runInNewContext(
    fs.readFileSync(path.join(__dirname, "../../../plugins/rsi-lab/frontend/dist/host-bridge.js"), "utf8"),
    sandbox,
  );
  return { host: sandbox.window.rsiLabHost, urls, state };
}

test("desktop iframe connects directly to its local Gateway and supports explicit local ports", async () => {
  for (const [options, expected] of [
    [{}, "ws://127.0.0.1:19000/ws"],
    [{ href: "http://localhost:5173/plugin/index.html" }, "ws://localhost:19000/ws"],
    [{ href: "http://127.0.0.1:5174/plugin/index.html", gatewayPort: "19004" }, "ws://127.0.0.1:19004/ws"],
    [{ href: "https://workbench.example/plugin/index.html" }, "wss://workbench.example/ws"],
  ]) {
    const { host, urls, state } = bridgeHost(options);
    assert.equal(await host.defaultRoot(), "D:/code/co-rsi");
    assert.equal(urls[0], expected);
    assert.equal(state.textContent, "宿主就绪");
  }
});

test("failed or closed handshakes reject immediately and allow a new connection", async () => {
  for (const failure of ["error", "close"]) {
    const { host, urls } = bridgeHost({ failure });
    await assert.rejects(host.defaultRoot(), /宿主|连接/);
    await assert.rejects(host.defaultRoot(), /宿主|连接/);
    assert.equal(urls.length, 2);
    assert.equal(host.isReady(), false);
  }
});

test("Gateway port overrides reject invalid values and remote hosts", async () => {
  for (const options of [
    { gatewayPort: "0" },
    { gatewayPort: "65536" },
    { gatewayPort: "19000/path" },
    { gatewayPort: "19000", href: "https://unrelated.example/plugin/index.html" },
  ]) {
    const { host, urls } = bridgeHost(options);
    await assert.rejects(host.defaultRoot(), /端口配置无效/);
    assert.equal(urls.length, 0);
  }
});

test("host bridge forwards resume and event pagination over the registered RPC", async () => {
  const requests = [];
  class Socket {
    constructor() {
      this.readyState = 1;
      this.listeners = {};
      queueMicrotask(() => this.listeners.open());
    }
    addEventListener(name, handler) {
      this.listeners[name] = handler;
    }
    send(text) {
      const request = JSON.parse(text);
      requests.push(request);
      queueMicrotask(() =>
        this.listeners.message({
          data: JSON.stringify({ type: "res", id: request.id, ok: true, payload: { success: true } }),
        }),
      );
    }
  }
  const sandbox = {
    URL,
    URLSearchParams,
    setTimeout,
    clearTimeout,
    WebSocket: Socket,
    window: { location: { href: "http://127.0.0.1:1234/plugin/index.html" } },
    document: { getElementById: () => null },
    console,
  };
  vm.runInNewContext(
    fs.readFileSync(path.join(__dirname, "../../../plugins/rsi-lab/frontend/dist/host-bridge.js"), "utf8"),
    sandbox,
  );
  await sandbox.window.fetch("/api/resume", { method: "POST", body: JSON.stringify({ name: "same", confirm: true }) });
  await sandbox.window.fetch("/api/events?name=same&stream=observations&limit=100");
  await sandbox.window.fetch("/api/call-record?name=same&call_id=A&part=logs&offset=0");
  assert.equal(requests[0].method, "plugin.rsi_lab.http");
  assert.equal(requests[0].params.path, "/api/resume");
  assert.equal(requests[1].params.path, "/api/events");
  assert.equal(requests[2].params.path, "/api/call-record");
  const id = "a".repeat(32);
  const post = { method: "POST", body: JSON.stringify({ id }) };
  const root = "/api/assistant";
  await sandbox.window.fetch(`${root}/threads`);
  await sandbox.window.fetch(`${root}/events?id=${id}&after_seq=5`);
  assert.equal(requests.at(-1).params.query.after_seq, "5");
  for (const route of [
    "threads/delete",
    "drafts/undo",
    "proposals",
    `proposals/${id}/approve`,
    `proposals/${id}/reject`,
  ]) {
    await sandbox.window.fetch(`${root}/${route}`, post);
    assert.equal(requests.at(-1).params.path, `${root}/${route}`);
    assert.equal(requests.at(-1).params.body.id, id);
  }
  await assert.rejects(sandbox.window.fetch(`${root}/proposals/${id}/approve`), /拒绝访问/);
  await assert.rejects(sandbox.window.fetch(`${root}/proposals/invalid/approve`, post), /拒绝访问/);
  await assert.rejects(sandbox.window.fetch(`${root}/proposals/${id}/execute`, post), /拒绝访问/);
});

test("scope rendering consumes the fixed path and ignores responses from the previous template", async () => {
  const { element, run } = app();
  run(`
    state.root = "/platform";
    state.catalog = {scope_control: true, scale_defaults: {max_attempts: 3}, experiments: [
      {path: "first.yaml", benchmark: "searchqa"}, {path: "second.yaml", benchmark: "searchqa"}
    ]};
    const requests = [];
    post = (path, body) => new Promise((resolve) => requests.push({path, body, resolve}));
  `);
  element("optimizationObject").value = "harness";
  element("baseSelect").value = "first.yaml";
  element("methodSelect").value = "opro";
  const first = run("renderEditableScope()");
  run(`requests[0].resolve({selection:{available:true,kind:"instruction",
    rules:[{path:"prompts/lesson.md",component:"prompt",modules:["instruction"]}]}})`);
  await first;
  assert.match(element("scopePaths").innerHTML, /prompts\/lesson\.md/);
  assert.doesNotMatch(element("scopePaths").innerHTML, /prompts\/system\.md/);
  assert.doesNotMatch(element("scopePaths").innerHTML, /checkbox/);

  element("methodSelect").value = "ahe";
  const stale = run("renderEditableScope()");
  element("baseSelect").value = "second.yaml";
  const fresh = run("renderEditableScope()");
  assert.equal(element("scopePaths").innerHTML, "");
  element("expName").value = "scope-test";
  element("maxAttempts").value = "1";
  assert.throws(() => run("collectForm()"), /等待当前编辑范围/);
  run(`requests[2].resolve({selection:{available:true,kind:"files",files:[
    {path:"skills/team/brief/SKILL.md",component:"skill",modules:["writing"]},
    {path:"skills/team/rank/SKILL.md",component:"skill",modules:["research"]}
  ]}})`);
  await fresh;
  run(`requests[1].resolve({selection:{available:true,kind:"files",
    files:[{path:"skills/stale/SKILL.md",component:"skill",modules:["old"]}]}})`);
  await stale;
  assert.match(element("scopePaths").innerHTML, /writing/);
  assert.match(element("scopePaths").innerHTML, /skills\/team\/rank\/SKILL\.md" checked/);
  assert.doesNotMatch(element("scopePaths").innerHTML, /skills\/stale/);
  element("scopePaths").querySelectorAll = () => [{ value: "skills/team/rank/SKILL.md" }];
  const payload = run("collectForm()");
  assert.equal(payload.base, "second.yaml");
  assert.deepEqual(Array.from(payload.editable_paths), ["skills/team/rank/SKILL.md"]);
});

test("editing a reviewed budget preserves operators and epochs only for the same template", () => {
  const { element, run } = app();
  run(`
    state.root = "/platform";
    state.catalog = {scale_defaults: {max_attempts: 100}, method_templates: [], experiments: [
      {path: "first.yaml", benchmark: "searchqa", method: "gepa", max_attempts: 100},
      {path: "second.yaml", benchmark: "searchqa", method: "gepa", max_attempts: 100}
    ]};
    applyAssistantPlan({
      form: {base: "first.yaml", optimization_object: "harness", name: "sample", max_attempts: 100,
        operators: {optimize: "custom", gate: "reviewed_gate"}},
      summary: {num_epochs: 1, counts: {train: 6, val: 3, test: 3}},
      preview: "name: sample"
    });
  `);
  const edit = (id, value) => {
    const target = element(id);
    target.value = value;
    element("configFields").listeners.get("input")({ target: { id, closest: () => null } });
  };
  edit("expName", "renamed");
  assert.equal(run("activeYaml().content"), "name: sample");
  edit("tokenLimit", "50000");
  assert.equal(run("activeYaml()"), null);
  assert.equal(run("collectForm().num_epochs"), 1);
  assert.equal(run("collectForm().token_limit"), 50000);
  assert.equal(run("collectForm().operators.optimize"), "custom");
  const change = element("configFields").listeners.get("change");
  const target = { dataset: { stage: "optimize" }, value: "updated", closest: (id) => id === "#operatorFields" };
  change({ target });
  assert.equal(run("collectForm().operators.optimize"), "updated");
  target.value = "";
  change({ target });
  assert.equal(run("collectForm().operators.optimize"), undefined);
  assert.equal(run("collectForm().operators.gate"), "reviewed_gate");
  edit("maxAttempts", "0");
  assert.equal(run("collectForm().num_epochs"), undefined);
  edit("maxAttempts", "100");
  // The scope check must work even before the form's change event bubbles.
  element("methodSelect").value = "opro";
  assert.equal(run("collectForm().num_epochs"), undefined);
  assert.equal(run("collectForm().operators.gate"), undefined);
  element("methodSelect").value = "";
  assert.equal(run("collectForm().operators.gate"), "reviewed_gate");
  edit("baseSelect", "second.yaml");
  assert.equal(run("collectForm().operators.gate"), undefined);
  assert.equal(run("collectForm().num_epochs"), undefined);
  edit("baseSelect", "first.yaml");
  assert.equal(run("collectForm().num_epochs"), undefined);
});

test("method options use backend availability and explain disabled methods", () => {
  const { element, run } = app();
  element("optimizationObject").value = "harness";
  run(`
    state.catalog = {method_templates:[{id:"gepa",label:"GEPA"},{id:"ahe",label:"AHE"}]};
    applyMethod = () => {};
    renderMethodOptions({path:"fixture.yaml",scope:{rules:[{path:"skills/**"}]},method_availability:{
      gepa:{available:false,reason:"模板未开放 Target 注册的指令文件"},ahe:{available:true}}});
  `);
  const [inherit, gepa, ahe] = element("methodSelect").options;
  assert.equal(inherit.value, "");
  assert.equal(gepa.disabled, true);
  assert.match(gepa.text, /模板未开放/);
  assert.equal(ahe.disabled, false);
  assert.equal(ahe.text, "AHE");
});

test("launching an unchanged official variant uses its original YAML", async () => {
  const { element, run } = app();
  run(`state.root = "/platform";
    state.catalog = {scale_defaults:{max_attempts:8}, experiments:[{
      path:"examples/searchqa/recipe.yaml",
      benchmark:"searchqa", origin:"example", official_variant:true, method:"ace",
      counts:{train:"all",val:"all",test:"all"}, max_attempts:3, token_limit:null,
    }]};
    localStorage.setItem = () => {};
    toast = () => {};
    requests = [];
    post = async (route, payload) => { requests.push({route, payload}); return {commands:[]}; };
  `);
  element("baseSelect").value = "examples/searchqa/recipe.yaml";
  element("expName").value = "research";
  element("agentBackend").value = "liteagent";
  run("applyBaseDefaults(currentBase())");
  assert.equal(String(element("maxAttempts").value), "3");
  element("maxAttempts").value = String(element("maxAttempts").value);
  await run("createAndRun()");
  assert.equal(run("requests.length"), 1);
  assert.equal(run("requests[0].route"), "/api/start");
  assert.equal(run("requests[0].payload.experiment"), element("baseSelect").value);

  run(`requests = [];
    state.modelConfig = {revision:"rev-1"};
    post = async (route, payload) => {
      requests.push({route, payload});
      return {path:"generated/research.yaml", commands:[]};
    };`);
  await run("createAndRun()");
  assert.deepEqual(
    Array.from(run("requests"), (request) => request.route),
    ["/api/experiment", "/api/start"],
  );
  assert.equal(run("requests[0].payload.base"), element("baseSelect").value);
  assert.equal(run("requests[1].payload.experiment"), "generated/research.yaml");
});

test("the pipeline displays the frozen AHE Gate and only configured or observed stages", () => {
  const { element, run } = app();
  run(`renderPipeline({config:{operators:{rollout:"sampler",diagnose:"debugger",optimize:"editor",
    filter:"paths",gate:"AHEAttributionGate"},fixed_operator_stages:["gate"]}, calls:[]})`);
  assert.doesNotMatch(element("pipeline").innerHTML, /SELECT/);
  assert.match(element("pipeline").innerHTML, /GATE（固定）/);
  assert.match(element("pipeline").innerHTML, />AHEAttributionGate<\/code>/);
  run(`renderPipeline({config:{operators:{rollout:"ace",diagnose:"reflect",optimize:"library.operators.optimize.ace_playbook_updater.ACEPlaybookUpdater",filter:"guard"}},
    calls:[{stage:"select",finished_at:"recorded before upgrade"}]})`);
  assert.match(element("pipeline").innerHTML, /SELECT/);
  assert.doesNotMatch(element("pipeline").innerHTML, /GATE/);
  assert.match(element("pipeline").innerHTML, />ACEPlaybookUpdater<\/code>/);
});

test("generic artifact form renders group parameters and file-defined goals", () => {
  const { element, run } = app();
  run(`state.catalog={stages:[{stage:'optimize',label:'优化'}],operators:[],experiments:[{
    path:'artifact:tetris_group',optimization_objects:['artifact'],operators:{optimize:'artifact_single_agent'},
    operator_choices:{optimize:['artifact_single_agent','artifact_single_patch']},
    operator_configs:{optimize:{timeout:1900}},orchestrator_config:{num_agents:6},
    task_agents:[{id:'self-play',objective_file:'context/objectives/self-play.md'}]}]};`);
  element("baseSelect").value = "artifact:tetris_group";
  run("renderOperatorFields()");
  assert.match(element("operatorFields").innerHTML, /artifactFlowConfig/);
  assert.match(element("operatorFields").innerHTML, /artifactOperatorConfig/);
  assert.match(element("operatorFields").innerHTML, /context\/objectives\/self-play.md/);
});

test("file-defined Harness form preserves independent rollout settings", () => {
  const { element, run } = app();
  run(`state.root='/platform';state.catalog={scale_defaults:{max_attempts:1},stages:[{stage:'optimize',label:'优化'}],operators:[],experiments:[{
    path:'artifact:werewolf_arena',configuration_kind:'file_recipe',optimization_objects:['harness'],
    operators:{optimize:'artifact_single_agent'},operator_choices:{optimize:['artifact_single_agent']},
    operator_configs:{optimize:{timeout:1920}},orchestrator_config:{rollout_workers:4,optimization_workers:6},
    task_agents:[{id:'codex-evidence',objective_file:'context/objectives/codex-evidence.md'}]}]};`);
  element("baseSelect").value = "artifact:werewolf_arena";
  element("optimizationObject").value = "harness";
  element("expName").value = "werewolf";
  element("maxAttempts").value = "1";
  run("renderOperatorFields()");
  assert.match(element("operatorFields").innerHTML, /artifactFlowConfig/);
  assert.match(element("operatorFields").innerHTML, /context\/objectives\/codex-evidence.md/);
  element("artifactFlowConfig").value = '{"rollout_workers":4,"optimization_workers":6}';
  element("artifactOperatorConfig").value = '{"optimize":{"timeout":1920}}';
  const payload = run("collectForm()");
  assert.equal(payload.optimization_object, "harness");
  assert.equal(payload.orchestrator_config.rollout_workers, 4);
  assert.equal(payload.orchestrator_config.optimization_workers, 6);
});

test("group chart renders independent continuous retained-policy lines", () => {
  const { element, run } = app();
  element("chartScore").setAttribute = () => {};
  const buttons = [];
  element("chartScoreLegend").querySelectorAll = () => buttons;
  for (const id of ["a", "b", "c"])
    buttons.push({
      dataset: { groupAgent: id },
      addEventListener(_event, handler) {
        this.click = handler;
      },
    });
  run(`renderGroupScoreChart(document.getElementById('chartScore'),[
  {id:'a',label:'a',metric:'rank',points:[{round:0,score:3.5,status:'baseline'},{round:1,score:1.5,status:'promoted'}]},
  {id:'b',label:'b',metric:'rank',points:[{round:0,score:3.5,status:'baseline'},{round:1,score:3.5,candidate_score:5,status:'rejected_gate'}]},
  {id:'c',label:'c',metric:'rank',points:[{round:0,score:3.5,status:'baseline'},{round:1,score:1.5,status:'promoted'}]}
 ]);`);
  const html = element("chartScore").innerHTML;
  assert.equal((html.match(/class="group-score-line"/g) || []).length, 3);
  assert.match(html, /保留父本/);
  assert.match(html, /候选 5/);
  assert.match(element("chartScoreLegend").innerHTML, /rank/);
  assert.doesNotMatch(html, /stroke-dasharray/);
  assert.match(html, /stroke-opacity="0.55"/);
  buttons[2].click();
  assert.equal((element("chartScore").innerHTML.match(/class="group-score-line"/g) || []).length, 1);
  assert.match(element("chartScore").innerHTML, /data-agent="c"/);
  assert.match(element("chartScore").innerHTML, /stroke-opacity="1"/);
  assert.match(element("chartScoreLegend").innerHTML, /data-group-agent="c" aria-pressed="true"/);
  buttons[2].click();
  assert.equal((element("chartScore").innerHTML.match(/class="group-score-line"/g) || []).length, 3);
});

test("parallel CANN form forwards independent exploration and evaluation counts", () => {
  const { element, run } = app();
  run(
    `state.root='/platform';state.catalog={scale_defaults:{max_attempts:1},experiments:[{path:'artifact:cannbench', runner:'cannbench-product', optimization_objects:['artifact']}], method_templates:[{id:'tree_exploration',optimization_objects:['artifact']}]};`,
  );
  for (const [id, value] of Object.entries({
    baseSelect: "artifact:cannbench",
    methodSelect: "tree_exploration",
    optimizationObject: "artifact",
    expName: "parallel",
    maxAttempts: "1",
    cannExplorationWorkers: "6",
    cannEvaluationWorkers: "2",
  }))
    element(id).value = value;
  const payload = run("collectForm()");
  assert.equal(payload.exploration_workers, 6);
  assert.equal(payload.evaluation_workers, 2);
  element("cannEvaluationWorkers").value = "0";
  assert.throws(() => run("collectForm()"), /正整数/);
});

test("shipped HTML contains every parallel CANN form control", () => {
  const html = fs.readFileSync(path.join(__dirname, "../../../corsi/lab/static/index.html"), "utf8");
  for (const id of ["cannParallelFields", "cannExplorationWorkers", "cannEvaluationWorkers"]) {
    assert.match(html, new RegExp('id="' + id + '"'));
  }
});

test("evolution chart positions by round and score and connects only actual parents", () => {
  const { element, run } = app();
  for (const id of ["chartScore", "scoreVal", "scoreTrain"]) element(id).setAttribute = () => {};
  run(`state.detail={optimization_flow:'tree_exploration',evolution_tree:{primary_metric:'score',selected_version:'a',nodes:[
 {node_id:'root',snapshot_id:'a',status:'root',committed:true,evaluations:[{split:'val',metrics:{score:50}}]},
 {node_id:'attempt-0-branch-0',snapshot_id:'b',parent_node_id:'root',status:'admitted',committed:true,evaluations:[{split:'val',metrics:{score:49}}]},
 {node_id:'attempt-0-branch-1',snapshot_id:'c',parent_node_id:'root',status:'admitted',committed:true,evaluations:[{split:'val',metrics:{score:51}}]},
 {node_id:'attempt-2-branch-0',snapshot_id:'d',parent_node_id:'root',status:'running',committed:false,evaluations:[{split:'val',metrics:{score:49}}]},
 {node_id:'attempt-2-branch-1',parent_node_id:'attempt-0-branch-0',status:'running',committed:false,
  evaluations:[{split:'val',snapshot_id:'b',metrics:{score:100}}]}
 ]}}; renderDetailScore([]);`);
  const html = element("chartScore").innerHTML;
  assert.equal((html.match(/data-tree-node=/g) || []).length, 4);
  assert.equal((html.match(/class="evolution-edge"/g) || []).length, 3);
  const points = [...html.matchAll(/<circle cx="([^"]+)" cy="([^"]+)"/g)].map((m) => ({
    x: Number(m[1]),
    y: Number(m[2]),
  }));
  assert.equal(points[1].x, points[2].x); // same round
  assert.ok(points[2].y < points[0].y && points[0].y < points[1].y); // higher score is higher
  assert.equal(points[1].y, points[3].y); // equal scores, different rounds
  assert.ok(points[3].x > points[1].x);
  assert.match(html, /data-parent="root" data-child="attempt-2-branch-0"/); // skip generations
  assert.doesNotMatch(html, /data-child="attempt-2-branch-1"/); // no invented zero score
  assert.match(html, /轮次（0 为初始父本）/);
  assert.match(html, /evolution-node selected/);
  assert.match(html, /evolution-node pending/);
  assert.doesNotMatch(element("chartScoreLegend").innerHTML, /data-tree-node|button/);
  assert.match(html, /aria-label="[^"]*父代：/);
  assert.match(html, /--lineage-color:var\(--chart-1\)/);
  assert.match(html, /--lineage-color:var\(--chart-2\)/);
  run(`selectedScoreSplit='train';renderDetailScore([])`);
  assert.match(element("chartScore").innerHTML, /暂无 train 成绩/);
  assert.doesNotMatch(element("chartScore").innerHTML, /<circle/);
});

test("call input and log pages load only on demand and reuse completed pages", async () => {
  const { run } = app();
  run(`state.root='/platform';state.selected='example';pageReads=0;
 api=async()=>{pageReads++;return {text:'input archive',size:100,has_more:false}};
 content={textContent:''};next={};node={dataset:{},querySelector:s=>s==='.call-record-content'?content:next};`);
  assert.equal(run("pageReads"), 0);
  await run(`loadCallRecord(node,'A','input')`);
  assert.equal(run("pageReads"), 1);
  assert.equal(run("content.textContent"), "input archive");
  await run(`loadCallRecord(node,'A','input')`);
  assert.equal(run("pageReads"), 1);
  await run(`loadCallRecord(node,'A','logs')`);
  assert.equal(run("pageReads"), 2);
});

test("descendants inherit lineage colors and nodes expose hover details without a list", () => {
  const { element, run } = app();
  for (const id of ["chartScore", "scoreVal", "scoreTrain"]) element(id).setAttribute = () => {};
  run(`renderEvolutionTree(document.getElementById('chartScore'),{nodes:[
 {node_id:'root',snapshot_id:'a',status:'root',committed:true,evaluations:[{split:'val',metrics:{score:50}}]},
 {node_id:'attempt-0-branch-0',parent_node_id:'root',status:'admitted',committed:true,evaluations:[{split:'val',metrics:{score:51}}]},
 {node_id:'attempt-0-branch-1',parent_node_id:'root',status:'admitted',committed:true,evaluations:[{split:'val',metrics:{score:49}}]},
 {node_id:'attempt-1-branch-0',parent_node_id:'attempt-0-branch-0',status:'admitted',committed:true,evaluations:[{split:'val',metrics:{score:52}}]}
 ]})`);
  const html = element("chartScore").innerHTML;
  assert.equal((html.match(/style="--lineage-color:var\(--chart-1\)"/g) || []).length, 2);
  assert.equal((html.match(/style="--lineage-color:var\(--chart-2\)"/g) || []).length, 1);
  assert.match(html, /父代：第 1 轮 · 分支 1/);
  assert.doesNotMatch(element("chartScoreLegend").innerHTML, /button|evolution-node-list/);
});

test("each new root edge gets its own point color even in a later round", () => {
  const { element, run } = app();
  for (const id of ["chartScore", "scoreVal", "scoreTrain"]) element(id).setAttribute = () => {};
  run(`renderEvolutionTree(document.getElementById('chartScore'),{nodes:[
 {node_id:'root',status:'root',committed:true,evaluations:[{split:'val',metrics:{score:50}}]},
 {node_id:'attempt-0-branch-0',parent_node_id:'root',status:'admitted',committed:true,evaluations:[{split:'val',metrics:{score:51}}]},
 {node_id:'attempt-0-branch-1',parent_node_id:'root',status:'admitted',committed:true,evaluations:[{split:'val',metrics:{score:49}}]},
 {node_id:'attempt-1-branch-0',parent_node_id:'attempt-0-branch-0',status:'admitted',committed:true,evaluations:[{split:'val',metrics:{score:52}}]},
 {node_id:'attempt-1-branch-1',parent_node_id:'root',status:'admitted',committed:true,evaluations:[{split:'val',metrics:{score:48}}]}
 ]})`);
  const html = element("chartScore").innerHTML;
  const fills = [...html.matchAll(/<circle[^>]+style="fill:([^;]+);/g)].map((m) => m[1]);
  assert.equal(fills.length, 5);
  assert.notEqual(fills[0], fills[1]);
  assert.notEqual(fills[1], fills[2]);
  assert.equal(fills[1], fills[3]);
  assert.notEqual(fills[4], fills[1]);
  assert.notEqual(fills[4], fills[2]);
  const shipped = fs.readFileSync(path.join(__dirname, "../../../corsi/lab/static/index.html"), "utf8");
  assert.match(shipped, /app\.js\?v=20261229-home/);
  assert.match(shipped, /host-bridge\.js\?v=20261229-experiments/);
  assert.match(shipped, /assistant-store\.js\?v=20261229-tables/);
  assert.match(shipped, /agent\.js\?v=20261229-home/);
  assert.match(shipped, /agent-view\.js\?v=20261229-tables/);
  assert.match(shipped, /experiment-assistant\.js\?v=20261229-experiments/);
  assert.match(shipped, /styles\.css\?v=20261229-home/);
  assert.doesNotMatch(shipped, /data-(nav|page)="overview"|id="recentRuns"/);
  assert.equal(shipped.match(/data-nav="runs"/g).length, 1);
  const ids = Array.from(shipped.matchAll(/\sid="([^"]+)"/g), (match) => match[1]);
  assert.equal(new Set(ids).size, ids.length, "shared navigation must not reuse detail panel IDs");
  assert.match(shipped, /model-settings\.js\?v=20261229-models/);
});

test("custom node inspector opens on hover, escapes content and stays within viewport", () => {
  const { element, run } = app();
  for (const id of ["chartScore", "scoreVal", "scoreTrain"]) element(id).setAttribute = () => {};
  const handlers = {};
  const point = {
    dataset: { treeNode: "1" },
    setAttribute() {},
    getBoundingClientRect: () => ({ left: 600, bottom: 470, width: 10 }),
    addEventListener: (name, fn) => {
      handlers[name] = fn;
    },
  };
  element("chartScore").querySelectorAll = () => [point];
  const tooltip = element("evolutionTooltip");
  tooltip.style = { setProperty() {} };
  tooltip.offsetWidth = 300;
  tooltip.offsetHeight = 230;
  run(`window.innerWidth=640;window.innerHeight=500;renderEvolutionTree(document.getElementById('chartScore'),{primary_metric:'score',nodes:[
 {node_id:'root',status:'root',committed:true,evaluations:[{split:'val',metrics:{score:50}}]},
 {node_id:'attempt-0-branch-0',parent_node_id:'root',snapshot_id:'abcdef1234567890',status:'admitted',committed:true,reason:'<script>bad</script>',evaluations:[{split:'val',metrics:{score:51}}]}
 ]})`);
  assert.doesNotMatch(element("chartScore").innerHTML, /<title>/);
  handlers.mouseenter({ clientX: 630, clientY: 480 });
  assert.equal(tooltip.hidden, false);
  assert.match(tooltip.innerHTML, /EVOLUTION \/ NODE/);
  assert.match(tooltip.innerHTML, /Δ PARENT/);
  assert.match(tooltip.innerHTML, /\+1/);
  assert.match(tooltip.innerHTML, /&lt;script&gt;/);
  assert.doesNotMatch(tooltip.innerHTML, /<script>/);
  assert.ok(parseFloat(tooltip.style.left) + 300 <= 640 - 12);
  assert.ok(parseFloat(tooltip.style.top) + 230 <= 500 - 12);
  handlers.keydown({ key: "Escape" });
  assert.equal(tooltip.hidden, true);
  handlers.focus();
  assert.equal(tooltip.hidden, false);
  handlers.blur();
  assert.equal(tooltip.hidden, true);
});

test("workspace switch clears retained states and drops outstanding list responses", async () => {
  const { element, run } = app();
  run(`
    state.root = "/old";
    state.runs = [{name:"old"}];
    state.selected = "old";
    state.overview = {board:[{name:"old"}]};
    localStorage.setItem = () => {};
    renderAgentBackends = syncSettingsToForm = startTimers = toast = () => {};
    showRoute = async () => {};
    api = async (url) => {
      if (url.startsWith("/api/runs?root=%2Fold")) return new Promise(resolve => { oldReply = resolve; });
      if (url.startsWith("/api/runs")) throw new Error("offline");
      return {experiments:[]};
    };
  `);
  element("tickTotal").textContent = "12";
  element("workspaceStats").textContent = "旧工作区数据";
  const pending = run("loadRuns({fast:true})");
  element("rootInput").value = "/new";
  await run("connect()");
  await run("loadRuns({fast:true})");
  assert.match(element("runList").innerHTML, /状态待确认/);
  run('oldReply({runs:[{name:"stale"}]})');
  await pending;
  assert.equal(run("state.runs.length"), 0);
  assert.equal(run("state.overview"), null);
  assert.equal(run("state.selected"), null);
  assert.equal(element("detailBody").hidden, true);
  assert.equal(element("tickTotal").textContent, "—");
  assert.equal(element("workspaceStats").textContent, "");
});

test("Agent shows the archived error and routes resume commands to guidance", async (t) => {
  const run = agent();
  t.after(() => run("window.rsiAgent.leave()"));
  run(`detail = {...detail, status:'failed', checkpoint_available:false,
    recovery:{code:'archived_failure',message:'父本验证判分超时，已判分 0/16 题。'}};
    $('recoveryDialog').showModal = function() {this.open = true};
    window.rsiAgent.enter(state.root, started.id, true)`);
  await settle();
  assert.equal(run("model.recoveryGuide"), true);
  assert.match(run("model.stage"), /判分超时/);
  run("act('send','恢复运行')");
  await settle();
  assert.equal(run("$('recoveryDialog').open"), true);
  assert.equal(run("$('recoveryCreate').hidden"), true);
  assert.equal(run("requests.length"), 0);
});

test("archived failure without checkpoints can preview a new draft without launching it", async () => {
  const { element, run } = app();
  const dialog = element("recoveryDialog");
  dialog.showModal = () => {
    dialog.open = true;
  };
  dialog.close = () => {
    dialog.open = false;
  };
  await run(`state.selected='source'; state.detail={name:'source', status:'failed',
    job:{experiment:'original.yaml'}, recovery:{code:'archived_failure',message:'判分超时'}};
    const actions=[];
    api=async()=>({yaml_editor:true,experiments:[{path:'original.yaml',benchmark:'searchqa'}]});
    post=async (path,body)=>{
      actions.push(body.action);
      return body.action==='list' ? {checkpoints:[]} : {preview:true,content:'name: '+body.name};
    }; window.confirm=()=>true; $('confirmRun').checked=true; resumeSelected()`);
  assert.equal(element("recoveryReason").textContent, "判分超时");
  assert.equal(element("recoveryCreate").disabled, true);
  assert.equal(element("recoveryDraft").hidden, false);
  await run("draftFromRecovery()");
  assert.equal(run("actions.join()"), "list,preview-yaml");
  assert.equal(run("location.hash"), "#/new", element("recoverySummary").textContent);
  assert.match(run("activeYaml().content"), /^name: source-copy-/);
  assert.equal(element("confirmRun").checked, false);
});

test("a stopped frozen evaluation offers a new draft without querying checkpoints or restarting", async () => {
  const { element, run } = app();
  element("recoveryDialog").showModal = function () {
    this.open = true;
  };
  await run(`state.selected='source'; state.detail={name:'source',status:'stopped',resume_available:false,
    job:{experiment:'original.yaml'}, recovery:{code:'evaluation_incomplete',message:'冻结评测已归档'}};
    const actions=[]; post=async path=>actions.push(path); resumeSelected()`);
  assert.equal(element("recoveryReason").textContent, "冻结评测已归档");
  assert.equal(element("recoveryCreate").hidden, true);
  assert.equal(element("recoveryDraft").hidden, false);
  assert.equal(run("actions.length"), 0);
});

test("unknown execution only shows inspection advice without querying checkpoints or restarting", async () => {
  const { element, run } = app();
  element("recoveryDialog").showModal = function () {
    this.open = true;
  };
  await run(`state.selected='unknown'; state.detail={name:'unknown',status:'unknown',
    job:{experiment:'original.yaml'}, recovery:{code:'unknown',message:'检查进程'}};
    const actions=[]; post=async path=>actions.push(path); resumeSelected()`);
  assert.equal(element("recoveryReason").textContent, "检查进程");
  assert.equal(element("recoveryCreate").hidden, true);
  assert.equal(element("recoveryDraft").hidden, true);
  assert.equal(run("actions.length"), 0);
});

test("latest committed point is visible from detail before any list or preview request", async () => {
  const { element, run } = app();
  const dialog = element("recoveryDialog");
  dialog.showModal = () => {
    dialog.open = true;
  };
  await run(`state.selected='run'; state.detail={name:'run',run_id:'id',status:'failed',
    recovery:{code:'archived_failure'},phase:{max_attempts:100},config:{round_limit:null},
    latest_checkpoint:{source_run_id:'id',checkpoint_id:'round:3',completed_round:3}};
    const actions=[];post=async(path,body)=>{actions.push(body.action);return {start_round:4}};
    resumeSelected()`);
  assert.equal(run("actions.length"), 0);
  assert.match(element("recoverySummary").textContent, /第 3 轮已保存/);
  await run("createRecoveryBranch()");
  assert.equal(run("actions.join()"), "preview");
  assert.match(element("recoveryCreate").textContent, /第 4 轮/);
  assert.doesNotMatch(element("recoverySummary").textContent, /剩余/);
});

test("unconfirmed termination previews the latest round only upon request without starting a run", async () => {
  const { element, run } = app();
  const dialog = element("recoveryDialog");
  dialog.showModal = () => {
    dialog.open = true;
  };
  await run(`state.selected='source'; state.detail={name:'source', status:'failed',
    job:{error:'termination unconfirmed'}, phase:{max_attempts:100}, config:{round_limit:4}};
    const recoveryCalls=[];
    post=async (path,body)=>{
      recoveryCalls.push([path,body.action,body.selection?.checkpoint_id]);
      return body.action==='list' ? {checkpoints:[2,1].map(n=>({completed_round:n,source_run_id:'id',checkpoint_id:'round:'+n}))}
        : {start_round:3,inherit:{evaluations:[1,2]},reevaluate:[]};
    }; resumeSelected()`);
  assert.equal(run("recoveryCalls.map(r=>r[1]).join()"), "list");
  await run("createRecoveryBranch()");
  assert.match(element("recoverySummary").textContent, /第 3 轮继续，剩余 2 轮/);
  assert.equal(element("recoveryCreate").disabled, false);
  dialog.open = false;
  await run("createRecoveryBranch()");
  assert.equal(run("recoveryCalls.map(r=>r[1]).join()"), "list,preview");
  assert.equal(run("recoveryCalls[1][2]"), "round:2");
  assert.equal(run(`needsRecoveryGuide({status:'failed',error:'other'})`), false);
});

test("selecting other points reuses the same list and never triggers preview", async () => {
  const { element, run } = app();
  for (const id of ["recoveryDialog", "checkpointDialog"]) {
    const dialog = element(id);
    dialog.showModal = () => {
      dialog.open = true;
    };
    dialog.close = () => {
      dialog.open = false;
    };
  }
  await run(`const actions=[]; state.selected='sample';state.detail={name:'sample',status:'failed',
    recovery:{code:'archived_failure'}};
    post=async(path,body)=>{actions.push(body.action);return {candidates:[],checkpoints:[
      {source_run_id:'id',checkpoint_id:'round:2',completed_round:2}]}};
    resumeSelected()`);
  element("recoveryOther").listeners.get("click")();
  assert.equal(element("checkpointDialog").open, true);
  assert.equal(element("checkpointPoint").disabled, false);
  assert.equal(element("checkpointPoint").options[0].label, "第 2 轮");
  assert.equal(run("actions.join()"), "list");
});

test("checkpoint preview shows carry-over and invalidates after an input change", async () => {
  const { element, run } = app();
  element("checkpointPoint").value = JSON.stringify({ source_run_id: "source-id", checkpoint_id: "round:3" });
  element("checkpointName").value = "branch";
  element("checkpointOverrides").value = '{"loop":{"max_attempts":8}}';
  run(`
    checkpointSource = {name: 'source', root: state.root, route: location.hash};
    post = async (route, body) => {
      checkpointRequest = {route, body};
      return {start_round:4, overrides:body.overrides, inherit:{tasks:true},
        rebuild:[], reevaluate:[], estimated_copy_bytes:200};
    };
  `);
  await run("previewCheckpoint()");
  assert.equal(run("checkpointRequest.route"), "/api/checkpoints");
  assert.equal(run("checkpointRequest.body.selection.checkpoint_id"), "round:3");
  assert.equal(run("checkpointRequest.body.overrides.loop.max_attempts"), 8);
  assert.equal(JSON.parse(element("checkpointPreview").textContent).起始轮次, 4);
  assert.equal(element("checkpointCreate").disabled, false);
  run("resetCheckpointPreview()");
  assert.equal(element("checkpointCreate").disabled, true);
  assert.equal(run("checkpointPlan"), null);
});

test("checkpoint creation cannot reuse a preview from another workspace", async () => {
  const { element, run } = app();
  element("checkpointPoint").value = JSON.stringify({ source_run_id: "source-id", checkpoint_id: "round:3" });
  element("checkpointName").value = "MyBranch";
  run(`
    state.root = 'first';
    checkpointSource = {name: 'source', root: state.root, route: location.hash};
    const actions = [];
    post = async (_, body) => { actions.push(body.action); return {}; };
  `);
  await run("previewCheckpoint()");
  assert.equal(run("checkpointPlan.branch_name"), "mybranch");
  await run("state.root = 'second'; createCheckpointBranch()");
  assert.equal(run("actions.join()"), "preview");
  assert.equal(element("checkpointCreate").disabled, true);
});

test("history groups candidates and checkpoints by round and submits distinct stable selections", async () => {
  const { element, run } = app();
  run(`
    const candidates = [
      {round: 3, slot: 0, node_id:"attempt-2-candidate-0", status:"promoted", scores:{val:{score:0.8}}},
      {round: 3, slot: 1, node_id:"attempt-2-candidate-1", status:"rejected_gate"},
      {round: 4, slot: 0, node_id:"attempt-3-candidate-0", status:"no_change"},
    ].map(row => ({source_run_id:"run", snapshot_id:"same-content", ...row}));
    const checkpoints = [3, 4].map(round => ({
      source_run_id:"run", completed_round:round, checkpoint_id:"round:" + round,
    }));
    renderCheckpointPoints($("checkpointPoint"), {candidates, checkpoints});
    checkpointSource = {name: "source", root: state.root, route: location.hash};
    post = async (route, body) => {
      requests.push(body.selection);
      return {start_round:1, inherit:{}, rebuild:[], reevaluate:[]};
    };
    const requests = [];
  `);
  const menu = element("checkpointPoint");
  assert.deepEqual(
    menu.options.map((group) => group.label),
    ["第 3 轮", "第 4 轮"],
  );
  assert.match(menu.options[0].options[0].text, /val score=0.8/);
  assert.match(menu.options[1].options[0].text, /no_change/);
  for (const group of menu.options) {
    for (const option of group.options) {
      menu.value = option.value;
      await run("previewCheckpoint()");
    }
  }
  assert.deepEqual(
    JSON.parse(run("JSON.stringify(requests)")).map((row) => row.node_id || row.checkpoint_id),
    ["attempt-2-candidate-0", "attempt-2-candidate-1", "round:3", "attempt-3-candidate-0", "round:4"],
  );
});

test("evaluation coverage appears in the existing completeness cell", () => {
  const { element, run } = app();
  run(`renderEvaluations([
    {evaluation_id:"old", split:"val", metrics:{correct:0.5}, complete:true},
    {evaluation_id:"new", split:"test", metrics:{correct:0.75}, complete:false,
      progress:{evaluated_questions:2,question_count:8,valid_samples:9,planned:24,failed_samples:1,repetitions:3}},
  ])`);
  const html = element("evalRows").innerHTML;
  assert.match(html, /不完整或未知<\/span> · 已评 2\/8 题 · 有效采样 9\/24 · 失败 1/);
  assert.match(html, /<td>✓<\/td>/);
  assert.equal((html.match(/<td[ >]/g) || []).length, 10);
  assert.equal(run("evaluationQuantity({evaluated_questions:9, question_count:8})"), "");
  assert.equal(run("evaluationQuantity({evaluated_questions:-1, question_count:8})"), "");
  assert.equal(run('evaluationQuantity({evaluated_questions:"<script>", question_count:8})'), "");
  assert.equal(
    run(
      "evaluationQuantity({evaluated_questions:null, question_count:8, repetitions:3, valid_samples:9, planned:24, failed_samples:1})",
    ),
    "有效采样 9/24 · 失败 1",
  );
});

test("team metric cards omit duplicated player metrics while competitive metrics remain", () => {
  const { element, run } = app();
  run(
    `updateCard('metricTrain',{'player_1.score':1119,'player_2.score':1119,'team.score':1119,'team.completion':0.47,'team.faults':0})`,
  );
  assert.match(element("metricTrain").innerHTML, /1,119/);
  assert.doesNotMatch(element("metricTrain").innerHTML, /player_/);
  assert.match(element("metricTrain").innerHTML, /完成率/);
  run(`updateCard('metricVal',{'hunter.rank':1,'collector.rank':2})`);
  assert.match(element("metricVal").innerHTML, /hunter.rank/);
});

test("token summary uses one actual-usage contract and preserves unknown completeness", () => {
  const { run } = app();
  assert.equal(run(`tokenSummary({known_tokens:0,incomplete_usage:3}).tokens`), null);
  assert.equal(run(`tokenSummary({reported_tokens:125,reported_complete:false,known_tokens:20}).tokens`), 125);
  assert.equal(run(`tokenSummary({summary:{tokens:250,complete:true},known_tokens:0}).complete`), true);
});

test("detail cards follow the retained snapshot and keep final-test status visible", () => {
  const { element, run } = app();
  element("metricTokens").textContent = "—";
  run(`renderCalls=renderDetailScore=renderTimeline=renderEvaluations=renderAttempts=renderLogOptions=()=>{};
    state.detail={name:'selected',status:'running',selected_version:'kept',
      metrics:{val:{score:999},test:{score:999}},evaluations:[
        {snapshot_id:'kept',split:'val',metrics:{score:42},complete:true},
        {snapshot_id:'rejected',split:'val',metrics:{score:999},complete:true},
        {snapshot_id:'kept',split:'test',metrics:{score:88},complete:true,coverage:0.5}
      ]};renderDetail();`);
  assert.match(element("metricVal").innerHTML, /42/);
  assert.doesNotMatch(element("metricVal").innerHTML, /999/);
  assert.equal(element("testCard").hidden, false);
  assert.match(element("metricTest").innerHTML, /尚未完成最终测试/);
  run(`state.detail.selected_version='unmeasured';renderDetail()`);
  assert.match(element("metricVal").innerHTML, /暂无完整评测/);
  run(`state.detail.selected_version='kept';state.detail.evaluations.push(
    {snapshot_id:'kept',split:'test',metrics:{score:77},complete:true,coverage:1});renderDetail()`);
  assert.match(element("metricTest").innerHTML, /77/);
});

test("run headline distinguishes the initial test, actual work, failure and archive copies", () => {
  const { element, run } = app();
  element("metricTokens").textContent = "—";
  run(`renderCalls=renderDetailScore=renderTimeline=renderEvaluations=renderAttempts=renderLogOptions=()=>{};
    const report = {snapshot_id:'initial', split:'test', complete:true, coverage:1, metrics:{score:31}};
    const other = {...report, metrics:{score:999}};
    state.detail = {name:'qa', status:'completed', phase:{attempts_started:0, max_attempts:0},
      result:{selected_version:'initial', reason:'evaluation_only'}, metrics:{test:other.metrics},
      evaluations:[report, {...other, snapshot_id:'discarded'}, {...other, is_probe:true},
        {...other, is_showcase:true}, {...other, coverage:0.5}, {...other, complete:false}]};
    renderDetail();`);
  assert.match(element("runHeadline").textContent, /初始/);
  assert.doesNotMatch(element("phaseLine").textContent, /0\s*\/\s*0/);
  assert.match(element("metricTest").innerHTML, /31/);
  assert.doesNotMatch(element("metricTest").innerHTML, /999/);
  run("state.detail.evaluations.shift(); renderDetail()");
  assert.match(element("metricTest").innerHTML, /尚未完成最终测试/);
  run("state.detail.execution={source:'archive_copy',status:'completed'}; renderDetail()");
  assert.match(element("runContext").textContent, /归档/);
  run(`state.detail={name:'ongoing', status:'running', execution:{status:'running'},
    phase:{label:'运行中 · 准备输入', attempts_started:0, max_attempts:3}}; renderDetail();`);
  assert.match(element("runHeadline").textContent, /准备输入/);
  assert.doesNotMatch(element("runContext").textContent, /归档/);
  run("state.detail={name:'failed', status:'failed', status_detail:'exit 1'}; renderDetail()");
  assert.match(element("runHeadline").textContent, /失败/);
});

test("review selects the retained candidate, separates attempt outcomes and escapes evidence", () => {
  const { element, run } = app();
  run(`const review = {status:'completed', selected_version:'kept',
    attempts:['promoted','admitted','failed','updated','rejected_gate'].map((status,i) => ({
      attempt_id:'attempt-'+i, status, reason:i===4?'<script>unsafe</script>':'evidence-'+i,
      parent_snapshot_id:'parent', candidate_snapshot_id:i===0?'kept':'candidate-'+i, finished_at:100+i
    }))};
    renderVersionReview(review);`);
  const list = element("versionList").innerHTML;
  assert.match(list, /<button/);
  for (const label of ["已晋升", "已入选", "失败", "已更新", "未通过门控"]) assert.ok(list.includes(label), label);
  assert.equal((list.match(/最终选中/g) || []).length, 1);
  assert.match(element("versionEvidence").innerHTML, /evidence-0/);
  run("state.reviewAttempt='attempt-4'; renderVersionReview(review)");
  assert.match(element("versionEvidence").innerHTML, /&lt;script&gt;unsafe/);
  assert.doesNotMatch(element("versionEvidence").innerHTML, /<script>/);
  run("state.reviewAttempt=null; review.selected_version='parent'; renderVersionReview(review)");
  assert.doesNotMatch(element("versionList").innerHTML, /最终选中/);
  assert.match(element("versionEvidence").innerHTML, /unsafe/);
});

test("candidate changes use matched validation reports and exclude incomplete or unrelated measurements", () => {
  const { run } = app();
  run(`
    const attempt = {attempt_id:'t2', parent_snapshot_id:'p', candidate_snapshot_id:'c'};
    const parent = {snapshot_id:'p', split:'val', complete:true, coverage:1, attempt_id:'t2', metrics:{score:0.5}};
    const candidate = {...parent, snapshot_id:'c', metrics:{score:0.625}};
    const detail = {config:{primary_metric:'score',metric_definitions:{score:{format:'percent'}}},
      evaluations:[parent, candidate, {...parent, attempt_id:'t1', metrics:{score:1}}]};
  `);
  assert.match(run("versionScores(detail,attempt)"), /\+12\.5 个百分点/);
  for (const override of [
    "split:'test'",
    "is_showcase:true",
    "is_probe:true",
    "complete:false",
    "coverage:0.8",
    "snapshot_id:'another'",
    "conditions:{metrics:{score:{format:'number'}}}",
  ]) {
    assert.equal(
      run(`versionScores({...detail,evaluations:[parent,{...candidate,${override}}]},attempt)`),
      "",
      override,
    );
  }
  assert.equal(run("versionScores({...detail,group_series:[{}]},attempt)"), "");
});

test("baseline, terminal and non-paper runs keep their own controls and progress", () => {
  const { run, element } = app();
  run(`const unfinished = {calls:[{stage:'gate',status:'running'}]};
    renderPipeline({...unfinished,status:'failed'});`);
  assert.doesNotMatch(element("pipeline").innerHTML, /stage active|1 运行/);
  run("renderPipeline({...unfinished,config:{max_attempts:0}})");
  assert.match(element("pipeline").innerHTML, /数据准备.*版本初始化.*最终评测/);
  assert.doesNotMatch(element("pipeline").innerHTML, /GATE|运行中/);
  assert.equal(run("hasPaperView({job:{kind:'artifact'},config:{scenario:'tank_arena'}})"), false);
  assert.equal(run("hasPaperView({job:{kind:'artifact'},config:{scenario:'paper_refinement'}})"), true);
});

test("pair comparison preserves B minus A, percentage points, ties and a minimized metric unit", () => {
  const { element, run } = app();
  const summary = element("pairSummary");
  element("compareTestMetric").value = "score";
  run(`const pair = ['<A>', 'run-B'].map((name,i) => ({
    name, scenario:'searchqa', scoring:'skillopt-hard-f1', test:{score:i?0.625:0.5, duration:i?3:5},
    metric_definitions:{score:{format:'percent',unit:'fraction',direction:'maximize'},
      duration:{format:'number',unit:'s',direction:'minimize'}}
  })); renderPairSummary(pair);`);
  assert.equal(summary.hidden, false);
  assert.match(summary.innerHTML, /&lt;A&gt;/);
  assert.match(summary.innerHTML, /run-B/);
  const text = () => summary.innerHTML.replace(/<[^>]*>/g, "");
  assert.match(text(), /\+\s*12\.5/);
  assert.match(summary.innerHTML, /百分点/);
  run("pair[1].test.score=0.5; renderPairSummary(pair)");
  assert.equal(summary.hidden, false);
  assert.match(text(), /0|持平|相同/);
  element("compareTestMetric").value = "duration";
  run("renderPairSummary(pair)");
  assert.match(text(), /[-−]\s*2(?:\.0+)?\s*s/);
  assert.doesNotMatch(summary.innerHTML, /百分点/);
  for (const change of [
    "scenario:'other'",
    "scoring:'other'",
    "scenario:''",
    "scoring:null",
    "test:{}",
    "test:{duration:'3'}",
    "test:{duration:NaN}",
    "metric_definitions:{duration:{format:'number',unit:'ms'}}",
    "metric_definitions:{duration:{format:'percent',unit:'s'}}",
  ]) {
    run(`renderPairSummary(pair); renderPairSummary([pair[0], {...pair[1], ${change}}])`);
    assert.equal(summary.hidden, true, change);
  }
  run("renderPairSummary(pair.map(item => ({...item, scoring:null})))");
  assert.equal(summary.hidden, true);
  run("renderPairSummary(pair); renderPairSummary([pair[0]])");
  assert.equal(summary.hidden, true);
  run("renderPairSummary(pair); renderPairSummary([...pair, pair[0]])");
  assert.equal(summary.hidden, true);
});

test("overview labels retained-version score and pending measurement separately", () => {
  const { run, element } = app();
  run(`showSummaries([{name:'parallel',status:'running',config:{},selected_version:'kept',score:60,
    trend:{split:'val',metric:'score',values:[40,60]}}])`);
  assert.match(element("runList").innerHTML, /当前保留版本评分 60/);
  assert.match(element("runList").innerHTML, /保留版本 ·/);
  run(
    `showSummaries([{name:'parallel',status:'running',config:{},selected_version:'pending',score:null,score_pending:true}])`,
  );
  assert.match(element("runList").innerHTML, /当前保留版本待测评/);
  assert.doesNotMatch(element("runList").innerHTML, /评分 60/);
});

test("shared chart viewport supports anchored wheel zoom, drag, limits and reset", () => {
  const { element, run } = app();
  const svg = element("chartScore");
  const events = {};
  svg.setAttribute = (k, v) => {
    svg[k] = v;
  };
  svg.addEventListener = (k, fn) => {
    events[k] = fn;
  };
  svg.getBoundingClientRect = () => ({ left: 0, top: 0, width: 800, height: 400 });
  svg.setPointerCapture = () => {};
  svg.parentElement = { scrollLeft: 0 };
  run('state.detail={name:"zoom-test"}; setScoreViewBox($("chartScore"),800,400)');
  let prevented = false;
  events.wheel({
    ctrlKey: false,
    deltaY: -1,
    preventDefault() {
      prevented = true;
    },
  });
  assert.equal(prevented, false);
  events.wheel({
    ctrlKey: true,
    deltaY: -1,
    clientX: 400,
    clientY: 200,
    preventDefault() {
      prevented = true;
    },
  });
  assert.equal(prevented, true);
  assert.ok(Number(svg.viewBox.split(" ")[2]) < 800);
  const before = Number(svg.viewBox.split(" ")[0]);
  events.pointerdown({ button: 0, pointerId: 1, clientX: 400, clientY: 200 });
  events.pointermove({ pointerId: 1, clientX: 420, clientY: 200 });
  assert.ok(Number(svg.viewBox.split(" ")[0]) < before);
  events.pointercancel();
  run('zoomScoreChart($("chartScore"),1000)');
  assert.equal(element("chartZoomLevel").textContent, "800%");
  assert.equal(element("chartZoomIn").disabled, true);
  run('zoomScoreChart($("chartScore"),0.0001)');
  assert.equal(element("chartZoomOut").disabled, true);
  element("chartZoomReset").onclick();
  assert.equal(svg.viewBox, "0 0 800 400");
  assert.equal(element("chartZoomLevel").textContent, "100%");
});

test("tree, serial and group renderers retain zoom on refresh and reset for another run", () => {
  const { element, run } = app();
  const svg = element("chartScore");
  svg.clientWidth = 800;
  svg.clientHeight = 360;
  svg.setAttribute = (k, v) => {
    svg[k] = v;
  };
  for (const id of ["scoreVal", "scoreTrain"]) element(id).setAttribute = () => {};
  run(
    `state.detail={name:'serial'};renderDetailScore([{evaluation_id:'baseline',split:'val',metrics:{score:5}}]);zoomScoreChart($('chartScore'),2);`,
  );
  const serial = svg.viewBox;
  run(`renderDetailScore([{evaluation_id:'baseline',split:'val',metrics:{score:5}}])`);
  assert.equal(svg.viewBox, serial);
  run(
    `state.detail={name:'tree',optimization_flow:'tree_exploration',evolution_tree:{nodes:[]}};renderDetailScore([])`,
  );
  assert.equal(element("chartZoomLevel").textContent, "100%");
  run(
    `zoomScoreChart($('chartScore'),2);state.detail.evolution_tree.nodes=[{node_id:'root',snapshot_id:'a',evaluations:[{split:'val',metrics:{score:5}}]}];renderDetailScore([])`,
  );
  assert.equal(element("chartZoomLevel").textContent, "200%");
  run(
    `state.detail={name:'group',group_series:[{id:'a',label:'A',metric:'score',points:[{round:0,score:5}]}]};renderDetailScore([]);zoomScoreChart($('chartScore'),2);renderDetailScore([])`,
  );
  assert.equal(element("chartZoomLevel").textContent, "200%");
});

test("pipeline shows only current-round stages without agent or history cards", () => {
  const { run, element } = app();
  for (const total of [4, 1]) {
    run(`renderPipeline({config:{operators:{optimize:'PrivateArtifactAgent',filter:'SyntaxCheck'}}, calls:[],
      round_progress:{mode:'${total === 4 ? "parallel" : "serial"}',rounds:[
        {round:4,committed:true,implementation:{completed:${total},total:${total}},branches:[]},
        {round:5,implementation:{completed:1,running:${total - 1},waiting:0,total:${total}},
         branches:[{label:'player_<x>',implementation_status:'running',active_stage:'optimize'}],
         stages:{optimize:{total:${total},completed:1,running:${total - 1},failed:0}}}]}})`);
    const html = element("pipeline").innerHTML;
    assert.match(html, new RegExp("1/" + total + " 已结束"));
    assert.doesNotMatch(html, /历史轮次|实现完成|round-progress/);
    assert.doesNotMatch(html, /player_|round-branch|等待后续阶段/);
    assert.doesNotMatch(html, /0\/0|16\/20/);
  }
});

test("unchanged detail refresh advances check time while preserving archive sync time", async () => {
  const { element, run } = app();
  element("metricTokens").textContent = "—";
  run(`state.root='/platform';state.selected='example';
 clock=Date.parse('2026-11-26T09:09:00Z');
 Date=class extends Date { constructor(...args) { super(...(args.length?args:[clock])); } };
 updateCard=renderCalls=renderDetailScore=renderTimeline=renderEvaluations=renderAttempts=renderLogOptions=()=>{};
 toast=()=>{};
 archiveTime='2026-11-26T09:07:36Z';
 api=async()=>({name:'example',status:'running',sync:{refreshed_at:archiveTime},phase:{attempts_started:0,max_attempts:10}});`);
  await run("loadDetail(false)");
  assert.equal(run("state.detail.checked_at"), "2026-11-26T09:09:00.000Z");
  assert.match(element("runSummaryFields").innerHTML, /最近检查/);
  assert.match(element("runSummaryFields").innerHTML, /归档同步/);
  run("clock+=30000");
  await run("loadDetail(false)");
  assert.equal(run("state.detail.checked_at"), "2026-11-26T09:09:30.000Z");
  assert.equal(run("state.detail.sync.refreshed_at"), "2026-11-26T09:07:36Z");
  run(`clock+=30000;api=async()=>{throw new Error('offline')}`);
  await run("loadDetail(false)");
  assert.equal(run("state.detail.checked_at"), "2026-11-26T09:09:30.000Z");
  assert.match(element("phaseLine").textContent, /offline/);
});

test("a stale game replay response cannot replace another experiment", async () => {
  const { element, run } = app();
  run(`state.root='/root';state.selected='one';state.detail={game_replay:{ready:true,snapshot_id:'aaaa'}};
    api=()=>new Promise(resolve=>{finishReplay=resolve;}); pendingReplay=loadGameReplay();
    resetGameReplay();state.selected='two';finishReplay({html:'old game'});`);
  await run("pendingReplay");
  assert.equal(element("gameReplayFrame").src, undefined);
  assert.equal(element("gameReplayFrame").hidden, true);
});

test("embedded game component mounts only trusted assets after parent handshake", () => {
  const listeners = {};
  const scripts = [];
  const sent = [];
  const data = { textContent: "{}" };
  const parent = {};
  const sandbox = {
    window: {
      parent,
      addEventListener: (name, fn) => {
        listeners[name] = fn;
      },
    },
    document: {
      documentElement: { dataset: { game: "tank" } },
      getElementById: (id) => (id === "data" ? data : null),
      createElement: () => ({}),
      body: { append: (node) => scripts.push(node), prepend() {} },
    },
  };
  vm.runInNewContext(
    fs.readFileSync(path.join(__dirname, "../../../corsi/lab/static/games/player.js"), "utf8"),
    sandbox,
  );
  const port = { start() {}, postMessage: (message) => sent.push(message) };
  listeners.message({ source: {}, data: { type: "corsi-game-connect" }, ports: [port] });
  assert.equal(sent.length, 0);
  listeners.message({ source: parent, data: { type: "corsi-game-connect" }, ports: [port] });
  assert.equal(sent[0].type, "connected");
  port.onmessage({
    data: {
      type: "replay",
      game_id: "tank",
      replay: {
        seed: 17,
        frames: [],
        roster: [
          { id: "collector", source_sha256: "e142abdddcfe2a4ff26b91fe8c925e26b0b1512429d194ee4c2722c0f1513dbd" },
        ],
      },
    },
  });
  assert.equal(scripts.length, 1);
  assert.equal(scripts[0].src, "tank.js");
  assert.equal(JSON.parse(data.textContent).seed, 17);
  assert.equal(JSON.parse(data.textContent).player_labels.collector, "DAgger 多头神经网络");
  scripts[0].onload();
  assert.equal(sent.at(-1).type, "ready");
  port.onmessage({ data: { type: "replay", game_id: "tank", replay: { seed: 18 } } });
  assert.equal(scripts.length, 1);
});

test("all game component pages use external scripts and styles", () => {
  const directory = path.join(__dirname, "../../../corsi/lab/static/games");
  for (const game of ["tank", "tetris", "kitchen", "werewolf"]) {
    const html = fs.readFileSync(path.join(directory, game + ".html"), "utf8");
    assert.match(html, new RegExp('data-game="' + game + '"'));
    assert.match(html, /<script src="player.js" defer>/);
    assert.match(html, new RegExp('href="' + game + '\\.css"'));
    assert.doesNotMatch(html, /<script>/);
    assert.doesNotMatch(html, /<style>/);
    assert.ok(fs.readFileSync(path.join(directory, game + ".js"), "utf8").includes("requestAnimationFrame"));
  }
});

test("declared duration keeps its unit and lower value wins the comparison", () => {
  const { element, run } = app();
  run(`
    const metric_definitions = {
      duration: {label: "Elapsed time", unit: "s", format: "number", direction: "minimize"}
    };
    updateCard("metricTest", {duration: 5}, metric_definitions);
    renderComparisonTable([5, 3].map((duration) => ({
      name: "fixture-" + duration, test: {duration}, metric_definitions, group: "fixture",
    })));
  `);
  assert.match(element("metricTest").innerHTML, /Elapsed time<\/dt><dd>5 s/);
  const result = element("compareTable").innerHTML;
  assert.match(result, /<td>5 s<\/td>/);
  assert.match(result, /comparison-best">3 s<\/strong>/);
  assert.doesNotMatch(result, /%/);
});

test("model object option appears dynamically and model resume triggers /api/start with resume", async () => {
  const { element, run } = app();
  element("optimizationObject").options = [
    { value: "harness", text: "Harness", index: 0 },
    { value: "artifact", text: "Artifact", index: 1 },
  ];
  element("optimizationObject").value = "harness";

  run(`
    state.catalog = { experiments: [{ path: 'searchqa/e.yaml', benchmark: 'searchqa', optimization_objects: ['harness'] }] };
    renderExperimentSelectors();
  `);
  assert.deepEqual(
    element("optimizationObject").options.map((opt) => opt.value),
    ["harness", "artifact"],
  );

  run(`
    state.catalog = { experiments: [
      { path: 'searchqa/e.yaml', benchmark: 'searchqa', optimization_objects: ['harness'] },
      { path: 'model:dummy', benchmark: 'model_eval', optimization_objects: ['model'], kind: 'model' },
    ] };
    renderExperimentSelectors();
  `);
  assert.deepEqual(
    element("optimizationObject").options.map((opt) => opt.value),
    ["harness", "artifact", "model"],
  );

  run(`
    state.catalog = { experiments: [{ path: 'searchqa/e.yaml', benchmark: 'searchqa', optimization_objects: ['harness'] }] };
    $('optimizationObject').value = 'model';
    renderExperimentSelectors();
  `);
  assert.deepEqual(
    element("optimizationObject").options.map((opt) => opt.value),
    ["harness", "artifact"],
  );
  assert.equal(element("optimizationObject").value, "harness");

  element("metricTokens").textContent = "—";
  run(`
    const posted = [];
    window.confirm = () => true;
    post = async (url, body) => { posted.push({ url, body }); return { ok: true }; };
    loadDetail = async () => {};
    renderCalls = renderDetailScore = renderTimeline = renderEvaluations = renderAttempts = renderLogOptions = () => {};
    state.detail = {
      name: 'model-run-1',
      run_root: '/tmp/model-run-1',
      status: 'stopped',
      job: { kind: 'model', runner: 'dummy-local-model', experiment: 'model:dummy', status: 'stopped' },
      model_resume: true,
      config: {},
      attempts: [],
      evaluations: [],
      phase: { label: '已暂停' },
    };
    renderDetail();
    window.__posted = posted;
  `);
  assert.equal(element("artifactResume").hidden, false);
  await element("artifactResume").listeners.get("click")();
  const calls = run("window.__posted");
  assert.equal(calls.length, 1);
  assert.equal(calls[0].url, "/api/start");
  assert.equal(calls[0].body.resume, true);
  assert.equal(calls[0].body.run_name, "model-run-1");

  run(`
    state.detail = {
      name: 'model-run-2',
      run_root: '/tmp/model-run-2',
      status: 'stopped',
      job: { kind: 'model', runner: 'dummy-local-model', experiment: 'model:dummy', status: 'stopped' },
      model_resume: false,
      config: {},
      attempts: [],
      evaluations: [],
      phase: { label: '已停止' },
    };
    renderDetail();
  `);
  assert.equal(element("artifactResume").hidden, true);
});

test("collectForm produces a valid payload for a selected model template", () => {
  const { element, run } = app();
  element("optimizationObject").options = [
    { value: "harness", text: "Harness", index: 0 },
    { value: "artifact", text: "Artifact", index: 1 },
  ];
  element("optimizationObject").value = "harness";

  run(`
    state.root = '/platform';
    state.catalog = {
      scale_defaults: { max_attempts: 3 },
      experiments: [
        {
          path: 'model:dummy',
          name: 'Dummy Model',
          benchmark: 'model_eval',
          optimization_objects: ['model'],
          kind: 'model',
          configuration_kind: 'model_runner',
          counts: { train: 0, val: 0, test: 0 },
        },
      ],
      method_templates: [],
    };
    renderExperimentSelectors();
    $('optimizationObject').value = 'model';
    renderExperimentSelectors();
  `);
  assert.equal(element("baseSelect").value, "model:dummy");
  element("expName").value = "my-model-exp";
  element("maxAttempts").value = "2";

  const payload = run("collectForm()");
  assert.equal(payload.optimization_object, "model");
  assert.equal(payload.base, "model:dummy");
  assert.equal(payload.name, "my-model-exp");
  assert.equal(payload.max_attempts, 2);
});

test("standalone without an Agent hides the new experiment assistant", () => {
  const { run, element } = app();
  run('window.rsiLabHost.runtime="standalone"; window.rsiLabHost.capabilities={assistant:false}');
  run(fs.readFileSync(path.join(__dirname, "../../../corsi/lab/static/experiment-assistant.js"), "utf8"));
  assert.equal(element("experimentBee").hidden, true);
});

test("cached Agent cards follow Harness changes without reloading templates", async (t) => {
  const run = agent();
  t.after(() => run("window.rsiAgent.leave()"));
  run(`
    const setConnection = connected => {
      state.harnesses = {items:[
        {id:'liteagent',connected:true,ready:['planner']},
        {id:'jiuwenswarm',connected,ready:['target']}
      ]};
      window.rsiAgent.enter(state.root,'',true);
    };
    state.catalog.experiments[0] = {...state.catalog.experiments[0],path:'examples/searchqa/recipe.yaml',
      benchmark:'searchqa',optimization_objects:['harness'],backend:'jiuwenswarm'};
    state.catalogReady = Promise.resolve(state.catalog);
    let reads = 0;
    api = async () => { reads++; return state.catalog; };
    setConnection(false);
  `);
  await settle();
  assert.match(run("model.caseChecks[0].label"), /缺 1 项/);
  run("window.rsiAgent.leave(true); setConnection(true)");
  assert.equal(run("model.caseChecks[0].ready"), true);
  run("window.rsiAgent.leave(true); setConnection(false)");
  assert.match(run("model.caseChecks[0].label"), /缺 1 项/);
  assert.equal(run("reads"), 0);
  run(`setConnection(true);
    api = async () => ({ ...state.catalog, harnesses: {items:state.harnesses.items.slice(0,1)} });
    act("case", "examples/searchqa/recipe.yaml");
    act("case-plan")`);
  await settle();
  assert.match(run("model.caseChecks[0].label"), /缺 1 项/);
  assert.equal(run("requests.length"), 0);
});

test("local game cards use their artifact runner even when optimizing a Harness", async (t) => {
  const run = agent();
  t.after(() => run("window.rsiAgent.leave()"));
  await run(`api = async () => ({experiments:[{...state.catalog.experiments[0],
    path:'artifact:werewolf_arena', benchmark:'werewolf_arena', optimization_objects:['harness'], backend:null,
    preflight:{docker_required:false, docker:null, missing_images:[], missing_environment:[]}}]});
    act('case','artifact:cannbench');
    act('case-plan')`);
  assert.equal(run("model.caseChecks[0].path"), "artifact:werewolf_arena");
  assert.equal(run("model.caseChecks[0].ready"), true);
});

test("dual mode cards recheck the selected runtime and pin it to the plan", async (t) => {
  const run = agent();
  t.after(() => run("window.rsiAgent.leave()"));
  await run(`const ready = {docker_required:true,docker:true,missing_images:[],missing_environment:[]};
    state.catalog.experiments = [{path:'artifact:game',benchmark:'game',execution_mode:'os_light',
      execution_modes:[{mode:'os_light'},{mode:'container'}],
      preflight:{...ready,docker_required:false,issues:['需要 Node.js']},mode_preflight:{container:ready}}];
    api = async () => state.catalog;
    act('case','artifact:game')`);
  assert.match(run("model.guide.issues.join()"), /Node.js/);
  run("act('case-mode','container')");
  assert.equal(run("model.guide.ready"), true);
  assert.equal(run("requests.length"), 0);
  await run("act('case-plan')");
  assert.equal(run("requests[0].body.execution_mode"), "container");
  assert.equal(run("requests[0].body.template_path"), "artifact:game");
});

test("case preflight blocks stale ready cards and never plans when rechecking", async (t) => {
  const run = agent();
  t.after(() => run("window.rsiAgent.leave()"));
  assert.equal(run("model.caseChecks[0].ready"), true);
  await run(`const base = state.catalog.experiments[0];
    api = async path => ({experiments:[{...base, runner:'cannbench-product',
      missing:['CANNBENCH_ROOT','CORSI_CANNBENCH_PASSWORD','corsi-cannbench-runtime:local']}]});
    act('case', 'artifact:cannbench');
    act('case-plan')`);
  assert.match(run("model.caseChecks[0].label"), /缺 3 项/);
  assert.match(run("model.caseChecks[0].issues.join()"), /env.rsi-lab.*credentials.env.*corsi-cannbench-runtime/);
  await run(`api = async () => state.catalog; act('case-refresh')`);
  assert.equal(run("model.caseChecks[0].ready"), true);
  assert.equal(run("requests.length"), 0);
});

test("host case skips Docker but still checks required environment", async (t) => {
  const run = agent();
  t.after(() => run("window.rsiAgent.leave()"));
  await run(`const check = {docker_required:false,docker:null,missing_images:[],missing_environment:['MODEL_NAME']};
    state.catalog.experiments = [{path:'demo',backend:'liteagent',benchmark:'searchqa',optimization_objects:['harness'],preflight:check}];
    api = async () => state.catalog;
    act('case','demo')`);
  assert.equal(run("model.guide.label"), "缺少运行配置");
  assert.doesNotMatch(run("model.guide.issues.join()"), /Docker/);
  await run("check.missing_environment = []; act('case-refresh')");
  assert.equal(run("model.caseChecks[0].ready"), true);
});

test("SWE-Bench explains Docker for grading and rechecks without a runner image", async (t) => {
  const run = agent();
  t.after(() => run("window.rsiAgent.leave()"));
  run(`const check = {grading_requires_docker:true,grading_image_policy:'on_demand',usage_source:'local_acp',docker_required:true,docker:false,missing_images:[],missing_environment:[]};
    state.catalog.experiments = [{path:'demo',backend:'jiuwenswarm',benchmark:'swebench',preflight:check}];
    api = async () => state.catalog;
    act('case','demo')`);
  assert.match(run("model.caseChecks[0].strategy"), /官方评分需要 Docker/);
  assert.match(run("model.caseChecks[0].strategy"), /Token 由 Agent 上报/);
  assert.equal(run("model.guide.label"), "Docker 不可用");
  assert.match(run("model.guide.issues.join()"), /官方评分需要 Docker/);
  await run("check.docker = true; check.workspace_issue = '需要本地 ACP Target'; act('case-refresh')");
  assert.equal(run("model.guide.label"), "Git 工作区未就绪");
  assert.match(run("model.guide.issues.join()"), /本地 ACP Target/);
  await run("delete check.workspace_issue; act('case-refresh')");
  assert.equal(run("model.caseChecks[0].ready"), true);
  assert.equal(run("model.caseChecks[0].label"), "基础环境已就绪");
  assert.match(run("model.caseChecks[0].strategy"), /评分时按需下载镜像/);
  await run("check.grading_image_policy = 'local'; act('case-refresh')");
  assert.match(run("model.caseChecks[0].strategy"), /需预装评分镜像/);
  assert.doesNotMatch(run("model.caseChecks[0].strategy"), /下载/);
  assert.equal(run("requests.length"), 0);
});

test("SWE-Bench dependency issues surface setupCommand without online install", async (t) => {
  const run = agent();
  t.after(() => run("window.rsiAgent.leave()"));
  run(`const check = {grading_requires_docker:true,docker_required:true,docker:true,
      missing_images:[],missing_environment:[],python_issues:['pyarrow>=16（未安装）','swebench==4.1.0（当前 3.0）'],
      setup_command:"pip install 'corsi[swebench]'"};
    state.catalog.experiments = [{path:'demo',backend:'jiuwenswarm',benchmark:'swebench',preflight:check}];
    act('case','demo')`);
  assert.equal(run("model.guide.label"), "Python 依赖未就绪");
  assert.match(run("model.guide.issues.join()"), /pyarrow.*swebench==4.1.0/);
  assert.equal(run("model.guide.installSwebench"), undefined);
  assert.equal(run("model.guide.setupCommand"), "pip install 'corsi[swebench]'");
  await run("act('case-install')");
  assert.equal(run("requests.length"), 0);
});

test("agent-view guards approval buttons via proposalActionLabel and syncApprovalButtons", () => {
  const source = fs.readFileSync(path.join(__dirname, "../../../corsi/lab/static/agent-view.js"), "utf8");
  assert.match(source, /function proposalActionLabel\(model\)/);
  assert.match(source, /function syncApprovalButtons\(model\)/);
  assert.match(source, /confirmProposal\.disabled\s*=\s*!label\s*\|\|\s*ackBlocked\s*\|\|\s*executing/);
  assert.match(source, /startBtn\.disabled\s*=\s*!model\?\.canStart\s*\|\|\s*ackBlocked\s*\|\|\s*executing/);
  assert.match(source, /ack\.addEventListener\("change",\s*\(\)\s*=>\s*\{\s*syncApprovalButtons\(currentModel\);/);
  assert.doesNotMatch(source, /case-install/);
});

test("manual grading requirement does not imply a CO-RSI runner image", () => {
  const { run, element } = app();
  run(`state.catalog = {experiments:[{path:'demo',preflight:{grading_requires_docker:true,grading_image_policy:'on_demand',usage_source:'local_acp'}}]};
    $('baseSelect').value = 'demo';
    state.health = {docker_available:true, image_count:0};
    refreshImageHealth()`);
  assert.match(element("configHint").innerHTML, /官方评分需要 Docker/);
  assert.match(element("configHint").innerHTML, /未经网关核验/);
  assert.match(element("configHint").innerHTML, /评分时按需下载镜像/);
  assert.doesNotMatch(element("configHint").innerHTML, /无 CO-RSI 镜像/);
});

test("manual setup shows the selected workspace failure even with Docker ready", () => {
  const { run, element } = app();
  run(`state.catalog = {experiments:[
    {path:'restricted',preflight:{grading_requires_docker:true,workspace_issue:'本地 ACP 无法保证 <max_calls>'}},
    {path:'local',preflight:{grading_requires_docker:true}}
  ]};
  state.health = {docker_available:true};
  $('baseSelect').value = 'restricted';
  refreshImageHealth()`);
  assert.match(element("configHint").innerHTML, /Git 工作区未就绪.*本地 ACP 无法保证 &lt;max_calls&gt;/);
  assert.match(element("configHint").innerHTML, /Docker 就绪/);
  run("$('baseSelect').value = 'local'; refreshImageHealth()");
  assert.doesNotMatch(element("configHint").innerHTML, /Git 工作区未就绪|max_calls/);
});

test("manual image selection keeps host default and only shows relevant Docker status", () => {
  const { run, element } = app();
  run(`state.catalog = {experiments:[{path:'demo'}]};
    $('baseSelect').value = 'demo';
    state.health = {docker_available:false, docker_error:'offline'};
    renderImagePicker([{name:'corsi-cannbench-runtime:local'}]);
    refreshImageHealth()`);
  assert.equal(element("imageInput").value, "");
  assert.doesNotMatch(element("configHint").innerHTML, /Docker/);
  assert.match(element("configHint").innerHTML, /模型凭证/);
  assert.equal(element("ticker").title, "");
  run(`$('imageInput').value = 'runner'; renderImagePicker([]); refreshImageHealth()`);
  assert.equal(element("imageInput").value, "runner");
  assert.match(element("configHint").innerHTML, /Docker 缺失/);
  run(`$('imageInput').value = ''; currentBase().case_images = ['worker']; refreshImageHealth()`);
  assert.match(element("configHint").innerHTML, /Docker 缺失/);
});

test("case cards require fresh Docker evidence before planning", async (t) => {
  const run = agent();
  t.after(() => run("window.rsiAgent.leave()"));
  await run(`const row = state.catalog.experiments[0];
    let check = {...row.preflight, missing_images:['kitchen:local'], build:'docker build example'};
    api = async () => ({experiments:[{...row,preflight:check}]});
    act('case','artifact:cannbench');
    act('case-plan')`);
  assert.match(run("model.guide.issues.join()"), /kitchen:local.*docker build example/);
  await run(`check = {...row.preflight,docker:false}; act('case-refresh')`);
  assert.equal(run("model.guide.label"), "Docker 不可用");
  await run(`check = undefined; act('case-refresh')`);
  assert.equal(run("model.guide.label"), "待复查");
  await run(`check = {...row.preflight,missing_environment:['MODEL_NAME']}; act('case-refresh')`);
  assert.match(run("model.guide.issues.join()"), /MODEL_NAME/);
  await run(`check = {...row.preflight,broker_error:'max_calls 超过 Broker 上限'}; act('case-refresh')`);
  assert.match(run("model.guide.issues.join()"), /max_calls/);
  assert.ok(!run("model.guide.ready"));
  await run(`check = row.preflight; act('case-refresh')`);
  assert.equal(run("model.guide.ready"), true);
  assert.equal(run("requests.length"), 0);
});

test("case preflight rejects check failures and a late response after leaving", async (t) => {
  const run = agent();
  t.after(() => run("window.rsiAgent.leave()"));
  await run(`api = async () => {throw Error('offline')}; act('case', 'artifact:cannbench'); act('case-plan')`);
  assert.equal(run("model.guide.label"), "待复查");
  await run(`api = async () => state.catalog; act('case-refresh')`);
  run(`api = () => new Promise(resolve => finish = resolve); act('case', 'artifact:cannbench');
    act('case-plan'); window.rsiAgent.leave(); finish(state.catalog)`);
  await settle();
  assert.equal(run("requests.length"), 0);
});

test("recommendations rank ready templates first and deduplicate benchmark variants", (t) => {
  const run = agent();
  t.after(() => run("window.rsiAgent.leave()"));
  run(`const row = state.catalog.experiments[0]; state.catalog.experiments = [
    {...row, missing:['docker']}, {...row, benchmark:'aime', path:'a1', missing:['tool']},
    {...row, benchmark:'aime', path:'a2'}, {...row, benchmark:'searchqa', path:'s'},
    {...row, benchmark:'unknown', path:'custom'}, {...row, benchmark:'baseline',max_attempts:0},
    {...row, benchmark:'frozen',frozen_only:true}, {...row, benchmark:'invalid',error:'broken'}
  ]; window.rsiAgent.enter(state.root, '', true)`);
  assert.equal(run("model.caseChecks.map(c => c.path).join(',')"), "s,a2,custom,artifact:cannbench");
  assert.equal(run("requests.length"), 0);
});

test("standalone cards show the reviewed epoch budget and block missing shortcut settings", (t) => {
  const run = agent();
  t.after(() => run("window.rsiAgent.leave()"));
  run(`window.rsiLabHost.runtime = 'standalone';
    const template = {...state.catalog.experiments[0], origin:'example', backend:'liteagent', method:'gepa',
      path:'quick', benchmark:'searchqa', rounds_per_epoch:2, max_attempts:100, round_limit:null};
    state.catalog.experiments = [{...template, quick_num_epochs:1}];
    window.rsiAgent.enter(state.root, '', true)`);
  assert.match(run("model.caseChecks[0].strategy"), /1 个周期，最多优化 2 轮.*100 次/);
  run(`state.catalog.experiments = [{...template, quick_error:'无法读取预算'}];
    window.rsiAgent.enter(state.root, '', true)`);
  assert.ok(!run("model.caseChecks[0].ready"));
  assert.equal(run("model.caseChecks[0].issues[0]"), "无法读取预算");
});

test("home cases distinguish GEPA epochs, fixed plans and legacy attempt caps", (t) => {
  const run = agent();
  t.after(() => run("window.rsiAgent.leave()"));
  run(`const template={...state.catalog.experiments[0],origin:'example',backend:'liteagent',method:'gepa',
    max_attempts:100,round_limit:null};
    state.catalog.experiments=[
      {...template,benchmark:'searchqa',path:'large',rounds_per_epoch:12},
      {...template,benchmark:'searchqa',path:'small',rounds_per_epoch:2,counts:{train:6,val:3,test:3}},
      {...template,benchmark:'aime',path:'aime',rounds_per_epoch:5,counts:{train:15,val:5,test:10}}];
    window.rsiAgent.enter(state.root,'',true)`);
  assert.equal(run("model.caseChecks.find(c=>c.path==='small').strategy"), "每周期 2 轮 · 共 12 题");
  assert.equal(run("model.caseChecks.find(c=>c.path==='aime').strategy"), "每周期 5 轮 · 共 30 题");
  run(`state.catalog.experiments=[{...template,path:'fixed',benchmark:'searchqa',round_limit:4},
    {...template,path:'legacy',benchmark:'aime',round_limit:undefined}];
    window.rsiAgent.enter(state.root,'',true)`);
  assert.match(run("model.caseChecks.find(c=>c.path==='fixed').strategy"), /最多 4 轮/);
  assert.doesNotMatch(run("model.caseChecks.find(c=>c.path==='legacy').strategy"), /100 轮/);
});

test("home cases keep stable titles, size and lightweight defaults across catalog refreshes", (t) => {
  const run = agent();
  t.after(() => run("window.rsiAgent.leave()"));
  run(`const sample={...state.catalog.experiments[0],origin:'example',backend:'liteagent',method:'component',
      counts:{train:8,val:4,test:4},scope:{rules:[{component:'skill'}]},max_attempts:1};
    const rows=['gpqa','mbpp'].flatMap(benchmark=>[
      {...sample,benchmark,path:benchmark+'-full',max_attempts:25},
      {...sample,benchmark,path:benchmark+'-small',name:benchmark+'-skill-tsi'}]);
    const showCases=()=>{state.catalog.experiments=rows;window.rsiAgent.enter(state.root,'',true)};
    showCases()`);
  assert.equal(run("model.caseChecks.map(c=>c.title).join()"), "MBPP 代码生成,GPQA 科学推理");
  assert.equal(run("model.caseChecks[0].meta"), "LiteAgent · 单技能优化");
  assert.equal(run("model.caseChecks[0].strategy"), "最多 1 轮 · 共 16 题");
  assert.equal(run("model.caseChecks.map(c=>c.path).join()"), "mbpp-small,gpqa-small");
  run("rows.reverse();showCases()");
  assert.equal(run("model.caseChecks.map(c=>c.path).join()"), "mbpp-small,gpqa-small");
  run("rows.find(r=>r.path==='mbpp-small').missing=['docker'];showCases()");
  assert.equal(run("model.caseChecks[0].path"), "mbpp-full");
  assert.match(run("model.caseChecks[0].strategy"), /25 轮/);
  assert.equal(run("requests.length"), 0);
});

test("unregistered case labels use the scenario or benchmark without leaking recipe names or partial counts", (t) => {
  const run = agent();
  t.after(() => run("window.rsiAgent.leave()"));
  run(`const item={...state.catalog.experiments[0],name:'assistant-generated-123',counts:{train:8}};
    state.catalog.experiments=[
      {...item,benchmark:'new_task',path:'new',scenario_label:'new-task-skill-tsi'},
      {...item,benchmark:'paper_refinement',path:'paper',scenario_label:'LaTeX 论文修订'}];
    window.rsiAgent.enter(state.root,'',true)`);
  assert.equal(run("model.caseChecks.map(c=>c.title).join()"), "New task,LaTeX 论文修订");
  assert.doesNotMatch(run("model.caseChecks[0].strategy"), /题/);
});

test("case refresh cannot silently substitute another recipe for the selected benchmark", async (t) => {
  const run = agent();
  t.after(() => run("window.rsiAgent.leave()"));
  run(`api = async () => ({experiments:[{...state.catalog.experiments[0],path:'replacement'}]});
    act('case','artifact:cannbench')`);
  await run("act('case-plan')");
  assert.equal(run("model.guide.label"), "模板已变更");
  assert.equal(run("requests.length"), 0);
});

test("unified case panel surfaces notices and merges probe issues with image build hints", async (t) => {
  const run = agent();
  t.after(() => run("window.rsiAgent.leave()"));
  await run(`const base = state.catalog.experiments[0];
    state.catalog.experiments = [{...base, benchmark:'aime', path:'examples/aime/recipe.yaml',
      preflight:{docker_required:false, docker:null, missing_images:[], missing_environment:[],
        notices:['正式批准并启动实验时，若本机尚无缓存将自动联网下载评测数据']}}];
    api = async () => state.catalog;
    act('case','examples/aime/recipe.yaml')`);
  assert.equal(run("model.guide.ready"), true);
  assert.equal(run("model.guide.label"), "本地就绪 · 首次需联网");
  assert.equal(run("model.guide.notices[0]"), "正式批准并启动实验时，若本机尚无缓存将自动联网下载评测数据");
  assert.equal(run("requests.length"), 0);

  await run(`state.catalog.experiments = [{...base, benchmark:'aime', path:'examples/aime/recipe.yaml',
      preflight:{docker_required:true, docker:true, missing_images:['appworld:local'],
        build:'docker build -t appworld:local .', missing_environment:[], issues:['缺少 Python 模块 openpyxl']}}];
    act('case-refresh')`);
  const merged = run("model.guide.issues.join(' | ')");
  assert.match(merged, /openpyxl/);
  assert.match(merged, /appworld:local/);
  assert.match(merged, /docker build -t appworld:local/);

  await run(`state.catalog.experiments = [{...base, benchmark:'aime', path:'examples/aime/recipe.yaml',
      preflight:{docker_required:true, docker:true, missing_images:['appworld:local'],
        build:'docker build -t appworld:local .', missing_environment:[], issues:['缺少本地 Docker 镜像：appworld:local']}}];
    act('case-refresh')`);
  assert.equal(run("model.guide.label"), "缺少运行镜像");
  assert.equal(run("model.guide.issues.filter(i => i.includes('appworld:local')).length"), 2);
});

test("manual config and gallery display and block missing_images and missing_environment", async () => {
  const { run, element } = app();
  run(`const writes = [];
    post = async (url, payload) => { writes.push({url, payload}); return {}; };
    state.catalog = {experiments:[{path:'demo', benchmark:'tank_arena', optimization_objects:['artifact'],
      preflight:{docker_required:true, docker:true, missing_images:['demo:local'],
        missing_environment:['DEMO_TOKEN'], notices:['需要联网拉数']}}]};
    $('baseSelect').value = 'demo';
    state.health = {docker_available:true};
    refreshImageHealth()`);
  const hint = element("configHint").innerHTML;
  assert.match(hint, /缺少镜像：demo:local/);
  assert.match(hint, /缺少环境变量：DEMO_TOKEN/);
  assert.match(hint, /需要联网拉数/);
  run("$('confirmRun').checked = true; $('expName').value = 'demo-run'");
  await run("createAndRun()");
  assert.equal(run("writes.filter(c => c.url === '/api/start').length"), 0);

  const tankPreset = run("GALLERY_PRESETS.find(item => item.caseId === 'tank-arena')");
  assert.equal(tankPreset.image, undefined);
  run(`state.gallery = GALLERY_PRESETS.find(item => item.caseId === 'tank-arena');
    state.catalog.experiments[0].path = 'artifact:tank_arena';
    $('baseSelect').value = 'artifact:tank_arena';
    $('confirmRun').checked = true;
    updateGalleryDependencies()`);
  assert.equal(run("galleryRunBlocked()"), true);
  assert.match(element("galleryDependencies").textContent, /demo:local/);
  assert.match(element("galleryDependencies").textContent, /DEMO_TOKEN/);
});

test("orbit separates baseline from current round and hides evolution for evaluation only", async (t) => {
  const run = agent();
  t.after(() => run("window.rsiAgent.leave()"));
  run("window.rsiAgent.enter(state.root, started.id, true)");
  await settle();
  await run(`detail.phase.attempts_started=0; detail.calls=[];
    detail.evaluation_progress=[{evaluation_id:'baseline',split:'val',evaluated_questions:0,question_count:16}];
    act('monitor-refresh')`);
  assert.equal(run("model.monitor.orbit.baseline"), true);
  assert.equal(run("model.monitor.orbit.progress"), "val · 已评 0/16 题");
  await run(`detail.phase.attempts_started=2;
    detail.round_progress={rounds:[{branches:[{attempt_id:'new'}]}]};
    detail.calls=[{stage:'rollout',attempt_id:'old',status:'failed'}, {stage:'rollout',attempt_id:'new',status:'running'}];
    detail.evaluation_progress.push({attempt_id:'new',split:'train',evaluated_questions:10,question_count:32});
    act('monitor-refresh')`);
  assert.equal(run("model.monitor.orbit.baseline"), false);
  assert.match(run("model.monitor.orbit.byStage.rollout.join()"), /10\/32/);
  assert.doesNotMatch(run("model.monitor.orbit.byStage.rollout.join()"), /old/);
  assert.equal(run('model.stages.find(s=>s.stage==="rollout").tone'), "active");
  await run(`detail.optimization_flow='evaluation'; act('monitor-refresh')`);
  assert.equal(run("model.monitor.orbit.enabled"), true);
  assert.equal(run("model.monitor.orbit.evaluationOnly"), true);
  assert.equal(run("model.monitor.orbit.history.tabs.length"), 0);
  assert.equal(run("model.monitor.orbit.panels.gate"), undefined);
  assert.equal(run("requests.length"), 0);
});

test("Agent separates failed round, selected version and final audit, including replay and bounded evidence", async (t) => {
  const run = agent();
  t.after(() => run("window.rsiAgent.leave()"));
  run(`const reason='InvalidOperatorOutput: Invalid structured diagnosis: Invalid task_ids references';
    const selected='04151a8d8ca8abcdef';
    detail={...detail, source_checkpoint:'round:1',selected_version:selected,
      config:{primary_metric:'correct', metric_definitions:{correct:{format:'percent'}},
        operators:{diagnose:'Diagnosis', optimize:'Optimize',filter:'Filter',gate:'Gate'}},
      attempts:[{attempt_id:'a',status:'promoted',candidate_snapshot_id:selected},
        {attempt_id:'b',status:'rejected_gate'}, {attempt_id:'c',status:'failed',reason}],
      calls:[{stage:'diagnose',attempt_id:'a',status:'completed',finished_at:1},
        {stage:'diagnose',attempt_id:'c',call_id:'c:diagnose',status:'failed',reason,finished_at:3,details_available:true}],
      round_progress:{rounds:['a','b','c'].map((id,i)=>({round:i+2,committed:true,
        branches:[{attempt_id:id,finished:true}]}))},
      evaluation_progress:[{evaluation_id:'test-audit',split:'test',snapshot_id:selected,
        question_count:32,evaluated_questions:10,reported:false}]};
    const reads=[];
    api=async url=>{reads.push(url);return url.startsWith('/api/run?') ? detail : {text:'record'}};
    window.rsiAgent.enter(state.root,'',true,detail.name)`);
  await settle();
  assert.equal(run("model.runStatus"), "最终评测中");
  assert.equal(run("model.monitor.orbit.history.tabs.map(t=>t.status).join()"), "已继承,已晋级,未晋级,异常,进行中");
  assert.match(run("model.monitor.orbit.history.notice"), /第 4 轮异常.*第 2 轮晋级.*无需干预/);
  assert.equal(run("model.stages.map(s=>s.caption).join()"), "输出校验失败,已跳过,已跳过,已跳过");
  assert.match(run("model.monitor.orbit.panels.diagnose.issue.text"), /任务编号/);
  assert.match(run("model.monitor.orbit.panels.diagnose.issue.impact"), /未生成/);
  assert.equal(run("model.metrics.find(m=>m.copy).copy"), "04151a8d8ca8abcdef");
  run("act('round',2)");
  await run("act('monitor-refresh')");
  assert.equal(run("model.monitor.orbit.history.key"), 2);
  assert.equal(run("model.monitor.orbit.progress"), "");
  assert.equal(run("model.monitor.orbit.panels.diagnose.issue"), undefined);
  assert.equal(run("model.stages[0].tone"), "done");
  assert.equal(run("model.canStop"), true);
  assert.equal(run("model.messages.filter(m=>m.highlight).length"), 3);
  assert.ok(run("reads.every(url=>url.startsWith('/api/run?'))"));
  run("act('round',null)");
  await run("act('record',{callId:'c:diagnose',part:'result',offset:42})");
  assert.match(run("reads.at(-1)"), /call-record.*name=run-1.*call_id=c%3Adiagnose.*part=result.*offset=42/);
  await run(`detail.status='failed'; detail.execution={status:'interrupted',source:'container'};
    Object.assign(detail.evaluation_progress[0],{complete:true,coverage:1,evaluated_questions:32});
    detail.metrics={test:{correct:0.8125}};
    detail.evaluations=[{...detail.evaluation_progress[0],metrics:detail.metrics.test}];
    act('monitor-refresh')`);
  assert.equal(run("model.runStatus"), "失败");
  assert.match(run("model.stage"), /容器.*中断.*最终评测记录/);
  assert.equal(run("model.monitor.orbit.history.tabs.at(-1).status"), "已完成");
  assert.match(run("model.messages.at(-1).text"), /最终评测已完成.*正确率/);
  assert.equal(run("model.metrics.at(-1).label"), "测试集正确率");
  assert.equal(run("model.canStop || model.canResume"), false);
  await run(`detail.execution={status:'exited',source:'job'};
    detail.status_detail='最终评测覆盖率为 0%，请核对 Broker 策略';
    Object.assign(detail.evaluation_progress[0],{coverage:0,evaluated_questions:0,failed_samples:32});
    detail.calls.at(-1).reason='InvalidOperatorOutput: Broker create failed (HTTP 400)';
    act('monitor-refresh')`);
  assert.equal(run("model.monitor.orbit.history.tabs.at(-1).status"), "执行失败");
  assert.match(run("model.stage"), /覆盖率为 0%/);
  assert.equal(run("model.stages[0].caption"), "任务创建失败");
  assert.equal(run("requests.length"), 0);
});

test("parallel rounds wait for commit, preserve raw failures and avoid inferring skipped siblings", async (t) => {
  const run = agent();
  t.after(() => run("window.rsiAgent.leave()"));
  run(`detail.round_progress={mode:'parallel',rounds:[{round:1,committed:false,branches:[
      {attempt_id:'a',finished:true,status:'failed'}, {attempt_id:'b',finished:true,status:'promoted'}]}]};
    detail.config.operators.diagnose='Diagnosis';
    detail.calls=[{attempt_id:'a',stage:'diagnose',status:'failed',finished_at:1,reason:'unclassified'}];
    window.rsiAgent.enter(state.root,'',true,detail.name)`);
  await settle();
  assert.equal(run("model.monitor.orbit.history.tabs[0].status"), "进行中");
  await run("detail.round_progress.rounds[0].committed=true; act('monitor-refresh')");
  assert.equal(run("model.monitor.orbit.history.tabs[0].status"), "部分异常");
  assert.match(run("model.monitor.orbit.panels.diagnose.issue.text"), /unclassified/);
  assert.equal(run('model.stages.some(s=>s.caption==="已跳过")'), false);
});

test("independent orbit panels keep stage events and worker tasks out of unrelated views", async (t) => {
  const run = agent();
  t.after(() => run("window.rsiAgent.leave()"));
  run("window.rsiAgent.enter(state.root, started.id, true)");
  await settle();
  await run(`detail.events=[{kind:'global-only'}, {kind:'trace-only',stage:'diagnose',attempt_id:'a'},
    {kind:'previous',stage:'diagnose',attempt_id:'b'}];
    detail.round_progress={rounds:[{round:2, branches:[{attempt_id:'a'}]}]};
    detail.calls=[{attempt_id:'a',stage:'optimize',workers:[{execution_id:'worker-job'}]}];
    detail.evaluation_progress=[{attempt_id:'a',split:'train',evaluated_questions:0,question_count:8}];
    act('monitor-refresh')`);
  run("const panels=model.monitor.orbit.panels");
  assert.equal(run("Object.keys(panels).length"), 10);
  assert.equal(run("new Set(Object.values(panels).map(p=>p.intro)).size"), 10);
  assert.equal(run("panels.rollout.progress[0].value"), 0);
  assert.equal(run("panels.gate.progress.length"), 0);
  assert.match(run("panels.diagnose.records.join()"), /trace-only/);
  assert.doesNotMatch(run("JSON.stringify(panels)"), /global-only|previous/);
  assert.match(run('panels["优化执行器"].records.join()'), /worker-job/);
  assert.doesNotMatch(run('JSON.stringify(panels["评测基准"])'), /worker-job|trace-only/);
  assert.match(run("model.monitor.events.join()"), /global-only/);
  assert.equal(run("requests.length"), 0);
});

test("ring monitor refreshes events and failure reason without posting or changing chat", async (t) => {
  const run = agent();
  t.after(() => run("window.rsiAgent.leave()"));
  run("window.rsiAgent.enter(state.root, started.id, true)");
  await settle();
  run("const before = model.messages.length; detail.events = [{kind:'first'}, {kind:'last'}]");
  await run("act('monitor-refresh')");
  assert.equal(run("model.monitor.events[0]"), "last");
  await run(
    "detail.status='failed'; detail.status_detail='External Broker has no call budget for the selected model'; act('monitor-refresh')",
  );
  assert.match(run("model.monitor.reason"), /调用预算/);
  assert.equal(run("model.messages.length"), run("before"));
  assert.equal(run("requests.length"), 0);
});

function beeHarness({ runtime = "plugin", assistant = true, page = "new" } = {}) {
  const elements = new Map();
  const storage = new Map();
  const winListeners = new Map();
  function makeEl(id) {
    if (!elements.has(id)) {
      const node = {
        id,
        hidden: false,
        disabled: false,
        value: "",
        textContent: "",
        href: "",
        open: false,
        style: {},
        dataset: {},
        className: "",
        listeners: new Map(),
        children: [],
        addEventListener(name, fn) {
          this.listeners.set(name, fn);
        },
        setAttribute(name, val) {
          this[name] = val;
        },
        getAttribute(name) {
          return this[name];
        },
        replaceChildren(...items) {
          this.children = items;
        },
        appendChild(child) {
          this.children.push(child);
          return child;
        },
        getBoundingClientRect() {
          return { left: 20, top: 20, width: 96, height: 96 };
        },
        setPointerCapture() {},
        hasPointerCapture() {
          return false;
        },
        releasePointerCapture() {},
        showModal() {
          this.open = true;
        },
        close() {
          this.open = false;
          this.listeners.get("close")?.();
        },
        focus() {},
      };
      elements.set(id, node);
    }
    return elements.get(id);
  }
  const calls = [];
  const reviewJob = {
    id: "b".repeat(32),
    action_proposal: {
      proposal_id: "bee-id",
      thread_id: "b".repeat(32),
      action: "run_start",
      config_sha256: "a".repeat(64),
      status: "pending",
    },
    status: "review",
    revision: 1,
    can_revise: true,
    message: "方案已生成，请核对后确认运行。",
    preview: "name: demo\nloop:\n  max_attempts: 1\n",
    summary: {
      dataset: "SearchQA",
      optimization_object: "harness",
      backend: "liteagent",
      max_attempts: 1,
      template: "examples/searchqa/recipe.yaml",
    },
  };
  let activePage = page;
  const context = vm.createContext({
    $: makeEl,
    document: {
      getElementById: makeEl,
      createElement: (tag) => {
        const child = {
          tag,
          localName: tag,
          classList: { add() {} },
          className: "",
          textContent: "",
          children: [],
          setAttribute(name, val) {
            this[name] = val;
          },
          appendChild(node) {
            this.children.push(node);
            return node;
          },
          append(...nodes) {
            this.children.push(...nodes);
          },
          replaceChildren(...items) {
            this.children = items;
          },
        };
        return child;
      },
    },
    window: {
      rsiLabHost: { runtime, capabilities: { assistant } },
      addEventListener(name, fn) {
        winListeners.set(name, fn);
      },
    },
    labStorage: {
      getItem: (k) => (storage.has(k) ? storage.get(k) : null),
      setItem: (k, v) => storage.set(k, String(v)),
      removeItem: (k) => storage.delete(k),
    },
    assistantEnabled: () => Boolean(assistant),
    assistantJobKey: (root) => `rsiLabExperimentAssistant:${root}`,
    currentRoute: () => ({ page: activePage }),
    setRoutePage: (nextPage) => {
      activePage = nextPage;
      winListeners.get("hashchange")?.();
    },
    runRoute: (name) => `#/runs/${encodeURIComponent(name)}`,
    state: { root: "/project", catalog: { experiments: [] } },
    location: { hash: page === "agent" ? "#/agent" : "#/new" },
    innerWidth: 1280,
    innerHeight: 800,
    toast() {},
    setTimeout,
    clearTimeout,
    URLSearchParams,
    console,
    api: async (url) => {
      calls.push({ method: "GET", url });
      return reviewJob;
    },
    post: async (url, body) => {
      calls.push({ method: "POST", url, body });
      if (url.endsWith("/approve"))
        return { ...reviewJob, status: "started", run_name: "assistant-run-1", can_revise: false };
      return reviewJob;
    },
  });
  vm.runInContext(
    fs.readFileSync(path.join(__dirname, "../../../corsi/lab/static/assistant-store.js"), "utf8"),
    context,
  );
  vm.runInContext(
    fs.readFileSync(path.join(__dirname, "../../../corsi/lab/static/experiment-assistant.js"), "utf8"),
    context,
  );
  return { context, makeEl, storage, calls, reviewJob, run: (src) => vm.runInContext(src, context) };
}

test("standalone and plugin #/new both enable the floating bee when assistant is enabled and #/agent hides it", () => {
  for (const runtime of ["standalone", "plugin"]) {
    const { makeEl, run } = beeHarness({ runtime, assistant: true, page: "new" });
    assert.equal(run("window.rsiAssistantStore.beeEnabled()"), true, runtime);
    assert.equal(makeEl("experimentBee").hidden, false, runtime);

    run("setRoutePage('agent')");
    assert.equal(makeEl("experimentBee").hidden, true, runtime);
  }
  const disabled = beeHarness({ runtime: "plugin", assistant: false, page: "new" });
  assert.equal(disabled.run("window.rsiAssistantStore.beeEnabled()"), false);
  assert.equal(disabled.makeEl("experimentBee").hidden, true);
});

test("floating bee renders conversation messages from store and API fallback, and clears them on clearJob", async () => {
  const { makeEl, run } = beeHarness({ runtime: "standalone", assistant: true, page: "new" });
  const bee = makeEl("experimentBee");
  bee.listeners.get("click")({ detail: 0 });

  // 1. Direct conversation persistence via setConversation / getConversation (without publish messages)
  assert.equal(run("typeof window.rsiAssistantStore.setConversation === 'function'"), true);
  assert.equal(run("typeof window.rsiAssistantStore.getConversation === 'function'"), true);
  run(`window.rsiAssistantStore.setConversation('/project', '${"a".repeat(32)}', [
    { role: 'user', text: '帮我规划 SearchQA' },
    { role: 'assistant', text: '已生成 1 轮方案。' },
  ])`);
  assert.equal(run(`window.rsiAssistantStore.getConversation('/project', '${"a".repeat(32)}').length`), 2);
  run(`window.rsiAssistantStore.publish('/project', {
    id: '${"a".repeat(32)}',
    status: 'review',
    revision: 1,
    can_revise: true,
    message: '方案已就绪',
    preview: 'name: demo',
  }, 'agent')`);
  const convText = JSON.stringify(makeEl("assistantMessages").children);
  assert.match(convText, /帮我规划 SearchQA/);
  assert.match(convText, /已生成 1 轮方案/);

  // 2. Fallback rendering from API events / reply when store has no explicit conversation list
  run(`window.rsiAssistantStore.clearJob('/project', 'agent')`);
  assert.equal(makeEl("assistantMessages").children.length, 0);
  assert.equal(run(`window.rsiAssistantStore.getConversation('/project', '${"a".repeat(32)}').length`), 0);

  run(`window.rsiAssistantStore.publish('/project', {
    id: '${"b".repeat(32)}',
    status: 'review',
    revision: 1,
    can_revise: true,
    events: ['读取技能 · corsi-experiment'],
    reply: '推荐使用 SearchQA 模板。',
    message: '方案已生成',
    preview: 'name: fallback-demo',
  }, 'agent')`);
  const fallbackText = JSON.stringify(makeEl("assistantMessages").children);
  assert.match(fallbackText, /读取技能 · corsi-experiment/);
  assert.match(fallbackText, /推荐使用 SearchQA 模板/);

  // 3. Clearing job empties #assistantMessages
  run(`window.rsiAssistantStore.clearJob('/project', 'agent')`);
  assert.equal(makeEl("assistantMessages").children.length, 0);
});

test("WorkSwarm plugin #/new shows the bee and shares assistant-store for plan, revise, and start", async () => {
  const { makeEl, calls, storage, run } = beeHarness({ runtime: "plugin", assistant: true });
  const bee = makeEl("experimentBee");
  assert.equal(run("window.rsiAssistantStore.beeEnabled()"), true);
  assert.equal(bee.hidden, false);

  // Dragging saves anchor position without opening modal.
  bee.listeners.get("pointerdown")({ button: 0, pointerId: 1, clientX: 20, clientY: 20 });
  bee.listeners.get("pointermove")({ pointerId: 1, clientX: 120, clientY: 140 });
  bee.listeners.get("pointerup")({ pointerId: 1 });
  assert.ok(storage.has("rsiLabExperimentBee"));

  // Clicking opens the dialog and submitting calls /api/experiment-assistant through the shared store.
  bee.listeners.get("click")({ detail: 0 });
  assert.equal(makeEl("experimentAssistant").open, true);
  makeEl("assistantPrompt").value = "用 SearchQA 跑一轮演进";
  await makeEl("assistantForm").listeners.get("submit")({ preventDefault() {} });
  assert.equal(calls[0].method, "POST");
  assert.equal(calls[0].url, "/api/experiment-assistant");
  assert.equal(calls[0].body.action, "plan");
  assert.equal(makeEl("assistantRun").hidden, false);
  assert.equal(makeEl("assistantRevision").hidden, false);
  assert.equal(makeEl("assistantOpenHome").href, `#/agent/${"b".repeat(32)}`);

  // Revising sends the feedback text back to the same job & revision via the shared store.
  makeEl("assistantFeedback").value = "改成 2 轮演进";
  makeEl("assistantFeedback").listeners.get("input")?.();
  assert.equal(makeEl("assistantRevise").disabled, false);
  await makeEl("assistantRevise").listeners.get("click")();
  assert.equal(calls[1].method, "POST");
  assert.equal(calls[1].url, "/api/experiment-assistant");
  assert.equal(calls[1].body.action, "plan");
  assert.equal(calls[1].body.id, "b".repeat(32));
  assert.equal(calls[1].body.revision, 1);
  assert.equal(calls[1].body.prompt, "改成 2 轮演进");
  const revisedConv = JSON.stringify(makeEl("assistantMessages").children);
  assert.match(revisedConv, /用 SearchQA 跑一轮演进/);
  assert.match(revisedConv, /改成 2 轮演进/);

  // Confirming run starts via shared store and navigates to run detail route.
  await makeEl("assistantRun").listeners.get("click")();
  assert.equal(calls[2].url, "/api/assistant/proposals/bee-id/approve");
  assert.equal("confirm" in calls[2].body, false);
  assert.equal(run("location.hash"), "#/runs/assistant-run-1");
  assert.equal(makeEl("experimentAssistant").open, false);
});

test("the standalone bee uses the home planner overrides only on the first message", async (t) => {
  const home = agent();
  t.after(() => home("window.rsiAgent.leave()"));
  home(`
    state.harnesses = {items:[{id:'jiuwenswarm', connected:true, ready:['planner']}]};
    state.modelConfig = {profiles:[{id:'main'},{id:'other'}], default_id:'main'};
    act('new'); act('runtime','jiuwenswarm'); act('planner-profile','other'); act('model','override');
    window.rsiAgent.leave(true);
  `);
  const { context, makeEl, calls } = beeHarness({ runtime: "standalone" });
  context.window.rsiAgent = home("window.rsiAgent");
  makeEl("experimentBee").listeners.get("click")({ detail: 0 });
  assert.equal(makeEl("assistantHarness").textContent, "JiuwenSwarm");
  for (const text of ["规划一个实验", "改为两轮"]) {
    makeEl("assistantPrompt").value = text;
    await makeEl("assistantForm").listeners.get("submit")({ preventDefault() {} });
  }
  assert.equal(calls[0].body.planner_runtime, "jiuwenswarm");
  assert.equal(calls[0].body.planner_profile, "other");
  assert.equal(calls[0].body.planner_model, "override");
  assert.equal(calls[1].body.revision, 1);
  assert.equal(
    Object.keys(calls[1].body).some((key) => key.startsWith("planner_")),
    false,
  );
});

test("assistant-store synchronizes updates between agent.js and experiment-assistant.js", async () => {
  const { makeEl, run } = beeHarness({ runtime: "plugin", assistant: true });
  makeEl("experimentBee").listeners.get("click")({ detail: 0 });
  assert.equal(makeEl("assistantRun").hidden, true);
  run(`window.rsiAssistantStore.publish('/project', {
    id: '${"c".repeat(32)}',
    status: 'review',
    revision: 2,
    can_revise: true,
    message: '来自 Agent 首页的新方案',
    preview: 'name: synced',
    summary: { dataset: 'SearchQA', max_attempts: 2 },
  }, 'agent')`);
  assert.equal(makeEl("assistantRun").hidden, false);
  assert.equal(makeEl("assistantYaml").textContent, "name: synced");
  assert.equal(makeEl("assistantOpenHome").href, `#/agent/${"c".repeat(32)}`);
});

test("late submitPlan after session switch does not repopulate labStorage or resurrect discarded plan", async (t) => {
  const run = agent();
  t.after(() => run("window.rsiAgent.leave()"));
  run(`
    let resolveLate;
    post = () => new Promise(resolve => { resolveLate = resolve; });
    act('new');
    act('send', '迟到的规划');
    resolveLater = () => resolveLate({
      id: '${"e".repeat(32)}',
      status: 'review',
      revision: 1,
      can_revise: true,
      preview: 'name: stale',
    });
  `);
  await settle();
  assert.equal(run(`act('new')`), false);
  run(`window.rsiAgent.enter(state.root, '', true, 'run-1'); resolveLater();`);
  await settle();
  assert.equal(run("labStorage.getItem(assistantJobKey(state.root))"), null);
  assert.equal(run("model.runName"), "run-1");
  assert.equal(run('model.jobId || ""'), "");
});

test("bee publish does not clobber active #/agent/run/<runName> route", async (t) => {
  const run = agent();
  t.after(() => run("window.rsiAgent.leave()"));
  run(`
    location.hash = '#/agent/run/run-1';
    window.rsiAgent.enter(state.root, '', true, 'run-1');
  `);
  await settle();
  assert.equal(run("model.runName"), "run-1");
  run(`window.rsiAssistantStore.commitJob(state.root, {
    id: '${"f".repeat(32)}',
    status: 'review',
    revision: 1,
    can_revise: true,
    preview: 'name: bee-plan',
  }, 'bee', { remember: true })`);
  await settle();
  assert.equal(run("location.hash"), "#/agent/run/run-1");
  assert.equal(run("model.runName"), "run-1");
});

test("act(new) in agent.js clears #experimentBee in the same workspace", async (t) => {
  const { makeEl, run: beeRun } = beeHarness({ runtime: "plugin", assistant: true });
  beeRun(`window.rsiAssistantStore.commitJob('/project', {
    id: '${"d".repeat(32)}',
    status: 'review',
    revision: 1,
    can_revise: true,
    message: '现有方案',
    preview: 'name: active',
    summary: { dataset: 'SearchQA', max_attempts: 1 },
  }, 'agent', { remember: true })`);
  makeEl("experimentBee").listeners.get("click")({ detail: 0 });
  await settle();
  assert.equal(makeEl("assistantRun").hidden, false);

  const agentRun = agent();
  t.after(() => agentRun("window.rsiAgent.leave()"));
  const clearedEvents = [];
  agentRun("window.rsiAssistantStore = null");
  const fakeStore = {
    pendingProposal: () => null,
    storedJobId: () => "d".repeat(32),
    clearJob(root, source) {
      clearedEvents.push({ root, source });
      beeRun(`window.rsiAssistantStore.clearJob(${JSON.stringify(root)}, ${JSON.stringify(source)})`);
    },
    subscribe: () => () => {},
  };
  agentRun("window").rsiAssistantStore = fakeStore;
  agentRun("state.root = '/project'; window.rsiAgent.enter('/project', '', true);");
  await settle();
  agentRun("act('new')");
  assert.deepEqual(clearedEvents, [{ root: "/project", source: "agent" }]);
  assert.equal(makeEl("assistantRun").hidden, true);
  assert.equal(makeEl("assistantYaml").textContent, "");
});

test("Agent Home receives a bee submission that finishes after navigation", async (t) => {
  const run = agent();
  t.after(() => run("window.rsiAgent.leave()"));
  run(`window.rsiAgent.leave(true);
    window.rsiAgent.enter(state.root,'',true);
    window.rsiAssistantStore.commitJob(state.root,review,'bee',{messages:[{role:'user',text:'需求'}]})`);
  assert.equal(run("model.preview"), "name: sample");
  assert.equal(run("location.hash"), "#/agent/" + "a".repeat(32));
  assert.equal(run("requests.length"), 0);
});

test("restoring streamed text replaces the partial reply in the Agent and the bee cache", async (t) => {
  const run = agent();
  t.after(() => run("window.rsiAgent.leave()"));
  run(`const partial = [{role:'user',text:'需求'}, {role:'assistant',status:'streaming',text:'半句'}];
    const completed = {...review,reply:'完整回答',history:[partial[0],{role:'assistant',text:'完整回答'}]};
    const store = window.rsiAssistantStore;
    store.setConversation(state.root,review.id,partial);
    api = async () => completed;
    window.rsiAgent.enter(state.root,review.id,true)`);
  await settle();
  assert.equal(run("model.messages.map(m=>m.text).join('/')"), "需求/完整回答");
  run(`store.setConversation(state.root,review.id,partial);
    store.commitJob(state.root,completed,'bee')`);
  assert.equal(run("store.getConversation(state.root,review.id).map(m=>m.text).join('/')"), "需求/完整回答");
});

test("reopening or losing an approval response rechecks the card without replaying it", async () => {
  for (const runtime of ["standalone", "plugin"]) {
    const { context, makeEl, run, reviewJob } = beeHarness({ runtime });
    const open = () => makeEl("experimentBee").listeners.get("click")({ detail: 0 });
    const button = makeEl("assistantRun");
    run('window.rsiAssistantStore.rememberJob("/project","b".repeat(32))');
    open();
    await settle();
    assert.equal(button.disabled, false);
    makeEl("assistantClose").listeners.get("click")();
    open();
    assert.equal(button.disabled, true);
    assert.equal(makeEl("assistantReject").disabled, true);
    await settle();
    let attempts = 0;
    context.post = async () => {
      attempts++;
      throw new Error("response lost");
    };
    context.api = async () => ({
      ...reviewJob,
      status: "started",
      run_name: "already-started",
      action_proposal: { ...reviewJob.action_proposal, status: "executed" },
    });
    await button.listeners.get("click")();
    assert.equal(button.hidden, true);
    await button.listeners.get("click")();
    assert.equal(attempts, 1);
  }
});

test("a late status read cannot restore confirmation after a shared launch", async () => {
  const { context, makeEl, run, reviewJob } = beeHarness({ runtime: "standalone" });
  const open = () => makeEl("experimentBee").listeners.get("click")({ detail: 0 });
  run('window.rsiAssistantStore.rememberJob("/project","b".repeat(32))');
  open();
  await settle();
  makeEl("assistantClose").listeners.get("click")();
  let finish;
  context.api = () =>
    new Promise((resolve) => {
      finish = resolve;
    });
  open();
  run(`window.rsiAssistantStore.commitJob("/project",{
    id:"b".repeat(32),revision:1,status:"started",run_name:"active"},"agent")`);
  finish(reviewJob);
  await settle();
  assert.equal(makeEl("assistantRun").hidden, true);
  assert.match(makeEl("assistantOpenHome").textContent, /查看实验进度/);
});

test("reopening the bee while submitting keeps the pending job and does not submit twice", async () => {
  const { context, makeEl, run, reviewJob } = beeHarness({ runtime: "standalone" });
  const open = () => makeEl("experimentBee").listeners.get("click")({ detail: 0 });
  const submit = () => makeEl("assistantForm").listeners.get("submit")({ preventDefault() {} });
  let resolve;
  let submissions = 0;
  context.post = () => {
    submissions++;
    return new Promise((finish) => {
      resolve = finish;
    });
  };
  open();
  makeEl("assistantPrompt").value = "用 SearchQA 生成方案";
  const pending = submit();
  makeEl("assistantClose").listeners.get("click")();
  open();
  assert.equal(makeEl("assistantPrompt").disabled, true);
  await submit();
  assert.equal(submissions, 1);
  resolve(reviewJob);
  await pending;
  assert.equal(run('window.rsiAssistantStore.storedJobId("/project")'), reviewJob.id);
  assert.equal(makeEl("assistantYaml").textContent, reviewJob.preview);
  assert.equal(makeEl("assistantPrompt").disabled, false);
});

test("a late bee response cannot unlock a pending request in another workspace", async () => {
  const { context, makeEl, run, reviewJob } = beeHarness({ runtime: "standalone" });
  const responses = [];
  context.post = () => new Promise((resolve) => responses.push(resolve));
  const submit = () => {
    makeEl("experimentBee").listeners.get("click")({ detail: 0 });
    makeEl("assistantPrompt").value = "生成方案";
    return makeEl("assistantForm").listeners.get("submit")({ preventDefault() {} });
  };
  const first = submit();
  makeEl("assistantClose").listeners.get("click")();
  run('state.root = "/other"');
  const second = submit();
  responses[0](reviewJob);
  await first;
  assert.equal(makeEl("assistantPrompt").disabled, true);
  assert.equal(run('window.rsiAssistantStore.storedJobId("/other")'), "");
  responses[1]({ ...reviewJob, id: "c".repeat(32) });
  await second;
  assert.equal(makeEl("assistantPrompt").disabled, false);
  assert.equal(run('window.rsiAssistantStore.storedJobId("/other")'), "c".repeat(32));
});

test("a missing standalone session can be detached without deleting the experiment", async () => {
  const { context, makeEl, calls, run } = beeHarness({ runtime: "standalone" });
  run('window.rsiAssistantStore.rememberJob("/project", "d".repeat(32))');
  context.api = async () => {
    throw new Error("找不到这条实验助手任务");
  };
  makeEl("experimentBee").listeners.get("click")({ detail: 0 });
  await settle();
  assert.equal(makeEl("assistantNew").hidden, false);
  makeEl("assistantNew").listeners.get("click")();
  assert.equal(run('window.rsiAssistantStore.storedJobId("/project")'), "");
  assert.equal(makeEl("assistantNew").hidden, true);
  assert.equal(makeEl("assistantPrompt").disabled, false);
  makeEl("assistantPrompt").value = "使用 SearchQA";
  await makeEl("assistantForm").listeners.get("submit")({ preventDefault() {} });
  assert.equal(calls.length, 1);
  assert.equal(calls[0].body.action, "plan");
  assert.equal(calls[0].body.id, undefined);
});

test("standalone bee retries a failed restore before sending a revision to the same job", async () => {
  const { context, makeEl, calls, run, reviewJob } = beeHarness({ runtime: "standalone" });
  run('window.rsiAssistantStore.rememberJob("/project", "b".repeat(32))');
  const fetch = context.api;
  context.api = async () => {
    throw new Error("timeout");
  };
  makeEl("experimentBee").listeners.get("click")({ detail: 0 });
  await settle();
  const prompt = makeEl("assistantPrompt");
  const submit = () => makeEl("assistantForm").listeners.get("submit")({ preventDefault() {} });
  assert.equal(prompt.disabled, true);
  assert.match(makeEl("assistantStatus").textContent, /timeout/);
  assert.equal(makeEl("assistantOpenHome").href, "#/agent/" + reviewJob.id);
  prompt.value = "改成两轮";
  await submit();
  assert.equal(calls.length, 0);
  context.api = fetch;
  await submit();
  assert.deepEqual(
    calls.map((call) => call.method),
    ["GET"],
  );
  assert.equal(prompt.disabled, false);
  assert.equal(prompt.value, "改成两轮");
  await submit();
  assert.equal(calls[1].body.id, reviewJob.id);
  assert.equal(calls[1].body.revision, reviewJob.revision);
});

test("standalone bee handles help locally and revises the shared job through one input", async () => {
  const { makeEl, calls, run } = beeHarness({ runtime: "standalone" });
  makeEl("experimentBee").listeners.get("click")({ detail: 0 });
  const submit = async (text) => {
    makeEl("assistantPrompt").value = text;
    await makeEl("assistantForm").listeners.get("submit")({ preventDefault() {} });
  };
  await submit("我能说什么？");
  assert.equal(calls.length, 0);
  assert.equal(makeEl("assistantMessages").children.length, 2);
  await submit("用 SearchQA 跑一轮演进");
  assert.equal(makeEl("assistantRevision").hidden, true);
  assert.equal(calls[0].body.action, "plan");
  await submit("改成两轮");
  assert.equal(calls[1].body.id, "b".repeat(32));
  assert.equal(calls[1].body.revision, 1);
  assert.equal(run('window.rsiAssistantStore.getConversation("/project","b".repeat(32)).length'), 6);
});

test("shipped Agent view parses as a browser script", () => {
  const source = fs.readFileSync(path.join(__dirname, "../../../corsi/lab/static/agent-view.js"), "utf8");
  assert.doesNotThrow(() => new vm.Script(source));
});

test("standalone bee ignores a previously viewed run and asks for confirmation on a reviewed plan", async () => {
  const { makeEl, run, calls } = beeHarness({ runtime: "standalone" });
  run(fs.readFileSync(path.join(__dirname, "../../../corsi/lab/static/agent.js"), "utf8"));
  run('state.lastViewedRun = "other-run"');
  makeEl("experimentBee").listeners.get("click")({ detail: 0 });
  const submit = async (text) => {
    makeEl("assistantPrompt").value = text;
    await makeEl("assistantForm").listeners.get("submit")({ preventDefault() {} });
  };
  await submit("进度");
  assert.equal(calls.length, 0);
  assert.match(run('window.rsiAssistantStore.getConversation("/project", "").at(-1).text'), /没有关联实验/);
  await submit("用 SearchQA 跑一轮演进");
  await submit("启动实验");
  assert.equal(calls.length, 1);
  assert.equal(calls[0].body.action, "plan");
  assert.match(run('window.rsiAssistantStore.getConversation("/project","b".repeat(32)).at(-1).text'), /确认按钮/);
});

test("standalone bee keeps the running experiment bound when asking for progress or help", async () => {
  const { makeEl, run, calls, reviewJob } = beeHarness({ runtime: "standalone" });
  run(fs.readFileSync(path.join(__dirname, "../../../corsi/lab/static/agent.js"), "utf8"));
  Object.assign(reviewJob, { status: "started", run_name: "assistant-run-1", can_revise: false });
  run('window.rsiAssistantStore.rememberJob("/project", "b".repeat(32))');
  makeEl("experimentBee").listeners.get("click")({ detail: 0 });
  assert.equal(makeEl("assistantPrompt").disabled, true);
  await settle();
  run('window.rsiAgent.readProgress = async (root, name) => name === "assistant-run-1" ? "运行中" : "错误"');
  for (const text of ["进度", "我能说什么", "停止", "帮我改成三轮"]) {
    makeEl("assistantPrompt").value = text;
    await makeEl("assistantForm").listeners.get("submit")({ preventDefault() {} });
  }
  assert.equal(calls.length, 1);
  assert.equal(calls[0].method, "GET");
  assert.match(run('window.rsiAssistantStore.getConversation("/project","b".repeat(32))[1].text'), /运行中/);
  assert.equal(makeEl("assistantOpenHome").href, "#/agent/" + "b".repeat(32));
});

test("evaluation monitor shares stage evidence, actual test progress and bounded activity", async (t) => {
  const run = agent();
  t.after(() => run("window.rsiAgent.leave()"));
  run(`detail={name:detail.name,status:"running",job:{evaluate_only:true,current_step:"prepare"},
    config:{counts:{train:2,val:1,test:1},primary_metric:"correct"},phase:{attempts_started:0}};
    window.rsiAgent.enter(state.root,started.id,true)`);
  await settle();
  assert.equal(run("model.stages[0].tone"), "active");
  assert.equal(run("model.metrics.length"), 0);
  await run(`detail.job.current_step="run"; detail.phase.has_preparation=true; act("monitor-refresh")`);
  assert.equal(run("model.stages.map(s=>s.tone).join()"), "done,active,");
  await run(`detail.evaluation_progress=[
    {split:"test",snapshot_id:"snap",evaluated_questions:0,question_count:1},
    {split:"test",is_probe:true,evaluated_questions:1,question_count:3}];
    detail.events=Array(40).fill({kind:"agent_tool_started",tool_kind:"search",message:"hidden"});
    act("monitor-refresh")`);
  assert.equal(run("model.stages.map(s=>s.tone).join()"), "done,done,active");
  assert.equal(run("model.metrics[0].value"), "0 / 1");
  assert.equal(run("model.monitor.orbit.panels.evaluate.progress[0].total"), 1);
  assert.equal(run("model.monitor.events.length"), 30);
  assert.equal(run("model.monitor.events[0]"), "Agent 调用工具 · 搜索");
  assert.equal(run("model.monitor.orbit.tokens"), "等待回传");
  await run(`detail.status="failed"; detail.status_detail="评分失败";
    Object.assign(detail.evaluation_progress[0],{complete:true,coverage:0,failed_samples:1});
    detail.evaluations=[{split:"test",snapshot_id:"snap",complete:true,coverage:0,metrics:{correct:0}}];
    act("monitor-refresh")`);
  assert.equal(run("model.stages.at(-1).tone"), "failed");
  assert.equal(run("model.monitor.reason"), "评分失败");
  assert.doesNotMatch(run("model.metrics.map(m=>m.label).join()"), /轮次|正确率/);
  await run(`detail.status="completed";detail.status_detail="";
    Object.assign(detail.evaluation_progress[0],{coverage:1,evaluated_questions:1,failed_samples:0});
    detail.evaluations[0].coverage=1;
    detail.usage={summary:{tokens:312,complete:false},calls:2};
    Object.assign(detail.job,{started_at:"2026-12-28T09:00:00Z",finished_at:"2026-12-28T09:01:15Z"});
    act("monitor-refresh")`);
  assert.equal(run("model.stages.at(-1).tone"), "done");
  assert.equal(run("model.metrics.at(-1).value"), "0%");
  assert.match(run("model.metrics.map(m=>m.value).join()"), /1 分 15 秒/);
});

test("older evaluation reports restore completed stages without inventing question counts", () => {
  const { run } = app();
  run(`const legacy={status:"completed",config:{max_attempts:0},selected_version:"keep",
    evaluations:[{split:"test",snapshot_id:"keep",complete:true,coverage:1},
      {split:"test",snapshot_id:"other",complete:false}]}`);
  assert.equal(run("pipelineStages(legacy).map(s=>s.tone).join()"), "done,done,done");
  assert.equal(run("hasQuestionProgress(finalEvaluation(legacy))"), false);
  assert.equal(run("pipelineStages({...legacy, evaluations:[]}).some(s=>s.tone)"), false);
});

test("shared history resumes from each thread's cursor and ignores overlapping deliveries", async () => {
  for (const runtime of ["plugin", "standalone"]) {
    const { context, run } = beeHarness({ runtime, assistant: true });
    const requests = [];
    const id = "a".repeat(32);
    const events = [
      { thread_id: id, seq: 1, kind: "user_message", payload: { text: "查询进度" } },
      { thread_id: id, seq: 2, kind: "tool_step", payload: { steps: [{ label: "读取进度" }] } },
      { thread_id: id, seq: 3, kind: "assistant_message", payload: { delta: "第", offset: 0 } },
      { thread_id: id, seq: 4, kind: "assistant_message", payload: { text: "第二轮" } },
    ];
    context.api = async (url) => {
      requests.push(new URL(url, "http://localhost").searchParams.get("after_seq"));
      return { id, conversation_events: requests.length === 1 ? events.slice(0, 3) : events.slice(1) };
    };
    const store = run("window.rsiAssistantStore");
    assert.equal((await store.fetchStatus("/project", id)).history.length, 1);
    const result = await store.fetchStatus("/project", id);
    assert.equal(result.history.length, 2);
    assert.equal(result.history.at(-1).steps[0].label, "读取进度");
    assert.equal(result.history.at(-1).text, "第二轮");
    await assert.rejects(store.fetchStatus("/other", id), /对话记录不连续/);
    assert.deepEqual(requests, ["0", "3", "0"]);
  }
});

test("an interrupted SSE turn resumes via polling across Unicode deltas, tool resets and late frames", async () => {
  const { context, run } = beeHarness({ runtime: "standalone", assistant: true });
  const store = run("window.rsiAssistantStore");
  const id = "b".repeat(32);
  const root = "/project";
  const row = (seq, kind, payload) => ({ thread_id: id, seq, kind, payload });
  const frame = (seq, events) => ({
    id,
    status: "planning",
    stream: { incremental: true, seq },
    last_seq: seq,
    conversation_events: events,
  });
  const first = frame(2, [
    row(1, "user_message", { text: "检查运行" }),
    row(2, "assistant_message", { delta: "🔎", offset: 0 }),
  ]);
  const polls = [
    first,
    frame(6, [
      row(4, "assistant_message", { field: "reasoning", delta: "检查模板", offset: 0 }),
      row(5, "tool_step", { steps: [{ label: "读取模板" }] }),
      row(6, "assistant_message", { delta: "已读取", offset: 0 }),
    ]),
  ];
  const cursors = [];
  context.api = async (url) => {
    cursors.push(new URL(url, "http://localhost").searchParams.get("after_seq"));
    return polls.shift();
  };
  const handlers = {};
  context.EventSource = class {
    constructor(url) {
      assert.equal(new URL(url, "http://localhost").searchParams.get("after_seq"), "2");
    }
    addEventListener(type, listener) {
      handlers[type] = listener;
    }
    close() {}
  };
  assert.equal((await store.fetchStatus(root, id)).stream.text, "🔎");
  let update;
  const handle = store.openStream(root, id, {
    onFrame: (job) => {
      update = job;
    },
  });
  handlers.state({
    data: JSON.stringify(
      frame(4, [
        row(3, "assistant_message", { delta: "搜索", offset: 1 }),
        row(4, "assistant_message", { field: "reasoning", delta: "检查模板", offset: 0 }),
      ]),
    ),
  });
  assert.equal(update.stream.text, "🔎搜索");
  assert.equal(update.stream.reasoning, "检查模板");
  handlers.error();
  assert.equal(handle.closed, true);
  const resumed = await store.fetchStatus(root, id);
  assert.equal(resumed.stream.text, "已读取");
  assert.equal(resumed.stream.reasoning, "检查模板");
  assert.equal(resumed.steps[0].label, "读取模板");
  assert.equal(resumed.history.length, 1);
  polls.push(
    {
      id,
      status: "review",
      last_seq: 7,
      conversation_events: [row(7, "assistant_message", { text: "已完成" })],
    },
    first,
  );
  const done = await store.fetchStatus(root, id);
  assert.equal(done.history[1].text, "已完成");
  assert.equal(done.history[1].steps[0].label, "读取模板");
  assert.equal((await store.fetchStatus(root, id)).status, "review");
  polls.push(frame(8, [row(8, "assistant_message", { delta: "错位", offset: 2 })]), first);
  await assert.rejects(store.fetchStatus(root, id), /对话记录不连续/);
  assert.equal((await store.fetchStatus(root, id)).stream.text, "🔎");
  assert.deepEqual(cursors, ["0", "4", "6", "7", "7", "0"]);
});
