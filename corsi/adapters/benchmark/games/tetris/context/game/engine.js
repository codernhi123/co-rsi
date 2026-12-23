// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
/* =============================================================================
 * engine.js — 对战俄罗斯方块核心规则引擎
 * -----------------------------------------------------------------------------
 * 设计约束：
 *   1. 纯逻辑，不依赖 DOM / Three.js / 计时器，可在 Node 中直接跑自动化测试。
 *   2. 所有时间推进都基于固定逻辑步进（tick），暂停时引擎不推进 tick，
 *      因此所有玩家的重力、锁定延迟、垃圾行应用节奏天然保持一致。
 *   3. 随机数全部使用可复现的种子化 RNG：每位玩家独立 7-bag + 独立 RNG，
 *      垃圾行空洞列也来自玩家 RNG，记录种子即可复现。
 *
 * 棋盘坐标约定：
 *   - 列 x: 0..COLS-1（左→右）
 *   - 行 y: 0..ROWS-1（上→下），其中 0..HIDDEN_ROWS-1 为隐藏出生区，
 *           HIDDEN_ROWS..ROWS-1 为 20 行可见区
 *   - 单元格值：0 空，1..7 对应 I,O,T,S,Z,J,L，8 = 垃圾行实心格
 * ========================================================================== */

export const COLS = 10;
export const VISIBLE_ROWS = 20;
export const HIDDEN_ROWS = 4;
export const ROWS = VISIBLE_ROWS + HIDDEN_ROWS;

export const CELL_EMPTY = 0;
export const CELL_GARBAGE = 8;
/** 永久封锁格：不可消除，每 30 秒从底部顶入一行，压缩可用高度 */
export const CELL_BEDROCK = 9;

export const PIECE_TYPES = ['I', 'O', 'T', 'S', 'Z', 'J', 'L'];
export const PIECE_INDEX = { I: 1, O: 2, T: 3, S: 4, Z: 5, J: 6, L: 7 };
export const TYPE_BY_INDEX = [null, 'I', 'O', 'T', 'S', 'Z', 'J', 'L'];

export const PIECE_COLORS = Object.freeze({
  I: 0x35d6e8, O: 0xf2c744, T: 0xb469ff, S: 0x4fdc6a,
  Z: 0xf2574f, J: 0x4f7cf2, L: 0xf59a3c,
});

/* =============================================================================
 * 攻击表（集中配置，首版规则）
 * -----------------------------------------------------------------------------
 * 消 1 行 -> 0，消 2 行 -> 1，消 3 行 -> 2，消 4 行 -> 4。
 * 后续要扩展 T-Spin / Back-to-Back 时，只需在这里增加条目，并通过
 * attackForLines(lines, context) 的 context 分支读取即可，引擎其他部分不需要改。
 * ========================================================================== */
export const ATTACK_TABLE = Object.freeze({ 1: 0, 2: 1, 3: 2, 4: 4 });

export const RULES = Object.freeze({
  attackTable: ATTACK_TABLE,
  garbageFilledCells: 9, // “九砖一空”
  maxAttackPerLock: 20,
  dasTicks: 7,           // 左右长按后开始连续移动的延迟
  arrTicks: 2,           // 长按连续移动间隔
});

/** 攻击表查询入口。tspin 等上下文预留给后续扩展。 */
export function attackForLines(lines, context = {}) {
  if (!lines || lines < 1) return 0;
  const table = RULES.attackTable;
  const base = table[lines] || 0;
  // 预留扩展位：if (context.tspin) return TSPIN_TABLE[...]
  return base;
}

/* ---------------------------------------------------------------------------
 * 方块形状：以包围盒矩阵定义，旋转由矩阵旋转推导（SRS 布局）
 * ------------------------------------------------------------------------ */
const BASE_MATRICES = {
  I: [
    [0, 0, 0, 0],
    [1, 1, 1, 1],
    [0, 0, 0, 0],
    [0, 0, 0, 0],
  ],
  J: [
    [1, 0, 0],
    [1, 1, 1],
    [0, 0, 0],
  ],
  L: [
    [0, 0, 1],
    [1, 1, 1],
    [0, 0, 0],
  ],
  O: [
    [1, 1],
    [1, 1],
  ],
  S: [
    [0, 1, 1],
    [1, 1, 0],
    [0, 0, 0],
  ],
  T: [
    [0, 1, 0],
    [1, 1, 1],
    [0, 0, 0],
  ],
  Z: [
    [1, 1, 0],
    [0, 1, 1],
    [0, 0, 0],
  ],
};

function rotateMatrixCW(matrix) {
  const n = matrix.length;
  const out = Array.from({ length: n }, () => new Array(n).fill(0));
  for (let y = 0; y < n; y++) {
    for (let x = 0; x < n; x++) {
      out[y][x] = matrix[n - 1 - x][y];
    }
  }
  return out;
}

function matrixToShape(matrix) {
  const cells = [];
  for (let y = 0; y < matrix.length; y++) {
    for (let x = 0; x < matrix[y].length; x++) {
      if (matrix[y][x]) cells.push([x, y]);
    }
  }
  return { cells, size: matrix.length, key: cells.map((c) => c.join(',')).join(';') };
}

/** SHAPES[type][rotation] -> { cells, size, key } */
export const SHAPES = (() => {
  const out = {};
  for (const type of PIECE_TYPES) {
    const rotations = [];
    let m = BASE_MATRICES[type];
    for (let rot = 0; rot < 4; rot++) {
      rotations.push(matrixToShape(m));
      m = rotateMatrixCW(m);
    }
    out[type] = rotations;
  }
  return out;
})();

/* SRS 踢墙表（已转换成“行号向下增大”的坐标，[dx, dyDown]） */
const JLSTZ_KICKS = {
  '0>1': [[0, 0], [-1, 0], [-1, -1], [0, 2], [-1, 2]],
  '1>0': [[0, 0], [1, 0], [1, 1], [0, -2], [1, -2]],
  '1>2': [[0, 0], [1, 0], [1, 1], [0, -2], [1, -2]],
  '2>1': [[0, 0], [-1, 0], [-1, -1], [0, 2], [-1, 2]],
  '2>3': [[0, 0], [1, 0], [1, -1], [0, 2], [1, 2]],
  '3>2': [[0, 0], [-1, 0], [-1, 1], [0, -2], [-1, -2]],
  '3>0': [[0, 0], [-1, 0], [-1, 1], [0, -2], [-1, -2]],
  '0>3': [[0, 0], [1, 0], [1, -1], [0, 2], [1, 2]],
};

