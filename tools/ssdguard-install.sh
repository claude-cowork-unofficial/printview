#!/bin/bash
# Installs the SSD guard (tools/ssdguard.py). Safe while printing: nothing restarts now.
# Remove it with:  sudo systemctl disable --now ssdguard
set -e
[ "$(id -u)" = 0 ] || { echo "Run it with sudo"; exit 1; }
REF="${1:-main}"
curl -fsSL "https://raw.githubusercontent.com/claude-cowork-unofficial/printview/$REF/tools/ssdguard.py" -o /usr/local/bin/ssdguard.py.new
python3 -m py_compile /usr/local/bin/ssdguard.py.new
mv /usr/local/bin/ssdguard.py.new /usr/local/bin/ssdguard.py
cat > /etc/systemd/system/ssdguard.service <<'U'
[Unit]
Description=Restart the Pi when the drive it runs from stops answering

[Service]
ExecStart=/usr/bin/python3 -u /usr/local/bin/ssdguard.py
Restart=always
RestartSec=10
OOMScoreAdjust=-1000
LimitMEMLOCK=infinity

[Install]
WantedBy=multi-user.target
U
systemctl daemon-reload
systemctl enable ssdguard >/dev/null 2>&1
systemctl restart ssdguard
sleep 20
if systemctl is-active -q ssdguard; then echo; journalctl -u ssdguard -n 1 -o cat --no-pager; echo "SSD GUARD IS ON"; else journalctl -u ssdguard -n 8 -o cat --no-pager; echo "PROBLEM: the guard did not start. Send Claude a picture of this"; fi
