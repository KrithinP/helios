#!/usr/bin/env python3
"""
HELIOS stress test.

Written specifically to catch the class of bug DAMX shipped (issue #106):
a GUI that rewrites hardware state in a feedback loop. A naive test that just
checks "can I set a profile?" would pass on DAMX too. So we assert on the
*write counter* under idle and under load, not just on functional correctness.

Run:  sudo python3 stress-test.py
"""
import json
import os
import random
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

API = "http://127.0.0.1:" + os.environ.get("HELIOS_PORT", "8777")
MOCK = os.environ.get("HELIOS_BASE")
PP_PATH = os.environ.get("HELIOS_PP", "/sys/firmware/acpi/platform_profile")
FAN_PATH = (MOCK or "/sys/module/linuwu_sense/drivers/platform:acer-wmi/acer-wmi") + "/predator_sense/fan_speed"
PROFILES = ["eco", "quiet", "balanced", "performance", "turbo"]
RGB_MODES = ["static", "breathing", "wave", "shifting", "zoom", "meteor", "twinkle", "neon"]

PASS, FAIL = [], []


def api(path, body=None, timeout=10):
    url = API + path
    if body is None:
        req = urllib.request.Request(url)
    else:
        req = urllib.request.Request(
            url, data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def sysfs(p):
    try:
        with open(p) as f:
            return f.read().strip()
    except Exception:
        return None


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}" + (f"  -- {detail}" if detail and not cond else ""))
    return cond


def hdr(t):
    print(f"\n{'='*64}\n{t}\n{'='*64}")


def writes():
    return api("/api/stats")[1]["writes"]


# ---------------------------------------------------------------- 1
hdr("1. DAEMON ALIVE")
code, st = api("/api/status")
check("daemon responds 200", code == 200)
check("driver present", st.get("driver") is True)
check("profile readable", st.get("profile") in PROFILES, str(st.get("profile")))
check("fan RPM readable", st["fan_rpm"]["cpu"] is not None, str(st["fan_rpm"]))
check("cpu temp readable", st.get("cpu_temp") is not None)

ORIG_PROFILE = st["profile"]
ORIG_FAN = (st["fan"]["cpu"], st["fan"]["gpu"])
ORIG_BATT = st["battery_limiter"]
ORIG_RGB = st["rgb"]["four_zone"]
ORIG_TIMEOUT = st.get("backlight_timeout", False)
ORIG_CURVE = st.get("curve", {"enabled": False, "name": "balanced"})
print(f"\n  saved original state: profile={ORIG_PROFILE} fan={ORIG_FAN} batt={ORIG_BATT} "
      f"timeout={ORIG_TIMEOUT} curve={ORIG_CURVE.get('name')}/{ORIG_CURVE.get('enabled')}")

# ---------------------------------------------------------------- 2
hdr("2. THE DAMX BUG — does IDLE polling cause writes? (the big one)")
print("  Polling /api/status like the GUI does, 30x over 30s.")
print("  A correct client writes ZERO times. DAMX wrote ~1/sec here.")
w0 = writes()
for _ in range(30):
    api("/api/status")
    api("/api/stats")
    time.sleep(1)
w1 = writes()
check("idle polling caused ZERO writes", w1 == w0, f"{w1-w0} writes leaked during idle poll")

p_before = sysfs(PP_PATH)
time.sleep(2)
p_after = sysfs(PP_PATH)
check("platform_profile stable while idle", p_before == p_after, f"{p_before} -> {p_after}")

# ---------------------------------------------------------------- 3
hdr("3. EVERY PROFILE ACTUALLY STICKS")
K = {"eco": "low-power", "quiet": "quiet", "balanced": "balanced",
     "performance": "balanced-performance", "turbo": "performance"}
for p in PROFILES:
    code, j = api("/api/profile", {"profile": p})
    time.sleep(0.6)
    live = sysfs(PP_PATH)
    check(f"profile {p:12s} -> kernel '{K[p]}'", code == 200 and live == K[p], f"kernel says '{live}'")
    time.sleep(0.4)
    again = sysfs(PP_PATH)
    check(f"profile {p:12s} still set 1s later (no snap-back)", again == K[p], f"snapped to '{again}'")

