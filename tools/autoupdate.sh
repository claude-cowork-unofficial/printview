#!/bin/bash
# Keeps PrintView up to date by itself: looks at GitHub every minute and installs what's new.
# - Never while the printer is printing or heating (a restart cuts the bed relay for a while): it waits.
# - Changes that don't concern the Pi (the phone app, the README) don't restart anything.
# - If the new version doesn't come up, the old one is put back and that version is never tried again.
# Installed by tools/autoupdate-install.sh. What it did: ~/.printview/update.log
REPO=claude-cowork-unofficial/printview
EVERY="${PV_EVERY:-60}"
ST="$HOME/.printview"; LOG="$ST/update.log"
if [ -f "$HOME/printwatch/docker-compose.yml" ]; then APP="$HOME/printwatch"; CAM="$HOME/camview"; SL="$HOME/pislice"
else APP="$HOME/printview"; CAM="$APP/camview"; SL="$APP/pislice"; fi
ADM="$HOME/pvadmin"; NEW="$ST/new"; OLD="$ST/old"
mkdir -p "$ST"
PORT=$(sed -n 's/^PORT=//p' "$APP/.env" 2>/dev/null | tail -1 | tr -d "\"'\r "); PORT="${PORT:-8080}"
say() { echo "$*"; echo "$(date '+%F %T') $*" >> "$LOG"; tail -n 400 "$LOG" > "$LOG.t" && mv "$LOG.t" "$LOG"; }

# the newest commit, straight from git's own address (no login, no hourly limit)
newest() {
  curl -fsS -m 20 "https://github.com/$REPO.git/info/refs?service=git-upload-pack" 2>/dev/null \
    | tr -d '\0' | grep -a ' refs/heads/main$' | head -1 | grep -aoE '[0-9a-f]{40} refs' | cut -c1-40
}

# everything that runs on the Pi, as one number
print_of() { (cd "$1" && find app camview pislice pvadmin Dockerfile requirements.txt docker-compose.yml install.sh tools/update.sh \
  -type f ! -name '*.pyc' -print0 2>/dev/null | sort -z | xargs -0 sha256sum | sha256sum | cut -c1-64); }

fetch() {
  rm -rf "$NEW" "$NEW.t"; mkdir -p "$NEW.t"
  curl -fsSL -m 300 "https://codeload.github.com/$REPO/tar.gz/$1" | tar xz -C "$NEW.t" --strip-components=1 || return 1
  [ -f "$NEW.t/tools/update.sh" ] && [ -f "$NEW.t/app/main.py" ] && mv "$NEW.t" "$NEW"
}

# prints why it has to wait, nothing if it may go
wait_for() {
  local r
  [ -e "$CAM/data/exercising" ] && { echo "the axis exercise is running"; return; }
  curl -fs -m 5 http://127.0.0.1:8099/ping 2>/dev/null | grep -q '"busy":true' && { echo "the Pi is slicing"; return; }
  r=$(curl -fs -m 8 "http://127.0.0.1:$PORT/api/idle" 2>/dev/null)
  if [ -z "$r" ] && curl -fs -m 8 "http://127.0.0.1:$PORT/api/ping" >/dev/null 2>&1; then
    # a version from before /api/idle: ask for the whole status instead
    rm -f "$ST/down"
    curl -fs -m 8 "http://127.0.0.1:$PORT/api/status" 2>/dev/null | python3 -c '
import json, sys
try: p = json.load(sys.stdin)["printer"]
except Exception: sys.exit(print("can\x27t tell if the printer is printing"))
if p.get("busy") or p.get("state") not in ("IDLE", "FINISH", "FAILED"): print("a print is running")
elif p.get("connected") and ((p.get("bed_target") or 0) > 0 or (p.get("nozzle_target") or 0) > 0): print("the printer is heating")'
    return
  fi
  if [ -z "$r" ]; then
    # PrintView is down. A new version may be the cure, but give it ten minutes to come back first
    [ -e "$ST/down" ] || touch "$ST/down"
    [ -n "$(find "$ST/down" -mmin +10)" ] || echo "PrintView isn't answering"
    return
  fi
  rm -f "$ST/down"
  echo "$r" | grep -q '"idle": *true' || echo "$r" | sed 's/.*"why": *"\([^"]*\)".*/\1/'
}

