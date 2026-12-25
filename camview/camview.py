"""PrintWatch public web link. Separate from the phone app.

https://<pi>.ts.net:10000/<key>  -> live camera for anyone with the link.
Enter the access code there to unlock full control in the browser. Control requests are passed to
PrintWatch's own local API on the Pi (127.0.0.1:8080), so the phone app is never touched.

The master code (MASTER_CODE) opens the command center: freeze everyone on the general code,
change the general code, and see who is logged in. Master browsers are never frozen.

Files in ./data: key (link secret; delete + restart for a new link), sessions.json (logged-in browsers),
state.json (freeze switch + general code set from the command center, which overrides ACCESS_CODE).
"""
import base64, hashlib, hmac, json, os, re, secrets, threading, time, urllib.error, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

APP = os.environ.get("APP", "http://127.0.0.1:8080")
PISLICE = os.environ.get("PISLICE", "http://127.0.0.1:8099")
PORT = int(os.environ.get("PORT", "8090"))
MASTER = os.environ.get("MASTER_CODE", "").strip()
HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.environ.get("CAMVIEW_DATA", "/data")
os.makedirs(DATA, exist_ok=True)

KEYF = os.path.join(DATA, "key")
if not os.path.exists(KEYF) or not open(KEYF).read().strip():
    open(KEYF, "w").write(secrets.token_urlsafe(12))
KEY = open(KEYF).read().strip()
BASE = "/" + KEY
SESSION_DAYS = 30

# ---------------------------------------------------------------- state (freeze + general code)
STATEF = os.path.join(DATA, "state.json")
try:
    _state = json.load(open(STATEF))
except Exception:
    _state = {}
_state.setdefault("frozen", False)
_state.setdefault("code", None)
_state.setdefault("scare", False)     # jump scares for people without a code (switch on the Owner page)


def _save_state():
    tmp = STATEF + ".tmp"
    with open(tmp, "w") as f:
        json.dump(_state, f)
    os.replace(tmp, STATEF)


def master_code():
    """Set from the Pi admin app (state.json) overrides MASTER_CODE from the environment."""
    return (_state.get("master") or MASTER).strip()


def general_code():
    return (_state.get("code") or os.environ.get("ACCESS_CODE", "")).strip()


def tag_for(role):
    """Sessions die when their code changes."""
    code = master_code() if role == "master" else general_code()
    return hashlib.sha256((role + ":" + code).encode()).hexdigest()[:16]

# API calls allowed through (everything the phone app uses, minus phone pairing)
BLOCKED = ("/api/pair", "/api/remote", "/api/login", "/api/camview", "/api/bed/", "/api/timelapse/import")
# What anyone with the link (no code, or frozen) may read. Nothing that changes anything.
READ_ONLY = ("/api/status", "/api/job", "/api/job/plate.png", "/api/job/objects", "/api/job/pickat")
# Anyone with the link may look at (GET) everything else too, except these. Nothing that changes anything
# is a GET, so view-only can never change the printer; uploads are POSTs and stay blocked.
PUBLIC_DENY = ("/api/audio.pcm",)          # live sound stays master-only; the Owner page (/admin/) is master-only below


def hide_serials(body):
    """Serial numbers are only for the master code."""
    try:
        j = json.loads(body)
        for m in ((j.get("device") or {}).get("modules") or []):
            if m.get("sn"):
                m["sn"] = None
                m["sn_hidden"] = True
        return json.dumps(j).encode()
    except Exception:
        return b""                            # never fall back to the unfiltered text
_IP = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b|\b(?:[0-9a-fA-F]{1,4}:){3,7}[0-9a-fA-F]{1,4}\b")
_SN = re.compile(r'(\\?"(?:sn|serial|dev_id|mac|ip|addr)\\?"\s*:\s*)(\\?"[^"\\]*\\?"|\d+)', re.I)
_SERIAL = re.compile(r"\b(?=[0-9A-Z]*\d)(?=[0-9A-Z]*[A-Z])[0-9A-Z]{14,16}\b")
_LANTOK = re.compile(r"(/lan/tl/[^/\s]+/)[^/\s]+")


def redact(text):
    """Data flow for anyone but the master code: no IP addresses, serial numbers or private download links."""
    text = _SN.sub(lambda m: m.group(1) + ('\\"hidden\\"' if '\\"' in m.group(1) else '"hidden"'), text)
    text = _IP.sub("x.x.x.x", text)
    text = _SERIAL.sub("SERIAL", text)
    return _LANTOK.sub(r"\1hidden", text)


_rlock = threading.Lock()
_rcache = [b"", 0.0]

# ---------------------------------------------------------------- sessions
SESSF = os.path.join(DATA, "sessions.json")
_slock = threading.Lock()
try:
    _sessions = {k: v for k, v in json.load(open(SESSF)).items()
                 if v.get("role") in ("general", "master") and v.get("tag") == tag_for(v["role"])
                 and v.get("exp", 0) > time.time()}
except Exception:
    _sessions = {}


def _save_sessions():
    tmp = SESSF + ".tmp"
    with open(tmp, "w") as f:
        json.dump(_sessions, f)
    os.replace(tmp, SESSF)


_last_save = [0.0]


def new_session(role, ip, ua):
    tok = secrets.token_urlsafe(32)
    now = time.time()
    with _slock:
        _sessions[tok] = {"exp": now + SESSION_DAYS * 86400, "tag": tag_for(role), "role": role,
                          "id": secrets.token_hex(4), "ip": ip, "ua": ua[:300], "created": now, "seen": now}
        _save_sessions()
    return tok


def session(tok, ip=None):
    """The session for this cookie (or None). Also records last activity."""
    if not tok:
        return None
    with _slock:
        s = _sessions.get(tok)
        if not s or s["exp"] <= time.time() or s.get("tag") != tag_for(s.get("role")):
            return None
        s["seen"] = time.time()
        if ip:
            s["ip"] = ip
        if time.time() - _last_save[0] > 30:
            _last_save[0] = time.time()
            _save_sessions()
        return dict(s)


def drop_role(role):
    with _slock:
        for k in [k for k, v in _sessions.items() if v.get("role") == role]:
            del _sessions[k]
        _save_sessions()


def device(ua):
    ua = ua or ""
    os_ = next((n for k, n in (("Android", "Android"), ("iPhone", "iPhone"), ("iPad", "iPad"), ("Windows", "Windows"),
                                ("Mac OS X", "Mac"), ("CrOS", "Chromebook"), ("Linux", "Linux")) if k in ua), "Unknown device")
    br = next((n for k, n in (("Edg/", "Edge"), ("SamsungBrowser", "Samsung Internet"), ("Firefox", "Firefox"),
                               ("OPR/", "Opera"), ("Chrome", "Chrome"), ("Safari", "Safari")) if k in ua), "browser")
    return f"{br} on {os_}"


def end_session(tok):
    with _slock:
        if _sessions.pop(tok, None):
            _save_sessions()


# ---------------------------------------------------------------- visitor log (command center only)
# One row per device: same address + same browser are combined, with counts and first/last seen.
VISITF = os.path.join(DATA, "visitors.json")
_vlock = threading.Lock()
try:
    _visitors = json.load(open(VISITF))
except Exception:
    _visitors = {}
