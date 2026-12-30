"use strict";
const $ = (id) => document.getElementById(id);
const icons = {
  sliders: "M4 7h6m4 0h6M4 17h10m4 0h2M10 4v6m6 4v6",
  folder:
    "M2 6a2 2 0 0 1 2-2h6l3 3h7a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2z",
  activity: "M2 12h5l3-9 4 18 3-9h5",
  layers: "M2 7l10-5 10 5-10 5zM2 12l10 5 10-5M2 17l10 5 10-5",
  clock: "M22 12a10 10 0 1 1-20 0 10 10 0 1 1 20 0M12 6v6l4 2",
  play: "M6 4l13 8-13 8z",
};
document
  .querySelectorAll("i")
  .forEach(
    (i) =>
      (i.innerHTML =
        '<svg width="19" height="19" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="' +
        icons[i.dataset.icon] +
        '"/></svg>'),
  );
if (location.hash) {
  sessionStorage.setItem("key", location.hash.slice(1));
  history.replaceState(null, "", "/");
}
const key = sessionStorage.getItem("key");
const names = {
  upload: "上传",
  sync: "增量补传",
  probe: "测速",
  resume: "恢复",
};
let mode = "upload",
  busy = false,
  started = 0,
  points = [],
  prev = null,
  lastEnd = null,
  rate = 0,
  fps = 0;
