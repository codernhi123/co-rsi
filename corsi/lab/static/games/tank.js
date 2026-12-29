const $ = (id) => document.getElementById(id);
const canvas = $("arena");
const W = canvas.width;
const H = canvas.height;
let ctx = canvas.getContext("2d");
const teams = ["#f08b73", "#84bbdf", "#a5cc88", "#e9ca77"];
const roles = { hunter: "猎手", collector: "采集者", guardian: "守护者", tactician: "战术家" };
const skills = { shield: "护盾", boost: "疾驰", cloak: "隐身", repair: "维修", pierce: "穿甲" };
const directions = [
  [0, -1],
  [1, -1],
  [1, 0],
  [1, 1],
  [0, 1],
  [-1, 1],
  [-1, 0],
  [-1, -1],
];
let replay = null;
let playhead = 0;
let playing = false;
let lastTime = null;
let camera = 0;
let selected = null;
let unit = 50;
let gridSize = 21;
let uiFrame = -1;
let terrainCache = null;
let terrainKey = "";
let fpsStart = null;
let fpsFrames = 0;
const terrainSprites = new Map();
function cachedTerrain(x, y, type) {
  const key = `${camera}|${gridSize}|${x}|${y}|${type}`;
  let sprite = terrainSprites.get(key);
  const center = project(x + 0.5, y + 0.5);
  const left = Math.floor(center[0] - unit);
  const top = Math.floor(center[1] - unit * 1.4);
  if (!sprite) {
    sprite = document.createElement("canvas");
    sprite.width = Math.ceil(unit * 2);
    sprite.height = Math.ceil(unit * 2.2);
    const target = ctx;
    ctx = sprite.getContext("2d");
    ctx.translate(-left, -top);
    terrain(x, y, type);
    ctx = target;
    terrainSprites.set(key, sprite);
  }
  ctx.drawImage(sprite, left, top);
}
const clamp = (n, a, b) => Math.max(a, Math.min(b, n));
const hash = (x, y, k = 0) => {
  const t = Math.sin(x * 127.1 + y * 311.7 + k * 73.2) * 43758.5453;
  return t - Math.floor(t);
};
function tint(hex, amount) {
  return `rgb(${hex
    .slice(1)
    .match(/../g)
    .map((s) => clamp(parseInt(s, 16) + amount, 0, 255))
    .join(",")})`;
}
function rotated(x, y) {
  const c = gridSize / 2;
  const a = (camera * Math.PI) / 2;
  const dx = x - c;
  const dy = y - c;
  return [dx * Math.cos(a) - dy * Math.sin(a) + c, dx * Math.sin(a) + dy * Math.cos(a) + c];
}
function project(x, y, z = 0) {
  const [u, v] = rotated(x, y);
  return [W / 2 + (u - v) * unit * 0.5, H * 0.49 + (u + v - gridSize) * unit * 0.28 - z * unit * 0.82];
}
function depth(x, y) {
  const p = rotated(x, y);
  return p[0] + p[1];
}
function polygon(points, fill, stroke = null, width = 1) {
  if (!points.length) return;
  ctx.beginPath();
  ctx.moveTo(...points[0]);
  for (const p of points.slice(1)) ctx.lineTo(...p);
  ctx.closePath();
  ctx.fillStyle = fill;
  ctx.fill();
  if (stroke) {
    ctx.strokeStyle = stroke;
    ctx.lineWidth = width;
    ctx.stroke();
  }
}
function line(points, color, width = 1) {
  ctx.beginPath();
  ctx.moveTo(...points[0]);
  for (const p of points.slice(1)) ctx.lineTo(...p);
  ctx.strokeStyle = color;
  ctx.lineWidth = width;
  ctx.lineCap = "round";
  ctx.stroke();
}
function footprint(x, y, w, d, angle = 0) {
  const c = Math.cos(angle);
  const s = Math.sin(angle);
  return [
    [-w / 2, -d / 2],
    [w / 2, -d / 2],
    [w / 2, d / 2],
    [-w / 2, d / 2],
  ].map(([a, b]) => [x + a * c - b * s, y + a * s + b * c]);
}
function prism(points, z, height, top, left, right, edge = null) {
  for (let i = 0; i < points.length; i++) {
    const a = points[i];
    const b = points[(i + 1) % points.length];
    const pa = project(...a, z + height);
    const pb = project(...b, z + height);
    if (pb[0] < pa[0] - 0.001)
      polygon([project(...a, z), project(...b, z), pb, pa], pb[1] > pa[1] ? right : left, edge, 0.6);
  }
  polygon(
    points.map((p) => project(...p, z + height)),
    top,
    edge,
    0.6,
  );
}
function box(x, y, z, w, d, h, top, left, right, angle = 0, edge = null) {
  prism(footprint(x, y, w, d, angle), z, h, top, left, right, edge);
}
function worldLine(points, color, width = 1) {
  line(
    points.map((p) => project(...p)),
    color,
    width,
  );
}
function disc(x, y, z, r, fill, stroke = null, width = 1) {
  polygon(
    Array.from({ length: 24 }, (_, i) => {
      const a = (i * Math.PI) / 12;
      return project(x + Math.cos(a) * r, y + Math.sin(a) * r, z);
    }),
    fill,
    stroke,
    width,
  );
}
function shadow(x, y, w, d, opacity = 0.2) {
  polygon(
    footprint(x + 0.2, y + 0.19, w * 1.12, d * 1.12).map((p) => project(...p, 0.01)),
    `rgba(3,15,18,${opacity * 0.25})`,
  );
  polygon(
    footprint(x + 0.2, y + 0.19, w, d).map((p) => project(...p, 0.01)),
    `rgba(3,15,18,${opacity * 0.75})`,
  );
}
function tile(x, y, color, z = 0) {
  polygon(
    [
      [x, y],
      [x + 1, y],
      [x + 1, y + 1],
      [x, y + 1],
    ].map((p) => project(...p, z)),
    color,
    "#203a3211",
    0.6,
  );
}
function ground(frame) {
  const gradient = ctx.createRadialGradient(W * 0.5, H * 0.5, 70, W * 0.5, H * 0.55, W * 0.6);
  gradient.addColorStop(0, "#2c4345");
  gradient.addColorStop(0.62, "#1a2d34");
  gradient.addColorStop(1, "#13222d");
  ctx.fillStyle = gradient;
  ctx.fillRect(0, 0, W, H);
  ctx.save();
  ctx.filter = "blur(25px)";
  polygon(
    [
      [0, 0],
      [gridSize, 0],
      [gridSize, gridSize],
      [0, gridSize],
    ].map(([x, y]) => {
      const p = project(x, y, -0.9);
      return [p[0] + 5, p[1] + 13];
    }),
    "#050e1499",
  );
  ctx.restore();
  box(
    gridSize / 2,
    gridSize / 2,
    -0.72,
    gridSize + 0.12,
    gridSize + 0.12,
    0.63,
    "#867b63",
    "#4b5045",
    "#626451",
    0,
    "#182b2d",
  );
  for (let y = 0; y < gridSize; y++)
    for (let x = 0; x < gridSize; x++) {
      const t = frame.map[y][x];
      const variation = Math.floor(hash(x, y) * 12) - 6;
      tile(
        x,
        y,
        t === "w" ? "#387675" : t === "g" ? tint("#74845d", variation) : tint("#b7ad8d", variation),
        t === "w" ? -0.09 : 0,
      );
      if (t === "w") {
        const p = project(x + 0.5, y + 0.5, -0.08);
        line(
          [
            [p[0] - unit * 0.15, p[1]],
            [p[0] + unit * 0.12, p[1] - unit * 0.04],
          ],
          "#b9e3c52b",
          1.2,
        );
        line(
          [
            [p[0] - unit * 0.06, p[1] + unit * 0.1],
            [p[0] + unit * 0.19, p[1] + unit * 0.05],
          ],
          "#b9e3c51c",
          1,
        );
      } else if (t === "." && hash(x, y, 5) > 0.58) {
        for (let i = 0; i < 3; i++) {
          const p = project(x + 0.15 + hash(x, y, i + 10) * 0.7, y + 0.15 + hash(x, y, i + 20) * 0.7, 0.012);
          ctx.fillStyle = "#766d5238";
          ctx.fillRect(p[0], p[1], 1.4, 1);
        }
      }
    }
  // The compass belongs to the spectator camera, not to strategy observations.
  const origin = [W - 105, 112];
  const north = project(gridSize / 2, gridSize / 2 - 1);
  const center = project(gridSize / 2, gridSize / 2);
  const dx = north[0] - center[0];
  const dy = north[1] - center[1];
  const len = Math.hypot(dx, dy);
  ctx.save();
  ctx.translate(...origin);
  ctx.strokeStyle = "#6b8b8666";
  ctx.lineWidth = 1;
  ctx.beginPath();
  ctx.ellipse(0, 0, 31, 18, 0, 0, Math.PI * 2);
  ctx.stroke();
  line(
    [
      [0, 0],
      [(dx / len) * 25, (dy / len) * 25],
    ],
    "#d0dcb4",
    2,
  );
  ctx.fillStyle = "#9db0a5";
  ctx.font = "11px system-ui";
  ctx.textAlign = "center";
  ctx.fillText("N", (dx / len) * 43, (dy / len) * 43 + 4);
  ctx.restore();
}
function terrain(x, y, type) {
  const cx = x + 0.5;
  const cy = y + 0.5;
  if (type === "s") {
    shadow(cx, cy, 1.06, 1.04, 0.24);
    box(cx, cy, 0.015, 0.97, 0.97, 0.83, "#7c8f98", "#465a68", "#596f7b", 0, "#2d4552");
    box(cx, cy, 0.845, 0.84, 0.84, 0.055, "#97a7aa", "#6a8189", "#7a9197", 0, "#d2dcd12c");
    worldLine(
      [
        [cx - 0.33, cy, 0.905],
        [cx + 0.33, cy, 0.905],
      ],
      "#536b7477",
      1.2,
    );
    for (const a of [-0.28, 0.28])
      for (const b of [-0.28, 0.28]) disc(cx + a, cy + b, 0.907, 0.026, "#c6d0c5", "#50666d", 0.6);
  } else if (type === "b") {
    shadow(cx, cy, 1, 1, 0.2);
    const h = 0.63;
    box(cx, cy, 0.015, 0.95, 0.95, h, "#c58b69", "#8b4f3e", "#a4654d", 0, "#5b433a66");
    for (let row = 1; row < 3; row++) {
      const z = 0.015 + (h * row) / 3;
      worldLine(
        [
          [x + 0.025, y + 0.975, z],
          [x + 0.975, y + 0.975, z],
        ],
        "#e3b28b99",
        1,
      );
      worldLine(
        [
          [x + 0.975, y + 0.025, z],
          [x + 0.975, y + 0.975, z],
        ],
        "#e3b28b88",
        1,
      );
    }
    for (let row = 0; row < 3; row++)
      for (const offset of row % 2 ? [0.25, 0.75] : [0.5]) {
        worldLine(
          [
            [x + offset, y + 0.976, 0.02 + (h * row) / 3],
            [x + offset, y + 0.976, 0.02 + (h * (row + 1)) / 3],
          ],
          "#dfac8599",
          1,
        );
        worldLine(
          [
            [x + 0.976, y + offset, 0.02 + (h * row) / 3],
            [x + 0.976, y + offset, 0.02 + (h * (row + 1)) / 3],
          ],
          "#dfac8588",
          1,
        );
      }
    worldLine(
      [
        [x + 0.02, cy, 0.65],
        [x + 0.98, cy, 0.65],
      ],
      "#f0c39788",
      1,
    );
    worldLine(
      [
        [cx, y + 0.02, 0.65],
        [cx, cy, 0.65],
      ],
      "#f0c39788",
      1,
    );
    worldLine(
      [
        [x + 0.25, cy, 0.65],
        [x + 0.25, y + 0.98, 0.65],
      ],
      "#f0c39788",
      1,
    );
    worldLine(
      [
        [x + 0.75, cy, 0.65],
        [x + 0.75, y + 0.98, 0.65],
      ],
      "#f0c39788",
      1,
    );
  } else if (type === "m") {
    shadow(cx, cy, 0.83, 0.8, 0.13);
    for (const [dx, dy, w, d, h] of [
      [-0.12, 0.12, 0.65, 0.58, 0.23],
      [0.2, -0.17, 0.4, 0.43, 0.29],
      [-0.23, -0.22, 0.36, 0.35, 0.18],
      [0.2, 0.23, 0.32, 0.3, 0.15],
    ])
      box(cx + dx, cy + dy, 0.015, w, d, h, "#c4ae83", "#8b7a58", "#a38f68", hash(x, y) * 0.4, "#dcca9b44");
  } else if (type === "g") {
    for (let i = 0; i < 9; i++) {
      const px = x + 0.12 + hash(x, y, i) * 0.76;
      const py = y + 0.12 + hash(y, x, i + 11) * 0.76;
      const h = 0.12 + hash(x, y, i + 30) * 0.23;
      polygon(
        [project(px - 0.1, py, 0.015), project(px - 0.015, py, h), project(px + 0.1, py, 0.015)],
        i % 2 ? "#526f45" : "#74945c",
      );
      line([project(px, py, 0.01), project(px + 0.05, py - 0.04, h * 0.9)], "#a6b37488", 0.9);
    }
  }
}
function orientedPoint(x, y, lx, ly, angle, z) {
  return [x + lx * Math.cos(angle) - ly * Math.sin(angle), y + lx * Math.sin(angle) + ly * Math.cos(angle), z];
}
function tankModel(t) {
  const color = teams[t.seat];
  const x = t.x;
  const y = t.y;
  const angle = (t.hull * Math.PI) / 2;
  ctx.save();
  if (t.effects.cloak) ctx.globalAlpha = 0.4;
  if (selected === t.seat) disc(x, y, 0.025, 0.64, "#d6ed9615", "#e5f6b7aa", 1.5);
  for (const side of [-1, 1]) {
    const p = orientedPoint(x, y, side * 0.29, 0, angle, 0.04);
    box(p[0], p[1], 0.045, 0.19, 0.87, 0.2, "#3e4c48", "#17262a", "#25373b", angle, "#142127");
    for (let k = 0; k < 6; k++) {
      const yy = -0.35 + k * 0.14;
      worldLine(
        [
          orientedPoint(x, y, side * 0.29 - 0.085, yy, angle, 0.248),
          orientedPoint(x, y, side * 0.29 + 0.085, yy, angle, 0.248),
        ],
        "#83918a88",
        1.3,
      );
    }
  }
  box(x, y, 0.14, 0.55, 0.73, 0.17, tint(color, -15), tint(color, -80), tint(color, -50), angle, "#172b3077");
  box(x, y, 0.31, 0.47, 0.62, 0.055, tint(color, 15), tint(color, -50), tint(color, -25), angle, "#ffffff22");
  const vent = orientedPoint(x, y, 0, 0.2, angle, 0.371);
  box(vent[0], vent[1], 0.368, 0.27, 0.13, 0.014, "#48554b", "#293c3c", "#334442", angle);
  for (let k = 0; k < 4; k++)
    worldLine(
      [
        orientedPoint(x, y, -0.11 + k * 0.073, 0.15, angle, 0.385),
        orientedPoint(x, y, -0.11 + k * 0.073, 0.25, angle, 0.385),
      ],
      "#9dac8c66",
      1,
    );
  const turretAngle = (t.turret * Math.PI) / 4;
  const turret = Array.from({ length: 8 }, (_, i) => {
    const a = (i * Math.PI) / 4;
    return [x + Math.cos(a) * 0.235, y + Math.sin(a) * 0.235];
  });
  prism(turret, 0.35, 0.19, tint(color, 18), tint(color, -65), tint(color, -35), "#162b3455");
  disc(x, y, 0.545, 0.115, tint(color, -30), "#e7efcb77", 1);
  const barrel = orientedPoint(x, y, 0, -0.43, turretAngle, 0.44);
  box(barrel[0], barrel[1], 0.43, 0.105, 0.61, 0.1, "#bdc7b5", "#566761", "#879589", turretAngle, "#304542");
  const muzzle = orientedPoint(x, y, 0, -0.74, turretAngle, 0.445);
  box(muzzle[0], muzzle[1], 0.427, 0.145, 0.13, 0.13, "#697c73", "#263c3b", "#3d5650", turretAngle, "#1a3030");
  const antenna = orientedPoint(x, y, 0.19, 0.17, angle, 0.38);
  worldLine([antenna, [antenna[0], antenna[1], 0.82]], "#283b35", 1.3);
  const tip = project(antenna[0], antenna[1], 0.82);
  polygon([tip, [tip[0] + 9, tip[1] + 3], [tip[0], tip[1] + 7]], color);
  if (t.effects.shield || t.effects.spawn_guard) {
    const p = project(x, y, 0.27);
    const r = unit * 0.49;
    ctx.save();
    ctx.strokeStyle = t.effects.spawn_guard ? "#cbe9d3aa" : color;
    ctx.fillStyle = color + "0c";
    ctx.lineWidth = 1.2;
    ctx.beginPath();
    ctx.ellipse(p[0], p[1] - r * 0.28, r * 0.7, r * 0.66, 0, 0, Math.PI * 2);
    ctx.fill();
    ctx.stroke();
    ctx.beginPath();
    ctx.ellipse(p[0], p[1], r * 0.7, r * 0.37, 0, 0, Math.PI * 2);
    ctx.stroke();
    ctx.restore();
  }
  ctx.restore();
  const p = project(x, y, 1.02);
  ctx.save();
  ctx.font = "bold 11px system-ui";
  ctx.textAlign = "center";
  ctx.fillStyle = "#13252ed9";
  ctx.beginPath();
  ctx.roundRect(p[0] - 10, p[1] - 10, 20, 17, 4);
  ctx.fill();
  ctx.fillStyle = color;
  ctx.fillText(t.seat + 1, p[0], p[1] + 2);
  ctx.restore();
}
function pickupModel(p) {
  const x = p.x + 0.5;
  const y = p.y + 0.5;
  if (p.kind === "star") {
    const z = 0.35 + Math.sin(playhead * 0.14) * 0.045;
    disc(x, y, 0.02, 0.38, "#f8dc7217", "#e9cc6a55", 1);
    const c = project(x, y, z);
    const points = [];
    for (let i = 0; i < 8; i++) {
      const a = (i * Math.PI) / 4 - Math.PI / 2;
      const r = unit * (i % 2 ? 0.075 : 0.23);
      points.push([c[0] + Math.cos(a) * r, c[1] + Math.sin(a) * r]);
    }
    ctx.save();
    ctx.shadowColor = "#ffe8a1";
    ctx.shadowBlur = 15;
    polygon(points, "#ffe7a0", "#fff7d6", 1);
    ctx.restore();
    polygon([[c[0], c[1] - unit * 0.2], c, [c[0] + unit * 0.2, c[1]]], "#fff9da");
  } else {
    const top = p.kind === "repair" ? "#dfd9b8" : "#818e66";
    box(
      x,
      y,
      0.02,
      0.4,
      0.36,
      0.26,
      top,
      p.kind === "repair" ? "#a19e7a" : "#4c6047",
      p.kind === "repair" ? "#c2bc97" : "#617452",
      0,
      "#2d443966",
    );
    if (p.kind === "repair") {
      worldLine(
        [
          [x - 0.12, y, 0.29],
          [x + 0.12, y, 0.29],
        ],
        "#c16d55",
        3,
      );
      worldLine(
        [
          [x, y - 0.12, 0.29],
          [x, y + 0.12, 0.29],
        ],
        "#c16d55",
        3,
      );
    } else for (const dx of [-0.1, 0, 0.1]) box(x + dx, y, 0.28, 0.045, 0.2, 0.025, "#d4c392", "#8e9064", "#9ca779");
  }
}
function bombModel(b) {
  const x = b.x + 0.5;
  const y = b.y + 0.5;
  box(x, y, 0.02, 0.3, 0.3, 0.23, "#4b5550", "#263733", "#34463e", Math.PI / 4, "#122829");
  const p = project(x, y, 0.3);
  ctx.fillStyle = b.fuse < 8 ? "#ffd67e" : teams[b.owner];
  ctx.beginPath();
  ctx.arc(...p, 2.5, 0, Math.PI * 2);
  ctx.fill();
}
function frameIndex(tick) {
  let lo = 0;
  let hi = replay.frames.length - 1;
  while (lo < hi) {
    const mid = Math.ceil((lo + hi) / 2);
    if (replay.frames[mid].tick <= tick) lo = mid;
    else hi = mid - 1;
  }
  return lo;
}
function sceneAt(tick) {
  const i = frameIndex(tick);
  const f = replay.frames[i];
  const next = replay.frames[Math.min(i + 1, replay.frames.length - 1)];
  const fraction = next.tick > f.tick ? clamp((tick - f.tick) / (next.tick - f.tick), 0, 1) : 0;
  // Interpolate presentation only. Never blend a death or respawn into a teleport.
  const tanks = f.tanks.map((t) => {
    const other = next.tanks.find((p) => p.seat === t.seat);
    if (!other || !t.alive || !other.alive || t.lives !== other.lives || Math.hypot(t.x - other.x, t.y - other.y) > 1.5)
      return t;
    return { ...t, x: t.x + (other.x - t.x) * fraction, y: t.y + (other.y - t.y) * fraction };
  });
  return { frame: f, index: i, tanks, next, fraction };
}
function transientEffects(scene) {
  for (const e of replay.events.filter((e) => e.tick <= playhead && e.tick > playhead - 8)) {
    const age = playhead - e.tick;
    const tank = scene.tanks.find((t) => t.seat === e.seat);
    if (e.type === "fire" && age < 2 && tank?.alive) {
      const dir = directions[tank.turret];
      const p = project(tank.x + dir[0] * 0.81, tank.y + dir[1] * 0.81, 0.48);
      const r = unit * (0.16 - age * 0.035);
      ctx.save();
      ctx.globalAlpha = 1 - age / 2;
      ctx.shadowColor = "#ffcc67";
      ctx.shadowBlur = 18;
      polygon(
        [
          [p[0], p[1] - r],
          [p[0] + r, p[1]],
          [p[0], p[1] + r],
          [p[0] - r, p[1]],
        ],
        "#fff2bb",
      );
      ctx.restore();
    }
    if (e.type === "hit" && age < 3 && tank) {
      const p = project(tank.x, tank.y, 0.5);
      ctx.save();
      ctx.globalAlpha = 1 - age / 3;
      for (let i = 0; i < 5; i++) {
        const a = i * Math.PI * 0.4;
        line(
          [
            [p[0] + Math.cos(a) * age * 3, p[1] + Math.sin(a) * age * 3],
            [p[0] + Math.cos(a) * (age * 3 + 5), p[1] + Math.sin(a) * (age * 3 + 5)],
          ],
          "#ffe8a6",
          1.5,
        );
      }
      ctx.restore();
    }
    if (["explosion", "died", "terrain"].includes(e.type)) {
      let x = e.x + 0.5;
      let y = e.y + 0.5;
      if (e.type === "died") {
        const previous = replay.frames[frameIndex(Math.max(0, e.tick - 1))].tanks.find((t) => t.seat === e.seat);
        if (!previous) continue;
        x = previous.x;
        y = previous.y;
      }
      const strength = e.type === "terrain" ? 0.5 : 1;
      disc(x, y, 0.03, (0.2 + age * 0.1) * strength, `rgba(237,166,73,${(1 - age / 8) * 0.2})`);
      for (let i = 0; i < 6; i++) {
        const a = (i * Math.PI) / 3 + hash(x, y) * 4;
        const r = age * 0.075 * strength;
        const z = Math.max(0.02, (0.25 + age * 0.11 - age * age * 0.018) * strength);
        const p = project(x + Math.cos(a) * r, y + Math.sin(a) * r, z);
        ctx.save();
        ctx.globalAlpha = 1 - age / 8;
        ctx.fillStyle = i % 2 ? "#e6bd72" : "#f1dd9b";
        ctx.fillRect(p[0] - 2, p[1] - 2, 4, 4);
        ctx.restore();
      }
      if (e.type !== "terrain") {
        const p = project(x, y, 0.2 + age * 0.1);
        ctx.save();
        ctx.globalAlpha = (1 - age / 8) * 0.5;
        ctx.fillStyle = age < 2 ? "#ffd68a" : "#8b9181";
        ctx.beginPath();
        ctx.arc(p[0], p[1], unit * (0.13 + age * 0.025), 0, Math.PI * 2);
        ctx.fill();
        ctx.restore();
      }
    }
  }
}
function drawScene() {
  if (!replay) return;
  const scene = sceneAt(playhead);
  const f = scene.frame;
  gridSize = f.map.length;
  unit = Math.min(W / (gridSize + 4), H / (gridSize * 0.56 + 5));
  const key = camera + "|" + f.map.join("");
  // Cache the floor only; raised geometry shares the painter order with tanks.
  if (key !== terrainKey) {
    terrainCache = document.createElement("canvas");
    terrainCache.width = W;
    terrainCache.height = H;
    const target = ctx;
    ctx = terrainCache.getContext("2d");
    ground(f);
    ctx = target;
    terrainKey = key;
  }
  ctx.drawImage(terrainCache, 0, 0);
  for (const t of scene.tanks) if (t.alive) shadow(t.x, t.y, 0.86, 0.98, 0.3);
  const objects = [];
  for (let y = 0; y < gridSize; y++)
    for (let x = 0; x < gridSize; x++)
      if ("sbmg".includes(f.map[y][x]))
        objects.push({ d: depth(x + 0.5, y + 0.5), draw: () => cachedTerrain(x, y, f.map[y][x]) });
  for (const p of f.pickups) objects.push({ d: depth(p.x + 0.5, p.y + 0.5) + 0.02, draw: () => pickupModel(p) });
  for (const b of f.bombs) objects.push({ d: depth(b.x + 0.5, b.y + 0.5) + 0.03, draw: () => bombModel(b) });
  for (const t of scene.tanks) if (t.alive) objects.push({ d: depth(t.x, t.y) + 0.04, draw: () => tankModel(t) });
  objects.sort((a, b) => a.d - b.d);
  for (const object of objects) object.draw();
  for (const shell of f.shells) {
    const other = scene.next.shells.find((s) => s.id === shell.id);
    const dir = directions[shell.dir];
    const interpolate = other && other.bounces === shell.bounces;
    const x = (shell.hx + (interpolate ? (other.hx - shell.hx) * scene.fraction : 0)) / 2;
    const y = (shell.hy + (interpolate ? (other.hy - shell.hy) * scene.fraction : 0)) / 2;
    const p = project(x, y, 0.35);
    const tail = project(x - dir[0] * 0.5, y - dir[1] * 0.5, 0.35);
    ctx.save();
    ctx.shadowColor = "#ffe0a1";
    ctx.shadowBlur = 9;
    line([tail, p], "#f8d492aa", 2);
    ctx.fillStyle = "#fff4cd";
    ctx.beginPath();
    ctx.arc(...p, 2.7, 0, Math.PI * 2);
    ctx.fill();
    ctx.restore();
  }
  transientEffects(scene);
  if (scene.index !== uiFrame) {
    updateSidebar(f);
    uiFrame = scene.index;
  }
  $("time").value = Math.floor(playhead);
  $("clock").textContent = `${clock(playhead)} / ${clock(replay.duration_ticks)}`;
}
function clock(tick) {
  const s = Math.floor(tick / 10);
  return `${String(Math.floor(s / 60)).padStart(2, "0")}:${String(s % 60).padStart(2, "0")}`;
}
function label(seat) {
  const id = replay.roster[seat]?.id;
  return replay.player_labels?.[id] || replay.roster[seat]?.display_name || roles[id] || id || `车手 ${seat + 1}`;
}
function updateSidebar(frame) {
  const focused = $("players").contains(document.activeElement) ? document.activeElement.dataset.seat : null;
  $("players").replaceChildren();
  for (const t of frame.tanks) {
    const card = document.createElement("button");
    card.className = "player" + (selected === t.seat ? " selected" : "") + (!t.alive && !t.lives ? " out" : "");
    card.style.setProperty("--team", teams[t.seat]);
    card.dataset.seat = t.seat;
    card.setAttribute("aria-pressed", String(selected === t.seat));
    card.setAttribute("aria-label", `高亮${label(t.seat)}`);
    const head = document.createElement("div");
    head.className = "player-head";
    const seat = document.createElement("span");
    seat.className = "seat";
    seat.textContent = String(t.seat + 1).padStart(2, "0");
    const name = document.createElement("div");
    name.className = "player-name";
    name.textContent = label(t.seat);
    const sub = document.createElement("small");
    sub.textContent = replay.roster[t.seat].id.toUpperCase();
    name.append(sub);
    const score = document.createElement("div");
    score.className = "score";
    score.textContent = t.score;
    const scoreLabel = document.createElement("small");
    scoreLabel.textContent = "积分";
    score.append(scoreLabel);
    head.append(seat, name, score);
    const health = document.createElement("div");
    health.className = "health";
    health.setAttribute("aria-label", `生命 ${t.hp}/3`);
    for (let i = 0; i < 3; i++) {
      const bar = document.createElement("i");
      if (i < t.hp) bar.className = "filled";
      health.append(bar);
    }
    const stats = document.createElement("div");
    stats.className = "player-stats";
    for (const [text, value] of [
      ["命", t.lives],
      ["击杀", t.kills],
      ["星核", t.stars],
    ]) {
      const item = document.createElement("span");
      item.textContent = text;
      const b = document.createElement("b");
      b.textContent = value;
      item.append(b);
      stats.append(item);
    }
    const skill = document.createElement("span");
    skill.className = "skill";
    skill.textContent = t.fault ? "执行故障" : !t.alive ? (t.lives ? "复活中" : "已淘汰") : skills[t.skill] || "待出战";
    stats.append(skill);
    card.append(head, health, stats);
    card.onclick = () => {
      selected = selected === t.seat ? null : t.seat;
      uiFrame = -1;
      drawScene();
    };
    $("players").append(card);
  }
  if (focused !== null) $("players").querySelector(`[data-seat="${focused}"]`)?.focus({ preventScroll: true });
  const events = replay.events.filter((e) => e.tick <= playhead);
  const feed = events
    .filter((e) => ["died", "pickup", "respawn", "explosion", "policy_fault", "speech"].includes(e.type))
    .slice(-5)
    .reverse();
  $("feed").replaceChildren();
  for (const e of feed) {
    const row = document.createElement("div");
    row.className = "feed-row";
    const time = document.createElement("time");
    time.textContent = clock(e.tick);
    const text = document.createElement("span");
    const descriptions = {
      died: e.killer >= 0 ? `${label(e.killer)} 击毁 ${label(e.seat)}` : `${label(e.seat)} 被击毁`,
      pickup: `${label(e.seat)} 获取${({ star: "星核", ammo: "弹药补给", repair: "维修补给" })[e.kind] || "补给"}`,
      respawn: `${label(e.seat)} 返回战场`,
      explosion: "战场炸弹引爆",
      policy_fault: `${label(e.seat)} 停止控制`,
      speech: `${label(e.seat)}：${e.text || ""}`,
    };
    text.textContent = descriptions[e.type];
    row.append(time, text);
    $("feed").append(row);
  }
  if (!feed.length) {
    const empty = document.createElement("div");
    empty.className = "feed-empty";
    empty.textContent = "四位车手已就位，等待交锋。";
    $("feed").append(empty);
  }
  $("events").textContent = events
    .slice(-12)
    .map((e) => `${e.tick}  ${e.type}${e.seat === undefined ? "" : `  #${e.seat + 1}`}`)
    .join("\n");
  const ended = playhead >= replay.duration_ticks;
  $("winner").hidden = !ended;
  if (ended) {
    const winners = Object.entries(replay.standings)
      .filter(([, s]) => s.rank === 1)
      .map(([id]) => roles[id] || id);
    $("winner").textContent = `对局结束 · ${winners.join(" / ")} 获得第一名`;
  }
}
function controls() {
  fpsStart = null;
  fpsFrames = 0;
  $("play").textContent = playing ? "Ⅱ 暂停" : "▶ 播放";
  $("play-state").textContent = playing ? "REPLAYING" : playhead >= replay?.duration_ticks ? "FINISHED" : "PAUSED";
}
function load(data) {
  if (
    !data?.complete ||
    data.rules_version !== "local-tank-v1" ||
    !Array.isArray(data.frames) ||
    !data.frames.length ||
    data.roster?.length !== 4
  )
    throw Error("请选择完整的 Local Tank v1 回放");
  if (
    data.frames.some(
      (f, i) =>
        !Array.isArray(f.map) ||
        !Array.isArray(f.tanks) ||
        f.tanks.length !== 4 ||
        !Number.isFinite(f.tick) ||
        (i && f.tick <= data.frames[i - 1].tick),
    )
  )
    throw Error("回放帧不完整或顺序错误");
  replay = data;
  playhead = 0;
  playing = false;
  selected = null;
  lastTime = null;
  uiFrame = -1;
  terrainKey = "";
  terrainSprites.clear();
  $("time").max = data.duration_ticks;
  $("seed").textContent = data.seed;
  $("map-size").textContent = `${data.frames[0].map.length} × ${data.frames[0].map.length}`;
  $("status").classList.remove("error");
  $("status").textContent =
    `完整对局 · ${data.reason === "time_limit" ? "时限结算" : "自然终局"} · ${(data.duration_ticks / 10).toFixed(1)} 秒`;
  controls();
  drawScene();
}
$("play").onclick = () => {
  if (!replay) return;
  if (playhead >= replay.duration_ticks) playhead = 0;
  playing = !playing;
  lastTime = null;
  controls();
  drawScene();
};
$("reset").onclick = () => {
  playing = false;
  playhead = 0;
  lastTime = null;
  uiFrame = -1;
  controls();
  drawScene();
};
$("time").oninput = () => {
  playhead = Number($("time").value);
  lastTime = null;
  uiFrame = -1;
  controls();
  drawScene();
};
$("rotate-left").onclick = () => {
  camera = (camera + 3) % 4;
  terrainKey = "";
  drawScene();
};
$("rotate-right").onclick = () => {
  camera = (camera + 1) % 4;
  terrainKey = "";
  drawScene();
};
$("file").onchange = async () => {
  try {
    const file = $("file").files[0];
    if (file) load(JSON.parse(await file.text()));
  } catch (e) {
    $("status").textContent = e.message;
    $("status").classList.add("error");
  }
};
function animate(now) {
  if (playing && replay) {
    if (lastTime !== null)
      playhead = Math.min(
        replay.duration_ticks,
        playhead + Math.min(now - lastTime, 250) * 0.01 * Number($("speed").value),
      );
    lastTime = now;
    drawScene();
    if (fpsStart === null) fpsStart = now;
    else {
      fpsFrames++;
      if (now - fpsStart >= 1000) {
        $("play-state").textContent = `REPLAYING · ${Math.round((fpsFrames * 1000) / (now - fpsStart))} FPS`;
        fpsFrames = 0;
        fpsStart = now;
      }
    }
    if (playhead >= replay.duration_ticks) {
      playing = false;
      controls();
    }
  } else lastTime = null;
  requestAnimationFrame(animate);
}
try {
  load(JSON.parse($("data").textContent));
} catch {
  $("status").textContent = "载入一场对局，进入战场。";
}
requestAnimationFrame(animate);