_vdirty = threading.Event()
MAX_BROWSERS_PER_IP = 20      # one address inventing browser names can't fill the list (every address is still kept)


def _visit_saver():
    """Writes the visitor list at most every 10 s, so a flood of page loads can't keep the disk busy."""
    while True:
        _vdirty.wait()
        time.sleep(10)
        _vdirty.clear()
        with _vlock:
            data = json.dumps(_visitors)
        try:
            tmp = VISITF + ".tmp"
            with open(tmp, "w") as fh:
                fh.write(data)
            os.replace(tmp, VISITF)
        except OSError:
            pass


threading.Thread(target=_visit_saver, daemon=True).start()

# ---------------------------------------------------------------- rough location of visitor addresses (city, country)
# Looked up once per address from ip-api.com (free, no key), cached in geo.json. Approximate: it's where the
# internet provider is, often a nearby city. Home-network addresses aren't looked up.
GEOF = os.path.join(DATA, "geo.json")
_geolock = threading.Lock()
try:
    _geo = json.load(open(GEOF))
except Exception:
    _geo = {}
_geoq = []
_geoev = threading.Event()


def _private(ip):
    import ipaddress
    try:
        a = ipaddress.ip_address(ip)
        return a.is_private or a.is_loopback or a.is_link_local or a.is_reserved or ip.startswith("100.")
    except ValueError:
        return True


def geo_want(ip):
    with _geolock:
        if isinstance(_geo.get(ip), dict) or ip in _geoq or _private(ip) or len(_geoq) >= 500:
            return
        _geoq.append(ip)
    _geoev.set()


def _geo_worker():
    while True:
        _geoev.wait()
        with _geolock:
            ip = _geoq.pop(0) if _geoq else None
            if not _geoq:
                _geoev.clear()
        if not ip:
            continue
        place = None
        try:
            with urllib.request.urlopen(f"http://ip-api.com/json/{ip}?fields=status,city,regionName,country,lat,lon", timeout=8) as r:
                j = json.loads(r.read())
            if j.get("status") == "success":
                place = {"place": ", ".join(x for x in (j.get("city"), j.get("regionName"), j.get("country")) if x),
                         "lat": j.get("lat"), "lon": j.get("lon")}
        except Exception:
            pass
        with _geolock:
            if place:
                _geo[ip] = place
                try:
                    tmp = GEOF + ".tmp"
                    with open(tmp, "w") as fh:
                        json.dump(_geo, fh)
                    os.replace(tmp, GEOF)
                except OSError:
                    pass
        time.sleep(2)                                # stay well under the free limit (45 a minute)


threading.Thread(target=_geo_worker, daemon=True).start()


def geo_place(ip):
    """(place, lat, lon). Older entries saved without coordinates are looked up again."""
    if _private(ip):
        return "Home network", None, None
    with _geolock:
        g = _geo.get(ip)
    if isinstance(g, dict):
        return g.get("place"), g.get("lat"), g.get("lon")
    return g, None, None


_per_ip = {}
for _v in _visitors.values():
    _per_ip[_v.get("ip")] = _per_ip.get(_v.get("ip"), 0) + 1


def visit(ip, ua, kind, role=None):
    """kind: open (page load), watch (camera running), ok (right code), bad (wrong code)."""
    key = hashlib.sha256(f"{ip}|{ua}".encode()).hexdigest()[:16]
    geo_want(ip)
    now = time.time()
    with _vlock:
        v = _visitors.get(key)
        if not v:
            n = _per_ip.get(ip, 0)
            if n >= MAX_BROWSERS_PER_IP:
                key = hashlib.sha256(f"{ip}|other".encode()).hexdigest()[:16]
                ua, v = "many different browsers", _visitors.get(key)
        if not v:
            _per_ip[ip] = _per_ip.get(ip, 0) + 1
            v = _visitors[key] = {"ip": ip, "ua": ua[:300], "first": now, "last": now, "opens": 0,
                                  "watch_s": 0, "ok": 0, "bad": 0, "role": None}
        if kind == "watch":
            gap = now - v.get("seen_watch", 0)
            if gap < 15:
                v["watch_s"] += gap              # time with the camera open, counted from frame requests
            v["seen_watch"] = now
        elif kind in ("opens", "ok", "bad"):
            v[kind] += 1
        if role:
            v["role"] = role
        v["last"] = now
    _vdirty.set()


def visitors_list():
    now = time.time()
    with _vlock:
        rows = [dict(v, id=k) for k, v in _visitors.items()]
    with _glock:
        for r in rows:
            g = _guard.get(ipkey(r["ip"]))
            r["locked_s"] = round(g["until"] - now) if g and g["until"] > now else 0
    for r in rows:
        r["device"] = device(r.get("ua"))
        r["place"], r["lat"], r["lon"] = geo_place(r["ip"])
        if r["lat"] is None:
            geo_want(r["ip"])
        r["watch_min"] = round(r.pop("watch_s", 0) / 60, 1)
        r.pop("seen_watch", None)
    rows.sort(key=lambda r: -r["last"])
    return rows


# ---------------------------------------------------------------- Y-axis exercise (master / phone app only)
# Homes, lifts Z to 20 mm, then runs the toolhead back and forth along Y only, between Y20 and Y236.
# Stops by itself at the end, if a print starts, if the printer goes offline, or from Stop.
EX_X0, EX_X1 = 20, 236
EX_BATCH = 4                                     # back-and-forth pairs sent at a time (~20 s at 100 mm/s)
_ex = {"running": False, "started": None, "ends": None, "passes": 0, "hours": 24, "speed": 100,
       "stopped": None, "reason": ""}
_ex_stop = threading.Event()
_exlock = threading.Lock()


def _app(path, body=None, timeout=10):
    req = urllib.request.Request(APP + path, method="POST" if body is not None else "GET",
                                 data=json.dumps(body).encode() if body is not None else None)
    if body is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read())
        except Exception:
            return {"ok": False, "error": f"HTTP {e.code}"}


def _gcode(lines):
    r = _app("/api/cmd", {"action": "gcode", "gcode": lines})
    if not r.get("ok"):
        raise RuntimeError(r.get("error") or "printer refused the move")


def _printer_problem():
    p = (_app("/api/status") or {}).get("printer") or {}
    if not p.get("connected"):
        return "printer went offline"
    if p.get("busy"):
        return "a print is running"
    return None


EX_FLAG = os.path.join(DATA, "exercising")          # tools/autoupdate.sh waits while this exists
try:
    os.unlink(EX_FLAG)                                  # left over from a restart
except OSError:
    pass


