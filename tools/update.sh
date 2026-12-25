#!/bin/bash
set -e
# Two layouts: ~/printview is a git clone (made with the README), ~/printwatch + ~/camview is the older one.
if [ -n "$1" ]; then APP_DIR="$1"; CAM_DIR="${2:-$1/camview}"
elif [ -f "$HOME/printwatch/docker-compose.yml" ]; then APP_DIR="$HOME/printwatch"; CAM_DIR="$HOME/camview"
else APP_DIR="$HOME/printview"; CAM_DIR="$APP_DIR/camview"; fi
[ -f "$APP_DIR/docker-compose.yml" ] || { echo "No PrintView found in $APP_DIR. Install it first: https://github.com/claude-cowork-unofficial/printview"; exit 1; }
# Full PrintView update. It restarts PrintView, which runs the bed relay: only run it when nothing is printing.
if [ -d "$APP_DIR/.git" ]; then
  echo "== Downloading the latest PrintView"
  cd "$APP_DIR"
  git remote set-url origin https://github.com/claude-cowork-unofficial/printview.git
  if [ -n "$(git status --porcelain --untracked-files=no)" ]; then
    echo "== You changed some of PrintView's own files. They are put aside (git stash) so the update can go in."
    git -c user.name=printview -c user.email=printview@localhost stash
  fi
  git fetch -q origin main && git checkout -q -B main origin/main
  exec ./install.sh --update < /dev/null
fi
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
grep -q '/etc/localtime' "$APP_DIR/docker-compose.yml" || sed -i 's|^      - ./data:/data.*|&\n      - /etc/localtime:/etc/localtime:ro   # the Pi'"'"'s time zone|' "$APP_DIR/docker-compose.yml"
grep -q '^OFFLINE_MSG=' "$APP_DIR/.env" || printf '\nOFFLINE_MSG=Parents removed power cord\n' >> "$APP_DIR/.env"      # the message this layout always had; change it in Settings
rm -rf "$T"
echo "== Rebuilding and restarting PrintView (a minute or two)"
cd "$APP_DIR" && docker compose up -d --build 2>&1 | grep -v "^ *=>" || true
echo "== Starting the Pi slicer"
(cd "$HOME/pislice" && docker compose up -d 2>&1 && docker compose restart 2>&1) || true
echo "== Restarting the web link (locked down)"
cd "$CAM_DIR"
# The web link's container gets no powers it doesn't need: read-only system, no privileges, capped memory and
# processes. Written as an override next to the Pi's own compose file, and undone if the link doesn't come up.
OV=compose.override.yml; [ -f compose.yml ] || [ -f compose.yaml ] || OV=docker-compose.override.yml
link_ok() {
  for i in $(seq 1 20); do
    [ "$(curl -s -o /dev/null -m 5 -w '%{http_code}' http://127.0.0.1:8090/robots.txt)" = 200 ] && return 0
    sleep 2
  done
  return 1
}
NAME=$(docker compose config --services 2>/dev/null | head -1)
[ -f "$OV" ] && ! grep -q "PrintView lockdown" "$OV" && NAME=""      # someone else's override: leave it alone
if [ -n "$NAME" ]; then
  printf '# PrintView lockdown (made by tools/update.sh)\nservices:\n  %s:\n    read_only: true\n    tmpfs: ["/tmp"]\n    cap_drop: [ALL]\n    cap_add: [DAC_OVERRIDE]\n    security_opt: ["no-new-privileges:true"]\n    pids_limit: 400\n    mem_limit: 768m\n' "$NAME" > "$OV"
fi
docker compose pull -q 2>&1 || true
docker compose up -d --force-recreate 2>&1 || true
if link_ok; then echo "== Web link is up"
elif [ -n "$NAME" ]; then
  echo "== The locked-down web link didn't start, going back to the plain one"; docker logs --tail 15 camview 2>&1 || true
  rm -f "$OV"; docker compose up -d --force-recreate 2>&1 || true
  link_ok && echo "== Web link is up (without the lockdown)" || echo "== PROBLEM: the web link is not answering"
else echo "== PROBLEM: the web link is not answering"; fi
# This layout starts with the jump scares on (set once, after that the switch on the Owner page decides)
if [ ! -e "$HOME/.printview/scare_set" ]; then
  curl -fsS -m 5 -o /dev/null -X POST -H 'Content-Type: application/json' -H 'X-PW: 1' -d '{"on":true}' http://127.0.0.1:8091/admin/scare 2>/dev/null \
    && mkdir -p "$HOME/.printview" && touch "$HOME/.printview/scare_set" || true
fi
docker logs --since 3m camview 2>&1 | grep "WEAK CODE" | sort -u || true
echo "== Checking that the new code is really running"
WANT=$(grep -o 'VERSION = "[^"]*"' "$APP_DIR/app/printer_fixes.py" | cut -d'"' -f2); OK=""
PORT=$(sed -n 's/^PORT=//p' "$APP_DIR/.env" | tail -1 | tr -d "\"'\r "); PORT="${PORT:-8080}"
for i in $(seq 1 30); do
  if curl -fs -m 4 "http://127.0.0.1:$PORT/api/ping" | grep -q "\"version\": *\"$WANT\""; then OK=1; break; fi
  sleep 2
done
if [ -n "$OK" ]; then echo "== ALL DONE: version $WANT is running"; else echo "== PROBLEM: the new version is NOT running. Send Claude a picture of this:"; docker logs --tail 25 printwatch 2>&1; fi
