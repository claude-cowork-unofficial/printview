#!/usr/bin/env bash
# PrintView installer for a Raspberry Pi 5 (Raspberry Pi OS 64-bit).
# Run it from the printview folder:   ./install.sh
# Safe to run again: it keeps your settings and only fills in what's missing.
# ./install.sh --update  asks nothing (tools/update.sh uses it).
set -euo pipefail
cd "$(dirname "$0")"
HERE="$(pwd)"; UPDATE=""; [[ "${1:-}" == "--update" ]] && UPDATE=1

say()  { printf '\n\033[1;33m==>\033[0m %s\n' "$*"; }
ok()   { printf '    \033[1;32mOK\033[0m %s\n' "$*"; }
warn() { printf '    \033[1;31m!!\033[0m %s\n' "$*"; }
fail() { printf '\n\033[1;31mSTOPPED:\033[0m %s\n' "$*"; exit 1; }

# ---------------------------------------------------------------- 1. checks
[[ "$(uname -m)" == "aarch64" ]] || fail "This needs the 64-bit Raspberry Pi OS (yours reports $(uname -m)). Re-flash the card with 'Raspberry Pi OS (64-bit)'."

if ! command -v docker >/dev/null; then
  say "Docker isn't installed yet. Installing it now (takes a few minutes)..."
  curl -fsSL https://get.docker.com | sudo sh
  sudo usermod -aG docker "$USER"
  say "Docker installed. Reboot once so it takes effect:"
  echo "      sudo reboot"
  echo "    After the Pi is back, open a terminal and run the same thing again:"
  echo "      cd $HERE && ./install.sh"
  exit 0
fi
docker compose version >/dev/null 2>&1 || fail "The 'docker compose' part is missing. Run: curl -fsSL https://get.docker.com | sudo sh   then run ./install.sh again."
docker info >/dev/null 2>&1 || fail "Docker is installed but you can't use it yet. Reboot (sudo reboot), then run ./install.sh again."
ok "Docker is ready"

# ---------------------------------------------------------------- 2. printer details
# ask <prompt> <pattern> <what to say when it doesn't match>: asks again until the answer fits
ask() {
  local v
  while true; do
    read -rp "    $1" v || fail "No answer. Run ./install.sh again."
    v=$(printf '%s' "$v" | tr -d '[:space:]')
    if [[ "$v" =~ $2 ]]; then REPLY="$v"; return; fi
    warn "$3"
  done
}
if [[ ! -f .env ]]; then
  say "Printer details. On the P1S screen: Settings > WLAN / Network"
  echo "    (LAN Only Mode and Developer Mode must be ON. The access code and IP are on that same page."
  echo "     The serial number is on the sticker on the back of the printer, or in Bambu Studio > Device.)"
  ask "Printer IP address (like 192.168.1.50): " '^[0-9]{1,3}(\.[0-9]{1,3}){3}$' "That isn't an IP address. It is four numbers with dots, like 192.168.1.50"; IP="$REPLY"
  ask "Printer serial number (15 letters and numbers): " '^[A-Za-z0-9]{15}$' "That isn't 15 letters and numbers. Check the sticker on the back."; SERIAL="${REPLY^^}"
  ask "Access code (8 characters): " '^[A-Za-z0-9]{8}$' "The access code is exactly 8 letters and numbers."; CODE="$REPLY"
  ask "PIN to lock the phone web app (press Enter for none): " '^[A-Za-z0-9]*$' "Use only letters and numbers."; PIN="$REPLY"
  ask "ntfy address for phone alerts (press Enter to skip, see README): " '^(https?://[A-Za-z0-9._:/-]+)?$' "It looks like https://ntfy.sh/your-topic"; NTFY="$REPLY"
  ( umask 077; cat > .env <<EOF
PRINTER_IP=${IP}
PRINTER_SERIAL=${SERIAL}
ACCESS_CODE=${CODE}
APP_PIN=${PIN}
PORT=8080
NTFY_URL=${NTFY}
# Only for the optional Arduino bed relay (see the arduino folder). Leave off if you don't have one.
BED_CONTROL=off
EOF
  )
  ok "Saved to .env (to change something later: nano .env, then ./install.sh)"
fi
envget() { sed -n "s/^$1=//p" .env | tail -1 | tr -d "\"'\r"; }
PRINTER_IP=$(envget PRINTER_IP); PORT=$(envget PORT); PORT="${PORT:-8080}"

say "Checking the printer at ${PRINTER_IP}..."
bad=0
for port in 8883 6000 990; do
  if timeout 4 bash -c "</dev/tcp/${PRINTER_IP}/${port}" 2>/dev/null; then ok "port ${port} answers"; else warn "port ${port} doesn't answer"; bad=1; fi
done
[[ $bad == 0 ]] || warn "Check: printer on, LAN Only Mode on, Developer Mode on, and the IP is right. Continuing anyway."

