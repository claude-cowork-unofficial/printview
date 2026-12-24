"""PrintWatch: camera, controls and spaghetti detection for a Bambu P1S in LAN mode."""
import asyncio
import hashlib
import re
import hmac
import io
import json
import logging
import os
import secrets
import shutil
import threading
import time
from pathlib import Path

from aiohttp import web

from .timelapse import Timelapse
from .hms import HMS
from .predict import Predictor
from .scheduler import Scheduler
from .history import History
from .bedctl import BedControl
from .streams import STREAMS
from .camera import BambuCamera
from .dataset import Dataset
from .detector import DetectionLoop
from .printer import BambuPrinter
from . import mem, printer_fixes
printer_fixes.apply()   # printer.py on the Pi is kept as is; the fixed commands are applied from here
from . import sdcard as sd
from . import gcode3d
from .devinfo import DevInfo
from .platecheck import PlateCheck
from .usbcam import USBCam
from .usbaudio import USBAudio
from .printqueue import PrintQueue
from .spools import Spools, mapping_to_slot
from .automation import Automation
from .pifan import PiFan
from . import remote as rm
from .store import Events, Notifier, Settings
from .trainer import Trainer

logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("printwatch")
log.info("printer command fixes applied (%s)", printer_fixes.VERSION)      # update.sh waits for this line

STATIC = Path(__file__).parent / "static"


def env(name, default=None, required=False):
    v = os.environ.get(name, default)
    if required and not v:
        raise SystemExit(f"Missing {name} - set it in .env")
    return v


# ------------------------------------------------------------------ wiring
def build_app():
    ip = env("PRINTER_IP", required=True)
    serial = env("PRINTER_SERIAL", required=True).strip().upper()
    code = env("ACCESS_CODE", required=True).strip()
    data_dir = env("DATA_DIR", "/data")
    os.makedirs(data_dir, exist_ok=True)

    camera = BambuCamera(ip, code, int(env("CAMERA_PORT", "6000")))
    printer = BambuPrinter(ip, serial, code, int(env("MQTT_PORT", "8883")))
    settings = Settings(os.path.join(data_dir, "settings.json"))
    events = Events(os.path.join(data_dir, "events.json"))
    notifier = Notifier(env("NTFY_URL"), env("NTFY_TOKEN"))
    notifier.name_fn = lambda: settings.get("printer_name")
    card = sd.SDCard(ip, code, os.path.join(data_dir, "sdcache"))
    dataset = Dataset(data_dir, float(env("DATASET_MAX_GB", "3")))
    trainer = Trainer(dataset, os.path.join(data_dir, "custom_model.npz"), events)
    detector = DetectionLoop(env("MODEL_PATH", "/models/failure.onnx"),
                             camera, printer, settings, events, notifier, data_dir, dataset, trainer)

    def on_state(old, new, snap):
        detector.on_printer_state(old, new, snap.get("job") or "")
        if old is None:
            return  # first report after startup, not a real transition
        job = snap.get("job") or "Print"
        if new == "FINISH":
            events.add("done", f"Finished: {job}")
            if settings.get("notify_finish"):
                frame, _, _ = camera.latest()
                notifier.send("Print finished", job, tags="white_check_mark", image=frame)
        elif new == "FAILED":
            events.add("fail", f"Failed/stopped: {job}")
            if settings.get("notify_finish"):
                notifier.send("Print failed or stopped", job, priority="high", tags="x")
        elif new == "PAUSE":
            events.add("pause", "Paused")
        elif new == "RUNNING" and old == "PAUSE":
            events.add("resume", "Resumed")
        elif new == "RUNNING":
            events.add("start", f"Started: {job}")

    printer.on_change(on_state)

    app = web.Application(middlewares=[stream_middleware, web_link_middleware, remote_middleware, auth_middleware])
    app["remote_port"] = int(env("REMOTE_PORT", "8443")) if env("REMOTE", "on") != "off" else 0
    app["remote_host"] = (env("REMOTE_HOST") or "").strip()
    app["devices"] = rm.Devices(os.path.join(data_dir, "devices.json"))
    app["throttle"] = rm.Throttle()
    app["upnp"] = rm.UPnP(app["remote_port"]) if app["remote_port"] and env("UPNP", "on") != "off" else None
    if app["remote_port"]:
        app["cert"] = rm.ensure_cert(data_dir)
    app["timelapse"] = Timelapse(camera, printer, data_dir, events, settings)
    app["hms"] = HMS(data_dir)
    app["predict"] = Predictor(printer, data_dir)

    def _sched_start(b):
        ok = _start_from_body(app, b)
        if ok:
            app["events"].add("cmd", f"Scheduled print started: {os.path.basename(str(b.get('path')))}")
        return ok
    app["devinfo"] = DevInfo(printer)
    app["usbcam"] = USBCam()
    app["usbaudio"] = USBAudio()
    app["queue"] = PrintQueue(printer, data_dir, lambda b: _start_from_body(app, b), events)
    app["plate"] = PlateCheck(printer, camera, detector, notifier, events, settings, data_dir)
    app["spools"] = Spools(printer, settings, data_dir)
    app["history"] = History(printer, camera, data_dir, app["timelapse"], resolver=lambda job: _resolve_job_sync(app),
                             spools=app["spools"], cause_fn=lambda: _fail_cause(app))
    app["automation"] = Automation(printer, settings, events)
    app["pifan"] = PiFan(data_dir)
    threading.Thread(target=_weekly_report, args=(app, data_dir), daemon=True, name="report").start()
    app["schedule"] = Scheduler(printer, data_dir, _sched_start, events,
                                lambda t, m: notifier.send(t, m, tags="alarm_clock"))
    app["bedctl"] = BedControl(printer, env("BED_PORT", "/dev/ttyACM0"), data_dir, env("BED_CONTROL", "on") != "off")
    app["camera"], app["printer"], app["settings"] = camera, printer, settings
    app["events"], app["notifier"], app["detector"] = events, notifier, detector
    app["dataset"], app["trainer"] = dataset, trainer
    app["sd"], app["job_hint"] = card, {}
    app["pin"] = (env("APP_PIN") or "").strip()
    app["secret"] = load_secret(data_dir)

    app.router.add_get("/", index)
    app.router.add_get("/login", login_page)
    app.router.add_post("/api/login", login)
    app.router.add_get("/api/status", api_status)
    app.router.add_get("/api/timelapse", api_tl_list)
    app.router.add_post("/api/timelapse/{tid}/render", api_tl_render)
    app.router.add_get("/api/timelapse/{tid}/timelapse.mp4", api_tl_video)
    app.router.add_post("/api/timelapse/export", api_tl_export_start)
    app.router.add_get("/api/timelapse/export", api_tl_export_status)
    app.router.add_get("/api/timelapse/export.mp4", api_tl_export_file)
    app.router.add_get("/api/timelapse/{tid}/thumb.jpg", api_tl_thumb)
    app.router.add_get("/lan/tl/{tid}/{tok}", lan_tl_page)
    app.router.add_post("/api/timelapse/import", api_tl_import)
    app.router.add_get("/lan/tl/{tid}/{tok}/video.mp4", lan_tl_file)
    app.router.add_get("/api/stream", api_stream)
    app.router.add_post("/api/cmd", api_cmd)
    app.router.add_post("/api/settings", api_settings)
    app.router.add_get("/snapshot.jpg", snapshot)
    app.router.add_get("/cam2.jpg", cam2_jpg)
    app.router.add_get("/api/audio.pcm", audio_pcm)
    app.router.add_get("/api/queue", api_queue)
    app.router.add_post("/api/queue", api_queue_add)
    app.router.add_post("/api/queue/next", api_queue_next)
    app.router.add_post("/api/queue/{qid}/remove", api_queue_remove)
    app.router.add_post("/api/queue/{qid}/move", api_queue_move)
    app.router.add_get("/detection.jpg", detection_jpg)
    app.router.add_get("/stream.mjpg", mjpeg)
    app.router.add_post("/api/pair", api_pair)
    app.router.add_get("/api/remote", api_remote)
    app.router.add_post("/api/remote/forget", api_remote_forget)
    app.router.add_get("/api/ping", lambda r: web.json_response({"ok": True, "remote": bool(r.get("remote")), "version": printer_fixes.VERSION}))
    app.router.add_get("/api/idle", api_idle)
    app.router.add_get("/api/files", api_files)
    app.router.add_post("/api/upload", api_upload)
    app.router.add_get("/api/uploads", api_uploads)
    app.router.add_get("/api/files/download", api_file_download)
    app.router.add_post("/api/files/delete", api_file_delete)
    app.router.add_get("/api/trash", api_trash)
    app.router.add_post("/api/trash/restore", api_trash_restore)
    app.router.add_get("/api/files/info", api_file_info)
    app.router.add_get("/api/files/plate.png", api_file_plate)
    app.router.add_get("/api/files/gcode3d", api_file_gcode3d)
    app.router.add_post("/api/print", api_print_start)
    app.router.add_get("/api/schedule", api_schedule)
    app.router.add_get("/api/history", api_history)
    app.router.add_get("/api/history/photo/{name}", api_history_photo)
    app.router.add_post("/api/history/{hid}/note", api_history_note)
    app.router.add_get("/api/stats", api_stats)
    app.router.add_get("/api/stats/public", api_stats_public)
    app.router.add_get("/api/spools", api_spools)
    app.router.add_post("/api/spools/set", api_spools_set)
    app.router.add_post("/api/spools/check", api_spools_check)
    app.router.add_get("/api/pifan", api_pifan)
    app.router.add_post("/api/pifan", api_pifan_set)
    app.router.add_get("/api/report", api_report)
    app.router.add_post("/api/report/send", api_report_send)
    app.router.add_post("/api/schedule", api_schedule_add)
    app.router.add_post("/api/schedule/{jid}/cancel", api_schedule_cancel)
    app.router.add_get("/api/job", api_job)
    app.router.add_get("/api/job/plate.png", api_job_plate)
    app.router.add_get("/api/job/objects", api_job_objects)
    app.router.add_get("/api/job/pickat", api_job_pick_at)
    app.router.add_get("/api/timelapses", api_timelapses)
    app.router.add_get("/api/timelapses/thumb", api_timelapse_thumb)
    app.router.add_get("/api/timelapses/download", api_timelapse_download)
    app.router.add_get("/api/pa", api_pa)
    app.router.add_post("/api/pa", api_pa_cmd)
    app.router.add_get("/api/streams", api_streams)
    app.router.add_get("/api/bed", api_bed)
    app.router.add_post("/api/bed/{what}", api_bed_cmd)
    app.router.add_get("/api/camview/{what}", api_camview)
    app.router.add_post("/api/camview/{what}", api_camview)
    app.router.add_get("/train", train_page)
    app.router.add_get("/api/train", api_train_status)
    app.router.add_post("/api/train", api_train_now)
    app.router.add_post("/api/train/photo", api_train_photo)
    app.router.add_get("/api/plate/photo.jpg", api_plate_photo)
    app.router.add_post("/api/plate/answer", api_plate_answer)
    app.router.add_post("/api/plate/clean_now", api_plate_clean_now)
    app.router.add_get("/api/prints", api_prints)
    app.router.add_get("/api/prints/{pid}", api_print)
    app.router.add_post("/api/prints/{pid}/label", api_label)
    app.router.add_post("/api/prints/{pid}/delete", api_delete)
    app.router.add_get("/api/prints/{pid}/frame/{i}", api_frame)
    app.router.add_static("/static/", STATIC, show_index=False)
    app.router.add_get("/manifest.webmanifest", lambda r: web.FileResponse(
        STATIC / "manifest.webmanifest", headers={"Content-Type": "application/manifest+json"}))
    app.router.add_get("/sw.js", lambda r: web.FileResponse(
        STATIC / "sw.js", headers={"Content-Type": "text/javascript", "Cache-Control": "no-cache"}))

    async def on_startup(_):
        camera.start()
        printer.start()
        app["bedctl"].start()
        detector.start()
        app["automation"].start()
        app["loop"] = asyncio.get_running_loop()
        _kick_uploads(app)          # finish any copies a restart interrupted
        if app["upnp"]:
            app["upnp"].start()
        log.info("PrintWatch up - printer %s (%s)", ip, serial[-4:].rjust(len(serial), "*"))

    app.on_startup.append(on_startup)
    return app