const I_KICKS = {
  '0>1': [[0, 0], [-2, 0], [1, 0], [-2, 1], [1, -2]],
  '1>0': [[0, 0], [2, 0], [-1, 0], [2, -1], [-1, 2]],
  '1>2': [[0, 0], [-1, 0], [2, 0], [-1, 2], [2, -1]],
  '2>1': [[0, 0], [1, 0], [-2, 0], [1, -2], [-2, 1]],
  '2>3': [[0, 0], [2, 0], [-1, 0], [2, -1], [-1, 2]],
  '3>2': [[0, 0], [-2, 0], [1, 0], [-2, 1], [1, -2]],
  '3>0': [[0, 0], [1, 0], [-2, 0], [1, -2], [-2, 1]],
  '0>3': [[0, 0], [-1, 0], [2, 0], [-1, 2], [2, -1]],
};

function kicksFor(type, from, to) {
  if (type === 'O') return [[0, 0]];
  const table = type === 'I' ? I_KICKS : JLSTZ_KICKS;
  return table[`${from}>${to}`] || [[0, 0]];
}

/** 出生点：包围盒左上角；让方块第一帧出现在可见区第一行，隐藏区留作缓冲。 */
export const SPAWN_Y = HIDDEN_ROWS - 1; // 3

/* ---------------------------------------------------------------------------
 * 棋盘基础工具
 * ------------------------------------------------------------------------ */
export function createEmptyBoard() {
  return new Uint8Array(ROWS * COLS);
}

export function cellChar(value) {
  if (value === 0) return '.';
  if (value === CELL_GARBAGE) return 'G';
  if (value === CELL_BEDROCK) return 'B';
  return TYPE_BY_INDEX[value] || '.';
}

function charCell(ch) {
  if (ch === '.') return 0;
  if (ch === 'G') return CELL_GARBAGE;
  if (ch === 'B') return CELL_BEDROCK;
  const idx = PIECE_TYPES.indexOf(ch);
  if (idx < 0) throw new Error(`非法棋盘字符: ${ch}`);
  return idx + 1;
}

/**
 * 稀疏棋盘编码（RLE），用于游戏记录与控制体积。
 * 每行编码为 `<数量><字符>` 串，行之间用 "/" 分隔，共 ROWS 行。
 * 例：空行 -> "10."；一行的 9 格垃圾 + 1 空 -> "9G1."
 */
export function encodeBoard(board) {
  const rows = [];
  for (let y = 0; y < ROWS; y++) {
    let line = '';
    let run = 0;
    let prev = -1;
    for (let x = 0; x < COLS; x++) {
      const v = board[y * COLS + x];
      if (v === prev) {
        run++;
      } else {
        if (prev >= 0) line += `${run}${cellChar(prev)}`;
        prev = v;
        run = 1;
      }
    }
    line += `${run}${cellChar(prev)}`;
    rows.push(line);
  }
  return rows.join('/');
}

export function decodeBoard(encoded) {
  if (typeof encoded !== 'string') throw new Error('棋盘编码必须是字符串');
  const lines = encoded.split('/');
  if (lines.length !== ROWS) throw new Error(`棋盘行数错误: ${lines.length}`);
  const board = createEmptyBoard();
  for (let y = 0; y < ROWS; y++) {
    const line = lines[y];
    let x = 0;
    let i = 0;
    while (i < line.length) {
      let numStr = '';
      while (i < line.length && line[i] >= '0' && line[i] <= '9') {
        numStr += line[i++];
      }
      if (!numStr) throw new Error(`棋盘 RLE 解析失败: ${line}`);
      const count = parseInt(numStr, 10);
      const ch = line[i++];
      const value = charCell(ch);
      if (x + count > COLS) throw new Error(`棋盘行超宽: ${line}`);
      for (let k = 0; k < count; k++) board[y * COLS + x++] = value;
    }
    if (x !== COLS) throw new Error(`棋盘行宽不足: ${line}`);
  }
  return board;
}

export function boardCell(board, x, y) {
  if (x < 0 || x >= COLS || y < 0 || y >= ROWS) return -1;
  return board[y * COLS + x];
}

export function collides(board, type, rot, x, y) {
  const shape = SHAPES[type][rot];
  for (const [cx, cy] of shape.cells) {
    const bx = x + cx;
    const by = y + cy;
    if (bx < 0 || bx >= COLS || by < 0 || by >= ROWS) return true;
    if (board[by * COLS + bx] !== 0) return true;
  }
  return false;
}

export function isRowFull(board, y) {
  for (let x = 0; x < COLS; x++) if (board[y * COLS + x] === 0) return false;
  return true;
}

export function rowHasBedrock(board, y) {
  for (let x = 0; x < COLS; x++) if (board[y * COLS + x] === CELL_BEDROCK) return true;
  return false;
}

/**
 * 把棋盘整体上移 rows 行，并在底部补入永久封锁行（九砖一空不适用，整行实心且不可消除）。
 * 若上移会把已有方块挤出 24 行缓冲，返回 overflow=true 且棋盘保持不变。
 */
export function addBedrockRows(board, rows = 1) {
  const out = board.slice();
  for (let i = 0; i < rows; i++) {
    for (let x = 0; x < COLS; x++) {
      if (out[x] !== 0) return { board: out, overflow: true };
    }
    out.copyWithin(0, COLS);
    out.fill(CELL_BEDROCK, (ROWS - 1) * COLS, ROWS * COLS);
  }
  return { board: out, overflow: false };
}

/** 原地消行，返回消除行数（上方行下落，顶部补空）。含封锁格的行永不清除。 */
export function clearFullRows(board) {
  let cleared = 0;
  const out = new Uint8Array(ROWS * COLS);
  let write = ROWS - 1;
  for (let y = ROWS - 1; y >= 0; y--) {
    if (isRowFull(board, y) && !rowHasBedrock(board, y)) {
      cleared++;
      continue;
    }
    out.set(board.subarray(y * COLS, y * COLS + COLS), write * COLS);
    write--;
  }
  board.set(out);
  return cleared;
}

/** 列高、空洞、粗糙度、最大高度、列高标准差。用于 AI 评估与测试。 */
export function boardStats(board) {
  const heights = new Array(COLS).fill(0);
  let holes = 0;
  for (let x = 0; x < COLS; x++) {
    let top = -1;
    for (let y = 0; y < ROWS; y++) {
      if (board[y * COLS + x] !== 0) {
        top = y;
        break;
      }
    }
    if (top === -1) continue;
    heights[x] = ROWS - top;
    for (let y = top + 1; y < ROWS; y++) {
      if (board[y * COLS + x] === 0) holes++;
    }
  }
  let bumpiness = 0;
  for (let x = 0; x < COLS - 1; x++) bumpiness += Math.abs(heights[x] - heights[x + 1]);
  const maxHeight = heights.reduce((a, b) => Math.max(a, b), 0);
  const mean = heights.reduce((a, b) => a + b, 0) / COLS;
  const variance = heights.reduce((a, b) => a + (b - mean) * (b - mean), 0) / COLS;
  return { heights, holes, bumpiness, maxHeight, heightStd: Math.sqrt(variance) };
}