# ---------------------------------------------------------------- 3. build + start
mkdir -p data
say "Building and starting PrintView. The first time takes 5 to 15 minutes, later runs are quick..."
docker compose up -d --build
PI_IP=$(hostname -I | awk '{print $1}')
UP=""
for _ in $(seq 1 45); do curl -fs -m 3 "http://127.0.0.1:${PORT}/api/ping" >/dev/null 2>&1 && { UP=1; break; }; sleep 2; done
[[ -n "$UP" ]] || { docker logs --tail 25 printwatch 2>&1 || true; fail "PrintView didn't start. The lines above say why. Fix it (settings: nano .env), then run ./install.sh again."; }
ok "PrintView is running: http://${PI_IP}:${PORT}  (open it on a phone or computer on the same Wi-Fi)"

# ---------------------------------------------------------------- 4. Pi fan helper (runs outside Docker)
if [[ -z "$UPDATE" && -d /sys/devices/platform/cooling_fan ]]; then
  say "Installing the Pi fan helper (lets the Printer tab change the Pi's fan)..."
  sudo tee /etc/systemd/system/pvfan.service >/dev/null <<UNIT
[Unit]
Description=PrintView Pi fan helper
After=multi-user.target

[Service]
ExecStart=/usr/bin/python3 ${HERE}/pvadmin/pvfan.py ${HERE}/data
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
UNIT
  sudo systemctl daemon-reload && sudo systemctl enable --now pvfan && sudo systemctl restart pvfan && ok "Pi fan helper running"
fi

# ---------------------------------------------------------------- 5. optional public web link
# (re)starts the website and its helper that slices for phones, always with the newest files
start_web() {
  mkdir -p camview/data
  ( cd camview && docker compose up -d --force-recreate )
  ( cd pislice && docker compose up -d --force-recreate ) || warn "The slicing helper didn't start. The website works without it."
  local i
  for i in $(seq 1 30); do
    [[ "$(curl -s -o /dev/null -m 5 -w '%{http_code}' http://127.0.0.1:8090/robots.txt || true)" == 200 ]] && return 0
    sleep 2
  done
  docker logs --tail 25 camview 2>&1 || true
  fail "The website didn't start. The lines above say why."
}
if [[ -f camview/.env ]]; then WANT=y
elif [[ -n "$UPDATE" ]]; then WANT=n
else
  say "Optional: a public web link (watch and control from anywhere, protected by your own codes)"
  read -rp "    Set it up now? (y/N): " WANT || WANT=n
fi
if [[ "${WANT,,}" == y* ]]; then
  if [[ ! -f camview/.env ]]; then
    echo "    Pick two codes, 8 or more letters and numbers. The general code controls the printer;"
    echo "    the master code also opens the Owner page. Don't use words people can guess."
    ask "General code: " '^[A-Za-z0-9]{8,64}$' "Use 8 or more letters and numbers, no spaces."; GC="$REPLY"
    while true; do
      ask "Master code (different from the general code): " '^[A-Za-z0-9]{8,64}$' "Use 8 or more letters and numbers, no spaces."; MC="$REPLY"
      [[ "$MC" != "$GC" ]] && break
      warn "It has to be different from the general code."
    done
    ( umask 077; printf 'ACCESS_CODE=%s\nMASTER_CODE=%s\n' "$GC" "$MC" > camview/.env )
    ok "Codes saved to camview/.env"
  fi
  start_web
  ok "The website is running on the Pi"
fi
if [[ "${WANT,,}" == y* && -z "$UPDATE" ]]; then
  LINKPATH=$(docker logs camview 2>&1 | grep -o 'link path: .*' | tail -1 | sed 's/link path: //' || true)
  if ! command -v tailscale >/dev/null; then
    say "Installing Tailscale (it carries the public link, free for personal use)..."
    curl -fsSL https://tailscale.com/install.sh | sh
  fi
  if ! tailscale status >/dev/null 2>&1; then
    say "Sign in to Tailscale: open the link that appears below on any device and log in."
    sudo tailscale up
  fi
  say "Turning on the public link (if a page asks you to enable HTTPS / Funnel, approve it, then run ./install.sh again)..."
  sudo tailscale funnel --bg --https=10000 http://127.0.0.1:8090 || fail "Funnel wasn't allowed yet. Approve it in the page Tailscale showed, then run ./install.sh again."
  HOST=$(tailscale status --json | python3 -c 'import sys,json; print(json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))')
  ok "Public link:  https://${HOST}:10000${LINKPATH}"
  echo "    Anyone with this link can watch. Controls need your general or master code."
fi

# ---------------------------------------------------------------- 6. PrintView Admin, if it was installed before
if [[ -d "$HOME/pvadmin" ]]; then cp pvadmin/*.py "$HOME/pvadmin/" && ok "PrintView Admin updated"; fi

say "All done."
PI_IP=$(hostname -I | awk '{print $1}')
echo "    Android app: on your phone, download and install"
echo "      https://github.com/claude-cowork-unofficial/printview/raw/main/PrintView.apk"
echo "    then open it,"
echo "    and it finds your Pi by itself. Do this on your home Wi-Fi so the phone pairs."
echo "    Logs:     cd $HERE && docker compose logs -f"
echo "    Restart:  cd $HERE && docker compose restart"
echo "    Update:   $HERE/tools/update.sh   (only when nothing is printing)"