const text = (id, value) => ($(id).textContent = value);
const fmt = (n) => (n || 0).toLocaleString("zh-CN");
function bytes(n = 0) {
  let i = 0;
  while (n >= 1000 && i < 4) {
    n /= 1000;
    i++;
  }
  return n.toFixed(i ? 2 : 0) + " " + ["B", "KB", "MB", "GB", "TB"][i];
}
function clock(n) {
  n = Math.max(0, Math.round(n));
  return [Math.floor(n / 3600), Math.floor(n / 60) % 60, n % 60]
    .slice(n >= 3600 ? 0 : 1)
    .map((x) => String(x).padStart(2, "0"))
    .join(":");
}
async function api(path, body) {
  const r = await fetch("/api/" + path, {
    method: body ? "POST" : "GET",
    headers: { "X-Flasher": key || "", "Content-Type": "application/json" },
    body: body ? JSON.stringify(body) : undefined,
  });
  const data = await r.json();
  if (!r.ok) throw Error(data.error || "请从终端重新打开完整控制台链接");
  return data;
}
function setup() {
  const resume = mode === "resume",
    probe = mode === "probe",
    sync = mode === "sync";
  if (sync) $("protocol").value = "SMB";
  const smb = $("protocol").value === "SMB";
  $("protocol").disabled = sync;
  $("srcRow").hidden = resume || probe;
  $("taskRow").hidden = !resume;
  $("destRow").hidden = resume;
  $("strategyRow").hidden = smb;
  $("options").hidden = $("preview").hidden = resume || probe;
  $("credentials").hidden = !smb && !resume;
  $("dest").placeholder = smb ? "smb://nas/share/photos" : "nas:/backup/photos";
  text("go", "开始" + names[mode]);
  text(
    "hint",
    resume
      ? "使用已有上传任务的 ID。SSH 恢复请留空凭据。"
      : probe
        ? smb
          ? "在已有目录写入临时测速文件，完成后移除。"
          : "通过 SSH 测量通道带宽。"
        : sync
          ? "补传到已有目录，保留同名冲突和远端独有文件。"
          : "请指定新目录，父目录需已存在。" +
            (smb ? "" : "使用本机 SSH 配置。"),
  );
  document
    .querySelectorAll("nav button")
    .forEach((b) => b.classList.toggle("selected", b.dataset.mode === mode));
}
$("modes").onclick = (e) => {
  if (e.target.dataset.mode) {
    mode = e.target.dataset.mode;
    setup();
  }
};
$("protocol").onchange = () => {
  $("dest").value = "";
  $("password").value = "";
  setup();
};
$("folder").onclick = async () => {
  try {
    const { path } = await api("folder", {});
    if (path) $("source").value = path;
  } catch (e) {
    text("error", e.message);
  }
};
function disable(value) {
  busy = value;
  $("config").disabled = $("start").disabled = $("preview").disabled = value;
  document.querySelectorAll("nav button").forEach((b) => (b.disabled = value));
}
async function submit(preview) {
  if (busy || !$("form").reportValidity()) return;
  text("error", "");
  const data = { command: mode, dry_run: preview, sha256: $("sha256").checked };
  for (const id of ["source", "dest", "jobs", "task", "strategy"])
    data[id] = $(id).value;
  if (!$("credentials").hidden && !(preview && mode === "upload")) {
    data.user = $("user").value;
    data.password = $("password").value;
  }
  if (
    $("protocol").value === "SMB" &&
    mode !== "resume" &&
    !data.dest.startsWith("smb://")
  ) {
    text("error", "SMB 地址应以 smb:// 开头");
    return;
  }
  if (
    $("protocol").value === "SSH" &&
    mode !== "resume" &&
    data.dest.startsWith("smb://")
  ) {
    text("error", "请选择 SMB 协议");
    return;
  }
  if ($("protocol").value === "SMB") data.strategy = "auto";
  disable(true);
  try {
    await api("start", data);
    $("password").value = "";
    await poll();
  } catch (e) {
    text("error", e.message);
    disable(false);
  }
}
$("form").onsubmit = (e) => {
  e.preventDefault();
  submit(false);
};
$("preview").onclick = () => submit(true);
$("stop").onclick = async () => {
  try {
    await api("stop", {});
  } catch (e) {
    text("error", e.message);
  }
};
function draw() {
  const canvas = $("graph"),
    w = canvas.clientWidth,
    h = canvas.clientHeight,
    d = devicePixelRatio || 1;
  canvas.width = w * d;
  canvas.height = h * d;
  const c = canvas.getContext("2d");
  c.scale(d, d);
  c.strokeStyle = "#ffffff14";
  c.beginPath();
  for (let i = 0; i <= 4; i++) {
    let y = 1 + (i * (h - 2)) / 4;
    c.moveTo(0, y);
    c.lineTo(w, y);
    c.moveTo((i * w) / 4, 0);
    c.lineTo((i * w) / 4, h);
  }
  c.stroke();
  $("empty").hidden = !!started;
  if (!points.length) return;
  const t = points.at(-1).t,
    max = Math.max(1, ...points.map((p) => p.v)) * 1.12;
  const x = (p) => w - ((t - p.t) * w) / 60,
    y = (p) => h - 2 - ((h - 5) * p.v) / max;
  c.beginPath();
  points.forEach((p) => c.lineTo(x(p), y(p)));
  c.lineWidth = 2.2;
  c.strokeStyle = "#88edbd";
  c.stroke();
  c.lineTo(w, h);
  c.lineTo(x(points[0]), h);
  c.closePath();
  const g = c.createLinearGradient(0, 0, 0, h);
  g.addColorStop(0, "#6eeea755");
  g.addColorStop(1, "#6eeea703");
  c.fillStyle = g;
  c.fill();
}
const labels = {
  matched: "已匹配",
  missing_files: "待补文件",
  missing_dirs: "待补目录",
  missing_bytes: "待补数据",
  files: "文件数",
  bytes: "数据量",
  uploaded: "已补传",
  conflicts: "冲突",
  skipped: "跳过",
  extra_entries: "远端额外条目",
  peak_workers: "并发峰值",
  retries: "重试",
  task: "任务 ID",
  latency_ms: "延迟 (ms)",
  bytes_per_second: "平均速率",
  compare_seconds: "比对用时 (秒)",
  conflicts_sample: "冲突示例",
  skipped_sample: "跳过示例",
};
function report(j) {
  if (j.error) return j.error;
  return Object.entries(j.result || {})
    .map(
      ([k, v]) =>
        (labels[k] || k) +
        " " +
        (k === "bytes_per_second"
          ? bytes(v) + "/s"
          : k.endsWith("bytes")
            ? bytes(v)
            : Array.isArray(v)
              ? v.join("\n")
              : typeof v === "number"
                ? v.toLocaleString("zh-CN", { maximumFractionDigits: 2 })
                : v),
    )
    .join("  ·  ");
}
function render({ current: j, history: rows, picker }) {
  $("folder").hidden = !picker;
  disable(!!j.active);
  $("stop").hidden = !j.active;
  $("stop").disabled = ["发布文件", "正在停止"].includes(j.phase);
  const now = j.ended || Date.now() / 1000;
  if (j.started !== started) {
    started = j.started;
    points = [];
    prev = null;
    fps = rate = 0;
  }
  if (started && (!j.ended || prev?.t !== now)) {
    const p = { t: now, b: j.sent || 0, n: j.written || 0 };
    if (prev && now > prev.t) {
      rate = (p.b - prev.b) / (now - prev.t);
      fps = (p.n - prev.n) / (now - prev.t);
    }
    if (!prev || now - prev.t >= 0.35) {
      prev = p;
      points.push({ t: now, v: rate });
      points = points.filter((p) => now - p.t <= 60);
    }
  }
  const result = j.result || {},
    total = j.total ?? result.bytes ?? 0,
    count = j.total_files ?? result.files ?? 0;
  const pct = count ? Math.min(100, (100 * (j.files || 0)) / count) : 0;
  const finished = !!j.result;
  const summary = j.preview || j.command === "probe" || (!count && finished);
  text("phase", j.phase || "等待任务");
  text(
    "speed",
    ((j.active ? rate : result.bytes_per_second || 0) / 1e6).toFixed(2),
  );
  text(
    "range",
    j.ended && result.bytes_per_second ? "平均速率 · 最近 60 秒" : "最近 60 秒",
  );
  text("workers", j.workers ?? "—");
  text("fps", j.active ? fmt(Math.round(fps)) + " /s" : "—");
  text("elapsed", clock(started ? now - started : 0));
  text(
    "eta",
    j.active && rate > 0 && total > j.used
      ? clock((total - j.used) / rate)
      : "—",
  );
  text(
    "percent",
    summary
      ? finished
        ? j.preview
          ? "预览完成"
          : "完成"
        : "—"
      : pct.toFixed(1) + "%",
  );
  $("fill").style.width = (summary && finished ? 100 : pct) + "%";
  $("counts").hidden = summary;
  text("bytes", bytes(j.used) + " / " + bytes(total));
  text("files", fmt(j.files) + " / " + fmt(count) + " 个文件");
  const info = [
    j.dest,
    j.capacity ? "探测带宽 " + bytes(j.capacity) + "/s" : "",
    j.task ? "任务 ID " + j.task : "",
    j.matched !== undefined ? "已匹配 " + fmt(j.matched) : "",
    j.stages
      ? "已建目录 " +
        fmt(j.stages.dirs) +
        "  ·  已核对目录 " +
        fmt(j.stages.list) +
        "  ·  已校验哈希 " +
        fmt(j.stages.hash)
      : "",
  ].filter(Boolean);
  if (j.ended)
    info.splice(
      0,
      info.length,
      report(j) || j.phase,
      j.task && !result.task ? "任务 ID " + j.task : "",
    );
  text("detail", info.join("\n") || j.phase || "暂无进行中的任务");
  $("detail").classList.toggle("bad", !!j.error || !!result.conflicts);
  draw();
  if (lastEnd !== rows[0]?.ended) {
    lastEnd = rows[0]?.ended;
    $("records").replaceChildren();
    if (!rows.length) {
      const e = document.createElement("div");
      e.className = "blank";
      e.textContent = "任务完成后，结果将显示在这里";
      $("records").append(e);
    }
    for (const r of rows) {
      const d = document.createElement("details"),
        s = document.createElement("summary"),
        pre = document.createElement("pre");
      d.className = "record";
      s.textContent = [
        new Date(r.started * 1000).toLocaleTimeString("zh-CN"),
        (r.preview ? "预览 · " : "") + names[r.command],
        r.dest || r.task,
        r.phase,
        clock(r.ended - r.started),
      ]
        .filter(Boolean)
        .join("　");
      pre.textContent = [r.source, r.task, report(r)]
        .filter(Boolean)
        .join("\n");
      d.append(s, pre);
      $("records").append(d);
    }
  }
}
async function poll() {
  try {
    render(await api("state"));
    text("online", "本机已连接");
    $("online").className = "";
  } catch (e) {
    disable(true);
    text("online", "连接断开");
    $("online").className = "off";
    text("detail", e.message);
  }
}
setup();
window.onresize = draw;
(async function tick() {
  await poll();
  setTimeout(tick, 750);
})();