/**
 * 枚举当前方块所有合法落点（AI 的“合法动作集合”）。
 * 返回 [{ rotation, x, y, cells }]，cells 为绝对坐标；不同旋转产生同一组格子时去重。
 */
export function enumeratePlacements(board, current) {
  const type = current.type;
  const seen = new Set();
  const result = [];
  for (let rot = 0; rot < 4; rot++) {
    const size = SHAPES[type][rot].size;
    for (let x = -size; x <= COLS; x++) {
      if (collides(board, type, rot, x, SPAWN_Y)) continue;
      let y = SPAWN_Y;
      while (!collides(board, type, rot, x, y + 1)) y++;
      const cells = SHAPES[type][rot].cells.map(([cx, cy]) => [x + cx, y + cy]);
      if (cells.some(([bx, by]) => bx < 0 || bx >= COLS || by < 0 || by >= ROWS)) continue;
      const key = cells.map((c) => c.join(',')).sort().join(';');
      if (seen.has(key)) continue;
      seen.add(key);
      result.push({ rotation: rot, x, y, cells });
    }
  }
  return result;
}

/* ---------------------------------------------------------------------------
 * 可复现随机数（mulberry32）
 * ------------------------------------------------------------------------ */
export function createRng(seed) {
  const api = {
    state: seed >>> 0,
    next() {
      api.state = (api.state + 0x6d2b79f5) | 0;
      let t = api.state;
      t = Math.imul(t ^ (t >>> 15), t | 1);
      t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
      return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
    },
    int(maxExclusive) {
      return Math.floor(api.next() * maxExclusive);
    },
  };
  return api;
}

export function deriveSeed(seed, index) {
  let h = (seed ^ 0x9e3779b9) >>> 0;
  h = Math.imul(h ^ (index + 1), 0x85ebca6b) >>> 0;
  h ^= h >>> 13;
  h = Math.imul(h, 0xc2b2ae35) >>> 0;
  h ^= h >>> 16;
  return h >>> 0;
}

/* ---------------------------------------------------------------------------
 * 目标选择模式
 * ------------------------------------------------------------------------ */
export const TARGET_MODES = Object.freeze({
  ALL: 'all',              // 全体攻击：同时发给所有存活对手（默认）
  RANDOM: 'random',        // 随机选择存活对手
  ATTACKER: 'attacker',    // 攻击者回敬：优先最近给自己发垃圾行的对手
});

export const TARGET_MODE_LABELS = Object.freeze({
  all: '全体攻击（默认）',
  random: '随机目标',
  attacker: '攻击者回敬',
});

/* =============================================================================
 * 单局对战引擎
 * ========================================================================== */
export class BattleGame {
  /**
   * @param {object} options
   * @param {number} options.seed 主随机种子
   * @param {Array}  options.players [{ id, name, type:'human'|'ai', skin }]
   * @param {string} options.targetMode 'random' | 'attacker'
   * @param {number} options.lockDelayMs 锁定延迟（毫秒）
   * @param {number} options.maxLockResets 移动/旋转重置锁定延迟的最大次数
   * @param {number} options.gravityMs 每下落一格所需毫秒
   * @param {number} options.tickMs 逻辑步进毫秒
   */
  constructor(options = {}) {
    this.seed = (options.seed >>> 0) || 1;
    this.tickMs = options.tickMs || 1000 / 60;
    this.gravityTicks = Math.max(1, Math.round((options.gravityMs || 720) / this.tickMs));
    this.lockDelayTicks = Math.max(1, Math.round((options.lockDelayMs || 500) / this.tickMs));
    this.maxLockResets = options.maxLockResets ?? 15;
    this.dasTicks = options.dasTicks ?? RULES.dasTicks;
    this.arrTicks = options.arrTicks ?? RULES.arrTicks;
    this.targetMode = [TARGET_MODES.ALL, TARGET_MODES.RANDOM, TARGET_MODES.ATTACKER].includes(options.targetMode)
      ? options.targetMode
      : TARGET_MODES.ALL;
    this.snapshotInterval = options.snapshotInterval || 15;
    // 快照上限：超过后按 2 倍稀疏化，保证 8 人长局记录不会无限膨胀
    this.maxSnapshots = options.maxSnapshots || 1000;
    // 底部封锁：默认每 30 秒顶入 1 行不可消除的实心行；传 0 可关闭
    const bedrockMs = options.bedrockIntervalMs ?? 30000;
    this.bedrockIntervalTicks = bedrockMs > 0 ? Math.max(1, Math.round(bedrockMs / this.tickMs)) : 0;
    this.bedrockRowsPerPulse = Math.max(1, options.bedrockRowsPerPulse || 1);
    this.bedrockTimer = 0;
    this.bedrockPulses = 0;

    this.tick = 0;
    this.paused = false;
    this.finished = false;
    this.winnerId = null;
    this.draw = false;
    this.eliminationOrder = [];
    this.startedAt = Date.now();
    this.events = [];
    this.actions = [];
    this.snapshots = [];
    this.eventSeq = 0;

    // 目标选择使用独立 RNG，避免影响 7-bag 的公平性
    this.targetRng = createRng(deriveSeed(this.seed, 0x51ed));

    const list = options.players && options.players.length ? options.players : [
      { name: 'P1', type: 'human' }, { name: 'P2', type: 'ai' },
    ];

    this.players = list.map((cfg, index) => {
      const rngSeed = deriveSeed(this.seed, index);
      const pl = {
        index,
        id: cfg.id || `p${index + 1}`,
        name: cfg.name || `P${index + 1}`,
        type: cfg.type === 'ai' ? 'ai' : 'human',
        skin: cfg.skin || 'plush',
        alive: true,
        board: createEmptyBoard(),
        rng: createRng(rngSeed),
        rngSeed,
        bag: [],
        current: null,
        nextType: null,
        gravityTimer: 0,
        lockTimer: 0,
        lockResets: 0,
        piecesSpawned: 0,
        lines: 0,
        attackSent: 0,
        garbageReceived: 0,
        pendingQueue: [],
        pendingTotal: 0,
        held: { left: false, right: false, soft: false },
        dasDir: 0,
        dasTimer: 0,
        arrTimer: 0,
        lastAttackerId: null,
        lastAttackerTick: -1,
        eliminatedAtTick: null,
        eliminatedReason: null,
      };
      return pl;
    });
    this.byId = new Map(this.players.map((p) => [p.id, p]));
    this._snapshotPlayersConfig = this.players.map((p) => ({
      id: p.id, name: p.name, type: p.type, skin: p.skin, seed: p.rngSeed,
    }));
  }

