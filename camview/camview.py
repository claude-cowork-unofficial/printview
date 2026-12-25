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
_state.pop("scare", None)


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
        if method == "GET" and sub == "/me":
            s = session(self.cookie(), self.ip())
            return self.json(200, {"unlocked": bool(s), "role": s and s["role"], "frozen": _state["frozen"]})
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
            return self.json(200, {"frozen": _state["frozen"], "code_custom": bool(_state.get("code")),
                                   "sessions": rows})
        try:
            b = json.loads(self.body() or b"{}")
        except ValueError:
            b = {}
        if method == "POST" and sub == "/admin/freeze":
            _state["frozen"] = bool(b.get("frozen"))
            _save_state()
            return self.json(200, {"ok": True, "frozen": _state["frozen"]})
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