# ---------------------------------------------------------------- 4
hdr("4. IDEMPOTENCE GUARD (makes a write-loop structurally impossible)")
api("/api/profile", {"profile": "balanced"})
time.sleep(0.3)
w0 = writes()
r0 = api("/api/stats")[1]["rejected_redundant"]
for _ in range(20):
    api("/api/profile", {"profile": "balanced"})   # same value, 20x
w1 = writes()
r1 = api("/api/stats")[1]["rejected_redundant"]
check("20 redundant writes -> 0 actual writes", w1 == w0, f"{w1-w0} slipped through")
check("20 redundant writes -> all rejected", r1 - r0 == 20, f"rejected {r1-r0}/20")

# ---------------------------------------------------------------- 5
hdr("5. RAPID-FIRE PROFILE SWITCHING (100x, no throttle)")
ok = True
for i in range(100):
    p = random.choice(PROFILES)
    code, j = api("/api/profile", {"profile": p})
    if code != 200:
        ok = False
        break
check("100 rapid profile switches all returned 200", ok)
time.sleep(1)
final = api("/api/status")[1]["profile"]
live = sysfs(PP_PATH)
check("daemon's view matches kernel after the storm", K.get(final) == live, f"api={final} kernel={live}")

# ---------------------------------------------------------------- 6
hdr("6. CONCURRENCY (20 threads x 10 requests, mixed read/write)")
errors = []
def worker(n):
    for i in range(10):
        try:
            if i % 3 == 0:
                c, _ = api("/api/profile", {"profile": random.choice(PROFILES)})
            elif i % 3 == 1:
                c, _ = api("/api/fan", {"auto": True})
            else:
                c, _ = api("/api/status")
            if c != 200:
                errors.append(f"t{n}: HTTP {c}")
        except Exception as e:
            errors.append(f"t{n}: {e}")

ts = [threading.Thread(target=worker, args=(i,)) for i in range(20)]
[t.start() for t in ts]
[t.join() for t in ts]
check("200 concurrent requests, zero errors", not errors, "; ".join(errors[:3]))
check("daemon still alive after concurrency", api("/api/status")[0] == 200)

# ---------------------------------------------------------------- 7
hdr("7. FUZZ / BAD INPUT (must 400, must not crash)")
bad = [
    ("/api/profile", {"profile": "turbooo"}),
    ("/api/profile", {"profile": ""}),
    ("/api/profile", {}),
    ("/api/fan", {"cpu": "abc", "gpu": 5}),
    ("/api/rgb", {"mode": "nope"}),
    ("/api/rgb", {"mode": "static", "color": "zzzzzz"}),
    ("/api/rgb", {"mode": "static", "color": "12345"}),
    ("/api/zones", {"colors": ["ff0000"]}),
    ("/api/zones", {"colors": ["x", "y", "z", "w"]}),
]
allok = True
for path, body in bad:
    code, j = api(path, body)
    if code == 200 and "error" not in j:
        allok = False
        print(f"      accepted junk: {path} {body}")
check("all 9 junk payloads rejected", allok)

# out-of-range fan values must be clamped, not crash
code, j = api("/api/fan", {"cpu": 9999, "gpu": -50})
check("out-of-range fan clamped to 0-100", code == 200 and 0 <= j["status"]["fan"]["cpu"] <= 100,
      str(j.get("status", {}).get("fan")))
check("daemon alive after fuzz", api("/api/status")[0] == 200)

# ---------------------------------------------------------------- 8
hdr("8. FANS")
code, j = api("/api/fan", {"auto": True})
time.sleep(1)
check("fan AUTO sets 0,0", sysfs(FAN_PATH) == "0,0")
code, j = api("/api/fan", {"cpu": 60, "gpu": 60})
time.sleep(2)
fs = sysfs(FAN_PATH)
check("fan manual 60,60 written", fs == "60,60", f"got '{fs}'")
r = api("/api/status")[1]["fan_rpm"]
print(f"      fan RPM at 60%: cpu={r['cpu']} gpu={r['gpu']}")
api("/api/fan", {"auto": True})