  get alivePlayers() {
    return this.players.filter((p) => p.alive);
  }

  getPlayer(id) {
    return this.byId.get(id) || null;
  }

  start() {
    for (const pl of this.players) {
      this.spawnNext(pl);
    }
    this.checkGameOver();
    this.takeSnapshot(true);
    return this;
  }

  /* -----------------------------------------------------------------------
   * 随机与 7-bag：每位玩家独立背包，记录种子即可复现
   * -------------------------------------------------------------------- */
  refillBag(pl) {
    const bag = [1, 2, 3, 4, 5, 6, 7];
    for (let i = bag.length - 1; i > 0; i--) {
      const j = pl.rng.int(i + 1);
      const tmp = bag[i]; bag[i] = bag[j]; bag[j] = tmp;
    }
    pl.bag.push(...bag);
  }

  nextPieceType(pl) {
    if (pl.bag.length === 0) this.refillBag(pl);
    return pl.bag.shift();
  }

  spawnNext(pl) {
    if (!pl.alive) return false;
    const type = TYPE_BY_INDEX[this.nextPieceType(pl)];
    const rot = 0;
    const size = SHAPES[type][0].size;
    const x = Math.floor((COLS - size) / 2);
    let y = SPAWN_Y;
    if (collides(pl.board, type, rot, x, y)) y -= 1;
    if (collides(pl.board, type, rot, x, y)) {
      // 出生点被占：按规则判负（场地顶部溢出）
      pl.current = null;
      this.eliminate(pl, 'spawn-blocked');
      return false;
    }
    pl.current = { type, rot, x, y };
    pl.piecesSpawned++;
    pl.gravityTimer = 0;
    pl.lockTimer = 0;
    pl.lockResets = 0;
    return true;
  }

  /* -----------------------------------------------------------------------
   * 输入 / 动作
   * -------------------------------------------------------------------- */
  logAction(pl, action, extra) {
    if (this.suppressActions) return;
    const entry = { t: this.tick, p: pl.id, a: action };
    if (extra) Object.assign(entry, extra);
    this.actions.push(entry);
    if (this.actions.length > 60000) this.actions.splice(0, 1000);
  }

  canAct(pl) {
    return !!pl && pl.alive && !this.paused && !this.finished && !!pl.current;
  }

  tryMove(pl, dx, countAsAction = true, actionName = dx < 0 ? 'left' : 'right') {
    if (!this.canAct(pl)) return false;
    if (collides(pl.board, pl.current.type, pl.current.rot, pl.current.x + dx, pl.current.y)) return false;
    pl.current.x += dx;
    this.noteLockReset(pl);
    if (countAsAction) this.logAction(pl, actionName);
    return true;
  }

  moveLeft(playerId) {
    const pl = this.getPlayer(playerId);
    return this.tryMove(pl, -1);
  }

  moveRight(playerId) {
    const pl = this.getPlayer(playerId);
    return this.tryMove(pl, 1);
  }

  /** dir = 1 顺时针，-1 逆时针 */
  rotate(playerId, dir) {
    const pl = this.getPlayer(playerId);
    if (!this.canAct(pl)) return false;
    const piece = pl.current;
    const from = piece.rot;
    const to = (from + (dir > 0 ? 1 : 3)) % 4;
    const kicks = kicksFor(piece.type, from, to);
    for (const [dx, dy] of kicks) {
      if (!collides(pl.board, piece.type, to, piece.x + dx, piece.y + dy)) {
        piece.rot = to;
        piece.x += dx;
        piece.y += dy;
        this.noteLockReset(pl);
        this.logAction(pl, dir > 0 ? 'rotateCW' : 'rotateCCW', { rot: to });
        return true;
      }
    }
    return false;
  }

  rotateCW(playerId) { return this.rotate(playerId, 1); }
  rotateCCW(playerId) { return this.rotate(playerId, -1); }

  softDrop(playerId) {
    const pl = this.getPlayer(playerId);
    if (!this.canAct(pl)) return false;
    if (this.tryMoveDown(pl)) {
      this.logAction(pl, 'softDrop');
      return true;
    }
    return false;
  }

  /**
   * 硬降：直接落到底并立即锁定。
   * 这里的锁是一次性的：lockPiece() 会先把 current 置空，避免锁定延迟重复触发。
   */
  hardDrop(playerId) {
    const pl = this.getPlayer(playerId);
    if (!this.canAct(pl)) return false;
    let guard = 0;
    while (!collides(pl.board, pl.current.type, pl.current.rot, pl.current.x, pl.current.y + 1)) {
      pl.current.y++;
      if (++guard > ROWS + 4) break;
    }
    this.logAction(pl, 'hardDrop', { x: pl.current.x, rot: pl.current.rot });
    this.lockPiece(pl, 'hardDrop');
    return true;
  }

  setHeld(playerId, key, pressed) {
    const pl = this.getPlayer(playerId);
    if (!pl) return;
    if (key === 'left') pl.held.left = !!pressed;
    else if (key === 'right') pl.held.right = !!pressed;
    else if (key === 'soft') pl.held.soft = !!pressed;
    if (!pl.held.left && !pl.held.right) {
      pl.dasDir = 0;
      pl.dasTimer = 0;
      pl.arrTimer = 0;
    }
  }

  /** 锁定延迟重置：只在地面接触时生效，且有次数上限，避免无限拖延。 */
  noteLockReset(pl) {
    const piece = pl.current;
    if (!piece) return;
    const grounded = collides(pl.board, piece.type, piece.rot, piece.x, piece.y + 1);
    if (grounded && pl.lockResets < this.maxLockResets) {
      pl.lockResets++;
      pl.lockTimer = 0;
    }
  }

  tryMoveDown(pl) {
    if (!pl.current) return false;
    const p = pl.current;
    if (collides(pl.board, p.type, p.rot, p.x, p.y + 1)) return false;
    p.y++;
    pl.gravityTimer = 0;
    return true;
  }

  /* -----------------------------------------------------------------------
   * 逻辑步进
   * -------------------------------------------------------------------- */
  step() {
    if (this.paused || this.finished) return;
    this.tick++;
    for (const pl of this.players) {
      if (!pl.alive || !pl.current) continue;
      this.stepHeldInput(pl);
      this.stepGravity(pl);
      this.stepLockDelay(pl);
    }
    this.stepBedrock();
    this.takeSnapshot(false);
  }

