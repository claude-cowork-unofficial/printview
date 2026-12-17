#!/bin/bash
# Slice on Pi install. Only touches the website (camview) and the new pislice container.
# It does NOT restart or rebuild PrintView, so a running print and the bed relay are left alone.
set -e
CAM_DIR="$HOME/camview"; PS_DIR="$HOME/pislice"
[ -f "$CAM_DIR/camview.py" ] || { echo "No $CAM_DIR/camview.py found"; exit 1; }
echo "== Downloading"
T=$(mktemp -d); cd "$T"
curl -fsSL https://github.com/claude-cowork-unofficial/printview/archive/refs/heads/main.tar.gz | tar xz
S="$T/printview-main"
echo "== Copying files"
cp "$S"/camview/camview.py "$S"/camview/slicer_bridge.js "$S"/camview/slicer_early.js "$CAM_DIR/"
mkdir -p "$PS_DIR" && cp "$S"/pislice/pislice.js "$S"/pislice/compose.yml "$PS_DIR/"
rm -rf "$T"
echo "== Starting the Pi slicer (low priority, memory capped)"
cd "$PS_DIR" && docker compose up -d && docker compose restart
echo "== Restarting the website only"
cd "$CAM_DIR" && docker compose restart
sleep 3
curl -s 127.0.0.1:8099/ping && echo && echo "== ALL DONE"
