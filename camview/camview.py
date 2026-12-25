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
    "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InWlniLnrywdtPfhrR+gAEFSQICLSrlKaI3RYSfI4no6AGE0BpcHYcVDrJ6mPrrcOU5NodHyVEZJXxKtcKJysGDxVQlASgryImJfCrjqSVxFxZGluPnYw8KgJMqATtQF+FAKw6vzoSes6Rx43lStTEFNRTMuMTAwVVVVVVVVVVVVVVVVVVVVVVVVVf/7YMTngIzsqUKsJGzB+xVmlYYh2FVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVUxBTUUzLjEwMFVVVVVVVVVVVVVVVVVVVVVVVVVVVf/7YMTsAQ14fyrHpM6Bf4xhzPYJMFVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVV"
    "VVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVf/7YsSHA8AAAaQAAAAgAAA0gAAABFVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVU=")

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
