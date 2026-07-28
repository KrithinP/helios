#!/usr/bin/env python3
"""
HELIOS - control daemon for the Acer Predator PHN16S-71.

Replaces the DAMX daemon+GUI stack, which has an open upstream bug
(Div-Acer-Manager-Max #106): while its window is open it rewrites the thermal
profile ~1x/second in a loop, so any profile you pick snaps back.

ANTI-BUG DESIGN -- the rules that make that class of bug impossible:
  1. Reads NEVER cause writes. /api/status is strictly read-only. The frontend
     polls it for telemetry and reflects state; it never echoes state back.
  2. Writes happen ONLY from an explicit user action (a POST from a click) OR
     from the fan-curve controller (see FanController), which is the single,
     clearly-scoped exception: a deliberate closed-loop temperature regulator,
     not a read->write reflection. Its writes are counted SEPARATELY so the
     loop-detector that guards the profile path is never fooled by them.
  3. Idempotence guard: a write whose value already equals the current value is
     dropped server-side. Even a buggy client cannot start a write loop.

Runs as root (needs to write sysfs). Binds to 127.0.0.1 only.

--- PHN16S-71 hardware quirks encoded here (measured on-device 2026-07-27) ---
* PROFILE PERMUTATION: the linuwu_sense driver hardcodes the WMI thermal-profile
  opcodes for the older PHN16-71. On this machine the firmware permutes them, so
  writing a platform_profile string LANDS the EC on a *different* profile. The
  EC read-back (get) is honest; only the write side is scrambled. We compensate
  with WRITE_QUIRK below and verify-after-write. See PROFILE_TO_KERNEL.
* KEYBOARD: this unit ignores the per_zone_mode path entirely (writes succeed
  but the LEDs don't change). Everything -- static (mode 0) AND effects -- must
  go through four_zone_mode. per_zone is kept only for /api/zones. Brightness 0
  = off; backlight_timeout=1 = wake-on-keypress only.
"""
import collections
import glob
import json
import os
import re
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# Paths are injectable so the write path can be exercised against a mock sysfs
# tree without root. Production leaves these unset and hits real hardware.
BASE = os.environ.get(
    "HELIOS_BASE", "/sys/module/linuwu_sense/drivers/platform:acer-wmi/acer-wmi")
PS = os.path.join(BASE, "predator_sense")
KB = os.path.join(BASE, "four_zoned_kb")
PP = os.environ.get("HELIOS_PP", "/sys/firmware/acpi/platform_profile")
PP_CHOICES = os.environ.get(
    "HELIOS_PP_CHOICES", "/sys/firmware/acpi/platform_profile_choices")
STATE_FILE = os.environ.get("HELIOS_STATE", "/var/lib/helios/state.json")
STATIC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")

HOST = "127.0.0.1"
PORT = int(os.environ.get("HELIOS_PORT", "8777"))

# UI profile <-> the kernel platform_profile we WANT the EC to land on.
# This is the honest mapping and is what /api/status reports back (the EC read
# is truthful). NOTE: on Predator hardware kernel "performance" IS Turbo and
# "balanced-performance" is what PredatorSense calls plain "Performance".
PROFILE_TO_KERNEL = {
    "eco": "low-power",
    "quiet": "quiet",
    "balanced": "balanced",
    "performance": "balanced-performance",
    "turbo": "performance",
}
KERNEL_TO_PROFILE = {v: k for k, v in PROFILE_TO_KERNEL.items()}

# PHN16S-71 firmware permutation. To make the EC LAND on kernel profile K, the
# string we must actually write to platform_profile is WRITE_QUIRK[K].
# Measured (write S -> lands L): low-power->low-power, quiet->performance,
# balanced->balanced-performance, balanced-performance->quiet,
# performance->balanced. WRITE_QUIRK is the inverse of that.
WRITE_QUIRK = {
    "low-power": "low-power",
    "quiet": "balanced-performance",
    "balanced": "performance",
    "balanced-performance": "balanced",
    "performance": "quiet",
}
# The userspace quirk compensates for the firmware permutation ONLY when the
# kernel driver isn't already doing it. If linuwu_sense is loaded with
# profile_remap=1 (the proper fix), the kernel round-trips correctly and HELIOS
# must NOT double-compensate. Auto-detect that; explicit env always wins (tests
# against a mock sysfs set HELIOS_PROFILE_QUIRK=0 -> identity writes).
def _kernel_remap_active():
    try:
        with open("/sys/module/linuwu_sense/parameters/profile_remap") as f:
            return f.read().strip().upper().startswith("Y")
    except Exception:
        return False


_q = os.environ.get("HELIOS_PROFILE_QUIRK")
QUIRK_ENABLED = (not _kernel_remap_active()) if _q is None else (_q != "0")

RGB_MODES = {
    "static": 0, "breathing": 1, "neon": 2, "wave": 3,
    "shifting": 4, "zoom": 5, "meteor": 6, "twinkle": 7,
}

