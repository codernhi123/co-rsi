const replay = JSON.parse(document.getElementById("data").textContent);
const $ = (id) => document.getElementById(id);
const events = replay.events || [];
const names = replay.lineup || replay.roster || [];
const roles = { wolf: "狼人", seer: "预言家", guard: "守卫", villager: "村民", witch: "女巫" };
const phases = {
  night_wolf: "狼人行动",
  night_seer: "预言家查验",
  night_guard: "守卫保护",
  night_witch: "女巫行动",
  speech: "依次发言",
  vote: "放逐投票",
  finished: "对局结束",
};
const kindNames = {
  start: "对局开始",
  phase: "阶段切换",
  decision: "行动决策",
  speech: "玩家发言",
  dawn: "天亮结算",
  night: "夜幕降临",
  votes: "公开选票",
  exile: "放逐出局",
  check: "查验结果",
  tie: "投票平局",
  end: "对局结束",
  fault: "决策故障",
};
const colors = { wolf: "#c58095", seer: "#b6a0dd", guard: "#78bdc2", villager: "#d9bb82", witch: "#b6a0dd" };
const spots = names.map((_, i) => ({
  x: 500 + 355 * Math.sin((i * Math.PI * 2) / Math.max(names.length, 1)),
  y: 347 - 226 * Math.cos((i * Math.PI * 2) / Math.max(names.length, 1)),
}));
const canvas = $("board");
const ctx = canvas.getContext("2d");
let position = 0;
let playing = false;
let last = null;
let elapsed = 0;
let omniscient = true;
let focus = null;
function label(i) {
  const p = names[i] || {};
  return (
    replay.player_labels?.[p.id] ||
    p.name ||
    String(p.id || "未知玩家")
      .replace("jiuwenswarm", "Jiuwen")
      .replace("codex", "Codex")
      .replace(/-(gepa|opro|ace)$/i, (_, m) => " · " + m.toUpperCase())
  );
}
function visible(e) {
  return omniscient || e.visibility == null || e.visibility === "public";
}
function fold() {
  const alive = new Set(names.map((_, i) => i));
  let ballots = {};
  let lastEvent = null;
  let day = 1;
  let phase = "night_wolf";
  for (const e of events.slice(0, position)) {
    day = e.day || day;
    phase = e.phase || phase;
    if (e.kind === "dawn") for (const i of e.deaths || []) alive.delete(Number(i));
    if (e.kind === "exile") alive.delete(e.seat);
    if (e.kind === "night") ballots = {};
    if (e.kind === "votes") ballots = e.ballots || {};
    if (visible(e)) lastEvent = e;
  }
  return { alive, ballots, lastEvent, day, phase };
}
function round(x, y, w, h, r = 12) {
  ctx.beginPath();
  ctx.roundRect(x, y, w, h, r);
}
function ellipse(x, y, rx, ry, fill) {
  ctx.beginPath();
  ctx.ellipse(x, y, rx, ry, 0, 0, Math.PI * 2);
  ctx.fillStyle = fill;
  ctx.fill();
}
function text(value, x, y, size = 14, color = "#e7e6df", align = "center") {
  ctx.font = size + 'px "Segoe UI","Microsoft YaHei",sans-serif';
  ctx.textAlign = align;
  ctx.fillStyle = color;
  ctx.fillText(value, x, y);
}
function fitText(value, x, y, max, size = 14, color = "#e7e6df") {
  while (
    size > 9 &&
    ((ctx.font = size + 'px "Segoe UI","Microsoft YaHei",sans-serif'), ctx.measureText(value).width > max)
  )
    size--;
  text(value, x, y, size, color);
}
function roleArt(role, x, y, scale = 1) {
  ctx.save();
  ctx.translate(x, y);
  ctx.scale(scale, scale);
  const color = colors[role] || "#b2adc5";
  ellipse(0, 43, 44, 9, "#05091470");
  ctx.fillStyle = role === "wolf" ? "#4e344a" : role === "guard" ? "#2d606b" : role === "seer" ? "#56466d" : "#695846";
  ctx.beginPath();
  ctx.moveTo(-39, 37);
  ctx.quadraticCurveTo(-35, -3, 0, -6);
  ctx.quadraticCurveTo(35, -3, 39, 37);
  ctx.closePath();
  ctx.fill();
  ctx.strokeStyle = color;
  ctx.lineWidth = 1.5;
  ctx.beginPath();
  ctx.moveTo(-30, 30);
  ctx.lineTo(-19, 0);
  ctx.moveTo(30, 30);
  ctx.lineTo(19, 0);
  ctx.stroke();
  if (role === "wolf") {
    ctx.fillStyle = "#a5a8bd";
    ctx.beginPath();
    ctx.moveTo(-25, -23);
    ctx.lineTo(-30, -55);
    ctx.lineTo(-10, -42);
    ctx.lineTo(10, -42);
    ctx.lineTo(30, -55);
    ctx.lineTo(25, -23);
    ctx.lineTo(15, 1);
    ctx.lineTo(0, 12);
    ctx.lineTo(-15, 1);
    ctx.closePath();
    ctx.fill();
    ctx.fillStyle = "#414454";
    ctx.beginPath();
    ctx.moveTo(-25, -23);
    ctx.lineTo(-3, -8);
    ctx.lineTo(-12, -32);
    ctx.closePath();
    ctx.fill();
    ctx.beginPath();
    ctx.moveTo(25, -23);
    ctx.lineTo(3, -8);
    ctx.lineTo(12, -32);
    ctx.closePath();
    ctx.fill();
    ctx.fillStyle = "#ffd197";
    ctx.fillRect(-18, -23, 9, 3);
    ctx.fillRect(9, -23, 9, 3);
    ctx.fillStyle = "#30303e";
    ctx.beginPath();
    ctx.moveTo(-6, -2);
    ctx.lineTo(6, -2);
    ctx.lineTo(0, 4);
    ctx.fill();
  } else {
    ctx.fillStyle = role === "seer" || role === "witch" ? "#776184" : role === "guard" ? "#97b7bd" : "#b9997a";
    ctx.beginPath();
    ctx.moveTo(-26, -12);
    ctx.quadraticCurveTo(-30, -56, 0, -59);
    ctx.quadraticCurveTo(30, -56, 26, -12);
    ctx.closePath();
    ctx.fill();
    ctx.fillStyle = "#ddbaa0";
    ellipse(0, -22, 17, 24, "#ddbaa0");
    ctx.fillStyle = "#3f3341";
    ctx.fillRect(-10, -25, 5, 2);
    ctx.fillRect(5, -25, 5, 2);
    ctx.strokeStyle = "#a07068";
    ctx.beginPath();
    ctx.moveTo(-4, -10);
    ctx.lineTo(4, -10);
    ctx.stroke();
    if (role === "guard") {
      ctx.fillStyle = "#64848e";
      ctx.fillRect(-25, -43, 50, 10);
      ctx.fillStyle = "#b8d5d8";
      ctx.fillRect(-3, -55, 6, 19);
    } else if (role === "villager") {
      ellipse(0, -43, 34, 7, "#b79a67");
      ellipse(0, -49, 21, 12, "#9c7d51");
    } else {
      ctx.fillStyle = "#bba5db";
      ctx.beginPath();
      ctx.moveTo(0, -55);
      ctx.lineTo(5, -48);
      ctx.lineTo(0, -41);
      ctx.lineTo(-5, -48);
      ctx.closePath();
      ctx.fill();
    }
  }
  ctx.fillStyle = color;
  ctx.beginPath();
  ctx.moveTo(0, 12);
  ctx.lineTo(6, 20);
  ctx.lineTo(0, 29);
  ctx.lineTo(-6, 20);
  ctx.closePath();
  ctx.fill();
  ctx.restore();
}
function arrow(a, b, color, dashed = false) {
  if (!a || !b) return;
  const dx = b.x - a.x;
  const dy = b.y - a.y;
  const d = Math.hypot(dx, dy) || 1;
  const ax = a.x + (dx / d) * 80;
  const ay = a.y + (dy / d) * 65;
  const bx = b.x - (dx / d) * 80;
  const by = b.y - (dy / d) * 65;
  ctx.save();
  ctx.strokeStyle = color;
  ctx.fillStyle = color;
  ctx.lineWidth = 2.5;
  ctx.shadowColor = color;
  ctx.shadowBlur = 8;
  ctx.setLineDash(dashed ? [7, 6] : []);
  ctx.beginPath();
  ctx.moveTo(ax, ay);
  ctx.lineTo(bx, by);
  ctx.stroke();
  ctx.setLineDash([]);
  const angle = Math.atan2(by - ay, bx - ax);
  ctx.beginPath();
  ctx.moveTo(bx, by);
  ctx.lineTo(bx - 13 * Math.cos(angle - 0.4), by - 13 * Math.sin(angle - 0.4));
  ctx.lineTo(bx - 13 * Math.cos(angle + 0.4), by - 13 * Math.sin(angle + 0.4));
  ctx.closePath();
  ctx.fill();
  ctx.restore();
}
function renderBoard(state) {
  const { alive, ballots, lastEvent: e, phase, day } = state;
  const night = phase.startsWith("night");
  const ended = e?.kind === "end";
  ctx.clearRect(0, 0, 1000, 700);
  const bg = ctx.createLinearGradient(0, 0, 0, 700);
  bg.addColorStop(0, night ? "#121c35" : "#293644");
  bg.addColorStop(1, "#0b1520");
  ctx.fillStyle = bg;
  ctx.fillRect(0, 0, 1000, 700);
  for (let i = 0; i < 62; i++) {
    const x = (i * 137.5 + 43) % 1000;
    const y = (i * i * 31 + 29) % 340;
    ellipse(x, y, i % 5 === 0 ? 1.4 : 0.7, i % 5 === 0 ? 1.4 : 0.7, night ? "#bdcce177" : "#c5c1aa22");
  }
  const halo = ctx.createRadialGradient(500, 280, 10, 500, 340, 480);
  halo.addColorStop(0, night ? "#6282a220" : "#c9b58125");
  halo.addColorStop(1, "#00000000");
  ctx.fillStyle = halo;
  ctx.fillRect(0, 0, 1000, 700);
  for (let side = 0; side < 2; side++) {
    ctx.fillStyle = "#060e1c55";
    for (let i = 0; i < 9; i++) {
      const x = side ? 1000 - i * 32 : i * 32;
      ctx.beginPath();
      ctx.moveTo(x - 28, 420);
      ctx.lineTo(x, 195 + ((i * 41) % 110));
      ctx.lineTo(x + 28, 420);
      ctx.fill();
    }
  }
  ellipse(500, 420, 278, 144, "#00000044");
  ellipse(500, 400, 269, 147, "#141c28");
  ellipse(500, 379, 264, 142, "#4d4945");
  ellipse(500, 369, 264, 142, "#8b786055");
  ellipse(500, 364, 255, 134, "#262d35");
  ctx.strokeStyle = "#cbb28355";
  ctx.lineWidth = 2;
  ctx.beginPath();
  ctx.ellipse(500, 364, 246, 126, 0, 0, Math.PI * 2);
  ctx.stroke();
  ctx.strokeStyle = "#d0b48220";
  ctx.lineWidth = 1;
  ctx.beginPath();
  ctx.ellipse(500, 364, 229, 112, 0, 0, Math.PI * 2);
  ctx.stroke();
  ctx.save();
  ctx.translate(500, 364);
  ctx.scale(1, 0.55);
  ctx.strokeStyle = "#d1b87d30";
  ctx.beginPath();
  for (let i = 0; i < 12; i++) {
    const a = (i * Math.PI) / 6;
    const b = ((i + 5) * Math.PI) / 6;
    ctx.moveTo(Math.sin(a) * 145, Math.cos(a) * 145);
    ctx.lineTo(Math.sin(b) * 145, Math.cos(b) * 145);
  }
  ctx.stroke();
  ctx.restore();
  ellipse(500, 347, 52, 52, "#b9ac7920");
  ellipse(500, 347, 40, 40, night ? "#d4d1b3" : "#cfad69");
  if (night) ellipse(518, 332, 36, 36, "#29313b");
  text(
    ended
      ? { wolf: "狼人获胜", village: "好人获胜", draw: "平局" }[e.winner] || "对局结束"
      : night
        ? "月夜密议"
        : "白昼议事",
    500,
    438,
    22,
    "#e0c89d",
  );
  text(
    "DAY " + String(day).padStart(2, "0") + "  /  " + (ended ? "FINISHED" : night ? "NIGHT" : "DAYLIGHT"),
    500,
    460,
    10,
    "#a9a58f",
  );
  for (const [from, to] of Object.entries(ballots)) arrow(spots[Number(from)], spots[Number(to)], "#c0809a88", true);
  if (e?.kind === "decision" && Number.isInteger(e.action?.target))
    arrow(
      spots[e.seat],
      spots[e.action.target],
      phase === "night_guard" || phase === "night_seer" ? "#83d3d6" : "#e5bc7c",
    );
  if (e?.kind === "check" && Number.isInteger(e.visibility)) arrow(spots[e.visibility], spots[e.target], "#b6a0dd");
  names.forEach((player, i) => {
    const p = spots[i];
    const dead = !alive.has(i);
    const active = !ended && (e?.seat === i || (e?.kind === "check" && e.visibility === i));
    const role = omniscient ? replay.roles?.[i] : null;
    const color = colors[role] || "#b2adc5";
    ctx.save();
    if (dead) ctx.globalAlpha = 0.44;
    ellipse(p.x, p.y + 68, 91, 12, "#00000033");
    const gradient = ctx.createLinearGradient(p.x - 91, p.y - 74, p.x + 91, p.y + 77);
    gradient.addColorStop(0, active ? "#494338" : "#293243");
    gradient.addColorStop(1, "#111b2b");
    round(p.x - 91, p.y - 77, 182, 154, 15);
    ctx.fillStyle = gradient;
    ctx.fill();
    ctx.strokeStyle = active ? "#e5c381" : dead ? "#667083" : color + "66";
    ctx.lineWidth = active ? 2 : 1;
    ctx.stroke();
    ctx.fillStyle = "#ffffff06";
    round(p.x - 83, p.y - 69, 166, 96, 10);
    ctx.fill();
    roleArt(role, p.x, p.y - 4, 0.76);
    text(String(i + 1).padStart(2, "0"), p.x - 71, p.y - 53, 13, "#bdc4d0");
    text(
      player.backend === "codex" ? "C" : player.backend === "liteagent" ? "M" : "J",
      p.x + 70,
      p.y - 53,
      11,
      "#a8b5c7",
    );
    fitText(label(i), p.x, p.y + 45, 164, 14);
    text(
      (roles[role] || "隐藏身份") + (dead ? " · 已出局" : active ? " · 行动中" : " · 存活"),
      p.x,
      p.y + 64,
      11,
      dead ? "#b1a5ac" : color,
    );
    if (dead) {
      ctx.strokeStyle = "#cb9aaa66";
      ctx.lineWidth = 2;
      ctx.beginPath();
      ctx.moveTo(p.x - 24, p.y - 33);
      ctx.lineTo(p.x + 24, p.y + 8);
      ctx.moveTo(p.x + 24, p.y - 33);
      ctx.lineTo(p.x - 24, p.y + 8);
      ctx.stroke();
    }
    ctx.restore();
    const votes = Object.values(ballots).filter((v) => Number(v) === i).length;
    if (votes) {
      ellipse(p.x + 82, p.y + 19, 16, 16, "#9d5975");
      text(votes + "票", p.x + 82, p.y + 23, 10, "#fff0e9");
    }
  });
}
function describe(e) {
  if (!e) return "点击播放，跟随发言、技能和投票观察局势变化。";
  if (e.text) return e.text;
  if (e.kind === "decision") {
    const target = e.action?.target;
    return Number.isInteger(target)
      ? String(e.seat + 1) + "号 → " + String(target + 1) + "号 · " + (phases[e.phase] || "选择目标")
      : e.action?.speech || "提交本阶段行动。";
  }
  return kindNames[e.kind] || e.kind;
}
function seatLabel(e) {
  return Number.isInteger(e?.seat)
    ? String(e.seat + 1) + "号 · " + label(e.seat)
    : e?.kind === "check"
      ? "预言家私有查验"
      : "议事厅主持";
}
function draw() {
  const state = fold();
  const e = state.lastEvent;
  const night = state.phase.startsWith("night");
  focus = e;
  renderBoard(state);
  $("clock").textContent = String(position).padStart(3, "0") + " / " + String(events.length).padStart(3, "0");
  $("seek").value = position;
  $("phase").textContent =
    "第 " +
    state.day +
    (night ? " 夜" : " 天") +
    " · " +
    (!omniscient && night ? "夜间行动" : phases[state.phase] || "等待开局");
  $("day").textContent = "第 " + state.day + (night ? " 夜" : " 天");
  $("alive").textContent = state.alive.size + " / " + names.length + " 席存活";
  $("result").textContent =
    e?.kind === "end" ? describe(e) : omniscient ? "全知复盘 · 夜间私有行动可见" : "公共视角 · 身份与私有行动已隐藏";
  $("vision").textContent = omniscient ? "全知视角" : "公共视角";
  $("vision").setAttribute("aria-pressed", String(omniscient));
  $("scope").textContent = omniscient ? "OMNISCIENT" : "PUBLIC";
  $("focus-avatar").textContent = Number.isInteger(e?.seat) ? String(e.seat + 1).padStart(2, "0") : night ? "☾" : "☀";
  $("focus-name").textContent = seatLabel(e);
  $("focus-kind").textContent = kindNames[e?.kind] || "等待开局";
  $("focus-body").textContent = describe(e);
  $("more").hidden = !e;
  const view = $("events");
  view.replaceChildren();
  const recent = events
    .slice(0, position)
    .filter((x) => visible(x) && x.kind !== "decision")
    .slice(-4)
    .reverse();
  if (!recent.length) {
    const empty = document.createElement("p");
    empty.className = "empty";
    empty.textContent = "牌桌已就绪，等待第一条事件。";
    view.append(empty);
  }
  for (const item of recent) {
    const row = document.createElement("div");
    row.className = "event-row";
    const icon = document.createElement("span");
    icon.className = "event-icon";
    icon.textContent =
      { speech: "◌", votes: "↗", dawn: "☀", night: "☾", exile: "×", check: "◇", end: "✦" }[item.kind] || "·";
    const body = document.createElement("div");
    body.className = "event-text";
    body.textContent = describe(item);
    body.title = describe(item);
    const time = document.createElement("span");
    time.className = "event-time";
    time.textContent = "第 " + (item.day || 1) + " 天 · " + (kindNames[item.kind] || item.kind);
    body.append(time);
    row.append(icon, body);
    view.append(row);
  }
  $("play").textContent = playing ? "Ⅱ 暂停" : "▶ 播放";
}
function jump(value) {
  position = Math.max(0, Math.min(events.length, value));
  elapsed = 0;
  last = null;
  draw();
}
$("seek").max = events.length;
$("seed").textContent = "SEED / " + String(replay.seed ?? "—");
$("play").onclick = () => {
  if (position >= events.length) position = 0;
  playing = !playing;
  elapsed = 0;
  last = null;
  draw();
};
$("reset").onclick = () => {
  playing = false;
  jump(0);
};
$("seek").oninput = () => jump(Number($("seek").value));
$("vision").onclick = () => {
  omniscient = !omniscient;
  draw();
};
$("next").onclick = () => {
  const n = events.findIndex((e, i) => i >= position && ["phase", "night", "dawn", "end"].includes(e.kind));
  jump(n < 0 ? events.length : n + 1);
};
$("prev").onclick = () => {
  let n = -1;
  for (let i = 0; i < position - 1; i++) if (["phase", "night", "dawn", "end"].includes(events[i].kind)) n = i;
  jump(n < 0 ? 0 : n + 1);
};
$("more").onclick = () => {
  $("detail-title").textContent = seatLabel(focus) + " · " + (kindNames[focus?.kind] || "事件");
  $("detail-text").textContent = describe(focus);
  $("detail").showModal();
};
$("close-detail").onclick = () => $("detail").close();
function frame(now) {
  if (playing) {
    if (last != null) elapsed += (now - last) * Number($("speed").value);
    if (elapsed >= 1100) {
      position = Math.min(events.length, position + Math.floor(elapsed / 1100));
      elapsed %= 1100;
      if (position >= events.length) playing = false;
      draw();
    }
    last = now;
  }
  requestAnimationFrame(frame);
}
draw();
requestAnimationFrame(frame);