def _exercise():
    try:
        open(EX_FLAG, "w").close()
    except OSError:
        pass
    speed = _ex["speed"]
    f = int(speed * 60)
    pair_s = 2 * (EX_X1 - EX_X0) / speed + 0.5    # two strokes plus a little for speeding up / slowing down
    reason = "finished"
    try:
        _gcode(f"G28\nG90\nG1 Z20 F600\nG1 Y{EX_X0} F{f}")
        if _ex_stop.wait(90):                     # homing takes about a minute and a half
            reason = "stopped"
            return
        while time.time() < _ex["ends"]:
            why = _printer_problem()
            if why:
                reason = "stopped: " + why
                return
            _gcode("\n".join(f"G1 Y{EX_X1} F{f}\nG1 Y{EX_X0} F{f}" for _ in range(EX_BATCH)))
            with _exlock:
                _ex["passes"] += EX_BATCH
            if _ex_stop.wait(EX_BATCH * pair_s):
                reason = "stopped"
                return
    except Exception as e:  # noqa: BLE001
        reason = f"stopped: {e}"
    finally:
        try:
            _gcode("M400\nM18 X Y")              # finish the last strokes, then X/Y motors off (Z keeps holding the bed)
        except Exception:
            pass
        try:
            os.unlink(EX_FLAG)
        except OSError:
            pass
        with _exlock:
            _ex.update(running=False, stopped=time.time(), reason=reason)


def exercise_state():
    with _exlock:
        e = dict(_ex)
    e["left_s"] = max(0, round(e["ends"] - time.time())) if e["running"] and e["ends"] else 0
    e["range"] = [EX_X0, EX_X1]
    return e


def exercise_cmd(b):
    act = b.get("action")
    if act == "stop":
        _ex_stop.set()
        return {"ok": True}
    if act != "start":
        return {"ok": False, "error": "unknown action"}
    try:
        hours = float(b.get("hours", 24))
        speed = int(b.get("speed", 100))
    except (TypeError, ValueError):
        return {"ok": False, "error": "bad numbers"}
    if not (0.05 <= hours <= 48) or not (20 <= speed <= 500):
        return {"ok": False, "error": "hours 0.05-48, speed 20-500 mm/s"}
    with _exlock:
        if _ex["running"]:
            return {"ok": False, "error": "already running"}
    why = _printer_problem()
    if why:
        return {"ok": False, "error": "can't start: " + why}
    _ex_stop.clear()
    now = time.time()
    with _exlock:
        _ex.update(running=True, started=now, ends=now + hours * 3600, passes=0, hours=hours, speed=speed,
                   stopped=None, reason="")
    threading.Thread(target=_exercise, daemon=True).start()
    return {"ok": True}


# ---------------------------------------------------------------- guessing protection
# Per address: 10 wrong codes -> locked 10 min. After that, every wrong code doubles the lock
# (20 min, 40 min, 80 min ... up to 24 h). A correct code, or a day with no wrong codes, resets it.
# Safety net: 30 wrong codes in an hour from all addresses together pauses logins for an hour, and twice as long
# each time it happens again (up to 24 h), so guessing from many addresses gets nowhere. Addresses that have
# logged in before are exempt from that pause, so an attacker can't lock the owner out.
# Kept in guard.json, so a restart doesn't hand out fresh tries.
FREE_TRIES, FIRST_LOCK, MAX_LOCK = 10, 600, 86400
_glock = threading.Lock()
GUARDF = os.path.join(DATA, "guard.json")
try:
    _gsaved = json.load(open(GUARDF))
except Exception:
    _gsaved = {}
_guard = _gsaved.get("ips") or {}    # address (IPv6: its /64 network) -> {"fails": n, "strikes": k, "until": t, "last": t}
_all_fails = _gsaved.get("all") or []
_locked_until = [float(_gsaved.get("until") or 0)]
_all_strikes = [int(_gsaved.get("strikes") or 0), float(_gsaved.get("struck") or 0)]
_logging_in = set()


def ipkey(ip):
    """One home or attacker usually owns a whole IPv6 /64, so that counts as one address."""
    import ipaddress
    try:
        a = ipaddress.ip_address(ip)
        if a.version == 6:
            if a.ipv4_mapped:
                return str(a.ipv4_mapped)
            return str(ipaddress.ip_network((a, 64), strict=False))
        return str(a)
    except ValueError:
        return str(ip)[:64]


def _save_guard():
    now = time.time()
    for k in [k for k, g in _guard.items() if now - g["last"] > 86400 and now >= g["until"]]:
        del _guard[k]
    try:
        tmp = GUARDF + ".tmp"
        with open(tmp, "w") as fh:
            json.dump({"ips": _guard, "all": _all_fails, "until": _locked_until[0],
                       "strikes": _all_strikes[0], "struck": _all_strikes[1]}, fh)
        os.replace(tmp, GUARDF)
    except OSError:
        pass


def _known(key):
    with _vlock:
        return any(v.get("ok") and ipkey(v.get("ip") or "") == key for v in _visitors.values())


def _wait(sec):
    sec = int(sec + 59) // 60
    return f"{sec} min" if sec < 60 else f"{sec // 60} h {sec % 60} min" if sec % 60 else f"{sec // 60} h"


def login_blocked(ip):
    now = time.time()
    ip = ipkey(ip)
    known = now < _locked_until[0] and _known(ip)
    with _glock:
        if now < _locked_until[0] and not known:
            return f"Too many wrong codes from everyone. Logins are paused for {_wait(_locked_until[0] - now)}."
        g = _guard.get(ip)
        if g and now - g["last"] > 86400 and now >= g["until"]:
            _guard.pop(ip, None)
        elif g and now < g["until"]:
            return f"Too many wrong codes. Try again in {_wait(g['until'] - now)}."
    return None


def login_failed(ip):
    """Records a wrong code and returns the message to show."""
    now = time.time()
    ip = ipkey(ip)
    with _glock:
        try:
            return _count_fail(ip, now)
        finally:
            _save_guard()


def _count_fail(ip, now):
        _all_fails[:] = [t for t in _all_fails if now - t < 3600] + [now]
        if len(_all_fails) >= 30:
            if now - _all_strikes[1] > 3 * 86400:
                _all_strikes[0] = 0
            _all_strikes[:] = [_all_strikes[0] + 1, now]
            _locked_until[0] = now + min(MAX_LOCK, 3600 * 2 ** (_all_strikes[0] - 1))
            _all_fails.clear()
        g = _guard.setdefault(ip, {"fails": 0, "strikes": 0, "until": 0.0, "last": now})
        g["last"] = now
        if g["strikes"] == 0:
            g["fails"] += 1
            left = FREE_TRIES - g["fails"]
            if left > 0:
                return f"Wrong code. {left} tr{'y' if left == 1 else 'ies'} left."
        g["strikes"] += 1
        lock = min(MAX_LOCK, FIRST_LOCK * 2 ** (g["strikes"] - 1))
        g["until"] = now + lock
        return f"Wrong code. Locked for {_wait(lock)}."


def login_ok(ip):
    with _glock:
        if _guard.pop(ipkey(ip), None):
            _save_guard()


# ---------------------------------------------------------------- flood protection
# Each address gets a budget of requests (refilled all the time) and a limited number at once, so one visitor
# or script can't tie up the Pi. Logged-in browsers keep room of their own when strangers flood the link.
RATE, BURST = 40.0, 600.0          # requests a second, and how many at once after a quiet spell
PER_IP_OPEN, PER_IP_ACTIVE, STRANGERS = 100, 32, 190
_fcond = threading.Condition()
_flood = {}                        # address -> [budget, last time, open, active]
_strangers = [0]