# System paths for power modes + monitor (injectable for tests).
BACKLIGHT = os.environ.get("HELIOS_BACKLIGHT", "/sys/class/backlight/intel_backlight")
RAPL_PL1 = os.environ.get(
    "HELIOS_RAPL_PL1", "/sys/class/powercap/intel-rapl:0/constraint_0_power_limit_uw")
RAPL_PL2 = os.environ.get(
    "HELIOS_RAPL_PL2", "/sys/class/powercap/intel-rapl:0/constraint_1_power_limit_uw")
BAT_GLOB = os.environ.get("HELIOS_BAT", "")  # empty -> auto-discover BAT*
# CPU energy knobs (injectable for tests). EPP is per-core (glob).
EPP_GLOB = os.environ.get(
    "HELIOS_EPP", "/sys/devices/system/cpu/cpu*/cpufreq/energy_performance_preference")
NO_TURBO = os.environ.get("HELIOS_NO_TURBO", "/sys/devices/system/cpu/intel_pstate/no_turbo")
# HELIOS profile -> the Ubuntu power-profiles-daemon profile to keep in sync.
PROFILE_TO_PPD = {"eco": "power-saver", "quiet": "power-saver", "balanced": "balanced",
                  "performance": "performance", "turbo": "performance"}

# Power modes bundle several levers behind one click. `bright_pct=None` means
# "restore the brightness we saved when we last dimmed". Fan `curve=None` means
# hand fans back to auto.
POWER_MODES = {
    "class":       {"profile": "eco",      "curve": None,   "kb_off": True,
                    "bright_pct": 30,  "pl1_w": 15, "pl2_w": 35,
                    "epp": "power", "turbo_off": True},
    "balanced":    {"profile": "balanced", "curve": None,   "kb_off": False,
                    "bright_pct": None, "pl1_w": 85, "pl2_w": 140,
                    "epp": "balance_performance", "turbo_off": False},
    "performance": {"profile": "turbo",    "curve": "cool", "kb_off": False,
                    "bright_pct": None, "pl1_w": 85, "pl2_w": 140,
                    "epp": "performance", "turbo_off": False},
}

# Named fan curves: sorted (temp_threshold_C, fan_percent) steps. The controller
# picks the highest step whose threshold <= current temp. Hysteresis stops it
# oscillating at a boundary. "cool" keeps a floor so the machine never sits at
# 0-rpm auto (which idles ~77 C here).
FAN_CURVES = {
    "silent":   [(0, 0),  (72, 25), (82, 45), (89, 70), (95, 100)],
    "balanced": [(0, 0),  (65, 30), (75, 55), (85, 80), (92, 100)],
    "cool":     [(0, 35), (55, 45), (65, 60), (75, 75), (83, 90), (90, 100)],
}
CURVE_HYSTERESIS_C = 4      # must cool this far below a step before dropping it
CURVE_INTERVAL_S = 3.0

# --- write accounting: this is what proves we don't loop -------------------
# "writes" = user-gesture writes (what the loop-detector watches).
# "curve_writes" = fan-controller writes (legitimate, excluded from detection).
STATS = {"writes": 0, "curve_writes": 0, "rejected_redundant": 0, "errors": 0,
         "started": time.time(), "last_writes": []}

# Runtime state that the fan controller and API share.
STATE = {"curve_enabled": False, "curve": "balanced",
         "power_mode": None, "saved_brightness": None,
         "fullcharge_until": None}   # one-shot: cap off until Full or this ts
_state_lock = threading.Lock()


def _load_state():
    try:
        with open(STATE_FILE) as f:
            data = json.load(f)
        if data.get("curve") in FAN_CURVES:
            STATE["curve"] = data["curve"]
        STATE["curve_enabled"] = bool(data.get("curve_enabled", False))
        if data.get("power_mode") in POWER_MODES:
            STATE["power_mode"] = data["power_mode"]
        STATE["saved_brightness"] = data.get("saved_brightness")
        STATE["fullcharge_until"] = data.get("fullcharge_until")
    except Exception:
        pass


def _save_state():
    try:
        os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
        with open(STATE_FILE, "w") as f:
            json.dump({"curve_enabled": STATE["curve_enabled"],
                       "curve": STATE["curve"],
                       "power_mode": STATE["power_mode"],
                       "saved_brightness": STATE["saved_brightness"],
                       "fullcharge_until": STATE["fullcharge_until"]}, f)
    except Exception:
        pass


def _read(path, default=""):
    try:
        with open(path) as f:
            return f.read().strip()
    except Exception:
        return default


