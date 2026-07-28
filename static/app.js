/* HELIOS frontend.
 *
 * THE ONE RULE (this is the bug DAMX has — issue #106):
 *   render() NEVER calls post(). Polling updates the DOM and nothing else.
 *   Writes happen ONLY inside a user-gesture handler (click / change).
 * A read must never be able to trigger a write, or you get the feedback loop
 * that made DAMX rewrite the thermal profile once a second forever.
 */
const $ = (s) => document.querySelector(s);
const $$ = (s) => Array.from(document.querySelectorAll(s));

let LAST = null;
let dragging = false;   // don't let polling stomp a slider mid-drag
let brdrag = false;     // ditto for the brightness slider
let lastMode = "static"; // last keyboard mode, so brightness re-applies to it

async function get(p) {
  const r = await fetch(p);
  if (!r.ok) throw new Error(await r.text());
  return r.json();
}
async function post(p, body) {
  const r = await fetch(p, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body || {}),
  });
  const j = await r.json();
  if (!r.ok || j.error) throw new Error(j.error || "failed");
  return j;
}

function toast(msg, err) {
  const t = $("#toast");
  t.textContent = msg;
  t.classList.toggle("err", !!err);
  t.classList.add("show");
  clearTimeout(toast._t);
  toast._t = setTimeout(() => t.classList.remove("show"), 2200);
}

// Pull the current keyboard brightness out of status. per_zone is
// "c,c,c,c,BRIGHT"; four_zone is "mode,speed,BRIGHT,dir,r,g,b".
function kbBrightness(s) {
  try {
    const pz = (s.rgb.per_zone || "").split(",");
    if (pz.length === 5) return parseInt(pz[4], 10);
    const fz = (s.rgb.four_zone || "").split(",");
    if (fz.length === 7) return parseInt(fz[2], 10);
  } catch (e) {}
  return null;
}

function heat(el, v, lo, hi) {
  const pct = Math.max(0, Math.min(100, ((v - lo) / (hi - lo)) * 100));
  el.style.width = pct + "%";
  el.className = "fill" + (v >= 95 ? " crit" : v >= 85 ? " hot" : v >= 70 ? " warm" : "");
}

/* ---------- RENDER: read-only. Touches the DOM. Never posts. ---------- */
function render(s) {
  LAST = s;
  $("#lamp").classList.toggle("ok", !!s.driver);

  if (s.cpu_temp != null) {
    $("#cpu-temp").textContent = Math.round(s.cpu_temp);
    heat($("#cpu-bar"), s.cpu_temp, 35, 100);
  }
  $("#cpu-rpm").textContent = (s.fan_rpm.cpu ?? "--") + " RPM";

  if (s.gpu.temp != null) {
    $("#gpu-temp").textContent = Math.round(s.gpu.temp);
    heat($("#gpu-bar"), s.gpu.temp, 35, 95);
  }
  $("#gpu-rpm").textContent = (s.fan_rpm.gpu ?? "--") + " RPM";

  if (s.gpu.power != null) {
    $("#gpu-pwr").textContent = Math.round(s.gpu.power);
    heat($("#pwr-bar"), s.gpu.power, 0, 140);
  }
  $("#gpu-pstate").textContent = s.gpu.pstate || "P-";

  $$(".pf").forEach((b) => b.classList.toggle("on", b.dataset.p === s.profile));

  if (!dragging) {
    $("#fan-cpu").value = s.fan.cpu;
    $("#fan-gpu").value = s.fan.gpu;
    $("#fc-v").textContent = s.fan.cpu;
    $("#fg-v").textContent = s.fan.gpu;
  }
  const h = $("#fan-hint");
  h.textContent = s.fan.auto ? "0 = automatic" : `manual ${s.fan.cpu}% / ${s.fan.gpu}%`;
  h.classList.toggle("warn", !s.fan.auto);

  // fan curve state
  if (s.curve) {
    const ce = s.curve.enabled;
    $$(".cv").forEach((b) =>
      b.classList.toggle("on", ce && b.dataset.c === s.curve.name));
    const ch = $("#curve-hint");
    ch.textContent = ce
      ? `curve ON · ${s.curve.name.toUpperCase()} · regulating by temp`
      : "curve off · auto/manual";
    ch.classList.toggle("warn", ce);
  }

  // power mode highlight
  $$(".pm").forEach((b) => b.classList.toggle("on", b.dataset.pm === s.power_mode));

  // keyboard: brightness + always-on (timeout disabled)
  if (!brdrag) {
    const br = kbBrightness(s);
    if (br != null) { $("#rgb-bright").value = br; $("#br-v").textContent = br; }
  }
  $("#kb-timeout").classList.toggle("on", !s.backlight_timeout);

  $("#batt").classList.toggle("on", !!s.battery_limiter);
  $("#fullcharge").classList.toggle("on", !!s.fullcharge);

  $("#s-prof").textContent = s.profile.toUpperCase();
  $("#s-fan").textContent = s.fan.auto ? "AUTO" : `${s.fan.cpu}/${s.fan.gpu}`;
  $("#s-drv").textContent = s.driver ? "OK" : "DOWN";
}

