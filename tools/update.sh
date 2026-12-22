#!/bin/bash
set -e
APP_DIR="${1:-$HOME/printwatch}"; CAM_DIR="${2:-$HOME/camview}"
# Full PrintView update. It restarts PrintView, which runs the bed relay: only run it when nothing is printing.
echo "== Downloading the latest PrintView"
T=$(mktemp -d); cd "$T"
curl -fsSL https://github.com/claude-cowork-unofficial/printview/archive/refs/heads/main.tar.gz | tar xz
S="$T/printview-main"
echo "== Copying files"
for f in "$S"/app/*.py; do b=$(basename "$f"); [ "$b" = printer.py ] && continue; cp "$f" "$APP_DIR/app/$b"; done
cp -r "$S"/app/static "$APP_DIR/app/" 2>/dev/null || true
cp "$S"/camview/camview.py "$S"/camview/page.html "$S"/camview/second-slice.html "$S"/camview/slicer_bridge.js "$S"/camview/slicer_early.js "$CAM_DIR/"
mkdir -p "$HOME/pvadmin" && cp "$S"/pvadmin/*.py "$HOME/pvadmin/"
mkdir -p "$HOME/pislice" && cp "$S"/pislice/pislice.js "$S"/pislice/compose.yml "$HOME/pislice/"
grep -q 'c 81:' "$APP_DIR/docker-compose.yml" || sed -i 's|      - "c 188:\* rmw".*|&\n      - "c 81:* rmw"              # video* (USB webcam)|' "$APP_DIR/docker-compose.yml"
grep -q 'c 116:' "$APP_DIR/docker-compose.yml" || sed -i 's|      - "c 81:\* rmw".*|&\n      - "c 116:* rmw"             # sound devices (USB webcam mic)|' "$APP_DIR/docker-compose.yml"
rm -rf "$T"
echo "== Rebuilding and restarting PrintView (a minute or two)"
cd "$APP_DIR" && docker compose up -d --build 2>&1 | grep -v "^ *=>" || true
echo "== Starting the Pi slicer"
(cd "$HOME/pislice" && docker compose up -d 2>&1 && docker compose restart 2>&1) || true
echo "== Restarting the web link"
cd "$CAM_DIR" && docker compose restart 2>&1 || true
echo "== Checking that the new code is really running"
WANT=$(grep -o 'VERSION = "[^"]*"' "$APP_DIR/app/printer_fixes.py" | cut -d'"' -f2); OK=""
for i in $(seq 1 30); do
  if docker logs --since 10m printwatch 2>&1 | grep -q "printer command fixes applied ($WANT)"; then OK=1; break; fi
  sleep 2
done
if [ -n "$OK" ]; then echo "== ALL DONE: version $WANT is running"; else echo "== PROBLEM: the new version is NOT running. Send Claude a picture of this:"; docker logs --tail 25 printwatch 2>&1; fi
