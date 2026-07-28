# HELIOS

A Linux control panel for Acer Predator laptops — thermal profiles, fan curves, keyboard
lighting, battery limits, and live telemetry — built because the vendor stack had a bug that
made it unusable.

Developed and measured on a **Predator PHN16S-71** running Ubuntu 22.04.

---

## Why this exists

The DAMX stack (Div-Acer-Manager-Max) has open bug [#106](https://github.com/PXDiv/Div-Acer-Manager-Max/issues/106):
while its window is open it rewrites `platform_profile` about once a second in a loop, so any
profile you select snaps back. Measured on this machine at **16 writes per 20 seconds**.

That is a read-causes-write bug, and it is the kind of bug an architecture can rule out rather
than patch. HELIOS is built so it cannot happen:

1. **Reads never cause writes.** `/api/status` is strictly read-only. The frontend polls it and
   reflects state; it never echoes state back.
2. **Writes originate only from an explicit user gesture** — a POST from a click — or from the
   fan-curve controller, which is the single scoped exception: a deliberate closed-loop
   regulator, not a read-write reflection. Its writes are counted separately so they can never
   fool the loop detector guarding the profile path.
3. **Idempotence guard.** A write whose value already equals the current value is dropped
   server-side. Even a buggy client cannot start a write loop.
4. **Every write is counted** and exposed at `/api/stats`, so the property is testable rather
   than asserted.

`stress-test.py` asserts on exactly that: 58 checks, including *"idle polling caused ZERO
writes"*, *"20 redundant writes → 0 actual writes"*, and *"ZERO writes in 60s of idle"*.

## Hardware quirks this encodes

Two are worth knowing about if you are porting to another model, both measured on-device:

- **Profile permutation.** The `linuwu_sense` driver hardcodes WMI thermal-profile opcodes for
  the older PHN16-71. On the PHN16S-71 the firmware permutes them, so writing a
  `platform_profile` string lands the EC on a *different* profile. The read-back is honest —
  only the write side is scrambled. HELIOS compensates with a write quirk plus
  verify-after-write, and auto-detects and disables its own compensation if the kernel-side
  remap is present, so the two never double-correct.
- **Keyboard lighting.** This unit ignores the `per_zone_mode` path entirely: writes succeed,
  LEDs don't change. Static mode and effects both have to go through `four_zone_mode`.

## Architecture

```
helios-window.py   your user, no root    GTK3 + WebKit2 window
        │  http://127.0.0.1:8777
        ▼
server.py          root daemon           the only thing that touches sysfs
        │
        ▼
/sys/module/linuwu_sense/...             via the linuwu_sense kernel module
```

Roughly 1,000 lines of dependency-free Python for the daemon (stdlib `http.server` only), a
static frontend with no build step, and a 66-line window that is just a WebKit view.

**Security note:** the daemon runs as root because writing thermal and fan sysfs requires it. It
binds to `127.0.0.1` only and serves no remote interface. Read `server.py` before you install
something that runs as root on your machine — it is deliberately short enough to read.

### API

| Route | Purpose |
|---|---|
| `/api/status` | full state, read-only |
| `/api/monitor` | per-core CPU, memory, temperatures |
| `/api/stats` | write counters — how the no-write-loop property is verified |
| `/api/profile` | thermal profile |
| `/api/fan` | manual fan speeds |
| `/api/curve` | fan-curve controller |
| `/api/powermode` | composite power modes |
| `/api/rgb`, `/api/zones` | keyboard lighting |
| `/api/battery`, `/api/fullcharge` | battery telemetry and charge limit |

## Requirements

- An Acer Predator laptop, and the [Linuwu-Sense](https://github.com/0x7375646F/Linuwu-Sense)
  kernel module installed and loaded
- Python 3.10+ (stdlib only — no pip install)
- `gir1.2-webkit2-4.0`, `gir1.2-gtk-3.0`, `python3-gi` for the native window

The `profile_remap` kernel-side fix referenced in the daemon requires a patched `linuwu_sense`;
that patch is not in this repo yet. Without it HELIOS applies the equivalent correction in
userspace, which is the default path.

## Install

```bash
sudo ./install-helios.sh
```

Installs to `/opt/helios`, registers `helios.service`, and adds a desktop entry. The installer
disables the DAMX daemon if present — it leaves it installed, just inert.

## Test

```bash
python3 stress-test.py
```

58 checks against a running daemon: profile round-trips, a 100-switch storm, 200 concurrent
requests, nine malformed payloads, out-of-range clamping, a 60-second idle-write audit, and the
fan-curve write-bound assertions.

## Status and scope

This is a tool for one laptop model that grew from a personal fix. It is published because the
architecture — making a bug class impossible instead of patching an instance — is worth reading
even if you own different hardware. Ports to other Predator models are welcome; the quirks above
are the parts that will differ.

The UI backdrop images are not included in this repository.

## License

MIT — see [LICENSE](LICENSE). The `linuwu_sense` kernel module is a separate GPL-2.0 project;
HELIOS talks to it through sysfs and is not derived from it.