  /* -----------------------------------------------------------------------
   * 底部封锁：所有存活玩家同步上移，底部补入永久实心行
   * -------------------------------------------------------------------- */
  stepBedrock() {
    if (!this.bedrockIntervalTicks) return;
    this.bedrockTimer++;
    if (this.bedrockTimer < this.bedrockIntervalTicks) return;
    this.bedrockTimer = 0;
    this.bedrockPulses++;
    // 同一拍内先让所有玩家完成上移，再统一判定胜负，避免先被淘汰的人“提前”把对手判成赢家
    this._bedrockPulseActive = true;
    try {
      for (const pl of this.players) {
        if (pl.alive) this.raiseBedrock(pl, this.bedrockRowsPerPulse);
      }
    } finally {
      this._bedrockPulseActive = false;
    }
    this.checkGameOver();
    if (this.finished) this.takeSnapshot(true);
  }

  raiseBedrock(pl, rows) {
    const result = addBedrockRows(pl.board, rows);
    if (!result.overflow) {
      pl.board.set(result.board);
      // 棋盘上移后，当前方块可能被“顶住”，同步上移避免嵌进方块里
      let guard = 0;
      while (pl.current && pl.current.y > 0 && collides(pl.board, pl.current.type, pl.current.rot, pl.current.x, pl.current.y) && guard++ < ROWS) {
        pl.current.y--;
      }
      if (pl.current && (pl.current.y < 0 || collides(pl.board, pl.current.type, pl.current.rot, pl.current.x, pl.current.y))) {
        this.eliminate(pl, 'bedrock-crush');
      }
    } else {
      this.eliminate(pl, 'bedrock-overflow');
    }
    this.events.push({
      seq: ++this.eventSeq,
      t: this.tick,
      type: 'bedrock',
      player: pl.id,
      rows,
      pulse: this.bedrockPulses,
      overflow: result.overflow,
      board: encodeBoard(pl.board),
    });
  }

  stepHeldInput(pl) {
    const left = pl.held.left;
    const right = pl.held.right;
    const dir = left && !right ? -1 : right && !left ? 1 : 0;
    if (dir === 0) {
      pl.dasDir = 0;
      pl.dasTimer = 0;
      pl.arrTimer = 0;
      return;
    }
    if (pl.dasDir !== dir) {
      pl.dasDir = dir;
      pl.dasTimer = 0;
      pl.arrTimer = 0;
      this.tryMove(pl, dir, true, dir < 0 ? 'left' : 'right');
      return;
    }
    pl.dasTimer++;
    if (pl.dasTimer >= this.dasTicks) {
      pl.arrTimer++;
      if (pl.arrTimer >= this.arrTicks) {
        pl.arrTimer = 0;
        this.tryMove(pl, dir, true, dir < 0 ? 'left' : 'right');
      }
    }
  }

  stepGravity(pl) {
    if (!pl.current) return;
    const interval = pl.held.soft ? Math.min(this.gravityTicks, 2) : this.gravityTicks;
    pl.gravityTimer++;
    if (pl.gravityTimer >= interval) {
      pl.gravityTimer = 0;
      this.tryMoveDown(pl);
    }
  }

  stepLockDelay(pl) {
    if (!pl.current) return;
    const p = pl.current;
    const grounded = collides(pl.board, p.type, p.rot, p.x, p.y + 1);
    if (!grounded) {
      pl.lockTimer = 0;
      return;
    }
    pl.lockTimer++;
    if (pl.lockTimer >= this.lockDelayTicks) {
      this.lockPiece(pl, 'lockDelay');
    }
  }

  /* -----------------------------------------------------------------------
   * 锁定处理（顺序固定且可记录）
   *   1. 写入方块格子
   *   2. 消行
   *   3. 计算攻击
   *   4. 先按 1:1 抵消自己的 pendingGarbage
   *   5. 剩余攻击发送给目标（进入对手 pendingGarbage，不立即改棋盘）
   *   6. 应用自己剩余 pendingGarbage（从底部长入）
   *   7. 出生下一块；出生失败 -> 淘汰
   *   8. 检查胜负
   * -------------------------------------------------------------------- */
  lockPiece(pl, cause) {
    const piece = pl.current;
    if (!piece) return;
    pl.current = null;

    const value = PIECE_INDEX[piece.type];
    const shape = SHAPES[piece.type][piece.rot];
    for (const [cx, cy] of shape.cells) {
      const bx = piece.x + cx;
      const by = piece.y + cy;
      if (bx >= 0 && bx < COLS && by >= 0 && by < ROWS) pl.board[by * COLS + bx] = value;
    }

    const cleared = clearFullRows(pl.board);
    pl.lines += cleared;
    const attack = attackForLines(cleared);

    // ---- pendingGarbage 抵消：先抵消，再发送剩余 ----
    const canceled = Math.min(attack, pl.pendingTotal);
    if (canceled > 0) this.consumePending(pl, canceled);
    const outgoing = Math.min(attack - canceled, RULES.maxAttackPerLock);

    let targets = [];
    let sent = 0;
    if (outgoing > 0) {
      targets = this.resolveTargets(pl);
      for (const target of targets) this.enqueueGarbage(target, outgoing, pl);
      if (targets.length) {
        sent = outgoing;
        pl.attackSent += outgoing * targets.length;
      }
    }

    // ---- 应用自己剩余的 pendingGarbage ----
    const garbageResult = this.applyPendingGarbage(pl);

    this.events.push({
      seq: ++this.eventSeq,
      t: this.tick,
      type: 'lock',
      player: pl.id,
      cause,
      piece: piece.type,
      rot: piece.rot,
      x: piece.x,
      y: piece.y,
      lines: cleared,
      attack,
      canceled,
      sent,
      sentTotal: sent * targets.length,
      target: targets.length === 1 ? targets[0].id : null,
      targets: targets.map((t) => t.id),
      garbage: garbageResult,
      board: encodeBoard(pl.board),
      pendingAfter: pl.pendingTotal,
    });

    if (pl.alive) this.spawnNext(pl);
    this.checkGameOver();
    if (this.finished) this.takeSnapshot(true);
  }

