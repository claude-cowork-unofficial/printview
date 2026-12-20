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
# printer.py on the Pi has local changes that are not on GitHub, so it used to be skipped completely,
# which meant printer fixes never arrived. Now GitHub's changes are merged into the Pi's copy
# (3-way merge from the last shared version); the Pi's copy is backed up and kept if anything conflicts.
P="$APP_DIR/app/printer.py"
cp "$P" "$P.bak-$(date +%Y%m%d-%H%M%S)"
curl -fsSL https://raw.githubusercontent.com/claude-cowork-unofficial/printview/44d9c57/app/printer.py -o "$T/printer.base.py"
cp "$P" "$T/printer.mine.py"
if git merge-file -q "$T/printer.mine.py" "$T/printer.base.py" "$S/app/printer.py" && python3 -m py_compile "$T/printer.mine.py"; then
  cp "$T/printer.mine.py" "$P"; echo "== printer.py updated (your Pi changes kept)"
else
  echo "== printer.py NOT updated: GitHub changes clash with this Pi's own changes. Old copy kept, send this screen to Claude."
fi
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
echo "== ALL DONE"