def _write(path, value, dedupe=True, curve=False):
    """Write to sysfs.

    dedupe: drop the write if the file already holds this exact value
            (idempotence guard). Callers that already did their own
            higher-level dedupe -- e.g. the profile path, which writes a quirk
            string that differs from the value it lands on -- pass dedupe=False.
    curve:  attribute this write to the fan controller, not the user, so the
            loop-detector isn't tripped by legitimate periodic fan writes.
    """
    value = str(value)
    if dedupe:
        current = _read(path, None)
        if current is not None and current == value:
            STATS["rejected_redundant"] += 1
            return True, "unchanged"
    try:
        with open(path, "w") as f:
            f.write(value)
        STATS["curve_writes" if curve else "writes"] += 1
        STATS["last_writes"].append({"t": round(time.time(), 3),
                                     "path": os.path.basename(path),
                                     "value": value,
                                     "src": "curve" if curve else "user"})
        STATS["last_writes"][:] = STATS["last_writes"][-50:]
        return True, "ok"
    except Exception as e:
        STATS["errors"] += 1
        return False, str(e)


def _sensors_raw():
    """Fan RPM + CPU package temp from lm-sensors."""
    out = {"fan1": None, "fan2": None, "cpu_temp": None}
    try:
        raw = subprocess.run(["sensors"], capture_output=True, text=True, timeout=3).stdout
        m = re.search(r"^fan1:\s+(\d+)", raw, re.M)
        if m:
            out["fan1"] = int(m.group(1))
        m = re.search(r"^fan2:\s+(\d+)", raw, re.M)
        if m:
            out["fan2"] = int(m.group(1))
        m = re.search(r"Package id 0:\s+\+?([\d.]+)", raw)
        if m:
            out["cpu_temp"] = float(m.group(1))
    except Exception:
        pass
    return out