  /* -----------------------------------------------------------------------
   * pendingGarbage 队列：进入队列时只增加计数，不改棋盘
   * -------------------------------------------------------------------- */
  enqueueGarbage(target, lines, attacker) {
    if (!target || !target.alive || lines <= 0) return;
    target.pendingQueue.push(lines);
    target.pendingTotal += lines;
    target.garbageReceived += lines;
    if (attacker) {
      target.lastAttackerId = attacker.id;
      target.lastAttackerTick = this.tick;
    }
    this.events.push({
      seq: ++this.eventSeq,
      t: this.tick,
      type: 'garbageSent',
      from: attacker ? attacker.id : null,
      to: target.id,
      lines,
    });
  }

  consumePending(pl, lines) {
    let remaining = Math.min(lines, pl.pendingTotal);
    while (remaining > 0 && pl.pendingQueue.length) {
      const head = pl.pendingQueue[0];
      if (head <= remaining) {
        remaining -= head;
        pl.pendingTotal -= head;
        pl.pendingQueue.shift();
      } else {
        pl.pendingQueue[0] = head - remaining;
        pl.pendingTotal -= remaining;
        remaining = 0;
      }
    }
    return lines - remaining;
  }

  /**
   * 把自己 pendingGarbage 里所有行一次性从底部“长入”。
   * 行为：
   *   - 每行 9 个实心格 + 1 个空洞，空洞列由玩家 RNG 生成并记录；
   *   - 若内容被推进行号 < 0 的区域（超出 24 行缓冲），触发淘汰而不是数组越界。
   */
  applyPendingGarbage(pl) {
    const count = pl.pendingTotal;
    if (!count) {
      pl.pendingQueue = [];
      return { applied: 0, holes: [], overflow: false };
    }
    const holes = [];
    for (let i = 0; i < count; i++) holes.push(pl.rng.int(COLS));
    pl.pendingQueue = [];
    pl.pendingTotal = 0;

    if (count >= ROWS) {
      // 极端情况：一次待处理垃圾行足以填满整个棋盘，直接判负。
      this.eliminate(pl, 'garbage-overflow');
      return { applied: 0, holes, overflow: true };
    }

    // 底部封锁行视为“地板”：垃圾行长在封锁行上方，封锁行本身保持不动
    let bedrockTop = ROWS;
    while (bedrockTop > 0 && rowHasBedrock(pl.board, bedrockTop - 1)) bedrockTop--;
    if (count > bedrockTop) {
      this.eliminate(pl, 'garbage-overflow');
      return { applied: 0, holes, overflow: true };
    }

    // 溢出检测：任何已占用格会被推到行 0 以上
    for (let y = 0; y < count; y++) {
      for (let x = 0; x < COLS; x++) {
        if (pl.board[y * COLS + x] !== 0) {
          this.eliminate(pl, 'garbage-overflow');
          return { applied: 0, holes, overflow: true };
        }
      }
    }

    const next = new Uint8Array(ROWS * COLS);
    next.set(pl.board.subarray(bedrockTop * COLS, ROWS * COLS), bedrockTop * COLS);
    for (let y = count; y < bedrockTop; y++) {
      next.set(pl.board.subarray(y * COLS, y * COLS + COLS), (y - count) * COLS);
    }
    for (let i = 0; i < count; i++) {
      const row = bedrockTop - count + i;
      const hole = holes[i];
      for (let x = 0; x < COLS; x++) {
        next[row * COLS + x] = x === hole ? 0 : CELL_GARBAGE;
      }
    }
    pl.board.set(next);
    return { applied: count, holes, overflow: false };
  }

  /* -----------------------------------------------------------------------
   * 目标选择
   * -------------------------------------------------------------------- */
  resolveTargets(pl) {
    const opponents = this.players.filter((p) => p !== pl && p.alive);
    if (opponents.length === 0) return [];
    // 全体攻击：每个存活对手都收到同样数量的攻击（不拆分）
    if (this.targetMode === TARGET_MODES.ALL) return opponents;
    if (opponents.length === 1) return [opponents[0]];

    if (this.targetMode === TARGET_MODES.ATTACKER && pl.lastAttackerId) {
      const attacker = this.byId.get(pl.lastAttackerId);
      if (attacker && attacker !== pl && attacker.alive) return [attacker];
      // 攻击者已被淘汰 / 不存在：回退到随机存活对手
    }
    return [opponents[this.targetRng.int(opponents.length)]];
  }

  /** 兼容旧接口：返回本次攻击的第一个目标（全体攻击时用于确定性单目标查询） */
  pickTarget(pl) {
    return this.resolveTargets(pl)[0] || null;
  }

  setTargetMode(mode) {
    if ([TARGET_MODES.ALL, TARGET_MODES.RANDOM, TARGET_MODES.ATTACKER].includes(mode)) {
      this.targetMode = mode;
      this.events.push({ seq: ++this.eventSeq, t: this.tick, type: 'targetMode', mode });
    }
  }

  /* -----------------------------------------------------------------------
   * 淘汰 / 胜负
   * -------------------------------------------------------------------- */
  eliminate(pl, reason) {
    if (!pl.alive) return;
    pl.alive = false;
    pl.current = null;
    pl.eliminatedAtTick = this.tick;
    pl.eliminatedReason = reason;
    pl.pendingQueue = [];
    pl.pendingTotal = 0;
    pl.held.left = false;
    pl.held.right = false;
    pl.held.soft = false;
    this.eliminationOrder.push(pl.id);
    this.events.push({
      seq: ++this.eventSeq,
      t: this.tick,
      type: 'eliminated',
      player: pl.id,
      reason,
    });
    this.checkGameOver();
  }

  checkGameOver() {
    if (this.finished || this._bedrockPulseActive) return;
    const alive = this.alivePlayers;
    if (alive.length <= 1) {
      this.finished = true;
      this.winnerId = alive.length === 1 ? alive[0].id : null;
      this.winnerName = alive.length === 1 ? alive[0].name : null;
      // 所有人同一时刻被封锁行顶死时视为平局（例如所有人棋盘完全相同）
      this.draw = alive.length === 0;
      this.events.push({
        seq: ++this.eventSeq,
        t: this.tick,
        type: 'gameover',
        winner: this.winnerId,
        draw: this.draw,
        eliminationOrder: this.eliminationOrder.slice(),
      });
    }
  }

  /* -----------------------------------------------------------------------
   * 暂停 / 恢复：引擎不再推进 tick，所有玩家计时同步冻结
   * -------------------------------------------------------------------- */
  pause() {
    if (this.paused || this.finished) return;
    this.paused = true;
    this.events.push({ seq: ++this.eventSeq, t: this.tick, type: 'pause' });
  }

  resume() {
    if (!this.paused || this.finished) return;
    this.paused = false;
    this.events.push({ seq: ++this.eventSeq, t: this.tick, type: 'resume' });
  }

  togglePause() {
    if (this.paused) this.resume(); else this.pause();
    return this.paused;
  }