function hms(sec) {
  const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60);
  return h ? `${h}h${String(m).padStart(2, "0")}` : `${m}m`;
}

async function poll() {
  if (document.hidden) return;   // window hidden -> stop polling, let the daemon idle
  try {
    render(await get("/api/status"));
    const st = await get("/api/stats");
    $("#wstat").textContent = `writes ${st.writes} · blocked ${st.rejected_redundant}`;
    $("#s-w").textContent = st.writes;
    $("#s-b").textContent = st.rejected_redundant;
    $("#s-up").textContent = hms(st.uptime);
    // If this ever climbs while you're not clicking, something is looping.
    $("#s-note").textContent =
      st.writes_per_min > 5
        ? `WARNING: ${st.writes_per_min} writes/min — something is looping`
        : "no background writes · reads never mutate state";
    $("#s-note").classList.toggle("warn", st.writes_per_min > 5);
  } catch (e) { /* daemon restarting; next tick will catch up */ }
}

/* ---------- ACTIONS: only ever fired by a real user gesture ---------- */
$$(".pf").forEach((b) =>
  b.addEventListener("click", async () => {
    try {
      const j = await post("/api/profile", { profile: b.dataset.p });
      render(j.status);
      toast(`profile → ${b.dataset.p.toUpperCase()}`);
    } catch (e) { toast(e.message, true); }
  })
);

$("#fan-auto").addEventListener("click", async () => {
  try {
    render((await post("/api/fan", { auto: true })).status);
    toast("fans → AUTO");
  } catch (e) { toast(e.message, true); }
});

$("#fan-max").addEventListener("click", async () => {
  try {
    render((await post("/api/fan", { cpu: 100, gpu: 100 })).status);
    toast("fans → MAX");
  } catch (e) { toast(e.message, true); }
});

["fan-cpu", "fan-gpu"].forEach((id) => {
  const el = document.getElementById(id);
  el.addEventListener("pointerdown", () => (dragging = true));
  el.addEventListener("input", () => {
    $("#fc-v").textContent = $("#fan-cpu").value;
    $("#fg-v").textContent = $("#fan-gpu").value;
  });
  el.addEventListener("pointerup", () => (dragging = false));
  el.addEventListener("blur", () => (dragging = false));
});

$("#fan-apply").addEventListener("click", async () => {
  dragging = false;
  try {
    const j = await post("/api/fan", {
      cpu: +$("#fan-cpu").value,
      gpu: +$("#fan-gpu").value,
    });
    render(j.status);
    toast(`fans → ${$("#fan-cpu").value}% / ${$("#fan-gpu").value}%`);
  } catch (e) { toast(e.message, true); }
});