def flood_enter(key, member):
    """None if the request may go ahead, else the status to refuse it with. Pair every None with flood_leave."""
    now = time.time()
    with _fcond:
        if len(_flood) > 5000:
            for k in [k for k, f in _flood.items() if not f[2] and now - f[1] > 60]:
                del _flood[k]
        f = _flood.setdefault(key, [BURST, now, 0, 0])
        f[0] = min(BURST, f[0] + (now - f[1]) * RATE)
        f[1] = now
        if f[0] < 1 or f[2] >= PER_IP_OPEN:
            return 429
        if not member and _strangers[0] >= STRANGERS:
            return 503
        f[0] -= 1
        f[2] += 1
        if not member:
            _strangers[0] += 1
        ok = _fcond.wait_for(lambda: f[3] < PER_IP_ACTIVE, timeout=15)
        if not ok:
            f[2] -= 1
            if not member:
                _strangers[0] -= 1
            return 429
        f[3] += 1
    return None


def flood_leave(key, member):
    with _fcond:
        f = _flood.get(key)
        if f:
            f[2] -= 1
            f[3] -= 1
        if not member:
            _strangers[0] -= 1
        _fcond.notify_all()


# Lists that make the Pi ask the printer (or read the disk): strangers share one answer for a few seconds.
SHARED = ("/api/pa", "/api/files", "/api/timelapses", "/api/timelapse", "/api/history", "/api/prints", "/api/stats")
_shared, _shared_locks = {}, {k: threading.Lock() for k in SHARED}


def shared_get(sub):
    with _shared_locks[sub]:
        c = _shared.get(sub)
        if not c or time.time() - c[0] > 6:
            try:
                req = urllib.request.Request(APP + sub, headers={"X-PV-Web": "1"})
                try:
                    with urllib.request.urlopen(req, timeout=90) as r:
                        code, body = r.status, r.read()
                except urllib.error.HTTPError as e:
                    code, body = e.code, e.read()
                if sub == "/api/timelapse" and code == 200:      # home-network addresses and links aren't for strangers
                    j = json.loads(body)
                    j["lan"] = {}
                    for it in j.get("items") or []:
                        it.pop("lan_token", None)
                    body = json.dumps(j).encode()
            except Exception:
                code, body = 502, b'{"ok": false, "error": "PrintWatch isn\'t answering"}'
            c = _shared[sub] = (time.time(), code, body)
        return c[1], c[2]


# ---------------------------------------------------------------- camera (shared by every viewer)
_flocks = {"/frame.jpg": threading.Lock(), "/frame2.jpg": threading.Lock()}
_frames = {}   # source -> [jpeg, fetched at, etag]
SOURCES = {"/frame.jpg": ("/snapshot.jpg", 1.0), "/frame2.jpg": ("/cam2.jpg", 0.2)}


def frame(path="/frame.jpg"):
    src, every = SOURCES[path]
    with _flocks[path]:  # one fetch per interval no matter how many people watch
        f = _frames.setdefault(path, [b"", 0.0, ""])
        if time.time() - f[1] > every:
            try:
                with urllib.request.urlopen(APP + src, timeout=8) as r:
                    f[0] = r.read()
            except Exception:
                f[0] = b""
            f[1] = time.time()
            f[2] = '"' + hashlib.md5(f[0]).hexdigest()[:16] + '"' if f[0] else ""
        return f[0], f[2]


PAGE_FILE = os.path.join(HERE, "page.html")
SLICER_FILE = os.path.join(HERE, "second-slice.html")
BRIDGE_FILE = os.path.join(HERE, "slicer_bridge.js")
EARLY_FILE = os.path.join(HERE, "slicer_early.js")
SLICER_DIR = os.path.join(DATA, "slicer")       # the page and its two engines, ready to send, on disk instead of in memory
_slicer_cache = {"key": None, "parts": {}}
_slicer_lock = threading.Lock()


def _slicer_save(name, data):
    """Writes <name> and <name>.gz, returns its etag."""
    import gzip
    for suffix, body in (("", data), (".gz", gzip.compress(data, 6))):
        p = os.path.join(SLICER_DIR, name + suffix)
        with open(p + ".tmp", "wb") as f:
            f.write(body)
            f.flush()
            os.fsync(f.fileno())
        os.replace(p + ".tmp", p)
    return '"' + hashlib.md5(data).hexdigest()[:16] + '"'


def _slicer_page():
    """The slicer with the PrintView bridge added: {part: etag}, files in SLICER_DIR. Made again when any file changes."""
    try:
        key = [os.path.getmtime(SLICER_FILE), os.path.getsize(SLICER_FILE), os.path.getmtime(BRIDGE_FILE),
               os.path.getmtime(EARLY_FILE), os.path.getmtime(__file__)]
    except OSError:
        return None
    with _slicer_lock:
        if _slicer_cache["key"] != key:
            idx = os.path.join(SLICER_DIR, "index.json")
            try:                                          # still there from before a restart?
                j = json.load(open(idx))
                if j["key"] == key and all(os.path.getsize(os.path.join(SLICER_DIR, n)) == z for n, z in j["sizes"].items()):
                    _slicer_cache.update(key=key, parts=j["parts"])
                    return _slicer_cache["parts"]
            except (OSError, ValueError, KeyError):
                pass
            os.makedirs(SLICER_DIR, exist_ok=True)
            html = open(SLICER_FILE, "rb").read()
            # The slicer starts its engine 0.5 s after its script runs, but the engine data sits further down
            # the page, so over the internet it isn't loaded yet and the first slice fails. Wait for the full page.
            html = html.replace(b"setTimeout(() => { loadEngine().catch((e) => { status(e.message); }); }, 500);",
                                b"window.addEventListener('load', () => setTimeout(() => { loadEngine().catch((e) => { status(e.message); }); }, 500));")
            bridge = b"<script>\n" + open(BRIDGE_FILE, "rb").read() + b"\n</script>\n"
            early = b"<script>\n" + open(EARLY_FILE, "rb").read() + b"\n</script>\n"
            h = html.find(b"<head>")
            if h >= 0:
                html = html[:h + 6] + b"\n" + early + html[h + 6:]
            i = html.rfind(b"</body>")
            html = html[:i] + bridge + html[i:] if i >= 0 else html + bridge
            html += b"\n<script>window.__pvPageComplete = true;</script>\n"   # the early script checks this
            # Light page: the two big engines (slicing engine 16 MB, STEP reader 10 MB, both base64) are taken
            # out. Slicing and STEP reading happen on the Pi; the parts are only downloaded if this device
            # slices or reads STEP itself (/slicer/part/<id>). The page drops from ~10 MB to well under 1 MB.
            made = {}
            for bid in (b"ssWasm", b"occtWasm"):
                m = re.search(rb'<script[^>]*id="' + bid + rb'"[^>]*>', html)
                if not m:
                    continue
                a = m.end()
                e = html.find(b"</script>", a)
                data = html[a:e]
                made[bid.decode()] = _slicer_save(bid.decode(), data)
                html = html[:a] + html[e:]
            made["page"] = _slicer_save("page", html)
            sizes = {n: os.path.getsize(os.path.join(SLICER_DIR, n)) for p in made for n in (p, p + ".gz")}
            with open(idx + ".tmp", "w") as f:
                json.dump({"key": key, "parts": made, "sizes": sizes}, f)
            os.replace(idx + ".tmp", idx)
            _slicer_cache.update(key=key, parts=made)
        return _slicer_cache["parts"]