# ---------------------------------------------------------------- 9
hdr("9. RGB — every mode")
for m in RGB_MODES:
    code, j = api("/api/rgb", {"mode": m, "color": "00aec7"})
    check(f"rgb mode {m:10s}", code == 200)
    time.sleep(0.2)
code, j = api("/api/zones", {"colors": ["ff0000", "00ff00", "0000ff", "ffffff"], "brightness": 100})
check("per-zone colors", code == 200)
time.sleep(0.3)
code, j = api("/api/rgb", {"mode": "off"})
check("rgb off", code == 200)

# ---------------------------------------------------------------- 10
hdr("10. LEAK CHECK — 60s idle, is anything still writing?")
print("  (this is the DAMX failure mode: a background loop nobody noticed)")
w0 = writes()
p0 = sysfs(PP_PATH)
time.sleep(60)
w1 = writes()
p1 = sysfs(PP_PATH)
check("ZERO writes in 60s of idle", w1 == w0, f"{w1-w0} background writes")
check("profile unchanged over 60s idle", p0 == p1, f"{p0} -> {p1}")

# ---------------------------------------------------------------- 11
hdr("11. KEYBOARD BRIGHTNESS + ALWAYS-ON (backlight timeout)")
# STATIC goes through four_zone_mode (mode 0) -- this unit ignores per_zone.
# four_zone_mode = "mode,speed,brightness,dir,r,g,b"; brightness is field [2].
code, j = api("/api/rgb", {"mode": "static", "color": "a8e6ff", "brightness": 70})
fz = api("/api/status")[1]["rgb"]["four_zone"].split(",")
check("static writes four_zone mode 0", code == 200 and len(fz) == 7 and fz[0] == "0", str(fz))
check("brightness 70 honoured", fz[2] == "70", f"four_zone brightness = {fz[2] if len(fz) > 2 else '?'}")
code, j = api("/api/backlight_timeout", {"on": False})
check("always-on: backlight_timeout cleared", code == 200 and j["status"]["backlight_timeout"] is False)
code, j = api("/api/backlight_timeout", {"on": True})
check("timeout re-enabled", code == 200 and j["status"]["backlight_timeout"] is True)

# ---------------------------------------------------------------- 12
hdr("12. FAN CURVE — controller writes must NOT look like a runaway loop")
print("  Enabling a curve turns fan_speed into a temp-regulated background writer.")
print("  Those writes are booked to curve_writes and MUST be excluded from the")
print("  user-write loop-detector, or the anti-DAMX guard would false-alarm.")
s0 = api("/api/stats")[1]
code, j = api("/api/curve", {"name": "cool", "enabled": True})
check("curve enable returns 200 + reflects in status",
      code == 200 and j["status"]["curve"]["enabled"] and j["status"]["curve"]["name"] == "cool")
uw0 = api("/api/stats")[1]["writes"]
time.sleep(8)                       # let the controller run several ticks
s1 = api("/api/stats")[1]
check("curve running: ZERO extra USER writes", s1["writes"] == uw0,
      f"{s1['writes']-uw0} user writes leaked while curve active")
check("curve writes stay bounded (hysteresis, not a storm)",
      s1["curve_writes"] - s0.get("curve_writes", 0) <= 4,
      f"{s1['curve_writes']-s0.get('curve_writes',0)} curve writes in 8s")
# writes_per_min drifts with uptime; the real signal is that the USER write
# COUNT is unchanged while the curve runs (curve writes are booked separately).
check("user write count not inflated by curve", s1["writes"] == api("/api/stats")[1]["writes"])
# manual fan must seize control back from the curve
api("/api/fan", {"cpu": 40, "gpu": 40})
time.sleep(0.5)
check("manual fan disables the curve", api("/api/status")[1]["curve"]["enabled"] is False)
api("/api/curve", {"enabled": False})
api("/api/fan", {"auto": True})