$$("#modes .btn").forEach((b) =>
  b.addEventListener("click", async () => {
    try {
      lastMode = b.dataset.m;
      const j = await post("/api/rgb", {
        mode: b.dataset.m,
        color: $("#rgb-col").value.replace("#", ""),
        brightness: +$("#rgb-bright").value,
      });
      render(j.status);
      toast(`rgb → ${b.dataset.m.toUpperCase()}`);
    } catch (e) { toast(e.message, true); }
  })
);

// One-tap colour presets: uniform static (goes through per_zone).
$$("#presets .btn").forEach((b) =>
  b.addEventListener("click", async () => {
    try {
      lastMode = "static";
      $("#rgb-col").value = "#" + b.dataset.preset;
      const j = await post("/api/rgb", {
        mode: "static",
        color: b.dataset.preset,
        brightness: +$("#rgb-bright").value,
      });
      render(j.status);
      toast(`keyboard → ${b.textContent}`);
    } catch (e) { toast(e.message, true); }
  })
);

// Brightness re-applies to whatever mode is active.
{
  const el = $("#rgb-bright");
  el.addEventListener("pointerdown", () => (brdrag = true));
  el.addEventListener("input", () => ($("#br-v").textContent = el.value));
  const apply = async () => {
    brdrag = false;
    try {
      const j = await post("/api/rgb", {
        mode: lastMode === "off" ? "static" : lastMode,
        color: $("#rgb-col").value.replace("#", ""),
        brightness: +el.value,
      });
      render(j.status);
    } catch (e) { toast(e.message, true); }
  };
  el.addEventListener("change", apply);
}

// Fan curves: click to select+enable; click the active one to turn it off.
$$(".cv").forEach((b) =>
  b.addEventListener("click", async () => {
    try {
      const active = LAST && LAST.curve && LAST.curve.enabled
        && LAST.curve.name === b.dataset.c;
      const j = await post("/api/curve",
        { name: b.dataset.c, enabled: !active });
      render(j.status);
      toast(active ? "curve → OFF" : `curve → ${b.dataset.c.toUpperCase()}`);
    } catch (e) { toast(e.message, true); }
  })
);

// "ALWAYS ON" = disable the idle backlight timeout.
// backlight_timeout=true means the timeout is ENABLED (not always-on).
$("#kb-timeout").addEventListener("click", async () => {
  try {
    const currentlyAlwaysOn = !!(LAST && !LAST.backlight_timeout);
    // Flip: new timeout-enabled flag is the current always-on state.
    const j = await post("/api/backlight_timeout", { on: currentlyAlwaysOn });
    render(j.status);
    toast(currentlyAlwaysOn ? "backlight → idle timeout" : "backlight → ALWAYS ON");
  } catch (e) { toast(e.message, true); }
});

$("#zapply").addEventListener("click", async () => {
  try {
    const cols = $$(".zones .z").map((i) => i.value.replace("#", ""));
    const j = await post("/api/zones", { colors: cols, brightness: 100 });
    render(j.status);
    toast("zones set");
  } catch (e) { toast(e.message, true); }
});

$("#batt").addEventListener("click", async () => {
  try {
    const on = !(LAST && LAST.battery_limiter);
    render((await post("/api/battery", { on })).status);
    toast(`battery limit → ${on ? "ON" : "OFF"}`);
  } catch (e) { toast(e.message, true); }
});

$("#fullcharge").addEventListener("click", async () => {
  try {
    const on = !(LAST && LAST.fullcharge);
    render((await post("/api/fullcharge", { on })).status);
    toast(on ? "charging to 100% (cap will auto-restore)" : "80% cap restored");
  } catch (e) { toast(e.message, true); }
});

// Power modes: one click bundles profile + fans + screen + CPU cap + keyboard.
$$(".pm").forEach((b) =>
  b.addEventListener("click", async () => {
    try {
      const j = await post("/api/powermode", { mode: b.dataset.pm });
      render(j.status);
      toast(`power → ${b.dataset.pm.toUpperCase()}`);
      pollMonitor();
    } catch (e) { toast(e.message, true); }
  })
);

