#!/bin/bash
# Why did the bed or PrintView stop? Only reads logs, changes nothing. Shows the last 12 hours.
APP="$HOME/printwatch"; [ -d "$APP/data" ] || APP="$HOME/printview"
echo "WHY v3"
echo "NOW            $(date '+%b %d %H:%M:%S')"
echo "PI STARTED     $(date -d "$(uptime -s)" '+%b %d %H:%M:%S')"
for c in printwatch camview; do
  s=$(docker inspect -f '{{.State.StartedAt}}' $c 2>/dev/null) && echo "$(printf '%-14s' "$c") started $(date -d "$s" '+%b %d %H:%M:%S'), crashed and restarted $(docker inspect -f '{{.RestartCount}}' $c) times"
done
echo "POWER          $(vcgencmd get_throttled 2>/dev/null || echo unknown) (0x0 is good)"
echo "--- How the Pi's last run ended"
J="journalctl --no-pager -o short -b -1"
if $J -n 1 >/dev/null 2>&1 && [ -n "$($J -n 1 -q 2>/dev/null)" ]; then
  if $J -n 400 2>/dev/null | grep -qiE "systemd-shutdown|Reached target.*(power.?off|reboot|shutdown)|System is (powering down|rebooting)|Power key pressed"; then
    echo "It was shut down normally (button, menu or command)"
  else echo "It stopped suddenly, with no shutdown (power lost, or frozen)"; fi
  echo "Trouble logged before that:"
  $J -k 2>/dev/null | grep -iE "under-?voltage|USB disconnect|reset .*speed|I/O error|out of memory|oom-kill|hung task|blocked for more|thermal|EXT4-fs error|panic" | tail -6 | cut -c1-120
  echo "Last lines:"
  $J -n 4 2>/dev/null | cut -c1-120
else echo "The Pi doesn't keep the log of its last run"; fi
echo "--- Memory and freeze protection now"
free -m | awk '/Mem:/{print "Memory: "$2" MB, "$7" MB free"} /Swap:/{print "Swap: "$2" MB, "$3" MB used"}'
echo "Auto restart when frozen: $(systemctl show -p RuntimeWatchdogUSec --value 2>/dev/null) (0 = off)"
echo "--- Last thing each program logged before the Pi went down"
B=$(date -d "$(uptime -s)" +%s)
for c in printwatch camview pislice; do
  docker logs -t --since $((B - 21600)) "$c" 2>&1 | grep -v '"GET \|"HEAD ' | python3 -c '
import sys, re, time, calendar
boot, name, rows = float(sys.argv[1]), sys.argv[2], []
for l in sys.stdin:
    m = re.match(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)\S* (.*)", l)
    if m:
        t = calendar.timegm(time.strptime(m[1], "%Y-%m-%dT%H:%M:%S"))
        if t < boot - 60: rows.append((t, re.sub(r"\d+\.\d+\.\d+\.\d+", "(ip)", m[2])))
for t, x in rows[-3:]: print(name, time.strftime("%H:%M:%S", time.localtime(t)), x[:95])
' "$B" "$c"
done
echo "--- Bed relay"
python3 - "$APP/data" <<'P'
import glob, os, sys, time
from datetime import datetime
rows = []
files = sorted(glob.glob(os.path.join(sys.argv[1], "bedctl.log*")), key=os.path.getmtime)
off = None
for f in files:
    part = []
    try:
        for l in open(f, errors="replace"):
            l = l.replace("\0", "")          # a sudden power loss leaves empty bytes behind
            try:
                part.append((datetime.strptime(l[:19], "%Y-%m-%d %H:%M:%S").timestamp(), l[24:].strip()))
            except ValueError:
                pass
    except OSError as e:
        print("can't read the log:", e.strerror)
    if part:
        off = round((os.path.getmtime(f) - part[-1][0]) / 900) * 900      # the log may be in another time zone
        rows += [(t + off, x) for t, x in part]
rows.sort(key=lambda r: r[0])
rows = [r for r in rows if r[0] > time.time() - 43200]
if not rows:
    sys.exit("no bed log")
at = lambda t: time.strftime("%H:%M:%S", time.localtime(t))
out, last, cold = [], None, None
for t, x in rows:
    if last and t - last > 6:
        out.append(f"{at(last)} to {at(t)}  PrintView sent nothing for {(t - last) / 60:.1f} min: bed off")
    if x == "> O":
        cold = cold or t
    elif x == "> C":
        if cold and t - cold > 90:
            out.append(f"{at(cold)} to {at(t)}  relay off for {(t - cold) / 60:.1f} min")
        cold = None
    elif x.startswith("#") and "peak" not in x:
        out.append(f"{at(t)}  {x[2:]}")
    last = t
if cold:
    out.append(f"{at(cold)} until now  relay off")
print("\n".join(out[-22:]) or "no interruptions")
P
