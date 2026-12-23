#!/bin/bash
# Why did the bed or PrintView stop? Only reads logs, changes nothing. Shows the last 12 hours.
APP="$HOME/printwatch"; [ -d "$APP/data" ] || APP="$HOME/printview"
echo "NOW            $(date '+%b %d %H:%M:%S')"
echo "PI STARTED     $(date -d "$(uptime -s)" '+%b %d %H:%M:%S')"
for c in printwatch camview; do
  s=$(docker inspect -f '{{.State.StartedAt}}' $c 2>/dev/null) && echo "$(printf '%-14s' "$c") started $(date -d "$s" '+%b %d %H:%M:%S'), crashed and restarted $(docker inspect -f '{{.RestartCount}}' $c) times"
done
echo "POWER          $(vcgencmd get_throttled 2>/dev/null || echo unknown) (0x0 is good)"
echo "--- Pi: power, USB and memory trouble"
journalctl -k --since "12 hours ago" -o short --no-pager 2>/dev/null | grep -iE "under-?voltage|usb [0-9.-]+: USB disconnect|out of memory|ttyACM" | tail -8 | cut -c1-110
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