def load_secret(data_dir):
    p = os.path.join(data_dir, ".secret")
    try:
        with open(p) as f:
            return f.read().strip()
    except OSError:
        s = secrets.token_hex(32)
        with open(p, "w") as f:
            f.write(s)
        return s


# ------------------------------------------------------------------ auth (optional PIN)
OPEN_PATHS = ("/login", "/api/login", "/manifest.webmanifest", "/sw.js", "/static/", "/lan/", "/api/idle")


def auth_token(app):
    return hmac.new(app["secret"].encode(), app["pin"].encode(), hashlib.sha256).hexdigest()


QUIET = ("/api/streams", "/snapshot.jpg", "/cam2.jpg", "/api/audio.pcm", "/stream.mjpg", "/api/stream")   # not logged: the stream view itself, video


@web.middleware
async def stream_middleware(request, handler):
    """Log requests to the 'web' data stream: who (web link / phone / browser), what, result, time."""
    t0 = time.time()
    status = 500
    try:
        resp = await handler(request)
        status = resp.status
        return resp
    except web.HTTPException as e:
        status = e.status
        raise
    finally:
        if not request.path.startswith(QUIET):
            peer = request.remote or "?"
            who = "web link" if peer in ("127.0.0.1", "::1") and not request.get("remote") else \
                  "phone (away)" if request.get("remote") else "home " + peer
            STREAMS.add("web", f"{who} > Pi  {request.method} {request.path_qs[:120]}  -> {status}  {int((time.time() - t0) * 1000)} ms")


@web.middleware
async def web_link_middleware(request, handler):
    """Requests passed on by the public web link (camview marks them). Second line of defence:
    even if something slipped past camview's own checks, these never work from the web link."""
    if request.headers.get("X-PV-Web") and request.remote in ("127.0.0.1", "::1"):
        request["web"] = True
        if request.path.startswith(WEB_BLOCKED):
            raise web.HTTPForbidden(text="not from the web link")
    return await handler(request)


WEB_BLOCKED = ("/api/pair", "/api/remote", "/api/login", "/api/camview", "/api/bed/", "/api/timelapse/import", "/lan/")


@web.middleware
async def remote_middleware(request, handler):
    """Requests on the remote (HTTPS) port must carry a paired device key."""
    app = request.app
    sock = request.transport.get_extra_info("sockname") if request.transport else None
    is_remote = bool(app["remote_port"] and sock and sock[1] == app["remote_port"])
    request["remote"] = is_remote
    if not is_remote:
        return await handler(request)
    ip = request.remote or "?"
    if ip in ("127.0.0.1", "::1"):  # via Tailscale Funnel: use the real caller
        ip = request.headers.get("X-Forwarded-For", "").split(",")[-1].strip() or ip   # last entry: the one the proxy added
    if app["throttle"].is_blocked(ip):
        raise web.HTTPForbidden(text="blocked")
    auth = request.headers.get("Authorization", "")
    token = auth[7:] if auth.startswith("Bearer ") else request.query.get("k", "")
    if not app["devices"].check(token):
        app["throttle"].fail(ip)
        raise web.HTTPUnauthorized(text="pair this phone on your home Wi-Fi first")
    if request.path in ("/api/pair", "/api/remote/forget"):
        raise web.HTTPForbidden(text="only from home Wi-Fi")
    return await handler(request)


@web.middleware
async def auth_middleware(request, handler):
    app = request.app
    if request.get("remote") or not app["pin"] or request.path.startswith(OPEN_PATHS):
        return await handler(request)
    if hmac.compare_digest(request.cookies.get("pw_auth", ""), auth_token(app)):
        return await handler(request)
    if request.path.startswith("/api/") or request.path.endswith((".jpg", ".mjpg")):
        raise web.HTTPUnauthorized()
    raise web.HTTPFound("/login")


async def login_page(request):
    return web.FileResponse(STATIC / "login.html")


async def login(request):
    app = request.app
    try:
        body = await request.json()
    except ValueError:
        body = {}
    await asyncio.sleep(0.4)  # slow down guessing
    if not app["pin"] or hmac.compare_digest(str(body.get("pin", "")), app["pin"]):
        resp = web.json_response({"ok": True})
        if app["pin"]:
            resp.set_cookie("pw_auth", auth_token(app), max_age=60 * 60 * 24 * 365,
                            httponly=True, samesite="Strict")
        return resp
    return web.json_response({"ok": False}, status=403)


# ------------------------------------------------------------------ pages / api
async def index(request):
    return web.FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})


def _ago(sec):
    sec = int(sec)
    return f"{sec // 86400} days" if sec >= 2 * 86400 else f"{sec // 3600} h" if sec >= 3600 else f"{max(1, sec // 60)} min"


def _pi_health():
    """The Pi's own CPU temperature, memory and storage (readable from inside the container)."""
    out = {}
    try:
        with open("/sys/class/thermal/thermal_zone0/temp") as f:
            out["temp"] = round(int(f.read()) / 1000, 1)
    except (OSError, ValueError):
        out["temp"] = None
    try:
        mem = {}
        with open("/proc/meminfo") as f:
            for line in f:
                k, v = line.split(":", 1)
                mem[k] = int(v.split()[0]) // 1024
        out["mem_used_mb"], out["mem_total_mb"] = mem["MemTotal"] - mem["MemAvailable"], mem["MemTotal"]
    except (OSError, ValueError, KeyError):
        pass
    try:
        du = shutil.disk_usage(os.environ.get("DATA_DIR", "/data"))
        out["disk_free_gb"], out["disk_total_gb"] = round(du.free / 1e9), round(du.total / 1e9)
    except OSError:
        pass
    try:
        with open("/proc/uptime") as f:
            out["up_h"] = round(float(f.read().split()[0]) / 3600, 1)
    except (OSError, ValueError):
        pass
    return out


def full_status(app):
    return {
        "t": int(time.time()),
        "printer": app["printer"].status(),
        "camera": app["camera"].status(),
        "detector": app["detector"].status(),
        "settings": app["settings"].data,
        "training": {"trained": app["trainer"].model is not None,
                     "summary": (app["trainer"].report or {}).get("message"),
                     "review": app["dataset"].counts()["review"]},
        "notify": app["notifier"].enabled,
        "events": app["events"].list(15),
        "bedctl": app["bedctl"].status(),
        "timelapse": app["timelapse"].status(),
        "hms": app["hms"].status(app["printer"]),
        "predict": app["predict"].status(),
        "schedule": {"next": app["schedule"].next_up()},
        "device": app["devinfo"].status(),
        "plate": app["plate"].status(),
        "cam2": app["usbcam"].status(),
        "audio": app["usbaudio"].status(),
        "queue": app["queue"].status(),
        "automation": app["automation"].status(),
        "pifan": app["pifan"].status(),
        "pi": _pi_health(),
        "name": app["settings"].get("printer_name") or "",
    }


def _lan_token(app, tid):
    return hmac.new(app["secret"].encode() if isinstance(app["secret"], str) else app["secret"],
                    ("tl:" + tid).encode(), hashlib.sha256).hexdigest()[:24]


def _lan_ip(app):
    """The Pi's address on the home network (the one it uses to reach the printer)."""
    import socket
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sk:
            sk.connect((env("PRINTER_IP", "192.168.1.1"), 9))
            return sk.getsockname()[0]
    except OSError:
        return None


async def api_tl_list(request):
    tl = request.app["timelapse"]
    items = tl.list()
    for it in items:
        it["lan_token"] = _lan_token(request.app, it["id"])
    return web.json_response({"status": tl.status(), "items": items,
                              "lan": {"ip": _lan_ip(request.app), "port": int(env("PORT", "8080"))}})