  setSkin(playerId, skin) {
    const pl = this.getPlayer(playerId);
    if (!pl) return;
    pl.skin = skin;
    this.events.push({ seq: ++this.eventSeq, t: this.tick, type: 'skin', player: pl.id, skin });
  }

  /* -----------------------------------------------------------------------
   * 供 AI / 渲染使用的状态快照
   * -------------------------------------------------------------------- */
  ghostY(pl) {
    if (!pl || !pl.current) return null;
    const p = pl.current;
    let y = p.y;
    while (!collides(pl.board, p.type, p.rot, p.x, y + 1)) y++;
    return y;
  }

  getAISnapshot(playerId) {
    const pl = this.getPlayer(playerId);
    if (!pl || !pl.current) return null;
    return {
      tick: this.tick,
      playerId: pl.id,
      cols: COLS,
      rows: ROWS,
      hiddenRows: HIDDEN_ROWS,
      // 与游戏记录中的棋盘表示一致（RLE），同时提供可直接运算的数组副本
      boardEncoded: encodeBoard(pl.board),
      board: pl.board.slice(),
      current: { ...pl.current },
      pendingGarbage: pl.pendingTotal,
      lines: pl.lines,
      opponents: this.players
        .filter((p) => p !== pl)
        .map((p) => ({ id: p.id, alive: p.alive, pending: p.pendingTotal, lines: p.lines })),
    };
  }

  getLegalPlacements(playerId) {
    const pl = this.getPlayer(playerId);
    if (!pl || !pl.current) return [];
    return enumeratePlacements(pl.board, pl.current);
  }

  /**
   * 应用一个“落点动作”（AI 输出格式）：旋转 → 水平移动 → 硬降。
   * 用于 AI 执行器与测试，不绕过任何规则校验。
   */
  applyPlacement(playerId, placement, { log = true } = {}) {
    const pl = this.getPlayer(playerId);
    if (!pl || !pl.current || !placement) return false;
    // 落点动作由 AI 一次性给出，底层旋转/平移不再逐条写记录，只记录一个 aiPlace
    this.suppressActions = true;
    try {
      let guard = 0;
      while (pl.current && pl.current.rot !== placement.rotation && guard++ < 4) {
        if (!this.rotate(playerId, 1)) break;
      }
      guard = 0;
      while (pl.current && pl.current.x < placement.x && guard++ < COLS * 2) {
        if (!this.moveRight(playerId)) break;
      }
      while (pl.current && pl.current.x > placement.x && guard++ < COLS * 2) {
        if (!this.moveLeft(playerId)) break;
      }
    } finally {
      this.suppressActions = false;
    }
    if (!pl.current) return false;
    if (log) this.logAction(pl, 'aiPlace', { rot: placement.rotation, x: placement.x });
    this.hardDrop(playerId);
    return true;
  }

  getViewState() {
    return {
      tick: this.tick,
      paused: this.paused,
      finished: this.finished,
      winnerId: this.winnerId,
      targetMode: this.targetMode,
      players: this.players.map((p) => ({
        id: p.id,
        name: p.name,
        type: p.type,
        skin: p.skin,
        alive: p.alive,
        board: p.board,
        current: p.current ? { ...p.current } : null,
        ghostY: this.ghostY(p),
        pending: p.pendingTotal,
        lines: p.lines,
        attackSent: p.attackSent,
        eliminatedReason: p.eliminatedReason,
      })),
    };
  }

  /* -----------------------------------------------------------------------
   * 记录：稀疏快照 + 动作 + 事件 + 结果
   * -------------------------------------------------------------------- */
  takeSnapshot(force = false) {
    if (!force && this.tick % this.snapshotInterval !== 0) return;
    const snap = {
      t: this.tick,
      players: this.players.map((p) => ({
        id: p.id,
        alive: p.alive,
        lines: p.lines,
        pending: p.pendingTotal,
        board: encodeBoard(p.board),
        cur: p.current ? [p.current.type, p.current.rot, p.current.x, p.current.y] : null,
      })),
    };
    this.snapshots.push(snap);
    if (this.snapshots.length > this.maxSnapshots) {
      // 稀疏化：保留一半快照并加倍间隔，控制记录体积
      this.snapshots = this.snapshots.filter((_, i) => i % 2 === 0);
      this.snapshotInterval *= 2;
    }
  }

  /**
   * 游戏记录 JSON schema（也写在页面帮助中）：
   * {
   *   version, schema, createdAt, seed, tickMs, durationTicks,
   *   config: { targetMode, lockDelayMs, maxLockResets, gravityMs, players:[{id,name,type,skin,seed}] },
   *   actions: [{t,p,a,...}],
   *   events:  [{seq,t,type,...}],           // lock / garbageSent / eliminated / gameover / pause ...
   *   snapshots: [{t, players:[{id,alive,lines,pending,board(RLE),cur}]}],
   *   result: {finished, winnerId, winnerName, eliminationOrder}
   * }
   */
  toRecord() {
    return {
      version: '1.0.0',
      schema: 'tetris-battle-record/1',
      createdAt: new Date().toISOString(),
      seed: this.seed,
      tickMs: this.tickMs,
      durationTicks: this.tick,
      config: {
        targetMode: this.targetMode,
        lockDelayMs: Math.round(this.lockDelayTicks * this.tickMs),
        maxLockResets: this.maxLockResets,
        gravityMs: Math.round(this.gravityTicks * this.tickMs),
        tickMs: this.tickMs,
        snapshotInterval: this.snapshotInterval,
        bedrockIntervalMs: Math.round(this.bedrockIntervalTicks * this.tickMs),
        bedrockRowsPerPulse: this.bedrockRowsPerPulse,
        players: this._snapshotPlayersConfig.map((p) => ({ ...p })),
      },
      actions: this.actions,
      events: this.events,
      snapshots: this.snapshots,
      result: {
        finished: this.finished,
        winnerId: this.winnerId,
        winnerName: this.winnerName || null,
        draw: !!this.draw,
        eliminationOrder: this.eliminationOrder.slice(),
      },
    };
  }
}

/* =============================================================================
 * AI 接口（可替换）
 * -----------------------------------------------------------------------------
 * 任何 AI 只需要实现：
 *   decide(snapshot, legalActions) -> action
 *   - snapshot: engine.getAISnapshot(playerId) 的结构（含 RLE 棋盘与数组棋盘）
 *   - legalActions: engine.getLegalPlacements(playerId) 的结果
 *   - action: legalActions 中的某一项，形如 { rotation, x, y, cells }
 * 通过 registerAI(name, factory) 注册后即可在 UI 中替换，无需改动游戏引擎。
 * ========================================================================== */
