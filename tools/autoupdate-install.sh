#!/bin/bash
# Turns on automatic updates (tools/autoupdate.sh). Run it as your normal user, not with sudo.
# Safe while printing: the first update waits for the print too.   Turn off: sudo systemctl disable --now printview-update
set -e
[ "$(id -u)" != 0 ] || { echo "Run it without sudo"; exit 1; }
REF="${1:-main}"
mkdir -p "$HOME/.printview"
curl -fsSL "https://raw.githubusercontent.com/claude-cowork-unofficial/printview/$REF/tools/autoupdate.sh" -o "$HOME/.printview/autoupdate.sh.t"
bash -n "$HOME/.printview/autoupdate.sh.t"
chmod +x "$HOME/.printview/autoupdate.sh.t"; mv "$HOME/.printview/autoupdate.sh.t" "$HOME/.printview/autoupdate.sh"
sudo tee /etc/systemd/system/printview-update.service >/dev/null <<U
[Unit]
Description=PrintView automatic updates
After=network-online.target docker.service
Wants=network-online.target

[Service]
User=$(id -un)
ExecStart=$HOME/.printview/autoupdate.sh
Restart=always
RestartSec=30
Nice=5

[Install]
WantedBy=multi-user.target
U
sudo systemctl daemon-reload
sudo systemctl enable printview-update >/dev/null 2>&1
sudo systemctl restart printview-update
sleep 15
echo
if systemctl is-active -q printview-update; then tail -n 3 "$HOME/.printview/update.log" 2>/dev/null || true; echo "AUTO UPDATE IS ON"
else journalctl -u printview-update -n 8 -o cat --no-pager; echo "PROBLEM: automatic updates did not start. Send Claude a picture of this"; fi
