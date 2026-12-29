const replay = JSON.parse(document.getElementById("data").textContent);
const record = replay.record;
const frames = record.snapshots;
const $ = (id) => document.getElementById(id);
const ctx = $("board").getContext("2d");
let tick = 0;
let playing = false;
let last = 0;
$("seek").max = record.durationTicks;
$("seek").step = 1;
const colors = {
  ".": "#0b1525",
  G: "#697e96",
  B: "#3e4c60",
  I: "#40d6dc",
  O: "#f4ce56",
  T: "#b48be4",
  S: "#75cd94",
  Z: "#ec7983",
  J: "#638fe7",
  L: "#e9a761",
};
const shapes = {
  I: [
    [0, 1],
    [1, 1],
    [2, 1],
    [3, 1],
  ],
  O: [
    [1, 0],
    [2, 0],
    [1, 1],
    [2, 1],
  ],
  T: [
    [1, 0],
    [0, 1],
    [1, 1],
    [2, 1],
  ],
  S: [
    [1, 0],
    [2, 0],
    [0, 1],
    [1, 1],
  ],
  Z: [
    [0, 0],
    [1, 0],
    [1, 1],
    [2, 1],
  ],
  J: [
    [0, 0],
    [0, 1],
    [1, 1],
    [2, 1],
  ],
  L: [
    [2, 0],
    [0, 1],
    [1, 1],
    [2, 1],
  ],
};
function draw() {
  const frame = frames.findLast((f) => f.t <= tick) || frames[0];
  ctx.clearRect(0, 0, 1200, 600);
  if (!frame) return;
  const width = 1200 / frame.players.length;
  frame.players.forEach((p, i) => {
    const rows = p.board.split("/");
    const size = Math.min(21, (width - 26) / 10);
    const ox = i * width + 13;
    const oy = 65;
    ctx.fillStyle = p.alive ? "#dfebfd" : "#75859b";
    ctx.font = "bold 12px system-ui";
    ctx.fillText(replay.player_labels?.[p.id] || p.id, ox, 24, width - 26);
    ctx.font = "12px system-ui";
    ctx.fillText(`消行 ${p.lines} · 待收 ${p.pending}`, ox, 45);
    function cell(x, y, color) {
      if (y < 0 || y >= rows.length) return;
      ctx.fillStyle = color;
      ctx.fillRect(ox + x * size, oy + y * size, size - 1, size - 1);
      if (color !== "#0b1525") {
        ctx.fillStyle = "#ffffff22";
        ctx.fillRect(ox + x * size, oy + y * size, size - 1, 3);
      }
    }
    rows.forEach((row, y) => {
      let x = 0;
      for (const m of row.matchAll(/(\d+)(.)/g))
        for (let n = 0; n < Number(m[1]); n++) cell(x++, y, colors[m[2]] || "#8297b7");
    });
    if (p.cur) {
      const [type, rot, x, y] = p.cur;
      let cells = shapes[type] || [];
      for (let r = 0; r < rot; r++)
        cells = cells.map(([a, b]) => (type === "O" ? [a, b] : [(type === "I" ? 3 : 2) - b, a]));
      cells.forEach(([a, b]) => {
        cell(x + a, y + b, colors[type]);
      });
    }
    if (!p.alive) {
      ctx.fillStyle = "#0a1027aa";
      ctx.fillRect(ox, oy, 10 * size, rows.length * size);
      ctx.fillStyle = "#b8c6dc";
      ctx.fillText("已淘汰", ox + 30, oy + 180);
    }
  });
  $("seek").value = tick;
  $("info").textContent =
    `${((tick * record.tickMs) / 1000).toFixed(1)} / ${((record.durationTicks * record.tickMs) / 1000).toFixed(1)} 秒`;
  $("events").textContent = (record.events || [])
    .filter((e) => e.t <= tick)
    .slice(-5)
    .map((e) => JSON.stringify(e))
    .join("\n");
}
$("play").onclick = () => {
  playing = !playing;
  $("play").textContent = playing ? "暂停" : "播放";
};
$("reset").onclick = () => {
  tick = 0;
  playing = false;
  $("play").textContent = "播放";
  draw();
};
$("seek").oninput = () => {
  tick = Number($("seek").value);
  draw();
};
function loop(now) {
  if (playing) {
    tick = Math.min(
      record.durationTicks,
      tick + (Math.min(100, now - last) * Number($("speed").value)) / record.tickMs,
    );
    if (tick === record.durationTicks) {
      playing = false;
      $("play").textContent = "播放";
    }
    draw();
  }
  last = now;
  requestAnimationFrame(loop);
}
draw();
requestAnimationFrame(loop);