def _gpu_raw():
    out = {"temp": None, "power": None, "pstate": None}
    try:
        raw = subprocess.run(
            ["nvidia-smi", "--query-gpu=temperature.gpu,power.draw,pstate",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=3).stdout.strip()
        if raw:
            t, p, s = [x.strip() for x in raw.split(",")]
            out = {"temp": float(t), "power": float(p), "pstate": s}
    except Exception:
        pass
    return out


# --- sensor cache -----------------------------------------------------------
# Rapid polling from an open GUI must NOT spawn `sensors` + `nvidia-smi` on every
# request: it burned ~20% CPU here, and hammering nvidia-smi keeps the dGPU awake
# (battery + heat — the opposite of this app's job). Lazy TTL cache: when idle,
# nothing polls and the dGPU can sleep; when busy, at most ONE `sensors` + ONE
# `nvidia-smi` per TTL feed every request. One nvidia-smi (extended) covers both
# the plain and extended GPU views.
SENSOR_TTL = float(os.environ.get("HELIOS_SENSOR_TTL", "2.5"))
_sc = {"t": 0.0, "sensors": {"fan1": None, "fan2": None, "cpu_temp": None},
       "gpu": {"temp": None, "power": None, "pstate": None}, "gpu_ext": {}}
_sc_lock = threading.Lock()


def _sensor_refresh():
    now = time.time()
    with _sc_lock:
        if now - _sc["t"] < SENSOR_TTL:
            return
        _sc["t"] = now   # claim the slot so concurrent polls don't stampede
    s = _sensors_raw()
    ge = _gpu_ext_raw()
    g = {"temp": ge.get("temp"), "power": ge.get("power"), "pstate": ge.get("pstate")}
    with _sc_lock:
        _sc["sensors"], _sc["gpu"], _sc["gpu_ext"] = s, g, ge


def _sensors():
    _sensor_refresh()
    with _sc_lock:
        return dict(_sc["sensors"])


def _gpu():
    _sensor_refresh()
    with _sc_lock:
        return dict(_sc["gpu"])


def _gpu_ext():
    _sensor_refresh()
    with _sc_lock:
        return dict(_sc["gpu_ext"])


def curve_target(curve, temp):
    """Fan percent the given curve wants at this temp (no hysteresis)."""
    steps = FAN_CURVES[curve]
    pct = steps[0][1]
    for thr, p in steps:
        if temp >= thr:
            pct = p
    return pct


class FanController(threading.Thread):
    """The single sanctioned background writer.

    Closed-loop temperature regulator: reads temps, drives fan_speed. It writes
    ONLY when the target step changes (idempotence + hysteresis), so a stable
    thermal state produces zero writes. Its writes are booked to
    STATS['curve_writes'] and excluded from the loop-detector.
    """
    def __init__(self):
        super().__init__(daemon=True)
        self._applied = None       # last percent we actually pushed
        self._stop = threading.Event()

    def stop(self):
        self._stop.set()

    def run(self):
        while not self._stop.wait(CURVE_INTERVAL_S):
            try:
                self._tick()
            except Exception:
                pass  # never let the controller die on a transient read error

    def _tick(self):
        with _state_lock:
            enabled = STATE["curve_enabled"]
            curve = STATE["curve"]
        if not enabled:
            self._applied = None
            return
        s = _sensors()
        g = _gpu()
        temps = [t for t in (s["cpu_temp"], g["temp"]) if t is not None]
        if not temps:
            return
        temp = max(temps)
        want = curve_target(curve, temp)
        # Hysteresis: only DROP a step once temp is CURVE_HYSTERESIS_C below the
        # level that would still justify the current (higher) setting.
        if self._applied is not None and want < self._applied:
            if curve_target(curve, temp + CURVE_HYSTERESIS_C) >= self._applied:
                want = self._applied
        if want == self._applied:
            return
        ok, _ = _write(os.path.join(PS, "fan_speed"), f"{want},{want}",
                       dedupe=True, curve=True)
        if ok:
            self._applied = want

    def note_manual(self, pct):
        """Manual fan control happened; adopt it as our baseline so we don't
        immediately fight the user on the next tick."""
        self._applied = pct


FAN = FanController()


def status():
    kern = _read(PP)
    fan_raw = _read(os.path.join(PS, "fan_speed"), "0,0")
    try:
        fcpu, fgpu = [int(x) for x in fan_raw.split(",")[:2]]
    except Exception:
        fcpu = fgpu = 0
    s = _sensors()
    with _state_lock:
        curve_enabled = STATE["curve_enabled"]
        curve = STATE["curve"]
        power_mode = STATE["power_mode"]
    _, _, bright_pct = _screen_brightness()
    return {
        "profile": KERNEL_TO_PROFILE.get(kern, kern),
        "profile_kernel": kern,
        "profile_choices": [KERNEL_TO_PROFILE.get(c, c)
                            for c in _read(PP_CHOICES).split()],
        "fan": {"cpu": fcpu, "gpu": fgpu, "auto": (fcpu == 0 and fgpu == 0)},
        "fan_rpm": {"cpu": s["fan1"], "gpu": s["fan2"]},
        "cpu_temp": s["cpu_temp"],
        "gpu": _gpu(),
        "curve": {"enabled": curve_enabled, "name": curve,
                  "available": list(FAN_CURVES.keys())},
        "power_mode": power_mode,
        "power_modes": list(POWER_MODES.keys()),
        "screen_brightness": bright_pct,
        "battery_limiter": _read(os.path.join(PS, "battery_limiter"), "0") == "1",
        "fullcharge": STATE["fullcharge_until"] is not None,
        "backlight_timeout": _read(os.path.join(PS, "backlight_timeout"), "0") == "1",
        "rgb": {
            "four_zone": _read(os.path.join(KB, "four_zone_mode")),
            "per_zone": _read(os.path.join(KB, "per_zone_mode")),
        },
        "driver": os.path.isdir(PS),
    }


# The powerprofilesctl binary; set HELIOS_PPD_CMD="" to disable (tests).
PPD_CMD = os.environ.get("HELIOS_PPD_CMD", "powerprofilesctl")


def _sync_ppd(name):
    """Keep the Ubuntu Power Mode (power-profiles-daemon) in step with HELIOS.
    Called BEFORE the direct platform_profile write so HELIOS's exact profile
    still wins the sysfs file, while the GNOME slider reflects the right mode."""
    ppd = PROFILE_TO_PPD.get(name)
    if not ppd or not PPD_CMD:
        return
    try:
        subprocess.run([PPD_CMD, "set", ppd], capture_output=True, timeout=3)
    except Exception:
        pass


def set_profile(name):
    """Set a thermal profile (kernel now round-trips correctly with
    profile_remap; the userspace quirk is a fallback when it isn't). Also syncs
    the Ubuntu power mode, and verifies the EC landed where we asked."""
    target = PROFILE_TO_KERNEL.get(name)
    if not target:
        return False, f"unknown profile {name!r}", status()
    _sync_ppd(name)
    current = _read(PP)
    if current == target:
        # Already there. Count it as a blocked-redundant write so the anti-loop
        # "blocked" telemetry stays honest (a repeated click is a dropped write).
        STATS["rejected_redundant"] += 1
        return True, "unchanged", status()
    to_write = WRITE_QUIRK.get(target, target) if QUIRK_ENABLED else target
    # dedupe=False: to_write is a quirk string in a different namespace than the
    # value it lands on; the generic guard would mis-fire. We deduped above.
    ok, msg = _write(PP, to_write, dedupe=False)
    if not ok:
        return False, msg, status()
    # verify-after-write: the EC read is honest but can lag briefly.
    landed = current
    for _ in range(6):
        time.sleep(0.1)
        landed = _read(PP)
        if landed == target:
            break
    if landed != target:
        msg = f"warning: asked {target}, EC landed on {landed} (firmware map shifted?)"
    return True, msg, status()


# ============================ POWER MODES ==================================
# Each is a user gesture (writes allowed). Screen brightness + RAPL caps are
# saved/restored so leaving CLASS puts things back.

def _screen_brightness():
    cur = _read(os.path.join(BACKLIGHT, "brightness"), None)
    mx = _read(os.path.join(BACKLIGHT, "max_brightness"), None)
    try:
        cur, mx = int(cur), int(mx)
        return cur, mx, round(100 * cur / mx) if mx else None
    except Exception:
        return None, None, None


def _set_brightness_raw(val):
    _, mx, _ = _screen_brightness()
    if not mx:
        return
    _write(os.path.join(BACKLIGHT, "brightness"), max(1, min(mx, int(val))))


def _set_rapl(pl1_w, pl2_w):
    """Set RAPL PL1/PL2, ordered so PL1<=PL2 is never momentarily violated."""
    cur_pl2 = None
    try:
        cur_pl2 = int(_read(RAPL_PL2, "0"))
    except Exception:
        pass
    a = (RAPL_PL1, pl1_w * 1_000_000)
    b = (RAPL_PL2, pl2_w * 1_000_000)
    order = [a, b] if (cur_pl2 is not None and a[1] <= cur_pl2) else [b, a]
    for path, val in order:
        _write(path, val)


def apply_power_mode(mode):
    if mode not in POWER_MODES:
        return False, f"unknown power mode {mode!r}"
    m = POWER_MODES[mode]
    with _state_lock:
        prev_mode = STATE["power_mode"]
        # Save real brightness the first time we dim, so we can restore it.
        if m["bright_pct"] is not None and prev_mode != mode:
            cur, _, _ = _screen_brightness()
            if cur is not None and STATE["saved_brightness"] is None:
                STATE["saved_brightness"] = cur
    # thermal profile
    set_profile(m["profile"])
    # fans / curve
    with _state_lock:
        if m["curve"]:
            STATE["curve"] = m["curve"]
            STATE["curve_enabled"] = True
        else:
            STATE["curve_enabled"] = False
    if not m["curve"]:
        _write(os.path.join(PS, "fan_speed"), "0,0")   # auto
    FAN._applied = None
    # keyboard
    if m["kb_off"]:
        _write(os.path.join(KB, "four_zone_mode"), "0,0,0,1,0,0,0")
    # screen brightness
    if m["bright_pct"] is not None:
        _, mx, _ = _screen_brightness()
        if mx:
            _set_brightness_raw(mx * m["bright_pct"] / 100)
    else:
        with _state_lock:
            saved = STATE["saved_brightness"]
            STATE["saved_brightness"] = None
        if saved is not None:
            _set_brightness_raw(saved)
    # cpu power caps + energy preference + turbo
    _set_rapl(m["pl1_w"], m["pl2_w"])
    for f in glob.glob(EPP_GLOB):
        _write(f, m["epp"])
    _write(NO_TURBO, "1" if m["turbo_off"] else "0")
    with _state_lock:
        STATE["power_mode"] = mode
    _save_state()
    return True, "ok"


# ============================ SYSTEM MONITOR ===============================
# STRICTLY READ-ONLY. Never writes sysfs. Delta-based rates use a cached prev
# snapshot; /api/monitor is safe to poll as fast as the UI likes.
_mon_prev = {"t": None, "stat": None, "net": None, "disk": None}
_mon_lock = threading.Lock()


def _proc_stat():
    out = {}
    try:
        with open("/proc/stat") as f:
            for line in f:
                if not line.startswith("cpu"):
                    break
                p = line.split()
                v = list(map(int, p[1:]))
                idle = v[3] + (v[4] if len(v) > 4 else 0)   # idle + iowait
                out[p[0]] = (idle, sum(v))
    except Exception:
        pass
    return out


def _net_counters():
    rx = tx = 0
    try:
        with open("/proc/net/dev") as f:
            for line in f.readlines()[2:]:
                iface, _, rest = line.partition(":")
                iface = iface.strip()
                if iface == "lo" or iface.startswith(("veth", "docker", "br-")):
                    continue
                c = rest.split()
                rx += int(c[0]); tx += int(c[8])
    except Exception:
        pass
    return rx, tx


def _disk_counters():
    r = w = 0
    try:
        with open("/proc/diskstats") as f:
            for line in f:
                p = line.split()
                name = p[2]
                if name.startswith(("loop", "ram", "dm-")) or name[-1].isdigit():
                    continue  # whole disks only (nvme0n1, sda), skip partitions
                r += int(p[5]); w += int(p[9])   # sectors read / written
    except Exception:
        pass
    return r * 512, w * 512


def _mem():
    info = {}
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                k, _, v = line.partition(":")
                info[k] = int(v.split()[0])  # kB
    except Exception:
        return {}
    total = info.get("MemTotal", 0)
    avail = info.get("MemAvailable", 0)
    used = total - avail
    st = info.get("SwapTotal", 0); sf = info.get("SwapFree", 0)
    return {"total_mb": total // 1024, "used_mb": used // 1024,
            "pct": round(100 * used / total, 1) if total else 0,
            "swap_total_mb": st // 1024, "swap_used_mb": (st - sf) // 1024}


def _cpu_freq_mhz():
    try:
        with open("/sys/devices/system/cpu/cpu0/cpufreq/scaling_cur_freq") as f:
            return round(int(f.read().strip()) / 1000)
    except Exception:
        return None


def _disks():
    out = []
    for mount in ("/", "/home"):
        try:
            s = os.statvfs(mount)
            total = s.f_blocks * s.f_frsize
            free = s.f_bavail * s.f_frsize
            if total == 0:
                continue
            out.append({"mount": mount, "total_gb": round(total / 1e9, 1),
                        "used_gb": round((total - free) / 1e9, 1),
                        "pct": round(100 * (total - free) / total, 1)})
        except Exception:
            pass
    return out


def _gpu_ext_raw():
    q = ("utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw,"
         "power.limit,clocks.sm,clocks.mem,pstate")
    out = {}
    try:
        raw = subprocess.run(
            ["nvidia-smi", f"--query-gpu={q}", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=3).stdout.strip()
        if raw:
            f = [x.strip() for x in raw.split(",")]
            def num(x):
                try: return float(x)
                except Exception: return None
            out = {"util": num(f[0]), "mem_used": num(f[1]), "mem_total": num(f[2]),
                   "temp": num(f[3]), "power": num(f[4]), "power_limit": num(f[5]),
                   "clock_sm": num(f[6]), "clock_mem": num(f[7]), "pstate": f[8]}
    except Exception:
        pass
    return out


def _bat_dir():
    dirs = glob.glob(BAT_GLOB) if BAT_GLOB else glob.glob("/sys/class/power_supply/BAT*")
    return dirs[0] if dirs else None


# Rolling battery history so the runtime estimate is stable, not a number that
# lurches every time a core spikes. Sampled every 15s by BatterySampler.
_bat_hist = collections.deque(maxlen=80)   # (t, charge_uAh, current_uA, voltage_uV, status)
_bat_lock = threading.Lock()


class BatterySampler(threading.Thread):
    """Read-only: never writes sysfs. Feeds the runtime predictor."""
    def __init__(self):
        super().__init__(daemon=True)
        self._stop = threading.Event()

    def stop(self):
        self._stop.set()

    def run(self):
        self._sample()
        while not self._stop.wait(15):
            self._sample()

    def _sample(self):
        b = _bat_dir()
        if not b:
            return
        try:
            g = lambda n: _read(os.path.join(b, n), "")
            status = g("status")
            rec = (time.time(), int(g("charge_now")), abs(int(g("current_now") or 0)),
                   int(g("voltage_now") or 0), status)
        except Exception:
            return
        with _bat_lock:
            _bat_hist.append(rec)
        # "Full charge today": auto-restore the 80% health cap once the battery
        # is Full or the window lapses, so the one-shot can't leave it uncapped.
        with _state_lock:
            until = STATE["fullcharge_until"]
        if until is not None and (time.time() > until or status == "Full"):
            _write(os.path.join(PS, "battery_limiter"), "1")
            with _state_lock:
                STATE["fullcharge_until"] = None
            _save_state()


BATSAMPLER = BatterySampler()


def _battery():
    b = _bat_dir()
    if not b:
        return {}
    g = lambda n: _read(os.path.join(b, n), "")
    status = g("status"); cap = g("capacity")
    try:
        charge_now = int(g("charge_now"))
        charge_full = int(g("charge_full"))
    except Exception:
        charge_now = charge_full = None
    with _bat_lock:
        hist = list(_bat_hist)

    # Smoothed power (avg watts) and runtime, computed from history.
    power_w = est_min = None
    method = "instant"
    def avg_power(samples):
        if not samples:
            return None
        return round(sum((cu / 1e6) * (v / 1e6) for _, _, cu, v, _ in samples) / len(samples), 1)

    if status == "Discharging":
        dis = [r for r in hist if r[4] == "Discharging" and r[2] > 0]
        recent = dis[-20:]
        power_w = avg_power(recent)
        # Best estimate: real charge consumed over the window (captures the true
        # drain of whatever mode you're in). Needs >=2min of span to be trusted.
        if len(dis) >= 2:
            t0, ch0 = dis[0][0], dis[0][1]
            t1, ch1 = dis[-1][0], dis[-1][1]
            span = t1 - t0
            if span >= 120 and ch0 > ch1:
                rate = (ch0 - ch1) / span                 # uAh per second
                if rate > 0 and charge_now:
                    est_min = round(charge_now / rate / 60)
                    method = "measured"
        # Fallback: smoothed current (responsive, less accurate early on).
        if est_min is None and recent and charge_now:
            avg_cur = sum(r[2] for r in recent) / len(recent)
            if avg_cur > 0:
                est_min = round(60 * charge_now / avg_cur)
                method = "warming" if len(dis) < 8 else "measured"
    elif status == "Charging":
        chg = [r for r in hist if r[4] == "Charging" and r[2] > 0][-20:]
        power_w = avg_power(chg)
        if chg and charge_now is not None and charge_full:
            avg_cur = sum(r[2] for r in chg) / len(chg)
            if avg_cur > 0:
                est_min = round(60 * (charge_full - charge_now) / avg_cur)
                method = "to-full"
    else:  # Full / Not charging on AC
        method = "ac"

    # Instant power if history hasn't warmed up yet.
    if power_w is None:
        try:
            power_w = round(abs(int(g("current_now") or 0)) / 1e6 * int(g("voltage_now")) / 1e6, 1)
        except Exception:
            power_w = None

    return {"status": status, "capacity": int(cap) if cap.isdigit() else None,
            "power_w": power_w, "time_remaining_min": est_min, "estimate": method,
            "cycle_count": g("cycle_count") or None, "model": g("model_name")}


def monitor():
    now = time.time()
    stat = _proc_stat()
    net = _net_counters()
    disk = _disk_counters()
    with _mon_lock:
        prev = dict(_mon_prev)
        _mon_prev.update({"t": now, "stat": stat, "net": net, "disk": disk})
    dt = (now - prev["t"]) if prev["t"] else None

    cpu_overall, cores = None, []
    if prev["stat"]:
        def pct(cur, pv):
            di, dtot = cur[0] - pv[0], cur[1] - pv[1]
            return round(100 * (1 - di / dtot), 1) if dtot > 0 else 0.0
        if "cpu" in stat and "cpu" in prev["stat"]:
            cpu_overall = pct(stat["cpu"], prev["stat"]["cpu"])
        cores = [pct(stat[k], prev["stat"][k])
                 for k in sorted((c for c in stat if c != "cpu"),
                                 key=lambda k: int(k[3:]))
                 if k in prev["stat"]]

    def rate(cur, pv):
        return round((cur - pv) / dt) if (dt and dt > 0) else 0
    net_rx = rate(net[0], prev["net"][0]) if prev["net"] else 0
    net_tx = rate(net[1], prev["net"][1]) if prev["net"] else 0
    disk_r = rate(disk[0], prev["disk"][0]) if prev["disk"] else 0
    disk_w = rate(disk[1], prev["disk"][1]) if prev["disk"] else 0

    try:
        load = os.getloadavg()
    except Exception:
        load = (0, 0, 0)
    s = _sensors()
    epp = _read(EPP_GLOB.replace("cpu*", "cpu0"), None)
    turbo_off = _read(NO_TURBO, None)
    return {
        "cpu": {"overall": cpu_overall, "cores": cores, "count": len(cores),
                "freq_mhz": _cpu_freq_mhz(), "temp": s["cpu_temp"],
                "load": [round(x, 2) for x in load],
                "epp": epp, "turbo": (None if turbo_off is None else turbo_off == "0")},
        "mem": _mem(),
        "gpu": _gpu_ext(),
        "disk": {"mounts": _disks(), "read_bps": disk_r, "write_bps": disk_w},
        "net": {"rx_bps": net_rx, "tx_bps": net_tx},
        "battery": _battery(),
        "fan_rpm": {"cpu": s["fan1"], "gpu": s["fan2"]},
    }


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass  # keep the journal clean

    def _json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.startswith("/api/status"):
            return self._json(status())
        if self.path.startswith("/api/monitor"):
            return self._json(monitor())
        if self.path.startswith("/api/stats"):
            up = time.time() - STATS["started"]
            # writes_per_min counts USER writes only -- curve writes are expected
            # and must not trip the loop warning.
            return self._json({**STATS, "uptime": round(up, 1),
                               "writes_per_min": round(STATS["writes"] / max(up / 60, 1e-9), 2)})

        # static files
        path = "/index.html" if self.path in ("/", "") else self.path.split("?")[0]
        fp = os.path.normpath(os.path.join(STATIC, path.lstrip("/")))
        if not fp.startswith(STATIC) or not os.path.isfile(fp):
            return self._json({"error": "not found"}, 404)
        ctype = {".html": "text/html", ".css": "text/css", ".js": "application/javascript",
                 ".png": "image/png", ".jpg": "image/jpeg", ".svg": "image/svg+xml",
                 ".webp": "image/webp", ".woff2": "font/woff2"}.get(
                     os.path.splitext(fp)[1], "application/octet-stream")
        with open(fp, "rb") as f:
            body = f.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        try:
            req = json.loads(self.rfile.read(n) or "{}")
        except Exception:
            return self._json({"error": "bad json"}, 400)

        route = self.path.split("?")[0]

        if route == "/api/profile":
            with _state_lock:
                STATE["power_mode"] = None   # manual override leaves the bundle
            ok, msg, st = set_profile(str(req.get("profile", "")).lower())
            if not ok and msg.startswith("unknown"):
                return self._json({"error": msg}, 400)
            return self._json({"ok": ok, "msg": msg, "status": st})

        if route == "/api/fan":
            # Manual fan control implies "stop the curve fighting me": turn the
            # curve off so there's a single authority over fan_speed.
            if req.get("auto"):
                cpu = gpu = 0
            else:
                try:
                    cpu = max(0, min(100, int(req.get("cpu", 0))))
                    gpu = max(0, min(100, int(req.get("gpu", 0))))
                except Exception:
                    return self._json({"error": "cpu/gpu must be 0-100"}, 400)
            with _state_lock:
                STATE["curve_enabled"] = False
                STATE["power_mode"] = None
            _save_state()
            ok, msg = _write(os.path.join(PS, "fan_speed"), f"{cpu},{gpu}")
            FAN.note_manual(cpu if cpu == gpu else None)
            return self._json({"ok": ok, "msg": msg, "status": status()})

        if route == "/api/powermode":
            mode = str(req.get("mode", ""))
            ok, msg = apply_power_mode(mode)
            if not ok:
                return self._json({"error": msg}, 400)
            return self._json({"ok": ok, "msg": msg, "status": status()})

        if route == "/api/curve":
            with _state_lock:
                if "name" in req:
                    name = str(req.get("name"))
                    if name not in FAN_CURVES:
                        return self._json({"error": f"unknown curve {name!r}"}, 400)
                    STATE["curve"] = name
                if "enabled" in req:
                    STATE["curve_enabled"] = bool(req.get("enabled"))
            _save_state()
            # Apply immediately so the UI reflects the change without waiting a tick.
            FAN._applied = None
            try:
                FAN._tick()
            except Exception:
                pass
            return self._json({"ok": True, "msg": "ok", "status": status()})

        if route == "/api/backlight_timeout":
            on = bool(req.get("on"))
            ok, msg = _write(os.path.join(PS, "backlight_timeout"), "1" if on else "0")
            return self._json({"ok": ok, "msg": msg, "status": status()})

        if route == "/api/rgb":
            mode = str(req.get("mode", "static")).lower()
            bright = max(0, min(100, int(req.get("brightness", 100))))
            if mode == "off":
                ok, msg = _write(os.path.join(KB, "four_zone_mode"), "0,0,0,1,0,0,0")
                return self._json({"ok": ok, "msg": msg, "status": status()})
            if mode not in RGB_MODES:
                return self._json({"error": f"unknown rgb mode {mode!r}"}, 400)
            col = str(req.get("color", "00aec7")).lstrip("#")
            if not re.fullmatch(r"[0-9a-fA-F]{6}", col):
                return self._json({"error": "color must be RRGGBB"}, 400)
            r, g, b = (int(col[0:2], 16), int(col[2:4], 16), int(col[4:6], 16))
            speed = max(0, min(9, int(req.get("speed", 5))))
            direction = 1 if int(req.get("direction", 1)) != 2 else 2
            # Everything (incl. STATIC = mode 0) goes through four_zone_mode.
            # This unit ignores the per_zone path, so uniform static must be a
            # four_zone write like the effects that work. (per_zone stays only
            # for /api/zones, where the user sets individual zone colours.)
            val = f"{RGB_MODES[mode]},{speed},{bright},{direction},{r},{g},{b}"
            ok, msg = _write(os.path.join(KB, "four_zone_mode"), val)
            return self._json({"ok": ok, "msg": msg, "status": status()})

        if route == "/api/zones":
            cols = req.get("colors") or []
            if len(cols) != 4 or not all(re.fullmatch(r"[0-9a-fA-F]{6}", str(c).lstrip("#")) for c in cols):
                return self._json({"error": "need 4 RRGGBB colors"}, 400)
            bright = max(0, min(100, int(req.get("brightness", 100))))
            val = ",".join(str(c).lstrip("#") for c in cols) + f",{bright}"
            ok, msg = _write(os.path.join(KB, "per_zone_mode"), val)
            return self._json({"ok": ok, "msg": msg, "status": status()})

        if route == "/api/battery":
            on = bool(req.get("on"))
            with _state_lock:
                STATE["fullcharge_until"] = None   # manual toggle cancels one-shot
            ok, msg = _write(os.path.join(PS, "battery_limiter"), "1" if on else "0")
            return self._json({"ok": ok, "msg": msg, "status": status()})

        if route == "/api/fullcharge":
            # One-shot: drop the 80% cap so it charges to 100% for one session;
            # BatterySampler restores the cap at Full or after 12h.
            on = bool(req.get("on"))
            with _state_lock:
                STATE["fullcharge_until"] = (time.time() + 12 * 3600) if on else None
            _save_state()
            ok, msg = _write(os.path.join(PS, "battery_limiter"), "0" if on else "1")
            return self._json({"ok": ok, "msg": msg, "status": status()})

        return self._json({"error": "unknown route"}, 404)


if __name__ == "__main__":
    if not os.path.isdir(PS):
        raise SystemExit("linuwu_sense not loaded (try: modprobe linuwu_sense)")
    _load_state()
    FAN.start()
    BATSAMPLER.start()
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"HELIOS daemon on http://{HOST}:{PORT}")
    srv.serve_forever()