save_old() {
  rm -rf "$OLD"; mkdir -p "$OLD"
  if [ -d "$APP/.git" ]; then git -C "$APP" rev-parse HEAD > "$OLD/sha"; return; fi
  cp -a "$APP/app" "$OLD/app" && cp -a "$APP/docker-compose.yml" "$OLD/" || return 1
  mkdir "$OLD/cam" "$OLD/sl" "$OLD/adm"
  find "$CAM" -maxdepth 1 -type f -exec cp -a {} "$OLD/cam/" \;
  find "$SL" -maxdepth 1 -type f -exec cp -a {} "$OLD/sl/" \; 2>/dev/null
  cp -a "$ADM"/*.py "$OLD/adm/" 2>/dev/null
  return 0
}

put_back() {
  if [ -f "$OLD/sha" ]; then
    (cd "$APP" && git checkout -q -B main "$(cat "$OLD/sha")" && ./install.sh --update < /dev/null); return
  fi
  cp -a "$OLD/app/." "$APP/app/"; cp -a "$OLD/docker-compose.yml" "$APP/"
  cp -a "$OLD/cam/." "$CAM/"; cp -a "$OLD/sl/." "$SL/" 2>/dev/null; cp -a "$OLD/adm/." "$ADM/" 2>/dev/null
  (cd "$APP" && docker compose up -d --build) 2>&1 | tail -5
  (cd "$CAM" && docker compose up -d --force-recreate) 2>&1 | tail -3
  (cd "$SL" && docker compose up -d --force-recreate) 2>&1 | tail -3
}

# both have to answer, or the update didn't work
healthy() {
  local i
  for i in $(seq 1 45); do
    curl -fs -m 4 "http://127.0.0.1:$PORT/api/ping" >/dev/null 2>&1 \
      && { [ ! -f "$CAM/.env" ] || curl -fs -m 4 -o /dev/null http://127.0.0.1:8090/robots.txt; } && return 0
    sleep 2
  done
  return 1
}

WAITING=""
check() {
  local sha why out rc
  sha=$(newest); [ -n "$sha" ] || return 0                                  # no internet: next minute
  [ "$sha" = "$(cat "$ST/sha" 2>/dev/null)" ] && return 0
  [ "$sha" = "$(cat "$ST/bad" 2>/dev/null)" ] && return 0
  if [ "$sha" != "$(cat "$NEW.sha" 2>/dev/null)" ] || [ ! -d "$NEW" ]; then
    fetch "$sha" || { rm -rf "$NEW.t"; return 0; }
    echo "$sha" > "$NEW.sha"
  fi
  if [ "$(print_of "$NEW")" = "$(cat "$ST/print" 2>/dev/null)" ]; then
    echo "$sha" > "$ST/sha"; say "${sha:0:7}: nothing in it for the Pi"; return 0
  fi
  why=$(wait_for)
  if [ -n "$why" ]; then
    [ "$why" = "$WAITING" ] || say "${sha:0:7} is ready, waiting: $why"
    WAITING="$why"; return 0
  fi
  WAITING=""
  say "installing ${sha:0:7}"
  save_old || { say "couldn't keep a copy of the old version (disk full?), not updating"; sleep 600; return 0; }
  out=$(bash "$NEW/tools/update.sh" 2>&1); rc=$?
  echo "$out" > "$ST/last.txt"
  if [ $rc = 0 ] && ! echo "$out" | grep -q "PROBLEM" && healthy; then
    echo "$sha" > "$ST/sha"; print_of "$NEW" > "$ST/print"
    say "${sha:0:7} is running"
    pkill -u "$(id -u)" -f "pvadmin/pvadmin.py" 2>/dev/null                 # systemd starts it again with the new files
  else
    say "${sha:0:7} didn't come up, putting the old version back"
    put_back >> "$ST/last.txt" 2>&1
    echo "$sha" > "$ST/bad"
    healthy && say "the old version is running again" || say "PROBLEM: PrintView is not answering"
  fi
  # this script may have changed as well
  if ! cmp -s "$NEW/tools/autoupdate.sh" "$0" && bash -n "$NEW/tools/autoupdate.sh" && [ ! -e "$ST/bad" -o "$(cat "$ST/bad" 2>/dev/null)" != "$sha" ]; then
    cp "$NEW/tools/autoupdate.sh" "$0.t" && chmod +x "$0.t" && mv "$0.t" "$0" && exec "$0"
  fi
}

[ "${1:-}" = once ] && { check; exit; }
while true; do check; sleep "$EVERY"; done