async def api_tl_import(request):
    """Add a finished video (from the Pi admin app) to the Videos list. Not reachable through the web link."""
    if request.get("remote") or request.get("web"):
        raise web.HTTPForbidden()
    name = re.sub(r'[\\/:*?"<>|\r\n]+', "_", os.path.basename(request.query.get("name", "video")))
    name = re.sub(r"(?i)\.(mp4|mov|m4v)$", "", name)[:120] or "video"
    root = request.app["timelapse"].root
    d = os.path.join(root, time.strftime("%Y-%m-%d_%H%M%S"))
    k = 1
    while os.path.exists(d):
        k += 1
        d = os.path.join(root, time.strftime("%Y-%m-%d_%H%M%S") + f"-{k}")
    os.makedirs(os.path.join(d, "frames"))
    tmp, got = os.path.join(d, "upload.tmp"), 0
    try:
        with open(tmp, "wb") as f:
            async for chunk in request.content.iter_chunked(1 << 20):
                got += len(chunk)
                if got > 8 * 1024 ** 3:
                    raise ValueError("too big (8 GB max)")
                f.write(chunk)
        if got < 1000:
            raise ValueError("empty file")
        os.replace(tmp, os.path.join(d, "timelapse.mp4"))
        with open(os.path.join(d, "meta.json"), "w") as f:
            json.dump({"job": name, "frames": 0, "t": int(time.time()), "done": True, "imported": True}, f)
    except Exception as e:  # noqa: BLE001
        shutil.rmtree(d, ignore_errors=True)
        return web.json_response({"ok": False, "error": str(e)}, status=400)
    request.app["timelapse"]._make_web(os.path.basename(d))
    return web.json_response({"ok": True, "id": os.path.basename(d), "name": name, "mb": round(got / 1e6, 1)})


async def lan_tl_page(request):
    """Home-network fast download: a plain http page that starts the download itself (a secure page
    can't start an http download directly without the browser complaining)."""
    tid, tok = request.match_info["tid"], request.match_info["tok"]
    if not hmac.compare_digest(tok, _lan_token(request.app, tid)) or not request.app["timelapse"].video_path(tid):
        raise web.HTTPNotFound(text="Link not valid (or not on the home network)")
    url = f"/lan/tl/{tid}/{tok}/video.mp4"
    return web.Response(content_type="text/html", text=f"""<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width">
<title>Downloading</title><body style="background:#0b0c0e;color:#eee;font:16px system-ui;display:grid;place-items:center;height:90vh;text-align:center">
<div>Downloading over your home network...<br><br><a style="color:#ffb224" href="{url}">Tap here if it doesn't start</a></div>
<script>location.href="{url}"</script>""")


async def lan_tl_file(request):
    tid, tok = request.match_info["tid"], request.match_info["tok"]
    if not hmac.compare_digest(tok, _lan_token(request.app, tid)):
        raise web.HTTPNotFound()
    return _tl_file(request.app, tid, dl=True)


async def api_tl_render(request):
    ok = request.app["timelapse"].render(request.match_info["tid"])
    return web.json_response({"ok": ok}, status=200 if ok else 404)


async def api_tl_thumb(request):
    p = request.app["timelapse"].thumb_path(request.match_info["tid"])
    if not p:
        raise web.HTTPNotFound()
    return web.FileResponse(p, headers={"Cache-Control": "max-age=3600"})


# ------------------------------------------------------------ export: all timelapses in one video
_export = {"state": "idle", "pct": 0, "msg": "", "count": 0}


def _export_path(app):
    d = os.path.join(os.path.dirname(app["timelapse"].root), "tl_export")
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, "All_timelapses.mp4")


async def api_tl_export_start(request):
    """Join every full-quality timelapse (oldest first) into one video. Stream copy, so no quality is lost;
    if the videos don't match (size or codec), they are re-encoded at high quality instead."""
    app = request.app
    if _export["state"] == "running":
        return web.json_response(dict(_export, ok=True))
    root = app["timelapse"].root
    vids = []
    for name in sorted(os.listdir(root)):
        v = os.path.join(root, name, "timelapse.mp4")
        if not name.startswith(".") and os.path.exists(v) and os.path.getsize(v) > 0:
            vids.append(v)
    if not vids:
        return web.json_response({"ok": False, "error": "No finished timelapses yet"}, status=400)
    _export.update(state="running", pct=0, msg="Joining %d timelapses" % len(vids), count=len(vids))
    asyncio.get_running_loop().run_in_executor(None, _export_run, _export_path(app), vids)
    return web.json_response(dict(_export, ok=True))


def _probe(v):
    """(format key, duration). The key holds everything that must match for a stream-copy join."""
    import subprocess
    try:
        r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                            "stream=codec_name,profile,width,height,pix_fmt,r_frame_rate,time_base:format=duration",
                            "-of", "json", v], capture_output=True, text=True, timeout=60)
        j = json.loads(r.stdout or "{}")
        st = (j.get("streams") or [{}])[0]
        if not st.get("width"):
            return None, 0.0
        key = (st.get("codec_name"), st.get("profile"), st.get("width"), st.get("height"), st.get("pix_fmt"),
               st.get("r_frame_rate"), st.get("time_base"))
        return key, float((j.get("format") or {}).get("duration") or 0)
    except Exception:  # noqa: BLE001
        return None, 0.0


def _ffmpeg(cmd, done_s, part_s, total_s):
    """Run ffmpeg with -progress on stdout, update the export percentage, return stderr tail on failure."""
    import subprocess
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    for line in p.stdout:
        if line.startswith("out_time_us="):
            try:
                t = min(part_s, int(line.split("=")[1]) / 1e6)
                _export["pct"] = min(99, int((done_s + t) / total_s * 100))
            except ValueError:
                pass
    err = p.stderr.read()
    return None if p.wait() == 0 else ((err or "ffmpeg failed").strip().splitlines() or ["ffmpeg failed"])[-1][:200]


