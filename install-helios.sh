#!/usr/bin/env bash
# Install HELIOS: root daemon (sysfs writes) + user-facing native window.
#
# Replaces the DAMX daemon+GUI, which has open upstream bug #106: while its
# window is open it rewrites platform_profile ~1x/sec in a loop, so any profile
# you pick snaps back. Measured here at 16 writes/20s.
#
# HELIOS cannot do that by construction:
#   - /api/status is read-only; the frontend's render() never posts
#   - writes only originate from a user gesture
#   - the daemon drops any write whose value already matches (idempotence guard)
#   - every write is counted -> /api/stats, which the stress test asserts on
set -o pipefail
[ "$EUID" -eq 0 ] || { echo "run with sudo"; exit 1; }

SRC="$(cd "$(dirname "$0")" && pwd)"
DEST=/opt/helios

echo "[1/5] Stopping the buggy DAMX stack (leaving it installed, just inert)"
systemctl disable --now damx-daemon.service 2>/dev/null
pkill -9 -x DivAcerManagerMax 2>/dev/null
rm -f /usr/share/applications/damx.desktop
echo "    damx-daemon: $(systemctl is-active damx-daemon 2>/dev/null || echo inactive)"

echo "[2/5] Installing HELIOS -> $DEST"
mkdir -p "$DEST"
cp -r "$SRC/server.py" "$SRC/helios-window.py" "$SRC/static" "$DEST/"
chmod +x "$DEST/server.py" "$DEST/helios-window.py"

echo "[3/5] Root daemon (only thing allowed to touch sysfs)"
cat > /etc/systemd/system/helios.service <<EOF
[Unit]
Description=HELIOS control daemon (Acer Predator PHN16S-71)
After=multi-user.target

[Service]
Type=simple
ExecStart=/usr/bin/python3 ${DEST}/server.py
Restart=on-failure
RestartSec=3
User=root
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable helios.service >/dev/null 2>&1
systemctl restart helios.service
sleep 2

if systemctl is-active --quiet helios; then
    echo "    daemon: RUNNING on 127.0.0.1:8777"
else
    echo "    !! daemon failed:"
    journalctl -u helios -n 10 --no-pager | tail -6 | sed 's/^/       /'
    exit 1
fi

echo "[4/5] Launcher"
cat > /usr/local/bin/helios <<EOF
#!/usr/bin/env bash
exec /usr/bin/python3 ${DEST}/helios-window.py "\$@"
EOF
chmod +x /usr/local/bin/helios

cat > /usr/share/applications/helios.desktop <<EOF
[Desktop Entry]
Name=HELIOS
Comment=Predator PHN16S-71 control — fans, thermal profiles, RGB
Exec=/usr/bin/python3 ${DEST}/helios-window.py
Icon=${DEST}/static/crest.png
Terminal=false
Type=Application
Categories=System;Settings;
Keywords=acer;predator;fan;rgb;thermal;
EOF

echo "[5/5] Smoke test"
S=$(curl -fsS http://127.0.0.1:8777/api/status 2>/dev/null)
if [ -n "$S" ]; then
    echo "$S" | /usr/bin/python3 -c "
import sys,json
d=json.load(sys.stdin)
print('    profile :', d['profile'])
print('    fans    :', d['fan_rpm'])
print('    cpu     :', d['cpu_temp'], 'C')
print('    gpu     :', d['gpu'])
print('    driver  :', d['driver'])
"
else
    echo "    !! API not responding"; exit 1
fi

echo
echo "=============================================================="
echo "HELIOS installed."
echo "  Launch:  helios          (or 'HELIOS' in your app menu)"
echo "  Daemon:  systemctl status helios"
echo "  CLI:     predator status"
echo "=============================================================="