export const AI_REGISTRY = new Map();

export function registerAI(name, factory) {
  AI_REGISTRY.set(name, factory);
}

export class SimpleAI {
  constructor(options = {}) {
    this.weights = Object.assign({
      lines: 6.0,
      holes: -7.5,
      bumpiness: -0.45,
      maxHeight: -0.55,
      heightStd: -0.85,
    }, options.weights || {});
    this.name = options.name || 'simple-heuristic';
  }

  scoreBoard(board, cleared) {
    const s = boardStats(board);
    const w = this.weights;
    return (
      w.lines * cleared +
      w.holes * s.holes +
      w.bumpiness * s.bumpiness +
      w.maxHeight * s.maxHeight +
      w.heightStd * s.heightStd
    );
  }

  decide(snapshot, legalActions) {
    if (!snapshot || !legalActions || legalActions.length === 0) return null;
    const typeIndex = PIECE_INDEX[snapshot.current.type];
    let best = null;
    let bestScore = -Infinity;
    for (const action of legalActions) {
      const board = snapshot.board.slice();
      for (const [x, y] of action.cells) {
        if (x < 0 || x >= COLS || y < 0 || y >= ROWS) { bestScore = -Infinity; }
        board[y * COLS + x] = typeIndex;
      }
      const cleared = clearFullRows(board);
      const score = this.scoreBoard(board, cleared);
      if (score > bestScore) {
        bestScore = score;
        best = action;
      }
    }
    return best;
  }
}

registerAI('simple', () => new SimpleAI());

/* ---------------------------------------------------------------------------
 * 记录校验 / 回放辅助：独立于引擎运行时的重建逻辑
 * ------------------------------------------------------------------------ */
export function applyPlacementToBoard(board, snapshotPlayer, event) {
  // 从锁定事件重建：写入方块 -> 消行 -> 长入垃圾行
  const next = board.slice();
  const idx = PIECE_INDEX[event.piece];
  const shape = SHAPES[event.piece][event.rot];
  for (const [cx, cy] of shape.cells) {
    const bx = event.x + cx;
    const by = event.y + cy;
    if (bx >= 0 && bx < COLS && by >= 0 && by < ROWS) next[by * COLS + bx] = idx;
  }
  clearFullRows(next);
  if (event.garbage && event.garbage.applied > 0) {
    const count = event.garbage.applied;
    const holes = event.garbage.holes;
    let bedrockTop = ROWS;
    while (bedrockTop > 0 && rowHasBedrock(next, bedrockTop - 1)) bedrockTop--;
    const shifted = new Uint8Array(ROWS * COLS);
    shifted.set(next.subarray(bedrockTop * COLS, ROWS * COLS), bedrockTop * COLS);
    for (let y = count; y < bedrockTop; y++) {
      shifted.set(next.subarray(y * COLS, y * COLS + COLS), (y - count) * COLS);
    }
    for (let i = 0; i < count; i++) {
      const row = bedrockTop - count + i;
      for (let x = 0; x < COLS; x++) shifted[row * COLS + x] = x === holes[i] ? 0 : CELL_GARBAGE;
    }
    return shifted;
  }
  return next;
}

/**
 * 校验记录自洽性：
 *   - schema/版本
 *   - 快照棋盘可解码
 *   - lock 事件链：上一条事件的棋盘 + 本次方块 + 消行 + 垃圾行 === 本次事件棋盘
 *   - 胜者存在于玩家列表
 * 返回 { ok, errors, stats }
 */
export function verifyRecord(record) {
  const errors = [];
  if (!record || record.schema !== 'tetris-battle-record/1') errors.push('schema 不匹配');
  const players = record?.config?.players || [];
  const ids = new Set(players.map((p) => p.id));
  if (ids.size < 2) errors.push('玩家数量不足');
  if (!record?.result?.finished) errors.push('对局未结束');
  if (record?.result?.winnerId && !ids.has(record.result.winnerId)) errors.push('胜者不在玩家列表中');
  if (record?.result?.finished && !record?.result?.winnerId && !record?.result?.draw) errors.push('对局结束但没有胜者');

  const snapshots = record?.snapshots || [];
  if (snapshots.length === 0) errors.push('缺少状态快照');
  for (const snap of snapshots) {
    for (const p of snap.players || []) {
      try {
        const board = decodeBoard(p.board);
        if (board.length !== ROWS * COLS) errors.push(`快照 ${snap.t} 棋盘尺寸错误`);
      } catch (e) {
        errors.push(`快照 ${snap.t} 解码失败: ${e.message}`);
      }
    }
  }

  // lock 事件链校验（底部封锁事件会整体上移棋盘，必须先按事件重放）
  const boards = new Map(players.map((p) => [p.id, createEmptyBoard()]));
  let lockCount = 0;
  let bedrockCount = 0;
  for (const ev of record?.events || []) {
    if (ev.type === 'bedrock') {
      bedrockCount++;
      const current = boards.get(ev.player) || createEmptyBoard();
      const rebuilt = addBedrockRows(current, ev.rows || 1);
      let actual;
      try {
        actual = decodeBoard(ev.board);
      } catch (e) {
        errors.push(`bedrock@${ev.t} 棋盘解码失败`);
        continue;
      }
      const expected = rebuilt.overflow ? current : rebuilt.board;
      for (let i = 0; i < expected.length; i++) {
        if (expected[i] !== actual[i]) { errors.push(`bedrock@${ev.t} 与重建棋盘不一致`); break; }
      }
      boards.set(ev.player, actual);
      continue;
    }
    if (ev.type !== 'lock') continue;
    lockCount++;
    const current = boards.get(ev.player) || createEmptyBoard();
    const expected = applyPlacementToBoard(current, null, ev);
    let actual;
    try {
      actual = decodeBoard(ev.board);
    } catch (e) {
      errors.push(`lock@${ev.t} 棋盘解码失败`);
      continue;
    }
    let same = true;
    for (let i = 0; i < expected.length; i++) {
      if (expected[i] !== actual[i]) { same = false; break; }
    }
    if (!same) errors.push(`lock@${ev.t} 与重建棋盘不一致`);
    boards.set(ev.player, actual);
  }
  if (lockCount === 0) errors.push('记录中没有锁定事件');
  if (record?.result?.winnerId && !boards.has(record.result.winnerId)) errors.push('胜者没有棋盘记录');

  return {
    ok: errors.length === 0,
    errors,
    stats: { players: players.length, snapshots: snapshots.length, locks: lockCount, bedrock: bedrockCount, actions: (record?.actions || []).length },
  };
}