SAFE_PATH = re.compile(r"/[A-Za-z0-9_./-]*")


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 20                                 # drop connections that stall (slow-drip attacks)
    server_version, sys_version = "PrintView", ""   # don't advertise software versions
    _left = 0                                    # bytes of this request's body not read yet

    # ------------------------------------------------------------ helpers
    def ip(self):
        # Tailscale Funnel adds the real caller's address as the LAST entry; anything before it was
        # sent by the visitor and can be faked, so it's ignored.
        if self.client_address[0] in ("127.0.0.1", "::1"):
            parts = [p.strip() for p in (self.headers.get("X-Forwarded-For") or "").split(",") if p.strip()]
            if parts:
                return parts[-1][:64]
        return self.client_address[0]

    def cookie(self):
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == "pw_s":
                return v
        return ""

    def send(self, code, body=b"", ctype="text/plain; charset=utf-8", extra=None):
        if isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.write_all(body)

    def write_all(self, body):
        """Send a body in pieces. The connection's 20 s timeout counts for a whole write, so one 20 MB write to a
        phone on mobile data got cut off partway (the slicer page arrived half-loaded). Each piece gets its own
        20 s instead, so slow links finish while a stalled connection is still dropped."""
        view = memoryview(body)
        for i in range(0, len(view), 256 * 1024):
            self.wfile.write(view[i:i + 256 * 1024])

    def json(self, code, obj, extra=None):
        self.send(code, json.dumps(obj), "application/json", extra)

    def parse_request(self):
        """Tailscale reuses one connection for many visitors. If a body is left unread (or its length is unclear),
        its bytes would be taken for the NEXT request, i.e. someone else's. So the length must be plain, and a
        connection with anything left over is closed, never reused."""
        self._left = 0
        if not super().parse_request():
            return False
        lens = self.headers.get_all("Content-Length") or []
        if self.headers.get("Transfer-Encoding") is not None or len(lens) > 1 or \
                (lens and not re.fullmatch(r"[0-9]{1,12}", lens[0].strip())):
            self._left = 1                       # forces the connection closed
            self.send(400, "bad request")
            return False
        self._left = int(lens[0]) if lens else 0
        return True

    def handle_expect_100(self):
        self.wfile.write(b"HTTP/1.1 100 Continue\r\n\r\n")
        return True

    def handle_one_request(self):
        super().handle_one_request()
        if self._left > 0:                       # refused before the body was read: soak up a little so the answer
            self.close_connection = True         # gets through, then hang up
            try:
                self.connection.settimeout(1)
                end, n = time.time() + 2, min(self._left, 1 << 20)
                while n > 0 and time.time() < end:
                    c = self.rfile.read1(min(65536, n))
                    if not c:
                        break
                    n -= len(c)
            except OSError:
                pass

    def take(self, n):
        """Read up to n bytes of this request's body, never past its end."""
        d = self.rfile.read(min(n, self._left)) if self._left > 0 else b""
        self._left = self._left - len(d) if d else self._left
        return d

    def body(self):
        """A small body (settings, codes). The whole thing must arrive within 15 s."""
        n = self._left
        if n <= 0 or n > 64_000:
            return b""                           # too big: ignored, and the connection is closed
        out, end = b"", time.time() + 15
        try:
            while len(out) < n:
                left = end - time.time()
                if left <= 0:
                    return b""
                self.connection.settimeout(max(0.1, left))
                c = self.rfile.read1(n - len(out))
                if not c:
                    return b""
                out += c
                self._left -= len(c)
        finally:
            self.connection.settimeout(self.timeout)
        return out

    def end_headers(self):
        if self._left > 0:
            self.send_header("Connection", "close")
            self.close_connection = True
        # Browser protections on every response: only load things from this page, never in a frame.
        self.send_header("Content-Security-Policy", getattr(self, "csp", None) or
                         "default-src 'self'; img-src 'self' blob: data:; style-src 'self' 'unsafe-inline'; "
                         "script-src 'none'; object-src 'none'; connect-src 'self'; frame-ancestors 'none'; "
                         "base-uri 'none'; form-action 'self'")
        self.csp = None
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Strict-Transport-Security", "max-age=31536000")
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=(), payment=(), usb=()")
        super().end_headers()

    # ------------------------------------------------------------ routing
    def do_GET(self):
        self.route("GET")

    def do_POST(self):
        self.route("POST")

    def route(self, method):
        key, member = ipkey(self.ip()), bool(session(self.cookie()))
        code = flood_enter(key, member)
        if code:
            return self.send(code, "Too many requests. Wait a moment.", extra={"Retry-After": "5"})
        try:
            self.serve(method)
        finally:
            flood_leave(key, member)

    def serve(self, method):
        path, _, query = self.path.partition("?")
        # Only plain paths. Encoded (%61), doubled (//), dot (/./, /../) or backslash paths could slip past
        # the block lists below and still reach the same place in PrintView, so they're refused outright.
        if not SAFE_PATH.fullmatch(path) or "//" in path or "/." in path:
            return self.send(400, "bad path")
        host = re.sub(r"[^A-Za-z0-9.:-]", "", self.headers.get("Host", ""))[:100]
        if method == "GET" and path == "/robots.txt":     # search engines may list the page (owner's choice)
            return self.send(200, f"User-agent: *\nAllow: {BASE}/$\nDisallow: {BASE}/api/\nDisallow: {BASE}/admin/\n"
                                  f"Sitemap: https://{host}{BASE}/sitemap.xml\n")
        if method == "GET" and path == BASE + "/sitemap.xml":
            return self.send(200, f'<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                                  f'<url><loc>https://{host}{BASE}/</loc></url></urlset>', "application/xml")
        if path != BASE and not path.startswith(BASE + "/"):
            return self.send(404, "not found")
        sub = path[len(BASE):] or "/"

        if method == "GET" and sub in ("/slicer", "/slicer/"):
            return self.slicer()
        if method == "GET" and sub in ("/slicer/part/ssWasm", "/slicer/part/occtWasm"):
            return self.slicer_part(sub.rsplit("/", 1)[1])
        if method == "GET" and sub in ("/", ""):
            visit(self.ip(), self.headers.get("User-Agent") or "", "opens")
            html = open(PAGE_FILE, encoding="utf-8").read().replace("__BASE__", BASE)
            # Only the page's own scripts run (each carries a one-time number); anything injected through a file
            # name, filament name or note can't, even if it got onto the page.
            nonce = secrets.token_urlsafe(16)
            html = html.replace("<script>", f'<script nonce="{nonce}">')
            self.csp = ("default-src 'self'; img-src 'self' blob: data:; style-src 'self' 'unsafe-inline'; "
                        f"script-src 'nonce-{nonce}'; object-src 'none'; connect-src 'self'; frame-ancestors 'none'; "
                        "base-uri 'none'; form-action 'self'")
            return self.send(200, html, "text/html; charset=utf-8")
        if method == "GET" and sub in SOURCES:
            visit(self.ip(), self.headers.get("User-Agent") or "", "watch")
            f, etag = frame(sub)
            if not f:
                return self.send(503, "no frame")
            if self.headers.get("If-None-Match") == etag:   # same picture as last time: send nothing
                self.send_response(304)
                self.send_header("ETag", etag)
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Content-Length", str(len(f)))
            self.end_headers()
            self.wfile.write(f)
            return
        if method == "GET" and sub in ("/scare.webp", "/scare.mp3"):
            pic = sub.endswith("webp")
            return self.send(200, base64.b64decode(SCARE_PIC if pic else SCARE_SOUND), "image/webp" if pic else "audio/mpeg",
                             {"Cache-Control": "public, max-age=604800"})
        if method == "GET" and sub == "/me":
            s = session(self.cookie(), self.ip())
            return self.json(200, {"unlocked": bool(s), "role": s and s["role"], "frozen": _state["frozen"],
                                   "scare": bool(_state["scare"]) and not s})
        if method == "POST" and sub == "/login":
            return self.login()
        if method == "POST" and sub == "/logout":
            end_session(self.cookie())
            return self.json(200, {"ok": True}, {"Set-Cookie": f"pw_s=; Path={BASE}; Max-Age=0; Secure; HttpOnly; SameSite=Strict"})

        # Read-only view: no code (or frozen) can still see status, AMS and the current job, never change them.
        s = session(self.cookie(), self.ip())
        view_only = not s or (s["role"] != "master" and _state["frozen"])
        if sub.startswith("/api/pislice/"):              # Slice on Pi: needs a code, like Send to printer
            if not s:
                return self.json(401, {"ok": False, "error": "locked"})
            if view_only:
                return self.json(423, {"ok": False, "error": "Controls are frozen by the owner"})
            if method == "POST" and self.headers.get("X-PW") != "1":
                return self.json(403, {"ok": False, "error": "bad request"})
            return self.pislice_proxy(method, sub[len("/api/pislice"):], query)
        if method == "GET" and sub == "/api/streams" and not (s and s["role"] == "master" and not view_only):
            return self.public_streams(query)      # everyone may watch the data flow, minus addresses and serials
        if view_only and method == "GET" and sub in READ_ONLY:
            return self.read_only(sub, query)
        if sub == "/api/stream":                       # never-ending status feed: the website doesn't use it
            return self.send(404, "not found")
        if view_only and method == "GET" and sub in SHARED and (not query or query == "refresh=1"):
            code, body = shared_get(sub)
            return self.send(code, body, "application/json")
        if view_only and method == "GET" and sub.startswith("/api/") and not sub.startswith(BLOCKED + PUBLIC_DENY):
            return self.proxy(method, sub + ("?" + query if query else ""))
        if s and s["role"] != "master" and method == "GET" and sub == "/api/status":
            return self.read_only(sub)          # same as the public, minus nothing but serial numbers
        if not s:
            return self.json(401, {"ok": False, "error": "locked"})
        if method == "POST" and self.headers.get("X-PW") != "1":   # blocks cross-site form posts
            return self.json(403, {"ok": False, "error": "bad request"})
        if sub.startswith("/admin/"):
            if s["role"] != "master":
                return self.json(403, {"ok": False, "error": "master code only"})
            return self.admin(method, sub, s)
        if s["role"] != "master" and _state["frozen"]:
            return self.json(423, {"ok": False, "error": "Controls are frozen by the owner"})
        if method == "POST" and sub == "/api/cmd" and s["role"] != "master":
            data = self.body()
            try:
                act = json.loads(data or b"{}").get("action")
            except ValueError:
                act = None
            if act == "gcode":
                return self.json(403, {"ok": False, "error": "Raw G-code needs the master code"})
            return self.proxy(method, sub, data)
        if method == "POST" and sub == "/api/pifan" and s["role"] != "master":
            return self.json(403, {"ok": False, "error": "The Pi fan needs the master code"})
        if method == "POST" and sub == "/api/prints/photos/delete" and s["role"] != "master":
            return self.json(403, {"ok": False, "error": "Needs the master code"})
        if method == "POST" and sub == "/api/train/photo":     # teaching the detector: master code only
            if s["role"] != "master":
                return self.json(403, {"ok": False, "error": "Uploading training photos needs the master code"})
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                n = 0
            if not 0 < n <= 2_000_000:
                return self.json(400, {"ok": False, "error": "picture too big"})
            req = urllib.request.Request(APP + sub, data=self.take(n), method="POST")
            req.add_header("Content-Type", "application/octet-stream")
            try:
                with urllib.request.urlopen(req, timeout=60) as r:
                    return self.send(r.status, r.read(), "application/json")
            except urllib.error.HTTPError as e:
                return self.send(e.code, e.read(), "application/json")
            except Exception:
                return self.json(502, {"ok": False, "error": "PrintWatch isn't answering"})
        if method == "GET" and sub == "/api/audio.pcm":     # live sound: master code only
            if s["role"] != "master":
                return self.json(403, {"ok": False, "error": "Sound needs the master code"})
            return self.audio_proxy()
        if method == "POST" and sub == "/api/upload":
            return self.upload_proxy(query)
        if sub.startswith("/api/") and not sub.startswith(BLOCKED):
            return self.proxy(method, sub + ("?" + query if query else ""))
        if method == "GET" and sub == "/detection.jpg":
            return self.proxy(method, sub)
        return self.send(404, "not found")

    def slicer_part(self, bid):
        """One of the big engine parts of the slicer, only fetched when this device slices or reads STEP itself."""
        etag = (_slicer_page() or {}).get(bid) if bid in ("ssWasm", "occtWasm") else None
        if not etag:
            return self.send(404, "not found")
        if self.headers.get("If-None-Match") == etag:
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        use_gz = "gzip" in (self.headers.get("Accept-Encoding") or "")
        path = os.path.join(SLICER_DIR, bid + (".gz" if use_gz else ""))
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        if use_gz:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(os.path.getsize(path)))
        self.send_header("ETag", etag)
        self.send_header("Cache-Control", "private, no-cache")
        self.end_headers()
        with open(path, "rb") as f:
            while True:
                c = f.read(262144)
                if not c:
                    break
                self.write_all(c)

    def slicer(self):
        """The in-browser slicer (Second Slice). It slices on the viewer's own device; "Send to printer"
        uploads the result through PrintView's normal upload (needs the general code)."""
        etag = (_slicer_page() or {}).get("page")
        if not etag:
            return self.send(404, "The slicer isn't installed on this Pi (second-slice.html missing).")
        # Set before the 304 below too: a browser copies a 304's headers onto its saved copy, so a 304 with
        # the site's strict policy would block the slicer's WebAssembly engine on every later visit.
        # The slicer runs its engine as WebAssembly in background workers made from the page itself.
        self.csp = ("default-src 'self' blob: data:; script-src 'self' 'unsafe-inline' 'unsafe-eval' 'wasm-unsafe-eval' blob: data:; "
                    "worker-src 'self' blob: data:; style-src 'self' 'unsafe-inline'; img-src 'self' blob: data:; "
                    "connect-src 'self' blob: data:; font-src 'self' data:; frame-ancestors 'self'; base-uri 'none'; form-action 'self'")
        if self.headers.get("If-None-Match") == etag:
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        use_gz = "gzip" in (self.headers.get("Accept-Encoding") or "")
        path = os.path.join(SLICER_DIR, "page" + (".gz" if use_gz else ""))
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        if use_gz:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(os.path.getsize(path)))
        self.send_header("ETag", etag)
        self.send_header("Cache-Control", "private, no-cache")     # checks for a new version, re-downloads only if changed
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.end_headers()
        with open(path, "rb") as f:
            while True:
                c = f.read(262144)
                if not c:
                    break
                self.write_all(c)

    def public_streams(self, query):
        try:
            with urllib.request.urlopen(APP + "/api/streams" + ("?" + query if query else ""), timeout=10) as r:
                body = r.read().decode("utf-8", "replace")
        except Exception:
            return self.json(502, {"ok": False, "error": "PrintWatch isn't answering"})
        return self.send(200, redact(body), "application/json")

    def read_only(self, sub, query=""):
        """Status is cached for a second so lots of viewers cost the printer app one request a second.
        Everyone but the master code gets it with the serial numbers taken out."""
        if sub in ("/api/job/plate.png", "/api/job/objects", "/api/job/pickat"):
            return self.proxy("GET", sub + ("?" + query if query else ""))
        if sub == "/api/job":
            try:
                with urllib.request.urlopen(APP + "/api/job", timeout=60) as r:
                    j = json.loads(r.read())
            except Exception:
                return self.json(502, {"ok": False, "error": "PrintWatch isn't answering"})
            if not isinstance(j, dict):
                j = {"found": False}
            return self.json(200, j)
        with _rlock:
            if time.time() - _rcache[1] > 1.0:
                try:
                    with urllib.request.urlopen(APP + "/api/status", timeout=6) as r:
                        j = json.loads(r.read())
                    _rcache[0] = hide_serials(json.dumps(j).encode())   # everything visible, serial numbers hidden
                except Exception:
                    _rcache[0] = b""
                _rcache[1] = time.time()
            body = _rcache[0]
        if not body:
            return self.json(502, {"ok": False, "error": "PrintWatch isn't answering"})
        return self.send(200, body, "application/json")

    def login(self):
        ip = self.ip()
        msg = login_blocked(ip)
        if msg:
            return self.json(429, {"ok": False, "error": msg})
        key = ipkey(ip)
        with _glock:                              # one try at a time, so tries can't be fired off side by side
            if key in _logging_in or len(_logging_in) >= 8:
                return self.json(429, {"ok": False, "error": "One try at a time. Wait a second."})
            _logging_in.add(key)
        try:
            return self._login(ip)
        finally:
            with _glock:
                _logging_in.discard(key)

    def _login(self, ip):
        try:
            code = str(json.loads(self.body() or b"{}").get("code", "")).strip()[:100]
        except (ValueError, AttributeError):
            code = ""
        time.sleep(0.8)  # slow down guessing
        msg = login_blocked(ip)
        if msg:
            return self.json(429, {"ok": False, "error": msg})
        role = None
        if master_code() and hmac.compare_digest(code.encode(), master_code().encode()):
            role = "master"
        elif general_code() and hmac.compare_digest(code.encode(), general_code().encode()):
            role = "general"
        ua = self.headers.get("User-Agent") or ""
        if not role:
            visit(ip, ua, "bad")
            return self.json(403, {"ok": False, "error": login_failed(ip)})
        visit(ip, ua, "ok", role)
        login_ok(ip)
        tok = new_session(role, ip, self.headers.get("User-Agent") or "")
        cookie = f"pw_s={tok}; Path={BASE}; Max-Age={SESSION_DAYS * 86400}; Secure; HttpOnly; SameSite=Strict"
        return self.json(200, {"ok": True, "role": role}, {"Set-Cookie": cookie})

    def admin(self, method, sub, me):
        if method == "GET" and sub == "/admin/state":
            now = time.time()
            with _slock:
                rows = [{"id": v["id"], "role": v["role"], "device": device(v.get("ua")), "ip": v.get("ip"),
                         "seen_s": round(now - v.get("seen", now)), "since": v.get("created"), "me": bool(me) and v["id"] == me["id"]}
                        for v in _sessions.values() if v["exp"] > now and v.get("tag") == tag_for(v.get("role"))]
            rows.sort(key=lambda r: (r["role"] != "master", r["seen_s"]))
            return self.json(200, {"frozen": _state["frozen"], "scare": bool(_state["scare"]), "code_custom": bool(_state.get("code")),
                                   "sessions": rows})
        try:
            b = json.loads(self.body() or b"{}")
        except ValueError:
            b = {}
        if method == "POST" and sub == "/admin/freeze":
            _state["frozen"] = bool(b.get("frozen"))
            _save_state()
            return self.json(200, {"ok": True, "frozen": _state["frozen"]})
        if method == "POST" and sub == "/admin/scare":
            _state["scare"] = bool(b.get("on"))
            _save_state()
            return self.json(200, {"ok": True, "scare": _state["scare"]})
        if method == "POST" and sub == "/admin/code":
            code = str(b.get("code", "")).strip()
            if not (8 <= len(code) <= 32) or not (code.isascii() and code.isalnum()):
                return self.json(400, {"ok": False, "error": "Use 8 to 32 letters or numbers"})
            if code == master_code():
                return self.json(400, {"ok": False, "error": "Can't be the same as the master code"})
            _state["code"] = code
            _save_state()
            drop_role("general")   # everyone on the old code is logged out
            return self.json(200, {"ok": True})
        if sub == "/admin/exercise":
            if method == "GET":
                return self.json(200, exercise_state())
            r = exercise_cmd(b)                  # body was read above
            return self.json(200 if r.get("ok") else 400, r)
        if method == "GET" and sub == "/admin/visitors":
            return self.json(200, {"visitors": visitors_list()})
        if method == "POST" and sub == "/admin/visitors/clear":
            with _vlock:
                _visitors.clear()
                _per_ip.clear()
                with open(VISITF, "w") as fh:
                    json.dump(_visitors, fh)
            return self.json(200, {"ok": True})
        if method == "POST" and sub == "/admin/kick":
            sid = str(b.get("id", ""))
            roles = ("general", "master") if me is None else ("general",)   # only the Pi itself can kick master users
            with _slock:
                for k in [k for k, v in _sessions.items() if v["id"] == sid and v["role"] in roles]:
                    del _sessions[k]
                _save_sessions()
            return self.json(200, {"ok": True})
        if method == "POST" and sub == "/admin/new_link":
            # A new secret link: the old one stops working right away and everyone is logged out.
            global KEY, BASE
            KEY = secrets.token_urlsafe(12)
            with open(KEYF, "w") as f:
                f.write(KEY)
            BASE = "/" + KEY
            with _slock:
                _sessions.clear()
                _save_sessions()
            print("link path: " + BASE, flush=True)
            return self.json(200, {"ok": True, "path": BASE})
        if method == "POST" and sub == "/admin/kick_all" and me is None:
            role = b.get("role")
            if role in ("general", "master"):
                drop_role(role)
            else:
                drop_role("general"); drop_role("master")
            return self.json(200, {"ok": True})
        if method == "POST" and sub == "/admin/master_code" and me is None:     # Pi admin app only
            code = str(b.get("code", "")).strip()
            if not (8 <= len(code) <= 32) or not all(c.isascii() and (c.isalnum() or c in "_-") for c in code):
                return self.json(400, {"ok": False, "error": "Use 8 to 32 letters, numbers, _ or -"})
            if code == general_code():
                return self.json(400, {"ok": False, "error": "Can't be the same as the general code"})
            _state["master"] = code
            _save_state()
            drop_role("master")    # everyone on the old master code is logged out
            return self.json(200, {"ok": True})
        return self.send(404, "not found")

    def upload_proxy(self, query):
        """Stream a print file (up to 500 MB) straight through to PrintView without holding it in memory."""
        import http.client
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        if n <= 0 or n > 500 * 1024 * 1024:
            return self.json(413, {"ok": False, "error": "File too big (500 MB max)"})
        host, port = APP.split("//", 1)[1].split(":")
        c = http.client.HTTPConnection(host, int(port), timeout=300)
        try:
            c.putrequest("POST", "/api/upload?" + query)
            c.putheader("Content-Type", "application/octet-stream")
            c.putheader("Content-Length", str(n))
            c.putheader("X-PV-Web", "1")
            c.endheaders()
            left = n
            while left:
                chunk = self.take(min(65536, left))
                if not chunk:
                    break
                c.send(chunk)
                left -= len(chunk)
            if left:                             # the sender hung up partway
                return self.json(400, {"ok": False, "error": "The upload was cut off"})
            r = c.getresponse()
            return self.send(r.status, r.read().decode(errors="replace"), "application/json")
        except Exception:
            return self.json(502, {"ok": False, "error": "Upload didn't reach PrintView"})
        finally:
            c.close()

    def pislice_proxy(self, method, sub, query):
        """Pass Slice on Pi requests to the slicing service on this Pi (streams the plate, up to 400 MB)."""
        import http.client
        if sub not in ("/start", "/status", "/result", "/step") or (sub in ("/start", "/step")) != (method == "POST"):
            return self.send(404, "not found")
        host, port = PISLICE.split("//", 1)[1].split(":")
        started = False
        c = http.client.HTTPConnection(host, int(port), timeout=330 if sub == "/step" else 120)
        try:
            if method == "POST":
                try:
                    n = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    n = 0
                if n <= 4 or n > 400 * 1024 * 1024:
                    return self.json(413, {"ok": False, "error": "Plate too big to send to the Pi (400 MB max)"})
                c.putrequest("POST", sub)
                c.putheader("Content-Type", "application/octet-stream")
                c.putheader("Content-Length", str(n))
                c.endheaders()
                left = n
                while left:
                    chunk = self.take(min(65536, left))
                    if not chunk:
                        break
                    c.send(chunk)
                    left -= len(chunk)
                if left:
                    return self.json(400, {"ok": False, "error": "The upload was cut off"})
            else:
                c.request("GET", sub + ("?" + query if query else ""))
            r = c.getresponse()
            size = r.getheader("Content-Length")
            if size is None:
                return self.send(r.status, r.read(1 << 20), r.getheader("Content-Type") or "application/json")
            self.send_response(r.status)
            self.send_header("Content-Type", r.getheader("Content-Type") or "application/json")
            self.send_header("Content-Length", size)
            self.send_header("Cache-Control", "no-store")
            started = True
            self.end_headers()
            while True:                          # passed on in pieces, so a huge result never sits in memory here
                chunk = r.read(65536)
                if not chunk:
                    break
                self.wfile.write(chunk)
        except Exception:
            if started:                          # already answering: just hang up
                self.close_connection = True
                return
            return self.json(502, {"ok": False, "error": "The Pi's slicer isn't running. Run the Slice on Pi install on the Pi."})
        finally:
            c.close()

    def audio_proxy(self):
        """Live sound: pass small pieces through right away (the normal proxy waits for 64 KB)."""
        try:
            r = urllib.request.urlopen(APP + "/api/audio.pcm", timeout=15)
        except Exception:
            return self.json(502, {"ok": False, "error": "no sound"})
        try:
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.close_connection = True
            self.end_headers()
            self.connection.settimeout(None)
            while True:
                chunk = r.read1(8192)
                if not chunk:
                    break
                self.wfile.write(chunk)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            r.close()

    def proxy(self, method, sub, data=None):
        if data is None and method == "POST":
            data = self.body()
        req = urllib.request.Request(APP + sub, data=data, method=method)
        req.add_header("X-PV-Web", "1")         # PrintView refuses web-link-blocked paths on its side too
        if data is not None:
            req.add_header("Content-Type", "application/json")
        if method == "GET" and self.headers.get("Range"):
            req.add_header("Range", self.headers["Range"])     # lets videos start fast and seek
        if sub.startswith("/api/files/gcode3d") and "gzip" in (self.headers.get("Accept-Encoding") or ""):
            req.add_header("Accept-Encoding", "gzip")      # pass the gzipped toolpath straight through
        try:
            r = urllib.request.urlopen(req, timeout=180)
        except urllib.error.HTTPError as e:
            r = e
        except Exception:
            return self.json(502, {"ok": False, "error": "PrintWatch isn't answering"})
        try:
            self.send_response(r.status if hasattr(r, "status") else r.code)
            for h in ("Content-Type", "Content-Disposition", "Content-Length", "Content-Encoding", "Accept-Ranges", "Content-Range"):
                if r.headers.get(h):
                    self.send_header(h, r.headers[h])
            self.send_header("Cache-Control", "no-store")
            if not r.headers.get("Content-Length"):
                self.send_header("Connection", "close")
                self.close_connection = True
            self.end_headers()
            while True:  # stream (timelapse downloads can be big)
                chunk = r.read(65536)
                if not chunk:
                    break
                self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            r.close()

    def log_message(self, *a):
        pass