/* ---------- SYSTEM MONITOR (read-only telemetry) ---------- */
function rate(bps) {
  if (bps == null) return "--";
  if (bps >= 1e6) return (bps / 1e6).toFixed(1) + " MB/s";
  if (bps >= 1e3) return (bps / 1e3).toFixed(0) + " KB/s";
  return bps + " B/s";
}
function coreClass(v) { return v >= 90 ? "hot" : v >= 60 ? "warm" : ""; }

function renderMonitor(m) {
  const c = m.cpu || {};
  if (c.overall != null) { $("#m-cpu").textContent = c.overall; $("#m-cpu-bar").style.width = c.overall + "%"; }
  $("#m-cpu-freq").textContent = (c.freq_mhz ?? "--") + " MHz";
  $("#m-cpu-temp").textContent = (c.temp != null ? Math.round(c.temp) : "--") + "°C";
  $("#m-load").textContent = (c.load || []).join("  ") || "--";

  // per-core bars: build once, then just update heights
  const grid = $("#m-cores");
  const cores = c.cores || [];
  if (grid.children.length !== cores.length) {
    grid.innerHTML = cores.map(() => "<i><span></span></i>").join("");
  }
  cores.forEach((v, i) => {
    const cell = grid.children[i];
    if (!cell) return;
    cell.className = coreClass(v);
    cell.firstChild.style.height = Math.max(4, v) + "%";
    cell.title = `core ${i}: ${v}%`;
  });

  const mem = m.mem || {};
  if (mem.pct != null) { $("#m-mem").textContent = mem.pct; $("#m-mem-bar").style.width = mem.pct + "%"; }
  $("#m-mem-sub").textContent =
    `${((mem.used_mb || 0) / 1024).toFixed(1)} / ${((mem.total_mb || 0) / 1024).toFixed(1)} GB · swap ${((mem.swap_used_mb || 0) / 1024).toFixed(1)} GB`;

  const g = m.gpu || {};
  if (g.util != null) { $("#m-gpu").textContent = g.util; $("#m-gpu-bar").style.width = g.util + "%"; }
  $("#m-gpu-sub").textContent =
    `${g.mem_used ?? "--"}/${g.mem_total ?? "--"} MiB · ${g.temp != null ? Math.round(g.temp) : "--"}°C · ${g.power != null ? Math.round(g.power) : "--"} W · ${g.pstate || "P-"}`;

  const d = m.disk || {}, n = m.net || {};
  $("#m-disk").textContent = `${rate(d.read_bps)} / ${rate(d.write_bps)}`;
  $("#m-net").textContent = `${rate(n.rx_bps)} / ${rate(n.tx_bps)}`;
  const store = (d.mounts || [])[0];
  $("#m-store").textContent = store ? `${store.pct}% of ${store.total_gb}GB` : "--";

  const bt = m.battery || {};
  $("#m-batt").textContent = bt.capacity != null ? `${bt.capacity}% ${bt.status || ""}`.trim() : "--";
  $("#m-batt-w").textContent = bt.power_w != null ? `${bt.power_w} W` : "--";
  if (bt.time_remaining_min != null) {
    const h = Math.floor(bt.time_remaining_min / 60);
    const t = `${h}h${String(bt.time_remaining_min % 60).padStart(2, "0")}`;
    // "warming" = estimate still stabilising; "to-full" = charging.
    $("#m-batt-eta").textContent =
      bt.estimate === "warming" ? "~" + t : bt.estimate === "to-full" ? t + " ↑" : t;
  } else {
    $("#m-batt-eta").textContent = bt.status === "Full" ? "full" : bt.estimate === "ac" ? "on AC" : "--";
  }
}

async function pollMonitor() {
  if (document.hidden) return;   // hidden -> skip; monitor spawns the priciest reads
  try { renderMonitor(await get("/api/monitor")); } catch (e) { /* transient */ }
}

poll();
setInterval(poll, 2000);
pollMonitor();
setInterval(pollMonitor, 1500);
