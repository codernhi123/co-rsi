// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import { fork } from 'node:child_process';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { BattleGame, PIECE_TYPES, TARGET_MODES } from './engine.mjs';

const request = JSON.parse(readFileSync(0, 'utf8'));
const { seed, roster, maxTicks, decisionMs, bedrockMs } = request;
const HOST = fileURLToPath(new URL('./policy-host.mjs', import.meta.url));
if (!Number.isInteger(seed) || seed < 1 || seed > 0xffffffff ||
    !Array.isArray(roster) || roster.length !== 6 || new Set(roster.map(p => p.id)).size !== 6 ||
    roster.some(p => typeof p.id !== 'string' || typeof p.source !== 'string') ||
    ![maxTicks, decisionMs, bedrockMs].every(n => Number.isSafeInteger(n) && n > 0)) {
  throw new Error('Invalid arena match');
}

function controller() {
  const child = fork(HOST, [], {
    execArgv: ['--permission', '--allow-fs-read=' + HOST, '--experimental-vm-modules',
      '--max-old-space-size=64'],
    stdio: ['ignore', 'ignore', 'ignore', 'ipc'],
    env: process.env.SystemRoot ? { SystemRoot: process.env.SystemRoot } : {},
  });
  child.on('error', () => {});
  const closed = new Promise(resolve => child.once('close', resolve));
  let decisionHostExpired = false;
  return {
    call(payload, deadline) {
      if (decisionHostExpired) return Promise.resolve({error: 'policy_timeout'});
      if (!child.connected) return Promise.resolve({error: 'policy_exit'});
      return new Promise(resolve => {
        const finish = result => {
          clearTimeout(timer);
          child.off('message', finish);
          child.off('close', exited);
          resolve(result);
        };
        const exited = () => finish({error: 'policy_exit'});
        const timer = setTimeout(() => {
          if (payload.input !== undefined) {
            // A late IPC reply has no request ID. Retire the host so it cannot
            // be mistaken for the response to another piece.
            decisionHostExpired = true;
            child.kill();
          }
          finish({error: 'policy_timeout'});
        }, deadline);
        child.once('message', finish);
        child.once('close', exited);
        child.send(payload, error => { if (error) exited(); });
      });
    },
    stop() {
      if (child.exitCode === null && child.signalCode === null) child.kill();
      return closed;
    },
  };
}

function observation(game, player) {
  const snapshot = game.getAISnapshot(player.id);
  const actions = game.getLegalPlacements(player.id);
  if (!snapshot || !PIECE_TYPES.includes(snapshot.current.type) ||
      snapshot.board.length !== snapshot.rows * snapshot.cols ||
      actions.some(a => !Number.isInteger(a.rotation) || a.rotation < 0 || a.rotation > 3 ||
        !Number.isInteger(a.x) || !Number.isInteger(a.y) || a.cells.length !== 4 ||
        a.cells.some(([x, y]) => !Number.isInteger(x) || x < 0 || x >= snapshot.cols ||
          !Number.isInteger(y) || y < 0 || y >= snapshot.rows))) {
    throw new Error('Invalid engine observation or legal placement');
  }
  return {snapshot: {...snapshot, board: Array.from(snapshot.board)}, actions};
}

function plan(current, action) {
  if (!action) return [];
  const turns = (action.rotation - current.rot + 4) % 4;
  const dx = action.x - current.x;
  return [...Array(turns).fill('rotateCW'),
    ...Array(Math.abs(dx)).fill(dx < 0 ? 'moveLeft' : 'moveRight'), 'hardDrop'];
}

const game = new BattleGame({
  seed, players: roster.map(({id}) => ({id, type: 'ai'})),
  targetMode: TARGET_MODES.RANDOM, bedrockIntervalMs: bedrockMs,
}).start();
const slots = roster.map(() => ({host: controller(), piece: -1, queue: [], wait: 0, cooldown: 0}));
// Recording never participates in physics or action selection.
const recording = request.capture !== 'result';
if (!recording) {
  game.takeSnapshot = () => {};
  game.snapshots = [];
}
const decisions = [];
const invalid = {};
try {
  const ready = await Promise.all(slots.map(({host}, i) =>
    host.call({source: roster[i].source, timeout: decisionMs}, 3000)));
  ready.forEach((result, i) => {
    if (result.ready !== true) invalid[roster[i].id] = result.error ?? 'initialization_error';
  });
  while (!Object.keys(invalid).length && !game.finished && game.tick < maxTicks) {
    const newlySpawned = new Set();
    const pending = [];
    for (const [i, player] of game.players.entries()) {
      const slot = slots[i];
      if (!player.alive || !player.current || slot.piece === player.piecesSpawned) continue;
      const input = observation(game, player);
      slot.piece = player.piecesSpawned;
      slot.wait = 18;
      slot.cooldown = 0;
      newlySpawned.add(i);
      pending.push((async () => {
        const reply = input.actions.length
          ? await slot.host.call({input: JSON.stringify(input), timeout: decisionMs}, decisionMs + 300)
          : null;
        const error = reply && (reply.error || (!Number.isSafeInteger(reply.index) ||
          reply.index < 0 || reply.index >= input.actions.length ? 'invalid_action' : null));
        const action = reply && !error ? input.actions[reply.index] : null;
        slot.queue = plan(input.snapshot.current, action);
        return {player: player.id, tick: game.tick, piece: input.snapshot.current.type,
          ...(request.training ? {snapshot: input.snapshot, actions: input.actions,
            index: reply?.index ?? null} : {}),
          board: input.snapshot.boardEncoded, pending: input.snapshot.pendingGarbage,
          action_count: input.actions.length, chosen: action, ...(error ? {error} : {})};
      })());
    }
    for (const decision of await Promise.all(pending)) {
      if (recording) decisions.push(decision);
      // A timeout has already produced an empty action queue. Keep the
      // engine running and preserve the reason in the replay.
      if (decision.error && decision.error !== 'policy_timeout') {
        invalid[decision.player] = decision.error;
      }
    }
    if (Object.keys(invalid).length) break;
    for (const [i, player] of game.players.entries()) {
      if (game.finished || !player.alive || !player.current || newlySpawned.has(i)) continue;
      const slot = slots[i];
      if (slot.wait > 0) { slot.wait--; continue; }
      if (!slot.queue.length) continue;
      if (slot.cooldown > 0) { slot.cooldown--; continue; }
      slot.cooldown = 4;
      game[slot.queue.shift()](player.id);
    }
    if (!game.finished) game.step();
    if (!recording) {
      game.actions = [];
      game.events = [];
    }
  }
} finally {
  await Promise.all(slots.map(slot => slot.host.stop()));
}
if (game.snapshots.at(-1)?.t !== game.tick) game.takeSnapshot(true);
process.stdout.write(JSON.stringify({
  invalid, record: game.toRecord(), decisions,
  eliminations: Object.fromEntries(game.players.map(p => [p.id, p.eliminatedAtTick])),
}));