class Owner(H):
    # (local only, no flood limits)
    """Owner port: only on the Pi itself (127.0.0.1:8091). PrintWatch forwards the phone app's
    command center here, so the paired app has master powers without a code."""

    def route(self, method):
        path = self.path.partition("?")[0]
        if path.startswith("/admin/"):
            return self.admin(method, path, None)
        return self.send(404, "not found")


class Server(ThreadingHTTPServer):
    """At most MAX_CONN connections at once; extras are closed straight away instead of piling up."""
    daemon_threads = True
    MAX_CONN = 256
    request_queue_size = 128

    def __init__(self, *a, **k):
        self._slots = threading.BoundedSemaphore(self.MAX_CONN)
        super().__init__(*a, **k)

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


# The jump scare: our own 3D render (four frames side by side, mouth closed to open) and our own synthesized scream.
# Kept in this file because every install mounts camview.py. Only fetched by a page that is about to use it.
SCARE_PIC = (
    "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")
SCARE_SOUND = (
    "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")

threading.Thread(target=Server(("127.0.0.1", int(os.environ.get("OWNER_PORT", "8091"))), Owner).serve_forever,
                 daemon=True).start()

if not general_code():
    print("WARNING: no ACCESS_CODE set", flush=True)
if not MASTER:
    print("WARNING: no MASTER_CODE set, command center is off", flush=True)
for _n, _c in (("general", general_code()), ("master", master_code())):
    if _c and (len(_c) < 8 or _c.isdigit() and len(_c) < 10):
        print(f"WEAK CODE: the {_n} code is short or only numbers", flush=True)
print("link path: " + BASE, flush=True)
Server(("127.0.0.1", PORT), H).serve_forever()
