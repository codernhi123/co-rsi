const replay = JSON.parse(document.getElementById("data").textContent);
const frames = replay.frames;
if (!Array.isArray(frames) || !frames.length) throw new Error("厨房回放缺少帧记录");
const canvas = document.getElementById("canvas");
let ctx = canvas.getContext("2d");
const CW = canvas.width;
const CH = canvas.height;
const palette = ["#82c8d1", "#e5a294", "#b7ce8d", "#b9a5d7"];
const names = { harbor: "码头小馆", market: "夜市分隔厨房", ferry: "渡轮厨房" };
const ingNames = {
  tomato: "番茄",
  onion: "洋葱",
  mushroom: "蘑菇",
  cabbage: "卷心菜",
  shrimp: "虾",
  rice: "米",
  pot: "汤锅",
  pan: "平底锅",
  plate: "餐盘",
  extinguisher: "灭火器",
};
const ingredients = { T: "tomato", O: "onion", M: "mushroom", L: "cabbage", S: "shrimp", R: "rice" };
let camera = 0;
let unit = 60;
let mapW = 13;
let mapH = 9;
let playing = true;
let time = frames[0].tick / 10;
let lastTime = null;
let uiTick = -1;
let cacheKey = "";
let floorLayer = null;
const sprites = new Map();
const seek = document.getElementById("seek");
seek.max = frames.length - 1;
const endTime = frames.at(-1).tick / 10;
function rot(x, y) {
  const dx = x - mapW / 2;
  const dy = y - mapH / 2;
  const a = (camera * Math.PI) / 2;
  return [dx * Math.cos(a) - dy * Math.sin(a), dx * Math.sin(a) + dy * Math.cos(a)];
}
function project(x, y, z = 0) {
  const [u, v] = rot(x, y);
  return [CW / 2 + (u - v) * unit * 0.58, CH * 0.53 + (u + v) * unit * 0.31 - z * unit * 0.8];
}
function depth(x, y) {
  const [u, v] = rot(x, y);
  return u + v;
}
function poly(points, color, stroke = null, width = 1) {
  ctx.beginPath();
  ctx.moveTo(...points[0]);
  for (const p of points.slice(1)) ctx.lineTo(...p);
  ctx.closePath();
  ctx.fillStyle = color;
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
  ctx.lineJoin = "round";
  ctx.stroke();
}
function worldLine(points, color, width = 1) {
  line(
    points.map((p) => project(...p)),
    color,
    width,
  );
}
function box(x, y, z, w, d, h, top, left, right, angle = 0) {
  const a = Math.cos(angle);
  const b = Math.sin(angle);
  const p = [
    [-w / 2, -d / 2],
    [w / 2, -d / 2],
    [w / 2, d / 2],
    [-w / 2, d / 2],
  ].map(([u, v]) => [x + u * a - v * b, y + u * b + v * a]);
  for (let i = 0; i < 4; i++) {
    const q = p[i];
    const r = p[(i + 1) % 4];
    const u = project(...q, z + h);
    const v = project(...r, z + h);
    if (v[0] < u[0]) poly([project(...q, z), project(...r, z), v, u], v[1] > u[1] ? right : left, "#142b2b30", 0.6);
  }
  poly(
    p.map((v) => project(...v, z + h)),
    top,
    "#e9ead51c",
    0.7,
  );
}
function disc(x, y, z, r, color, edge = null) {
  poly(
    Array.from({ length: 20 }, (_, i) =>
      project(x + Math.cos((i * Math.PI) / 10) * r, y + Math.sin((i * Math.PI) / 10) * r, z),
    ),
    color,
    edge,
    0.8,
  );
}
function orb(x, y, z, r, color) {
  const p = project(x, y, z);
  ctx.save();
  ctx.translate(...p);
  const g = ctx.createRadialGradient(-r * unit * 0.25, -r * unit * 0.35, 0, 0, 0, r * unit);
  g.addColorStop(0, color);
  g.addColorStop(1, shade(color, -45));
  ctx.fillStyle = g;
  ctx.beginPath();
  ctx.ellipse(0, 0, r * unit, r * unit * 0.91, 0, 0, Math.PI * 2);
  ctx.fill();
  ctx.restore();
}
function shade(hex, amount) {
  return (
    "#" +
    hex
      .replace("#", "")
      .match(/../g)
      .map((v) =>
        Math.max(0, Math.min(255, parseInt(v, 16) + amount))
          .toString(16)
          .padStart(2, "0"),
      )
      .join("")
  );
}
function ingredient(name, x, y, z, scale = 1, chopped = false) {
  const r = 0.13 * scale;
  if (chopped) {
    for (let i = 0; i < 4; i++)
      box(
        x + ((i % 2) - 0.5) * 0.13 * scale,
        y + (Math.floor(i / 2) - 0.5) * 0.13 * scale,
        z,
        0.11 * scale,
        0.09 * scale,
        0.05 * scale,
        { tomato: "#d76246", cabbage: "#a4bd74", onion: "#e3c19b", mushroom: "#ae8c64", shrimp: "#e79b72" }[name] ||
          "#eadab8",
        "#7c8b60",
        "#9ca573",
      );
    return;
  }
  if (name === "rice") {
    box(x, y, z, 0.3 * scale, 0.26 * scale, 0.25 * scale, "#ede3cc", "#c3b99e", "#d3c9ad");
    worldLine(
      [
        [x - 0.09 * scale, y - 0.14 * scale, z + 0.12 * scale],
        [x + 0.09 * scale, y - 0.14 * scale, z + 0.12 * scale],
      ],
      "#a97b4c",
      2,
    );
  } else if (name === "mushroom") {
    box(x, y, z, 0.09 * scale, 0.09 * scale, 0.2 * scale, "#e6dcc7", "#c8bea7", "#d3c8b2");
    orb(x, y, z + 0.19 * scale, r * 1.25, "#ad8963");
  } else if (name === "shrimp") {
    const p = project(x, y, z + 0.07);
    ctx.strokeStyle = "#ecaa80";
    ctx.lineWidth = 0.12 * unit * scale;
    ctx.beginPath();
    ctx.arc(p[0], p[1], r * unit * 0.7, 0.2, Math.PI * 1.6);
    ctx.stroke();
  } else {
    orb(x, y, z + r, r, name === "tomato" ? "#df7650" : name === "onion" ? "#e0c18a" : "#a0b97c");
    if (name === "cabbage") {
      disc(x, y, z + r * 1.65, r * 0.65, "#b7cc94");
    } else
      worldLine(
        [
          [x - 0.07 * scale, y, z + r * 1.9],
          [x, y, z + r * 2.1],
          [x + 0.07 * scale, y, z + r * 1.9],
        ],
        "#668762",
        Math.max(1, unit * 0.025),
      );
  }
}
function tile(x, y, color, z = 0) {
  poly(
    [
      [x, y],
      [x + 1, y],
      [x + 1, y + 1],
      [x, y + 1],
    ].map((p) => project(...p, z)),
    color,
    "#727e681a",
    0.7,
  );
}
function station(x, y, c) {
  const a = x + 0.5;
  const b = y + 0.5;
  if (c === "=") {
    box(a, b, 0.02, 0.98, 0.98, 0.09, "#a68a5d", "#705b42", "#7b674a");
    for (const d of [-0.28, 0, 0.28])
      worldLine(
        [
          [x + 0.05, b + d, 0.12],
          [x + 0.95, b + d, 0.12],
        ],
        "#6e5b4399",
        1,
      );
    return;
  }
  if ("><^v".includes(c)) {
    box(a, b, 0.02, 0.96, 0.96, 0.48, "#52676a", "#344e55", "#3e5960");
    box(a, b, 0.5, 0.88, 0.88, 0.05, "#263a40", "#334c51", "#40585b");
    for (let i = 0; i < 6; i++)
      worldLine(
        [
          [x + 0.1, y + 0.12 + i * 0.15, 0.565],
          [x + 0.9, y + 0.12 + i * 0.15, 0.565],
        ],
        "#6d8685",
        1.3,
      );
    const d = { ">": [0.23, 0], "<": [-0.23, 0], "^": [0, -0.23], v: [0, 0.23] }[c];
    worldLine(
      [
        [a - d[0], b - d[1], 0.59],
        [a + d[0], b + d[1], 0.59],
        [a + d[1] * 0.6, b - d[0] * 0.6, 0.59],
      ],
      "#c6b98f",
      2,
    );
    return;
  }
  const stove = c === "H";
  const sink = c === "W";
  const crate = !!ingredients[c];
  const wood = c === "B" || crate;
  box(
    a,
    b,
    0.02,
    0.96,
    0.96,
    0.47,
    wood ? "#a0835c" : stove ? "#546a72" : sink ? "#62818a" : "#4a726e",
    wood ? "#796247" : "#2e5051",
    wood ? "#96784f" : "#3b6160",
  );
  box(
    a,
    b,
    0.49,
    1,
    1,
    0.09,
    wood ? "#d2b386" : stove ? "#849397" : sink ? "#a0b8b9" : "#cad0be",
    wood ? "#9d8059" : "#6c8887",
    wood ? "#b5976c" : "#9baba2",
  );
  if (project(x + 1, y + 1)[0] > project(x, y + 1)[0]) {
    worldLine(
      [
        [x + 0.12, y + 1, 0.17],
        [x + 0.88, y + 1, 0.17],
        [x + 0.88, y + 1, 0.43],
        [x + 0.12, y + 1, 0.43],
        [x + 0.12, y + 1, 0.17],
      ],
      "#173d3d66",
      1,
    );
    worldLine(
      [
        [a - 0.08, y + 1.012, 0.35],
        [a + 0.08, y + 1.012, 0.35],
      ],
      "#b4c5ac",
      2,
    );
  }
  if (c === "B") {
    box(a, b, 0.59, 0.74, 0.6, 0.035, "#b69965", "#8c744b", "#a48a5c");
    for (const d of [-0.2, -0.07, 0.09, 0.2])
      worldLine(
        [
          [a - 0.27, b + d, 0.63],
          [a + 0.27, b + d, 0.63],
        ],
        "#856d4833",
        1,
      );
    box(a + 0.16, b - 0.12, 0.64, 0.28, 0.045, 0.025, "#d6dfda", "#8faaa9", "#9aacaa", -0.4);
    box(a + 0.31, b - 0.18, 0.64, 0.13, 0.055, 0.035, "#435657", "#273e42", "#334d4e", -0.4);
  } else if (stove) {
    for (const dx of [-0.22, 0.22]) {
      disc(a + dx, b, 0.59, 0.18, "#263c42", "#a5b1a2");
      disc(a + dx, b, 0.595, 0.12, "#5d5e47", "#c79758");
    }
    for (const dx of [-0.24, 0, 0.24]) orb(a + dx, b + 0.47, 0.4, 0.027, "#c8ccc0");
  } else if (sink) {
    box(a, b, 0.59, 0.75, 0.67, 0.018, "#475f66", "#44636b", "#4a6970");
    disc(a, b, 0.61, 0.22, "#769b9b", "#c4d4c4");
    worldLine(
      [
        [a, b - 0.35, 0.6],
        [a, b - 0.35, 0.97],
        [a, b - 0.15, 1.02],
        [a, b - 0.08, 0.87],
      ],
      "#cad9cf",
      unit * 0.055,
    );
  } else if (crate) {
    box(a, b, 0.6, 0.76, 0.72, 0.06, "#786947", "#806c4b", "#947c52");
    for (const dx of [-0.25, 0.25])
      for (const dy of [-0.22, 0.22]) ingredient(ingredients[c], a + dx, b + dy, 0.67, 0.8);
    for (const dy of [-0.41, 0.41]) box(a, b + dy, 0.6, 0.87, 0.06, 0.23, "#c3a16c", "#8a714e", "#a7895b");
  } else if (c === "Y" || c === "U") {
    for (let i = 0; i < (c === "Y" ? 4 : 2); i++) {
      disc(a, b, 0.62 + i * 0.035, 0.28, "#d9dfd2", "#94a8a0");
      disc(a, b, 0.63 + i * 0.035, 0.2, c === "Y" ? "#edf0df" : "#a4ad96");
    }
  } else if (c === "P") {
    box(a, b - 0.25, 0.6, 0.88, 0.17, 0.13, "#a9bf9b", "#688d80", "#7e9e88");
    const p = project(a, b, 0.63);
    ctx.font = `600 ${unit * 0.14}px system-ui`;
    ctx.fillStyle = "#4d7461";
    ctx.textAlign = "center";
    ctx.fillText("出 餐", p[0], p[1] + 3);
  } else if (c === "X") {
    box(a, b, 0.6, 0.48, 0.48, 0.22, "#5a7374", "#344f53", "#476365");
    disc(a, b, 0.84, 0.22, "#344e53", "#96aaa2");
  }
}
function vessel(item, x, y, z) {
  const pan = item.kind === "pan";
  const r = pan ? 0.27 : 0.25;
  disc(x, y, z, 0.3, "#152c3133");
  box(x, y, z, 0.42, 0.42, pan ? 0.09 : 0.24, "#748989", "#435d64", "#59747a");
  disc(x, y, z + (pan ? 0.1 : 0.25), r, "#31474a", "#b8c6bc");
  if (item.contents.length) {
    disc(
      x,
      y,
      z + (pan ? 0.11 : 0.26),
      r * 0.78,
      item.state === "burnt"
        ? "#353a32"
        : item.contents.includes("tomato")
          ? "#c57e50"
          : item.contents.includes("rice")
            ? "#d5c9a0"
            : "#a7ab71",
    );
  }
  if (pan)
    worldLine(
      [
        [x + 0.22, y, z + 0.07],
        [x + 0.63, y, z + 0.1],
      ],
      "#a4b5ae",
      unit * 0.055,
    );
  else
    for (const s of [-1, 1])
      worldLine(
        [
          [x + s * 0.22, y - 0.1, z + 0.18],
          [x + s * 0.34, y, z + 0.18],
          [x + s * 0.22, y + 0.1, z + 0.18],
        ],
        "#aebcb2",
        unit * 0.035,
      );
  if (item.state === "done") {
    for (let i = 0; i < 2; i++) {
      const p = project(x + (i - 0.5) * 0.18, y, z + 0.45 + ((time * 0.22 + i * 0.3) % 0.4));
      ctx.strokeStyle = "#edf2dd55";
      ctx.lineWidth = 1.5;
      ctx.beginPath();
      ctx.arc(p[0], p[1], unit * 0.055, -1.5, 1.3);
      ctx.stroke();
    }
  }
}
function itemModel(item, x, y, z, scale = 1) {
  if (item.kind === "ingredient") ingredient(item.name, x, y, z, scale, item.state === "chopped");
  else if (item.kind === "plate") {
    disc(x, y, z, 0.3 * scale, "#b2c4bc", "#d7e1cf");
    disc(x, y, z + 0.02, 0.24 * scale, "#f0edda");
    for (let i = 0; i < item.contents.length; i++) {
      const name = item.contents[i].split(":")[0];
      ingredient(
        name === "tomato_soup" ? "tomato" : name === "onion_mushroom_soup" ? "mushroom" : name,
        x + (i - 1) * 0.12,
        y,
        z + 0.04,
        0.6,
        true,
      );
    }
  } else if (item.kind === "pot" || item.kind === "pan") vessel(item, x, y, z);
  else {
    box(x, y, z, 0.19, 0.19, 0.4, "#d89975", "#a55449", "#bf6656");
    disc(x, y, z + 0.42, 0.1, "#364f52");
    worldLine(
      [
        [x, y, z + 0.43],
        [x + 0.12, y, z + 0.49],
        [x + 0.22, y, z + 0.25],
      ],
      "#273f43",
      unit * 0.035,
    );
  }
}
function chefModel(chef, next, blend, items, tick) {
  const x = chef.x + (next.x - chef.x) * blend;
  const y = chef.y + (next.y - chef.y) * blend;
  const c = palette[chef.seat];
  disc(x + 0.08, y + 0.08, 0.015, 0.34, "#122a3444");
  const moving = Math.hypot(next.x - chef.x, next.y - chef.y) > 0.01;
  const step = moving ? Math.sin(tick * 0.7) * 0.06 : 0;
  for (const s of [-1, 1]) box(x + s * 0.11, y + step * s, 0.02, 0.12, 0.19, 0.13, "#384d50", "#20373d", "#2d4246");
  box(x, y, 0.14, 0.35, 0.3, 0.33, c, shade(c, -40), shade(c, -20));
  box(x, y + 0.13, 0.18, 0.22, 0.04, 0.21, "#e5e6d6", "#adbcb0", "#c7cebf");
  orb(x, y, 0.57, 0.15, "#dfc3a1");
  for (const s of [-1, 1]) orb(x + s * 0.23, y, 0.36, 0.055, "#e2d5b9");
  disc(x, y, 0.68, 0.22, "#aebfb4");
  box(x, y, 0.68, 0.29, 0.28, 0.19, "#f0f0dc", "#c1d0c4", "#d5ded0");
  for (const dx of [-0.1, 0, 0.1]) orb(x + dx, y, 0.89, 0.1, "#edf1e0");
  const p = project(x, y, 0.6);
  const f = chef.facing;
  ctx.fillStyle = "#534e43";
  ctx.beginPath();
  ctx.arc(p[0] + Math.cos(f) * unit * 0.07, p[1] + Math.sin(f) * unit * 0.04, unit * 0.018, 0, 7);
  ctx.fill();
  const item = items.find((i) => i.id === chef.held);
  if (item) itemModel(item, x + Math.cos(f) * 0.36, y + Math.sin(f) * 0.36, 0.4, 0.8);
  const badge = project(x, y, 1.18);
  ctx.fillStyle = "#162a30df";
  ctx.beginPath();
  ctx.roundRect(badge[0] - 12, badge[1] - 10, 24, 17, 5);
  ctx.fill();
  ctx.fillStyle = c;
  ctx.font = "600 10px system-ui";
  ctx.textAlign = "center";
  ctx.fillText(String(chef.seat + 1).padStart(2, "0"), badge[0], badge[1] + 2);
}
function prepareScene(f) {
  mapW = f.level.width;
  mapH = f.level.height;
  unit = Math.min((CW * 0.87) / ((mapW + mapH) * 0.58), (CH * 0.76) / ((mapW + mapH) * 0.31 + 2));
  const closed = f.level.hatch?.state === "closed";
  const key = `${f.level.id}/${closed}/${camera}`;
  if (key === cacheKey) return;
  cacheKey = key;
  sprites.clear();
  floorLayer = document.createElement("canvas");
  floorLayer.width = CW;
  floorLayer.height = CH;
  const target = ctx;
  ctx = floorLayer.getContext("2d");
  const g = ctx.createRadialGradient(CW * 0.5, CH * 0.46, 30, CW * 0.5, CH * 0.5, CW * 0.64);
  g.addColorStop(0, "#354c4b");
  g.addColorStop(0.7, "#1b3038");
  g.addColorStop(1, "#14252f");
  ctx.fillStyle = g;
  ctx.fillRect(0, 0, CW, CH);
  ctx.save();
  ctx.filter = "blur(23px)";
  poly(
    [
      [0, 0],
      [mapW, 0],
      [mapW, mapH],
      [0, mapH],
    ].map(([x, y]) => project(x + 0.15, y + 0.2, -0.3)),
    "#071923aa",
  );
  ctx.restore();
  box(mapW / 2, mapH / 2, -0.55, mapW + 0.15, mapH + 0.15, 0.52, "#9a967d", "#536761", "#6b7d6d");
  for (let y = 0; y < mapH; y++)
    for (let x = 0; x < mapW; x++) {
      const hatch = f.level.rows[y][x] === "=";
      tile(x, y, hatch && !closed ? "#b6a17b" : (x + y) % 2 ? "#b7bd9f" : "#c5c9ad");
      if (hatch && !closed)
        for (const d of [0.2, 0.5, 0.8])
          worldLine(
            [
              [x + 0.02, y + d, 0.01],
              [x + 0.98, y + d, 0.01],
            ],
            "#8b785c55",
            1,
          );
    }
  ctx = target;
  for (let y = 0; y < mapH; y++)
    for (let x = 0; x < mapW; x++) {
      const c = f.level.rows[y][x];
      if (c === "." || (c === "=" && !closed)) continue;
      const p = project(x + 0.5, y + 0.5);
      const left = Math.floor(p[0] - unit);
      const top = Math.floor(p[1] - unit * 1.6);
      const sprite = document.createElement("canvas");
      sprite.width = Math.ceil(unit * 2);
      sprite.height = Math.ceil(unit * 2.5);
      const dest = ctx;
      ctx = sprite.getContext("2d");
      ctx.translate(-left, -top);
      station(x, y, c);
      ctx = dest;
      sprites.set(x + "," + y, { sprite, left, top });
    }
}
function frameAt(t) {
  let lo = 0;
  let hi = frames.length - 1;
  while (lo < hi) {
    const mid = Math.ceil((lo + hi) / 2);
    if (frames[mid].tick / 10 <= t) lo = mid;
    else hi = mid - 1;
  }
  return lo;
}
function draw() {
  const n = frameAt(time);
  const f = frames[n];
  const next = frames[Math.min(n + 1, frames.length - 1)];
  const blend = next.tick === f.tick ? 0 : Math.max(0, Math.min(1, (time * 10 - f.tick) / (next.tick - f.tick)));
  prepareScene(f);
  ctx.drawImage(floorLayer, 0, 0);
  const objects = [];
  for (let y = 0; y < mapH; y++)
    for (let x = 0; x < mapW; x++) {
      const sprite = sprites.get(x + "," + y);
      if (sprite)
        objects.push({ d: depth(x + 0.5, y + 0.5), draw: () => ctx.drawImage(sprite.sprite, sprite.left, sprite.top) });
    }
  for (const item of f.items) {
    const l = item.loc;
    const p =
      l.tile && !l.stack ? [l.tile[0] + 0.5, l.tile[1] + 0.5] : l.floor || (l.flight && [l.flight.x, l.flight.y]);
    if (!p) continue;
    const z = l.tile ? 0.61 : l.flight ? 0.65 : 0.03;
    objects.push({ d: depth(...p) + 0.04, draw: () => itemModel(item, ...p, z) });
  }
  for (const chef of f.chefs) {
    const nc = next.level.index === f.level.index ? next.chefs[chef.seat] : chef;
    objects.push({
      d: depth(chef.x + (nc.x - chef.x) * blend, chef.y + (nc.y - chef.y) * blend) + 0.1,
      draw: () => chefModel(chef, nc, blend, f.items, time * 10),
    });
  }
  for (const fire of f.fires)
    objects.push({
      d: depth(fire[0] + 0.5, fire[1] + 0.5) + 0.12,
      draw: () => {
        const p = project(fire[0] + 0.5, fire[1] + 0.5, 0.8);
        const r = unit * 0.2;
        poly(
          [
            [p[0] - r, p[1]],
            [p[0] - r * 0.7, p[1] - r],
            [p[0] - r * 0.2, p[1] - r * 0.6],
            [p[0] + r * 0.2, p[1] - r * 2.3],
            [p[0] + r, p[1] - r * 0.7],
            [p[0] + r * 0.7, p[1] + r * 0.2],
          ],
          "#dc9565",
        );
        orb(fire[0] + 0.5, fire[1] + 0.5, 0.87, 0.12, "#efd296");
      },
    });
  objects.sort((a, b) => a.d - b.d);
  for (const o of objects) o.draw();
  if (n !== uiTick) {
    uiTick = n;
    updateUI(f, n);
  }
}
const set = (id, v) => (document.getElementById(id).textContent = v);
function updateUI(f, n) {
  seek.value = n;
  set("score", f.score.total);
  set("completion", (f.score.total / 24).toFixed(1) + "%");
  set("scene-title", names[f.level.id] || f.level.id);
  set("clock", clock(time) + " / " + clock(endTime));
  set("state", playing ? "PLAYING" : "PAUSED");
  set(
    "environment",
    f.level.hatch
      ? "舱门 " +
          (f.level.hatch.state === "open" ? "开启" : "关闭") +
          " / " +
          Math.max(0, Math.ceil((f.level.hatch.next_toggle_tick - f.level.tick) / 10)) +
          "秒后切换"
      : "连击 " + f.score.streak + " / 关内得分 " + f.score.level,
  );
  const levels = document.getElementById("levels");
  levels.replaceChildren();
  Object.keys(names).forEach((id, i) => {
    const e = document.createElement("div");
    e.className = "level-step" + (i === f.level.index ? " active" : i < f.level.index ? " done" : "");
    const num = document.createElement("b");
    num.textContent = String(i + 1).padStart(2, "0");
    const label = document.createElement("span");
    label.textContent = names[id];
    const meta = document.createElement("em");
    meta.textContent =
      i === f.level.index
        ? Math.ceil(f.level.remaining_ticks / 10) + "s"
        : i < f.level.index
          ? (f.score.levels[i] || 0) + " PTS"
          : "待开启";
    e.append(num, label, meta);
    levels.append(e);
  });
  set("order-count", f.orders.length + " / 5");
  const orders = document.getElementById("orders");
  orders.replaceChildren();
  if (!f.orders.length) {
    const e = document.createElement("div");
    e.className = "empty";
    e.textContent = "台面就绪，等待下一张订单";
    orders.append(e);
  }
  for (const order of f.orders) {
    const recipe = f.recipes[order.recipe];
    const ratio = Math.max(0, order.remaining_ticks / order.patience_ticks);
    const card = document.createElement("article");
    card.className = "ticket" + (ratio < 0.25 ? " urgent" : "");
    const top = document.createElement("div");
    top.className = "ticket-top";
    const name = document.createElement("span");
    name.className = "dish-name";
    name.textContent = recipe.name;
    const patience = document.createElement("span");
    patience.className = "patience";
    patience.textContent = Math.ceil(order.remaining_ticks / 10) + "s";
    top.append(name, patience);
    const meta = document.createElement("div");
    meta.className = "ticket-meta";
    const a = document.createElement("span");
    const b = document.createElement("span");
    a.textContent = "ORDER " + String(order.id + 1).padStart(2, "0");
    b.textContent = recipe.base + " 基础分";
    meta.append(a, b);
    const bar = document.createElement("div");
    bar.className = "order-bar";
    const fill = document.createElement("i");
    fill.style.width = ratio * 100 + "%";
    bar.append(fill);
    card.append(top, meta, bar);
    orders.append(card);
  }
  const chefs = document.getElementById("chefs");
  chefs.replaceChildren();
  for (const chef of f.chefs) {
    const id = replay.roster[chef.seat].id;
    const item = f.items.find((i) => i.id === chef.held);
    const signal = f.signals.find((s) => s.seat === chef.seat)?.signal || 0;
    const card = document.createElement("div");
    card.className = "chef-card";
    card.style.setProperty("--team", palette[chef.seat]);
    const seat = document.createElement("div");
    seat.className = "seat";
    seat.textContent = String(chef.seat + 1).padStart(2, "0");
    const info = document.createElement("div");
    info.className = "chef-info";
    const name = document.createElement("div");
    name.className = "chef-name";
    name.textContent = replay.player_labels?.[id] || id;
    name.title = name.textContent;
    const status = document.createElement("small");
    status.textContent =
      id +
      " · " +
      (item
        ? item.kind === "plate" && !item.clean
          ? "脏餐盘"
          : ingNames[item.name || item.kind] || item.kind
        : "空手");
    info.append(name, status);
    const sig = document.createElement("span");
    sig.className = "signal";
    sig.title = "原始信号值，含义由策略自行决定";
    sig.textContent = signal ? "S" + signal : "—";
    card.append(seat, info, sig);
    chefs.append(card);
  }
}
function clock(seconds) {
  const s = Math.floor(seconds);
  return String(Math.floor(s / 60)).padStart(2, "0") + ":" + String(s % 60).padStart(2, "0");
}
document.getElementById("play").onclick = () => {
  playing = !playing;
  set("play", playing ? "Ⅱ 暂停" : "▶ 播放");
  set("state", playing ? "PLAYING" : "PAUSED");
};
document.getElementById("reset").onclick = () => {
  time = frames[0].tick / 10;
  uiTick = -1;
  draw();
};
seek.oninput = () => {
  time = frames[Number(seek.value)].tick / 10;
  uiTick = -1;
  draw();
};
function rotate(delta) {
  camera = (camera + delta + 4) % 4;
  cacheKey = "";
  draw();
}
document.getElementById("rotate-left").onclick = () => rotate(-1);
document.getElementById("rotate-right").onclick = () => rotate(1);
function animate(now) {
  if (lastTime !== null && playing)
    time = Math.min(
      endTime,
      time + Math.min(0.1, (now - lastTime) / 1000) * Number(document.getElementById("speed").value),
    );
  lastTime = now;
  draw();
  requestAnimationFrame(animate);
}
draw();
requestAnimationFrame(animate);