def _export_run(out, vids):
    """Videos already in the most common format are copied untouched. Any that differ (older render settings,
    imported videos) are converted one at a time to exactly that format (cached), then everything is joined with
    a stream copy. One video at a time keeps memory low on the Pi; a video that can't be read is skipped."""
    import shutil
    import tempfile
    from collections import Counter
    tmp = out + ".part.mp4"
    work = tempfile.mkdtemp(prefix="tlexport_", dir=os.path.dirname(out))
    cache = os.path.join(os.path.dirname(out), ".export_cache")
    os.makedirs(cache, exist_ok=True)
    try:
        info = [(v,) + _probe(v) for v in vids]
        skipped = [v for v, k, _d in info if k is None]
        info = [x for x in info if x[1] is not None]
        if not info:
            raise RuntimeError("None of the timelapse videos could be read")
        ref = Counter(k for _v, k, _d in info).most_common(1)[0][0]
        _c, _prof, w, h, pix, rate, tb = ref
        timescale = str(int(tb.split("/")[1])) if tb and "/" in tb else "15360"
        conv = [x for x in info if x[1] != ref]
        total = sum(d for _v, k, d in conv) + sum(d for _v, k, d in info) * 0.05 or 1.0
        done = 0.0
        parts = []
        for i, (v, k, d) in enumerate(info):
            if k == ref:
                parts.append(v)
                continue
            st = os.stat(v)
            name = "%d_%d_%s.mp4" % (int(st.st_mtime), st.st_size, os.path.basename(os.path.dirname(v)))
            c = os.path.join(cache, name)
            if not os.path.exists(c):
                _export["msg"] = "Converting %d of %d older videos to match" % (conv.index((v, k, d)) + 1, len(conv))
                cpart = c + ".part.mp4"
                vf = (f"fps={rate},scale={w}:{h}:force_original_aspect_ratio=decrease:flags=lanczos,"
                      f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1,format={pix}")
                err = _ffmpeg(["nice", "-n", "19", "ffmpeg", "-y", "-loglevel", "error", "-i", v, "-an", "-vf", vf,
                               "-c:v", "libx264", "-preset", "medium", "-crf", "18", "-pix_fmt", pix,
                               "-video_track_timescale", timescale, "-threads", "2",
                               "-progress", "pipe:1", "-nostats", cpart], done, d, total)
                if err:
                    skipped.append(v)
                    try:
                        os.remove(cpart)
                    except OSError:
                        pass
                    done += d
                    continue
                os.replace(cpart, c)
            parts.append(c)
            done += d
        _export["msg"] = "Joining %d videos" % len(parts)
        lst = os.path.join(work, "list.txt")
        with open(lst, "w") as fh:
            for v in parts:
                fh.write("file '%s'\n" % v.replace("'", "'\\''"))
        err = _ffmpeg(["nice", "-n", "19", "ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0",
                       "-i", lst, "-map", "0:v", "-c", "copy", "-movflags", "+faststart",
                       "-progress", "pipe:1", "-nostats", tmp], done, total - done, total)
        if err or not os.path.exists(tmp):
            raise RuntimeError(err or "join failed")
        os.replace(tmp, out)
        # drop cached conversions of videos that no longer exist
        keep = {os.path.basename(p) for p in parts}
        for n in os.listdir(cache):
            if n not in keep:
                try:
                    os.remove(os.path.join(cache, n))
                except OSError:
                    pass
        _export.update(state="done", pct=100, count=len(parts), skipped=len(skipped),
                       msg="Ready" + (" (%d unreadable video(s) left out)" % len(skipped) if skipped else ""),
                       bytes=os.path.getsize(out), made=int(time.time()))
    except Exception as e:  # noqa: BLE001
        _export.update(state="error", msg=str(e)[:200])
        try:
            os.remove(tmp)
        except OSError:
            pass
    finally:
        shutil.rmtree(work, ignore_errors=True)


async def api_tl_export_status(request):
    out = _export_path(request.app)
    st = dict(_export)
    if st["state"] != "running" and os.path.exists(out):
        st.update(ready=True, bytes=os.path.getsize(out), made=int(os.path.getmtime(out)))
    return web.json_response(st)


async def api_tl_export_file(request):
    out = _export_path(request.app)
    if not os.path.exists(out):
        raise web.HTTPNotFound()
    return web.FileResponse(out, headers={"Content-Type": "video/mp4",
                                          "Content-Disposition": 'attachment; filename="All_timelapses.mp4"'})


async def api_tl_video(request):
    return _tl_file(request.app, request.match_info["tid"], request.query.get("web") == "1", request.query.get("dl") == "1")


def _tl_file(app, tid, light=False, dl=False):
    # One light copy is made at a time: opening many videos at once must not start many conversions on the Pi.
    tl = app["timelapse"]
    if light and getattr(tl, "_web_busy", None) and "/" not in tid and ".." not in tid \
            and not os.path.exists(os.path.join(tl.root, tid, "timelapse_web.mp4")):
        light = False
    p = tl.video_path(tid, web=light)
    if not p:
        raise web.HTTPNotFound()
    job = (app["timelapse"]._meta(os.path.join(app["timelapse"].root, tid)).get("job") or tid)
    name = re.sub(r"(?i)(\.gcode)?\.3mf$", "", os.path.basename(str(job))) or "timelapse"
    name = re.sub(r'[\\/:*?"<>|\r\n]+', "_", name)[:120] + ".mp4"
    from urllib.parse import quote
    disp = ("attachment" if dl else "inline") + \
        f'; filename="{name.encode("ascii", "replace").decode().replace("?", "_")}"; filename*=UTF-8\'\'{quote(name)}'
    return web.FileResponse(p, headers={"Content-Type": "video/mp4", "Content-Disposition": disp})   # Range works


STARTED = time.time()


def not_idle(app):
    """Why PrintView must not be restarted right now (a restart cuts the bed relay for a while), or None."""
    p = app["printer"].status()
    if p.get("busy"):                       # also when it can't be reached: it may well be printing on
        return "a print is running"
    if p.get("state") not in ("IDLE", "FINISH", "FAILED"):
        if not p.get("connected") and time.time() - STARTED > 900:
            return None                     # never seen since the start: switched off
        return "the printer's state isn't known yet"
    if not p.get("connected"):
        return None                         # it said it was done, then it was switched off
    if (p.get("bed_target") or 0) > 0 or (p.get("nozzle_target") or 0) > 0:
        return "the printer is heating"
    nxt = app["schedule"].next_up()
    if nxt and nxt["at"] - time.time() < 900:
        return "a scheduled print starts soon"
    if (app.get("upload_state") or {}).get("current") or _upload_queue():
        return "a file is on its way to the printer"
    if _export["state"] == "running" or getattr(app["timelapse"], "rendering", None):
        return "a video is being made"
    return None


async def api_idle(request):
    """For tools/autoupdate.sh."""
    why = not_idle(request.app)
    return web.json_response({"idle": why is None, "why": why})


async def api_status(request):
    return web.json_response(full_status(request.app))


async def api_stream(request):
    """Server-sent events: status every second."""
    resp = web.StreamResponse(headers={
        "Content-Type": "text/event-stream", "Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
    await resp.prepare(request)
    try:
        while True:
            await resp.write(f"data: {json.dumps(full_status(request.app))}\n\n".encode())
            await asyncio.sleep(1)
    except (ConnectionResetError, asyncio.CancelledError):
        pass
    return resp


COMMANDS = {
    "pause": lambda p, b: p.pause(),
    "resume": lambda p, b: p.resume(),
    "stop": lambda p, b: p.stop(),
    "light_on": lambda p, b: p.light(True),
    "light_off": lambda p, b: p.light(False),
    "refresh": lambda p, b: p.pushall(),
    "speed": lambda p, b: p.set_speed(b.get("level")),
    "fan": lambda p, b: p.set_fan(b.get("fan"), b.get("percent", 0)),
    "temp": lambda p, b: p.set_temp(b.get("target"), b.get("value", 0)),
    "home": lambda p, b: p.home(),
    "jog": lambda p, b: p.jog(str(b.get("axis", "")), b.get("mm", 0)),
    "motors_off": lambda p, b: p.motors_off(),
    "ams_load": lambda p, b: p.ams_load(b.get("tray")),
    "ams_unload": lambda p, b: p.ams_unload(),
    "ams_resume": lambda p, b: p.ams_control("resume"),
    "ams_reset": lambda p, b: p.ams_control("reset"),
    "gcode": lambda p, b: p.console(b.get("gcode", "")),
    "extrude": lambda p, b: p.extrude(b.get("mm", 0)),
    "skip": lambda p, b: p.skip_objects(b.get("objects") or []),
    "ams_setting": lambda p, b: p.ams_setting(b.get("slot"), str(b.get("type", "PLA")), str(b.get("color", "")),
                                              b.get("min", 190), b.get("max", 230), str(b.get("idx", ""))),
    "ams_rfid": lambda p, b: p.ams_read_rfid(b.get("slot")),
    "ams_dry": lambda p, b: p.ams_dry(b.get("unit", 129), bool(b.get("on", True)), str(b.get("filament", "PLA")),
                                      b.get("temp", 55), b.get("hours", 4), bool(b.get("rotate", True))),
    "ams_options": lambda p, b: p.ams_user_setting(b.get("startup_read"), b.get("tray_read"), b.get("remain_calc")),
    "option": lambda p, b: p.print_option(str(b.get("name")), b.get("value")),
    "calibrate": lambda p, b: p.calibrate(b.get("bed"), b.get("vibration"), b.get("motor")),
}
LOGGED = {"pause": "Pause", "resume": "Resume", "stop": "Stop", "speed": "Speed change", "home": "Home",
          "ams_load": "AMS load", "ams_unload": "AMS unload", "gcode": "G-code", "skip": "Skip objects",
          "calibrate": "Calibration", "ams_setting": "AMS slot setting", "ams_dry": "AMS drying"}


async def api_cmd(request):
    body = await request.json()
    action = body.get("action")
    if action not in COMMANDS:
        return web.json_response({"ok": False, "error": "unknown action"}, status=400)
    printer = request.app["printer"]
    if action == "stop" and body.get("confirm") != "STOP":
        return web.json_response({"ok": False, "error": "stop needs confirmation"}, status=400)
    if action == "gcode" and not str(body.get("gcode", "")).strip():
        return web.json_response({"ok": False, "error": "empty G-code"}, status=400)
    if action == "ams_unload" and printer.busy:
        return web.json_response({"ok": False, "error": "can't unload while printing"}, status=409)
    try:
        ok = COMMANDS[action](printer, body)
    except PermissionError as e:
        return web.json_response({"ok": False, "error": str(e)}, status=409)
    except (ValueError, TypeError) as e:
        return web.json_response({"ok": False, "error": str(e)}, status=400)
    if action in LOGGED:
        detail = ""
        if action == "speed":
            detail = f": {['', 'Silent', 'Standard', 'Sport', 'Ludicrous'][int(body.get('level'))]}"
        elif action == "gcode":
            detail = f": {str(body.get('gcode', '')).strip().splitlines()[0][:40]}"
        request.app["events"].add("cmd", f"{LOGGED[action]}{detail} sent from app" if ok
                                  else f"{LOGGED[action]} failed: printer offline")
    return web.json_response({"ok": bool(ok), "error": None if ok else "printer not connected"},
                             status=200 if ok else 503)


async def api_settings(request):
    body = await request.json()
    return web.json_response(request.app["settings"].update(body))


async def snapshot(request):
    frame, fid, _ = request.app["camera"].latest()
    if not frame:
        raise web.HTTPServiceUnavailable(text="no camera frame yet")
    etag = f'"{fid}"'
    if request.headers.get("If-None-Match") == etag:
        raise web.HTTPNotModified()
    return web.Response(body=frame, content_type="image/jpeg",
                        headers={"Cache-Control": "no-cache", "ETag": etag})


async def api_queue(request):
    return web.json_response({"items": request.app["queue"].list()})


async def api_queue_add(request):
    try:
        it = request.app["queue"].add(await request.json())
    except (ValueError, TypeError) as e:
        return web.json_response({"ok": False, "error": str(e)}, status=400)
    return web.json_response({"ok": True, "item": it})


async def api_queue_next(request):
    try:
        b = await request.json()
    except Exception:  # noqa: BLE001
        b = {}
    app = request.app
    if not b.get("force"):
        q = app["queue"].list()
        if not q:
            return web.json_response({"ok": False, "error": "the queue is empty"}, status=400)
        reasons, photo = [], False
        if app["settings"].get("plate_check_next") and app["settings"].get("plate_check") is not False:
            r = await _run(app["plate"].check_now, q[0]["name"])
            if not r.get("ok"):
                reasons += r.get("reasons") or []
                photo = True
        try:
            reasons += await _spool_warnings(app, q[0]["body"])
        except Exception:  # noqa: BLE001
            pass
        if reasons:
            return web.json_response({"ok": False, "error": "Check before starting: " + "; ".join(reasons),
                                      "preflight": {"reasons": reasons, "photo": photo}}, status=409)
    try:
        it = await _run(app["queue"].start_next)
    except PermissionError as e:
        return web.json_response({"ok": False, "error": str(e)}, status=409)
    except (ValueError, TypeError) as e:
        return web.json_response({"ok": False, "error": str(e)}, status=400)
    return web.json_response({"ok": True, "item": it})


async def api_queue_remove(request):
    return web.json_response({"ok": request.app["queue"].remove(request.match_info["qid"])})


async def api_queue_move(request):
    b = await request.json()
    return web.json_response({"ok": request.app["queue"].move(request.match_info["qid"], int(b.get("delta", 0)))})


async def audio_pcm(request):
    """Live microphone: raw 16 kHz mono signed 16-bit little-endian PCM, until the listener hangs up."""
    au = request.app["usbaudio"]
    sub = au.subscribe(asyncio.get_running_loop())
    resp = web.StreamResponse(headers={"Content-Type": "application/octet-stream", "Cache-Control": "no-store",
                                       "X-Audio-Rate": "16000", "X-Accel-Buffering": "no"})
    await resp.prepare(request)
    try:
        while True:
            try:
                data = await asyncio.wait_for(sub[1].get(), timeout=10)
            except asyncio.TimeoutError:
                break                               # no sound for 10 s: mic gone
            await resp.write(data)
    except (ConnectionResetError, asyncio.CancelledError):
        pass
    finally:
        au.unsubscribe(sub)
    return resp


async def cam2_jpg(request):
    """Latest picture from the USB camera (starts it if nobody was watching)."""
    cam = request.app["usbcam"]
    frame, fid, t = cam.latest()
    for _ in range(40):                       # just started: wait up to ~4 s for the first picture
        if frame and time.time() - t < 10:
            break
        await asyncio.sleep(0.1)
        frame, fid, t = cam.latest()
    if not frame or time.time() - t > 10:
        return web.Response(status=503, text=cam.error or "USB camera starting")
    etag = f'"u{fid}"'
    if request.headers.get("If-None-Match") == etag:
        raise web.HTTPNotModified()
    return web.Response(body=frame, content_type="image/jpeg", headers={"Cache-Control": "no-cache", "ETag": etag})


async def detection_jpg(request):
    d = request.app["detector"]
    if not d.last_detection_jpeg:
        raise web.HTTPNotFound()
    return web.Response(body=d.last_detection_jpeg, content_type="image/jpeg",
                        headers={"Cache-Control": "no-cache"})


async def mjpeg(request):
    """Standard MJPEG stream - works in browsers, VLC, Home Assistant, etc."""
    cam = request.app["camera"]
    boundary = "frame"
    resp = web.StreamResponse(headers={
        "Content-Type": f"multipart/x-mixed-replace; boundary={boundary}", "Cache-Control": "no-cache"})
    await resp.prepare(request)
    last = -1
    try:
        while True:
            frame, fid, _ = cam.latest()
            if frame and fid != last:
                last = fid
                await resp.write(
                    f"--{boundary}\r\nContent-Type: image/jpeg\r\nContent-Length: {len(frame)}\r\n\r\n".encode()
                    + frame + b"\r\n")
            await asyncio.sleep(0.1)
    except (ConnectionResetError, asyncio.CancelledError):
        pass
    return resp


# ------------------------------------------------------------------ training / labeling
async def train_page(request):
    return web.FileResponse(STATIC / "train.html", headers={"Cache-Control": "no-cache"})


async def api_train_status(request):
    return web.json_response(request.app["trainer"].status())


async def api_train_now(request):
    request.app["trainer"].start_now()
    await asyncio.sleep(0.2)
    return web.json_response(request.app["trainer"].status())


async def api_plate_photo(request):
    p = request.app["plate"].photo()
    if not p:
        raise web.HTTPNotFound()
    return web.FileResponse(p, headers={"Cache-Control": "no-store"})


async def api_plate_answer(request):
    b = await request.json()
    try:
        r = await _run(request.app["plate"].answer, bool(b.get("clear")))
    except ValueError as e:
        return web.json_response({"ok": False, "error": str(e)}, status=400)
    return web.json_response({"ok": True, "result": r})


async def api_plate_clean_now(request):
    try:
        n = await _run(request.app["plate"].save_now_clean)
    except ValueError as e:
        return web.json_response({"ok": False, "error": str(e)}, status=400)
    return web.json_response({"ok": True, "clean_examples": n})


async def api_train_photo(request):
    """One spaghetti picture (raw JPEG/PNG body). Runs it through the detector and keeps it as a failure example."""
    data = await request.read()
    if not data or len(data) > 8_000_000:
        return web.json_response({"ok": False, "error": "send one picture, up to 8 MB"}, status=400)

    def work():
        from PIL import Image
        img = Image.open(io.BytesIO(data))
        img.load()
        img = img.convert("RGB")
        dets, feats = request.app["detector"].model.detect(img)
        if feats is None:
            raise ValueError("the detector gave no features for this picture")
        m = request.app["dataset"].add_photo(img, feats, sum(c for c, _ in dets))
        return m["n"], round(max([c for c, _ in dets] or [0]), 2)
    try:
        n, conf = await _run(work)
    except Exception as e:  # noqa: BLE001
        return web.json_response({"ok": False, "error": f"couldn't use that picture: {e}"}, status=400)
    request.app["trainer"].schedule()
    return web.json_response({"ok": True, "photos": n, "obico_saw": conf})


async def api_prints(request):
    ds = request.app["dataset"]
    out = []
    for m in ds.list():
        if m.get("source") == "upload":       # uploaded photos have their own card
            continue
        m = dict(m)
        m["thumb"] = None if m.get("frames_pruned") or not m["n"] else max(0, m["n"] // 2)
        out.append(m)
    return web.json_response(out)


async def api_print(request):
    ds = request.app["dataset"]
    pid = request.match_info["pid"]
    try:
        m = ds.meta(pid)
    except ValueError:
        raise web.HTTPBadRequest()
    if not m:
        raise web.HTTPNotFound()
    ticks = await asyncio.get_running_loop().run_in_executor(None, ds.ticks, pid)
    return web.json_response({"meta": m, "ticks": ticks})


async def api_label(request):
    body = await request.json()
    try:
        m = request.app["dataset"].set_label(request.match_info["pid"], body.get("label"), body.get("fail_start"))
    except KeyError:
        raise web.HTTPNotFound()
    except (ValueError, TypeError) as e:
        return web.json_response({"ok": False, "error": str(e)}, status=400)
    return web.json_response({"ok": True, "meta": m})


async def api_delete(request):
    try:
        request.app["dataset"].delete(request.match_info["pid"])
    except ValueError as e:
        return web.json_response({"ok": False, "error": str(e)}, status=400)
    return web.json_response({"ok": True})


async def api_frame(request):
    try:
        p = request.app["dataset"].frame_path(request.match_info["pid"], int(request.match_info["i"]))
    except ValueError:
        raise web.HTTPBadRequest()
    if not os.path.exists(p):
        raise web.HTTPNotFound()
    return web.FileResponse(p, headers={"Cache-Control": "max-age=86400"})


# ------------------------------------------------------------------ pressure advance (K) per slot
async def api_pa(request):
    p = request.app["printer"]
    try:
        entries = await _run(p.pa_list)
    except Exception as e:  # noqa: BLE001
        return web.json_response({"ok": False, "error": str(e)}, status=502)
    st = p.status()
    return web.json_response({"ok": True, "table": st.get("pa_table"), "nozzle": p._nozzle(), "entries": entries})


async def api_pa_cmd(request):
    b = await request.json()
    p = request.app["printer"]
    act = b.get("action")
    try:
        if act == "set":
            r = await _run(p.pa_set, int(b.get("slot")), float(b.get("k")), str(b.get("name") or ""))
            request.app["events"].add("cmd", f"K {r['k']:.3f} saved to slot {int(b.get('slot')) % 4 + 1 if int(b.get('slot')) != 254 else 'ext'}")
        elif act == "select":
            r = await _run(p.pa_select, int(b.get("slot")), int(b.get("cali_idx")), str(b.get("filament_id") or ""))
        elif act == "delete":
            r = await _run(p.pa_delete, int(b.get("cali_idx")), str(b.get("filament_id") or ""))
        else:
            return web.json_response({"ok": False, "error": "unknown action"}, status=400)
    except (ValueError, TypeError) as e:
        return web.json_response({"ok": False, "error": str(e)}, status=400)
    except Exception as e:  # noqa: BLE001
        return web.json_response({"ok": False, "error": str(e)}, status=502)
    return web.json_response({"ok": True, "result": r})


# ------------------------------------------------------------------ data streams (phone app)
async def api_streams(request):
    try:
        since = int(request.query.get("since", "0"))
    except ValueError:
        since = 0
    return web.json_response(STREAMS.since(since))


# ------------------------------------------------------------------ bed servo (Arduino) workaround
async def api_bed(request):
    b = request.app["bedctl"]
    return web.json_response({**b.status(), "log": b.log_lines()})


async def api_bed_cmd(request):
    """Test buttons and fault reset: home network page only (not the remote port, not the web link)."""
    if request.get("remote"):
        raise web.HTTPForbidden(text="home network only")
    b = request.app["bedctl"]
    what = request.match_info["what"]
    try:
        body = await request.json()
    except ValueError:
        body = {}
    if what == "reset":
        b.reset()
    elif what == "test":
        try:
            b.test(str(body.get("mode", "")), float(body.get("seconds", 60)))
        except (ValueError, TypeError) as e:
            return web.json_response({"ok": False, "error": str(e)}, status=400)
    else:
        raise web.HTTPNotFound()
    return web.json_response({"ok": True, **b.status()})


# ------------------------------------------------------------------ public web link (camview) command center
CAMVIEW_OWNER = os.environ.get("CAMVIEW_OWNER", "http://127.0.0.1:8091")


async def api_camview(request):
    """The phone app's command center for the public web link: freeze, change code, who's logged in.
    Forwards to camview's owner port, which only listens on the Pi itself."""
    import aiohttp
    what = request.match_info["what"]
    if what not in ("state", "freeze", "code", "kick", "exercise"):
        raise web.HTTPNotFound()
    data = await request.read() if request.method == "POST" else None
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8)) as s:
            async with s.request(request.method, f"{CAMVIEW_OWNER}/admin/{what}", data=data,
                                 headers={"Content-Type": "application/json"}) as r:
                return web.Response(body=await r.read(), status=r.status, content_type="application/json")
    except Exception:  # noqa: BLE001
        return web.json_response({"ok": False, "error": "The web link isn't running on the Pi"}, status=502)


# ------------------------------------------------------------------ SD card / jobs / timelapses
def _run(fn, *a):
    return asyncio.get_running_loop().run_in_executor(None, fn, *a)


def _sd_error(e):
    log.warning("sd card: %s", e)
    return web.json_response({"ok": False, "error": f"SD card: {e}"}, status=502)


UPLOAD_MAX = 500 * 1024 * 1024
MIN_FREE = 2 * 1024 ** 3          # uploads never take the last 2 GB of the Pi's disk


async def api_upload(request):
    """Raw file body; ?name=part.gcode.3mf. Saved on the Pi first (fast), then the Pi copies it to the
    printer's SD card in the background, one file at a time. GET /api/uploads shows how that's going."""
    name = os.path.basename((request.query.get("name") or "").replace("\\", "/")).strip()
    name = re.sub(r'[^\w .()+\-]', "_", name)[:120]
    if not re.search(r"\.(3mf|gcode)$", name, re.I):
        return web.json_response({"ok": False, "error": "Only .gcode.3mf, .3mf or .gcode files"}, status=400)
    qdir = _upload_dir()
    tmp = os.path.join(qdir, f".incoming-{time.time_ns()}.part")
    size = 0
    if shutil.disk_usage(qdir).free < UPLOAD_MAX + MIN_FREE or len(_upload_queue()) >= 20:
        return web.json_response({"ok": False, "error": "The Pi is nearly full or still copying other files. Try again later"},
                                 status=507)
    try:
        with open(tmp, "wb") as out:
            async for chunk in request.content.iter_chunked(65536):
                size += len(chunk)
                if size > UPLOAD_MAX:
                    raise ValueError("File too big (500 MB max)")
                out.write(chunk)
        if size < 100:
            raise ValueError("Empty file")
        final = os.path.join(qdir, f"{time.time_ns()}__{name}")
        os.replace(tmp, final)
    except Exception as e:  # noqa: BLE001
        try:
            os.remove(tmp)
        except OSError:
            pass
        return web.json_response({"ok": False, "error": str(e)}, status=413 if "big" in str(e) else 400)
    request.app["events"].add("cmd", f"Received {name} ({size // 1024} KB), sending it to the printer")
    _kick_uploads(request.app)
    return web.json_response({"ok": True, "queued": True, "name": name, "path": "/" + name, "size": size})


def _upload_dir():
    d = os.path.join(env("DATA_DIR", "/data"), "uploads", "queue")
    os.makedirs(d, exist_ok=True)
    return d


def _upload_queue():
    d = _upload_dir()
    return sorted(n for n in os.listdir(d) if "__" in n and not n.startswith("."))


def _kick_uploads(app):
    t = app.get("upload_task")
    if t is None or t.done():
        app["upload_task"] = asyncio.ensure_future(_upload_worker(app))


async def _upload_worker(app):
    """Copies queued files from the Pi to the printer's SD card, oldest first. Files stay on the Pi
    until they're on the card, so nothing is lost if the printer or the Pi restarts."""
    st = app.setdefault("upload_state", {"current": None, "done": [], "failed": []})
    while True:
        q = _upload_queue()
        if not q:
            st["current"] = None
            return
        fn = q[0]
        name = fn.split("__", 1)[1]
        path = os.path.join(_upload_dir(), fn)
        st["current"] = name
        err = None
        for attempt in range(3):
            try:
                await _run(app["sd"].upload, path, name)
                err = None
                break
            except Exception as e:  # noqa: BLE001
                err = str(e)[:160]
                await asyncio.sleep(15)
        try:
            if err:
                os.remove(path)
            else:
                await _run(app["sd"].adopt, path, "/" + name)
        except OSError:
            try:
                os.remove(path)
            except OSError:
                pass
        if err:
            st["failed"] = (st["failed"] + [{"name": name, "error": err, "t": int(time.time())}])[-20:]
            app["events"].add("cmd", f"Couldn't copy {name} to the printer: {err}")
        else:
            st["done"] = (st["done"] + [{"name": name, "t": int(time.time())}])[-20:]
            app["events"].add("cmd", f"Copied {name} to the printer's SD card")


async def api_uploads(request):
    st = request.app.get("upload_state") or {"current": None, "done": [], "failed": []}
    q = [n.split("__", 1)[1] for n in _upload_queue()]
    cur = st.get("current")
    return web.json_response({"ok": True, "current": cur, "waiting": [n for n in q if n != cur] if cur else q,
                              "done": st["done"], "failed": st["failed"]})


async def _known_file(app, path):
    files = await _run(app["sd"].models)
    return next((f for f in files if f["path"] == path), None)


async def api_file_download(request):
    path = request.query.get("path", "")
    try:
        f = await _known_file(request.app, path)
        if not f:
            raise web.HTTPNotFound()
        local = await _run(request.app["sd"].fetch, path, f.get("size"))
    except web.HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        return _sd_error(e)
    return web.FileResponse(local, headers={"Content-Type": "application/octet-stream",
                                            "Content-Disposition": f'attachment; filename="{f["name"]}"'})


async def api_file_delete(request):
    b = await request.json()
    path = str(b.get("path") or "")
    if request.app["printer"].status().get("busy") and path.endswith(os.path.basename(request.app["printer"].status().get("file") or "\0")):
        return web.json_response({"ok": False, "error": "That file is printing right now"}, status=409)
    try:
        f = await _known_file(request.app, path)
        if not f:
            return web.json_response({"ok": False, "error": "File not found on the SD card"}, status=404)
        # keep a copy on the Pi first (Recently deleted), so a delete can always be undone
        local = await _run(request.app["sd"].fetch, path, f.get("size"))
        tdir = os.path.join(env("DATA_DIR", "/data"), "trash")
        os.makedirs(tdir, exist_ok=True)
        await _run(shutil.copyfile, local, os.path.join(tdir, time.strftime("%Y%m%d-%H%M%S__") + f["name"]))
        await _run(request.app["sd"].delete, path)
    except Exception as e:  # noqa: BLE001
        return _sd_error(e)
    request.app["events"].add("cmd", f"Deleted {os.path.basename(path)} from the SD card")
    return web.json_response({"ok": True})


def _trash_dir():
    d = os.path.join(env("DATA_DIR", "/data"), "trash")
    os.makedirs(d, exist_ok=True)
    return d


async def api_trash(request):
    d = _trash_dir()
    items = []
    for n in sorted(os.listdir(d), reverse=True):
        p = os.path.join(d, n)
        if "__" in n and os.path.isfile(p):
            items.append({"id": n, "name": n.split("__", 1)[1], "deleted": n.split("__", 1)[0],
                          "size": os.path.getsize(p)})
    return web.json_response({"items": items})


async def api_trash_restore(request):
    b = await request.json()
    n = os.path.basename(str(b.get("id") or ""))
    p = os.path.join(_trash_dir(), n)
    if "__" not in n or not os.path.isfile(p):
        return web.json_response({"ok": False, "error": "Not in Recently deleted"}, status=404)
    try:
        await _run(request.app["sd"].upload, p, n.split("__", 1)[1])
    except Exception as e:  # noqa: BLE001
        return _sd_error(e)
    os.remove(p)
    request.app["events"].add("cmd", f"Restored {n.split('__', 1)[1]} to the SD card")
    return web.json_response({"ok": True})


async def api_files(request):
    try:
        files = await _run(request.app["sd"].models, request.query.get("refresh") == "1")
    except Exception as e:  # noqa: BLE001
        return _sd_error(e)
    return web.json_response(files)


def _model_path(path):
    """Only print files on the printer's card, never any other file on it."""
    if not path.lower().endswith(sd.MODEL_EXT) or not _sd_path_ok(path, "/") or not path.isprintable() \
            or os.path.dirname(path) not in sd.MODEL_DIRS or len(path) > 300:
        raise ValueError("not a print file")
    return path


async def _plates(app, path):
    _model_path(path)
    local = await _run(app["sd"].fetch, path)
    return local, await _run(sd.parse_3mf, local)


async def api_file_info(request):
    path = request.query.get("path", "")
    try:
        _, plates = await _plates(request.app, path)
    except Exception as e:  # noqa: BLE001
        return _sd_error(e)
    return web.json_response({"path": path, "plates": plates})


async def api_file_plate(request):
    path, idx = request.query.get("path", ""), int(request.query.get("plate", "1"))
    try:
        if idx == 0:      # list picture: read just the picture out of the file on the printer
            size = next((m["size"] for m in await _run(request.app["sd"].models) if m["path"] == path), None)
            if size is None:
                raise web.HTTPNotFound()
            png = await _run(request.app["sd"].thumb, path, size)
        else:
            local = await _run(request.app["sd"].fetch, _model_path(path))
            png = await _run(sd.plate_png, local, idx)
    except web.HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        return _sd_error(e)
    if not png:
        raise web.HTTPNotFound()
    return web.Response(body=png, content_type="image/png", headers={"Cache-Control": "max-age=3600"})


_G3D_LOCK = asyncio.Lock()


async def api_file_gcode3d(request):
    """Toolpath of one sliced plate for the 3D viewer (see gcode3d.py for the format)."""
    path, idx = request.query.get("path", ""), int(request.query.get("plate", "1"))
    try:
        local = await _run(request.app["sd"].fetch, _model_path(path))
        async with _G3D_LOCK:          # one parse at a time, the Pi has better things to do
            data = await _run(gcode3d.build, local, idx, os.path.join(env("DATA_DIR", "/data"), "g3d"))
    except Exception as e:  # noqa: BLE001
        return _sd_error(e)
    if not data:
        return web.json_response({"error": "This plate isn't sliced, so there is no toolpath to show."}, status=404)
    hdr = {"Cache-Control": "max-age=3600"}
    if "gzip" in request.headers.get("Accept-Encoding", ""):
        hdr["Content-Encoding"] = "gzip"
    else:
        import gzip
        data = gzip.decompress(data)
    return web.Response(body=data, content_type="application/octet-stream", headers=hdr)


STARTED_AT = time.time()


def build_report(app, days=7):
    h = app["history"].stats(time.time() - days * 86400)
    bc = app["bedctl"].status() or {}
    tl = app["timelapse"].status()
    us = (bc.get("uno_status") or {})
    lines = [
        f"Prints: {h['prints']} ({h['done']} done, {h['failed']} failed), {h['hours']} h printing",
        *([f"Bed controller: {'FAULT: ' + str(bc.get('fault')) if bc.get('fault') else 'OK'}, Uno glitches {us.get('X', '?')}"] if bc.get("enabled") else []),
        f"Disk: {tl.get('free_gb')} GB free",
        f"PrintView software running {_ago(time.time() - STARTED_AT)} (since its last restart or update), Pi on for {_ago((_pi_health().get('up_h') or 0) * 3600)}, printer {'online' if app['printer'].status().get('connected') else 'OFFLINE'}",
    ]
    return {"days": days, "lines": lines, "stats": h}


def _weekly_report(app, data_dir):
    mark = os.path.join(data_dir, "report_last.txt")
    while True:
        time.sleep(600)
        try:
            lt = time.localtime()
            last = float(open(mark).read()) if os.path.exists(mark) else 0
            if lt.tm_wday == 6 and lt.tm_hour >= 18 and time.time() - last > 5 * 86400:   # Sundays 6 PM
                r = build_report(app)
                app["notifier"].send("Weekly PrintView report", "\n".join(r["lines"]), tags="bar_chart")
                with open(mark, "w") as f:
                    f.write(str(time.time()))
        except Exception:  # noqa: BLE001
            log.exception("weekly report failed")


async def api_report(request):
    return web.json_response(build_report(request.app, int(request.query.get("days", 7))))


async def api_report_send(request):
    if not request.app["notifier"].enabled:
        return web.json_response({"ok": False, "error": "Phone notifications aren't set up (NTFY_URL)"}, status=409)
    r = build_report(request.app)
    request.app["notifier"].send("PrintView report", "\n".join(r["lines"]), tags="bar_chart")
    return web.json_response({"ok": True})


def _job_filaments(plate, mapping, use_ams, trays=None):
    """Filaments of a plate with the slot each one is printed from."""
    out = []
    for fl in plate.get("filaments") or []:
        slot = None
        if mapping and 0 < fl["id"] <= len(mapping):
            slot = mapping_to_slot(mapping[fl["id"] - 1])
        elif not use_ams:
            slot = 254
        out.append({"id": fl["id"], "type": fl.get("type"), "color": fl.get("color"), "used_g": fl.get("used_g"),
                    "used_m": fl.get("used_m"), "g": fl.get("used_g"), "slot": slot})
    return out


async def _spool_warnings(app, body):
    _, plates = await _plates(app, str(body.get("path", "")))
    pl = next((p for p in plates if p["index"] == int(body.get("plate", 1))), None)
    if not pl:
        return []
    fil = _job_filaments(pl, body.get("ams_mapping") or [], bool(body.get("use_ams", True)))
    return app["spools"].check(fil)


def _guess_slots(app, fil):
    """Prints started from Bambu Studio: no mapping known, so match each filament to a loaded spool
    of the same type with the closest color."""
    ams = app["printer"].status().get("ams") or {}
    trays = [t for t in ams.get("trays") or [] if not t.get("empty")]
    if ams.get("external") and ams["external"].get("type"):
        trays.append(ams["external"])

    def dist(a, b):
        try:
            a, b = a.lstrip("#"), b.lstrip("#")
            return sum((int(a[i:i + 2], 16) - int(b[i:i + 2], 16)) ** 2 for i in (0, 2, 4))
        except (ValueError, AttributeError, IndexError):
            return 10 ** 6
    for f in fil:
        same = [t for t in trays if (t.get("type") or "").upper() == (f.get("type") or "").upper()]
        if same:
            f["slot"] = min(same, key=lambda t: dist(f.get("color") or "", t.get("color") or ""))["slot"]
    return fil


def _resolve_job_sync(app):
    """Runs in a thread when a print starts: find its file and plate on the SD card."""
    loop = app.get("loop")
    if not loop:
        return None
    j = asyncio.run_coroutine_threadsafe(_current_job(app), loop).result(180)
    if not j or not j.get("plate"):
        return None
    hint = app["job_hint"]
    from_app = hint.get("path") == j["path"] and time.time() - hint.get("t", 0) < 6 * 3600
    mapping = hint.get("mapping") if from_app else None
    use_ams = hint.get("use_ams", True) if from_app else True
    fil = _job_filaments(j["plate"], mapping, use_ams)
    if not from_app:
        fil = _guess_slots(app, fil)
    return {"path": j["path"], "plate": j["plate"].get("index"), "seconds": j["plate"].get("seconds"),
            "filaments": fil, "mapping": None, "use_ams": use_ams}


def _fail_cause(app):
    if app["detector"].acted:
        return "Spaghetti detected"
    pc = app["plate"].result or {}
    if pc.get("ok") is False and time.time() - pc.get("t", 0) < 1800 and app["settings"].get("plate_pause"):
        return "Plate wasn't clear"
    try:
        items = app["hms"].status(app["printer"]).get("items") or []
    except Exception:  # noqa: BLE001
        items = []
    if items:
        return "Printer error: " + str(items[0].get("text") or items[0].get("code"))[:120]
    if app["printer"].status().get("print_error"):
        return "Printer error " + format(app["printer"].status()["print_error"] & 0xFFFFFFFF, "08X")
    if not app["printer"].status().get("connected"):
        return "Printer went offline"
    return "Stopped (by you or on the printer)"


async def api_history_note(request):
    b = await request.json()
    try:
        it = request.app["history"].note(request.match_info["hid"], b.get("note"), b.get("stars"))
    except (ValueError, TypeError) as e:
        return web.json_response({"ok": False, "error": str(e)}, status=400)
    return web.json_response({"ok": True, "item": it})


async def api_stats(request):
    try:
        days = int(request.query.get("days", "0"))
    except ValueError:
        days = 0
    since = time.time() - days * 86400 if days > 0 else 0
    st = request.app["history"].full_stats(since, request.app["settings"].get("currency") or "$")
    st["days"] = days
    return web.json_response(st)


async def api_stats_public(request):
    """The small stats card everyone sees on the web link (no money)."""
    if not request.app["settings"].get("public_stats"):
        return web.json_response({"enabled": False})
    h = request.app["history"]
    lt = time.localtime()
    month0 = time.mktime((lt.tm_year, lt.tm_mon, 1, 0, 0, 0, 0, 0, -1))
    m, a = h.full_stats(month0), h.full_stats(0)
    pick = lambda x: {k: x[k] for k in ("prints", "done", "success_pct", "hours", "grams")}
    return web.json_response({"enabled": True, "name": request.app["settings"].get("printer_name") or "",
                              "month": pick(m), "all": pick(a)})


async def api_spools(request):
    app = request.app
    return web.json_response({"spools": app["spools"].view(), "prices": app["settings"].get("prices"),
                              "currency": app["settings"].get("currency")})


async def api_spools_set(request):
    b = await request.json()
    try:
        rows = request.app["spools"].set(b.get("slot"), b.get("grams"), b.get("full"))
    except (ValueError, TypeError) as e:
        return web.json_response({"ok": False, "error": str(e)}, status=400)
    return web.json_response({"ok": True, "spools": rows})


async def api_spools_check(request):
    """Before a start: will the loaded spools last, and what will it cost?"""
    b = await request.json()
    app = request.app
    try:
        _, plates = await _plates(app, str(b.get("path", "")))
    except Exception as e:  # noqa: BLE001
        return _sd_error(e)
    pl = next((p for p in plates if p["index"] == int(b.get("plate", 1))), None)
    if not pl:
        return web.json_response({"warnings": [], "cost": None})
    fil = _job_filaments(pl, b.get("ams_mapping") or [], bool(b.get("use_ams", True)))
    return web.json_response({"warnings": app["spools"].check(fil), "cost": app["spools"].cost(fil),
                              "currency": app["settings"].get("currency"),
                              "grams": round(sum(f.get("g") or 0 for f in fil), 1)})


async def api_pifan(request):
    return web.json_response(request.app["pifan"].status())


async def api_pifan_set(request):
    b = await request.json()
    try:
        return web.json_response(request.app["pifan"].set(b.get("mode"), b.get("pct")))
    except (ValueError, TypeError) as e:
        return web.json_response({"ok": False, "error": str(e)}, status=400)


async def api_history(request):
    return web.json_response({"items": request.app["history"].list()})


async def api_history_photo(request):
    p = request.app["history"].photo_path(request.match_info["name"])
    if not p:
        raise web.HTTPNotFound()
    return web.FileResponse(p, headers={"Content-Type": "image/jpeg", "Cache-Control": "max-age=86400"})


def _start_from_body(app, b):
    ok = app["printer"].start_print(str(b.get("path", "")), int(b.get("plate", 1)), b.get("ams_mapping") or [],
                                    bool(b.get("use_ams", True)), bool(b.get("timelapse", False)),
                                    bool(b.get("bed_leveling", True)), bool(b.get("flow_cali", False)),
                                    bool(b.get("vibration_cali", True)))
    if ok:
        app["job_hint"].update(path=b.get("path"), plate=int(b.get("plate", 1)), t=time.time(),
                                      mapping=b.get("ams_mapping") or [], use_ams=bool(b.get("use_ams", True)))
        try:
            lvl = int(b.get("speed") or 2)
        except (TypeError, ValueError):
            lvl = 2
        if lvl in (1, 3, 4):
            threading.Thread(target=_speed_when_running, args=(app, lvl), daemon=True, name="startspeed").start()
    return ok


def _speed_when_running(app, lvl):
    """The printer resets the speed when a print starts, so set it once printing has really begun
    (after heating and calibration), then once more a minute later in case the first layer reset it."""
    pr = app["printer"]
    t0 = time.time()
    while time.time() - t0 < 3 * 3600:
        time.sleep(5)
        st = pr.status()
        if st.get("state") in ("FINISH", "FAILED", "IDLE") and time.time() - t0 > 120:
            return
        if st.get("state") == "RUNNING" and (st.get("layer") or 0) >= 1:
            for _ in range(2):
                try:
                    pr.set_speed(lvl)
                except Exception:  # noqa: BLE001
                    pass
                time.sleep(60)
                if pr.status().get("speed_level") == lvl:
                    break
            app["events"].add("cmd", f"Speed set to {SPEED_NAMES.get(lvl, lvl)} for this print")
            return


SPEED_NAMES = {1: "Silent", 2: "Standard", 3: "Sport", 4: "Ludicrous"}


async def api_schedule(request):
    return web.json_response({"items": request.app["schedule"].list()})


async def api_schedule_add(request):
    b = await request.json()
    at = b.pop("at", None)
    try:
        job = request.app["schedule"].add(b, at)
    except (ValueError, TypeError) as e:
        return web.json_response({"ok": False, "error": str(e)}, status=400)
    return web.json_response({"ok": True, "job": job})


async def api_schedule_cancel(request):
    ok = request.app["schedule"].cancel(request.match_info["jid"])
    return web.json_response({"ok": ok, "error": None if ok else "not waiting"}, status=200 if ok else 404)


async def api_print_start(request):
    b = await request.json()
    try:
        ok = _start_from_body(request.app, b)      # same path as the queue and schedule, so Speed counts here too
    except PermissionError as e:
        return web.json_response({"ok": False, "error": str(e)}, status=409)
    except (ValueError, TypeError) as e:
        return web.json_response({"ok": False, "error": str(e)}, status=400)
    if ok:
        request.app["events"].add("cmd", f"Print started from app: {os.path.basename(str(b.get('path')))}")
    return web.json_response({"ok": bool(ok), "error": None if ok else "printer not connected"},
                             status=200 if ok else 503)


async def _current_job(app):
    """Find the running job's 3MF on the SD card so we can show its plate and objects."""
    st = app["printer"].status()
    job = (st.get("job") or "").strip()
    hint = app["job_hint"]
    path, plate = None, None
    if hint.get("path") and job and job in os.path.basename(hint["path"]):
        path, plate = hint["path"], hint.get("plate")
    if not path and job:
        files = await _run(app["sd"].models)
        for f in files:
            if f["title"] == job or f["name"] == job:
                path = f["path"]
                break
    if not path:
        return None
    local, plates = await _plates(app, path)
    m = re.search(r"plate_(\d+)", st.get("file") or "")
    if m:
        plate = int(m.group(1))
    sliced = [pl for pl in plates if pl["sliced"]]
    if plate is None and len(sliced) == 1:
        plate = sliced[0]["index"]
    pl = next((x for x in plates if x["index"] == plate), sliced[0] if sliced else None)
    return {"path": path, "local": local, "plate": pl, "skipped": st.get("skipped") or [], "job": job}


async def api_job(request):
    try:
        j = await _current_job(request.app)
    except Exception as e:  # noqa: BLE001
        return _sd_error(e)
    if not j or not j["plate"]:
        return web.json_response({"found": False})
    pl = j["plate"]
    objs = [dict(o, skipped=o["id"] in j["skipped"]) for o in pl["objects"]]
    try:
        pick = (await _job_pick(j))[0] is not None
    except Exception:  # noqa: BLE001
        pick = False
    return web.json_response({"found": True, "pick": pick, "path": j["path"], "plate": pl["index"], "objects": objs,
                              "filaments": pl["filaments"], "seconds": pl["seconds"], "weight_g": pl["weight_g"]})


_pick_cache = {}


async def _job_pick(j):
    """(ids grid, background) for the running job's plate, cached per file."""
    key = (j["local"], os.path.getmtime(j["local"]), j["plate"]["index"])
    if key not in _pick_cache:
        _pick_cache.clear()
        oids = [o["id"] for o in j["plate"]["objects"]]
        _pick_cache[key] = await _run(sd.pick_layer, j["local"], j["plate"]["index"], oids)
    return _pick_cache[key]


async def api_job_plate(request):
    try:
        j = await _current_job(request.app)
        png = None
        if j and j["plate"]:
            sel = [int(x) for x in request.query.get("sel", "").split(",") if x.strip().isdigit()]
            ids, bg = await _job_pick(j)
            if ids is not None and (sel or j["skipped"]):
                png = await _run(sd.highlight_png, ids, bg, sel, set(j["skipped"]))
            if png is None:
                png = await _run(sd.plate_png, j["local"], j["plate"]["index"])
    except Exception as e:  # noqa: BLE001
        return _sd_error(e)
    if not png:
        raise web.HTTPNotFound()
    return web.Response(body=png, content_type="image/png", headers={"Cache-Control": "max-age=600"})


async def api_job_pick_at(request):
    """Which object is at a spot on the plate picture (x and y from 0 to 1)."""
    try:
        j = await _current_job(request.app)
        if not j or not j["plate"]:
            return web.json_response({"id": 0})
        ids, _bg = await _job_pick(j)
        if ids is None:
            return web.json_response({"id": 0, "pick": False})
        h, w = ids.shape
        x, y = float(request.query.get("x", -1)), float(request.query.get("y", -1))
        cx, cy = int(x * w), int(y * h)
        best = 0
        for r in range(0, 13, 2):   # nearest object within a few pixels, so a near miss still picks it
            ys, xs = slice(max(0, cy - r), min(h, cy + r + 1)), slice(max(0, cx - r), min(w, cx + r + 1))
            vals = ids[ys, xs]
            vals = vals[vals > 0]
            if vals.size:
                import numpy as np
                u, c = np.unique(vals, return_counts=True)
                best = int(u[c.argmax()])
                break
        return web.json_response({"id": best, "pick": True})
    except Exception as e:  # noqa: BLE001
        return _sd_error(e)


_objmap_cache = {}


async def api_job_objects(request):
    """Top-down map of where each object of the running job is on the plate, for picking what to skip."""
    try:
        j = await _current_job(request.app)
        if not j or not j["plate"]:
            raise web.HTTPNotFound()
        key = (j["local"], os.path.getmtime(j["local"]), j["plate"]["index"])
        if key not in _objmap_cache:
            _objmap_cache.clear()
            _objmap_cache[key] = await _run(sd.object_map, j["local"], j["plate"]["index"])
        return web.json_response(_objmap_cache[key], headers={"Cache-Control": "max-age=600"})
    except web.HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        return _sd_error(e)


async def api_timelapses(request):
    try:
        vids = await _run(request.app["sd"].timelapses, request.query.get("refresh") == "1")
    except Exception as e:  # noqa: BLE001
        return _sd_error(e)
    return web.json_response(vids)


def _sd_path_ok(path, prefix):
    return path.startswith(prefix) and ".." not in path


_sdthumb_busy = set()
_sdthumb_pool = None   # one background thread, so thumbnail fetches never crowd out other work


async def api_timelapse_thumb(request):
    """Thumbnail of a timelapse on the printer's SD card. Reading it from the printer over FTP can take many
    seconds each, and the phone app waited on them before it would start a video download. So answer at once:
    from the Pi's copy if there is one, otherwise 404 now and fetch it in the background for next time."""
    import hashlib as _h
    path = request.query.get("path", "")
    if not _sd_path_ok(path, "/timelapse/"):
        raise web.HTTPBadRequest()
    d = os.path.join(env("DATA_DIR", "/data"), "sdthumbs")
    f = os.path.join(d, _h.sha1(path.encode()).hexdigest() + ".jpg")
    if os.path.exists(f):
        return web.FileResponse(f, headers={"Content-Type": "image/jpeg", "Cache-Control": "max-age=86400"})
    if path not in _sdthumb_busy and len(_sdthumb_busy) < 50:
        _sdthumb_busy.add(path)
        sdc = request.app["sd"]

        def fetch():
            try:
                data = sdc.read_small(path)
                os.makedirs(d, exist_ok=True)
                with open(f + ".tmp", "wb") as fh:
                    fh.write(data)
                os.replace(f + ".tmp", f)
            except Exception:  # noqa: BLE001
                pass
            finally:
                _sdthumb_busy.discard(path)
        global _sdthumb_pool
        if _sdthumb_pool is None:
            from concurrent.futures import ThreadPoolExecutor
            _sdthumb_pool = ThreadPoolExecutor(max_workers=1)
        _sdthumb_pool.submit(fetch)
    return web.Response(status=404, text="not ready", headers={"Cache-Control": "no-store"})


async def api_timelapse_download(request):
    path = request.query.get("path", "")
    if not _sd_path_ok(path, "/timelapse/"):
        raise web.HTTPBadRequest()
    size = next((v["size"] for v in await _run(request.app["sd"].timelapses) if v["path"] == path), None)
    name = os.path.basename(path)
    ctype = "video/mp4" if name.lower().endswith(".mp4") else "video/x-msvideo"
    resp = web.StreamResponse(headers={"Content-Type": ctype,
                                       "Content-Disposition": f'attachment; filename="{name}"'})
    if size:
        resp.content_length = size
    await resp.prepare(request)
    loop = asyncio.get_running_loop()
    q = asyncio.Queue(maxsize=32)
    cancelled = threading.Event()

    def chunk(data):
        if cancelled.is_set():
            raise ConnectionAbortedError("phone disconnected")
        asyncio.run_coroutine_threadsafe(asyncio.wait_for(q.put(data), 60), loop).result()

    def worker():
        try:
            request.app["sd"].stream(path, chunk)
        except Exception as e:  # noqa: BLE001
            log.info("timelapse transfer ended: %s", e)
        finally:
            if not cancelled.is_set():
                asyncio.run_coroutine_threadsafe(q.put(None), loop).result()

    fut = loop.run_in_executor(None, worker)
    try:
        while True:
            data = await q.get()
            if data is None:
                break
            await resp.write(data)
    except (ConnectionResetError, asyncio.CancelledError):
        cancelled.set()
        while not q.empty():
            q.get_nowait()
    await fut
    return resp


# ------------------------------------------------------------------ remote access
def _remote_info(app):
    up = app["upnp"]
    host = app["remote_host"] or (up.external_ip if up else None)
    return {"enabled": bool(app["remote_port"]), "port": app["remote_port"], "host": host,
            "fingerprint": app["cert"][2] if app["remote_port"] else None,
            "upnp": None if not up else {"mapped": up.mapped, "error": up.error, "external_ip": up.external_ip,
                                         "lan_ip": up.lan_ip},
            "cgnat": bool(host and rm.cgnat(host)),
            "devices": app["devices"].public()}


async def api_pair(request):
    """Give this phone a key for remote access. Only on the home network."""
    if request.get("remote") or request.get("web") or not rm.is_private(request.remote or ""):
        raise web.HTTPForbidden(text="pair from your home Wi-Fi")
    app = request.app
    if not app["remote_port"]:
        return web.json_response({"ok": False, "error": "remote access is turned off on the Pi"}, status=400)
    try:
        body = await request.json()
    except ValueError:
        body = {}
    token = app["devices"].pair(str(body.get("name", "phone")))
    app["events"].add("cmd", f"Phone paired for remote access: {str(body.get('name', 'phone'))[:30]}")
    return web.json_response({"ok": True, "token": token, **_remote_info(app)})


async def api_remote(request):
    info = _remote_info(request.app)
    if request.get("remote"):
        info.pop("devices", None)
    return web.json_response(info)


async def api_remote_forget(request):
    if request.get("remote") or not rm.is_private(request.remote or ""):
        raise web.HTTPForbidden()
    body = await request.json()
    request.app["devices"].remove(str(body.get("id", "")))
    return web.json_response({"ok": True})


def main():
    import ssl
    mem.tune()
    app = build_app()

    async def serve():
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        await web.TCPSite(runner, env("HOST", "0.0.0.0"), int(env("PORT", "8080"))).start()
        log.info("home network: http://<pi>:%s", env("PORT", "8080"))
        if app["remote_port"]:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.minimum_version = ssl.TLSVersion.TLSv1_2
            ctx.load_cert_chain(app["cert"][0], app["cert"][1])
            await web.TCPSite(runner, "0.0.0.0", app["remote_port"], ssl_context=ctx).start()
            log.info("remote access: https port %d (paired phones only), cert sha256 %s...",
                     app["remote_port"], app["cert"][2][:16])
        while True:
            await asyncio.sleep(3600)

    asyncio.run(serve())


if __name__ == "__main__":
    main()