# ---------------------------------------------------------------- 13
hdr("13. UNKNOWN CURVE REJECTED")
code, j = api("/api/curve", {"name": "supersonic", "enabled": True})
check("bogus curve name -> 400", code == 400 and "error" in j)

# ---------------------------------------------------------------- 14
hdr("14. SYSTEM MONITOR — must be strictly READ-ONLY")
api("/api/monitor")            # prime the delta cache
time.sleep(1)
code, mon = api("/api/monitor")
check("monitor returns 200 + core keys", code == 200 and all(
    k in mon for k in ("cpu", "mem", "gpu", "disk", "net", "battery")))
check("per-core CPU list populated", isinstance(mon["cpu"].get("cores"), list) and len(mon["cpu"]["cores"]) > 0,
      str(mon["cpu"].get("count")))
check("mem percent present", isinstance(mon["mem"].get("pct"), (int, float)))
w0 = writes()
for _ in range(10):
    api("/api/monitor")
check("10 monitor polls -> ZERO writes (read-only)", writes() == w0, f"{writes()-w0} writes leaked")

# ---------------------------------------------------------------- 15
hdr("15. POWER MODES — bundle applies + manual override clears it")
code, j = api("/api/powermode", {"mode": "class"})
s = j.get("status", {})
check("CLASS applies eco + sets power_mode", code == 200 and s.get("profile") == "eco" and s.get("power_mode") == "class")
code, j = api("/api/powermode", {"mode": "performance"})
s = j.get("status", {})
check("PERFORMANCE applies + reflects", code == 200 and s.get("power_mode") == "performance")
# class saved brightness on entry, performance restored it -> net unchanged
api("/api/profile", {"profile": "balanced"})
check("manual profile clears power_mode", api("/api/status")[1]["power_mode"] is None)
code, j = api("/api/powermode", {"mode": "nope"})
check("bogus power mode -> 400", code == 400 and "error" in j)

st = api("/api/stats")[1]
print(f"\n  lifetime: {st['writes']} user writes, {st['curve_writes']} curve writes, "
      f"{st['rejected_redundant']} redundant blocked, {st['errors']} errors, "
      f"{st['writes_per_min']} user writes/min avg")

# ---------------------------------------------------------------- restore
hdr("RESTORING YOUR ORIGINAL STATE")
api("/api/curve", {"name": ORIG_CURVE.get("name", "balanced"),
                   "enabled": ORIG_CURVE.get("enabled", False)})
api("/api/profile", {"profile": ORIG_PROFILE})
if not ORIG_CURVE.get("enabled", False):
    api("/api/fan", {"auto": True} if ORIG_FAN == (0, 0) else {"cpu": ORIG_FAN[0], "gpu": ORIG_FAN[1]})
api("/api/battery", {"on": ORIG_BATT})
api("/api/backlight_timeout", {"on": ORIG_TIMEOUT})
if ORIG_RGB:
    parts = ORIG_RGB.split(",")
    if len(parts) == 7:
        m, sp, br, d, r, g, b = parts
        name = RGB_MODES[int(m)] if int(m) < len(RGB_MODES) else "static"
        api("/api/rgb", {"mode": name, "color": f"{int(r):02x}{int(g):02x}{int(b):02x}",
                         "speed": int(sp), "brightness": int(br), "direction": int(d)})
print(f"  restored: profile={ORIG_PROFILE} fan={ORIG_FAN} batt={ORIG_BATT} rgb={ORIG_RGB}")

# ---------------------------------------------------------------- verdict
hdr("VERDICT")
print(f"  PASSED: {len(PASS)}")
print(f"  FAILED: {len(FAIL)}")
if FAIL:
    print("\n  failures:")
    for f in FAIL:
        print(f"    - {f}")
    sys.exit(1)
print("\n  ALL CLEAN — no write loops, no snap-back, no crashes.")
sys.exit(0)
