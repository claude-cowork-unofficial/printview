"""Printer-command fixes that must reach every Pi.

The Pi keeps its own copy of printer.py (it has local changes that are not on GitHub), so updates
used to leave it untouched and printer fixes never arrived. This module is always updated and,
at startup, puts the fixed versions of these commands onto the printer class, whatever printer.py
the Pi has. Each command matches what Bambu Studio / Orca send:

- AMS HT slots (PrintView numbers the HT tray unit_id*4, e.g. 512) are sent as ams_id 128+, slot 0
- start print: ams_mapping + ams_mapping2 like Studio, external spool mixed with the AMS
- AMS units that are unplugged disappear (the status list replaces, like Studio)
- a spool taken out of a slot disappears too (Studio clears a tray that comes without a type)
- a spool without a type set shows as "not set", not as an empty slot
- the AMS HT slot shows as "in use" (the printer reports tray_now 128+, PrintView numbers it 512+)
- load heats for the filament that is loaded (Studio: middle of its nozzle range), unload names the unit
- a print can't start with a slot that isn't connected, or twice (double tap, two schedules at once)
"""
import json
import logging
import os
import re
import time

from . import printer as _p

log = logging.getLogger("printer")
START_GAP_S = 20                # the printer takes a few seconds to report that it left idle
VERSION = "2026-12-24b"        # update.sh looks for this in the log to prove the new code is running


def slot_ids(slot):
    """PrintView slot number -> (target, ams_id, slot_id)."""
    slot = int(slot)
    if slot == 254:
        return 254, 255, 0                      # external spool
    if 0 <= slot <= 15:
        return slot, slot // 4, slot % 4        # AMS / AMS 2 Pro / AMS lite
    if slot % 4 == 0 and 128 <= slot // 4 < 254:
        return slot // 4, slot // 4, 0          # AMS HT (one tray), numbered unit_id*4 by PrintView
    if 128 <= slot < 254:
        return slot, slot, 0                    # AMS HT given by unit id
    raise ValueError("bad slot")


def build_mapping(ams_mapping, use_ams=True):
    """Filament -> slot mapping in the form Bambu Studio sends it (P1 firmware reads ams_mapping2).
    External = -1 / {255, 0}, unused = -1 / {255, 255}, AMS HT = unit id / {128+, 0}."""
    v0, v2, n_ams = [], [], 0
    for m in ams_mapping or []:
        try:
            m = int(m)
        except (TypeError, ValueError):
            m = -1
        if m in (254, 255):
            v0.append(-1)
            v2.append({"ams_id": 255, "slot_id": 0})
            continue
        try:
            target, ams_id, sid = slot_ids(m)
        except ValueError:
            v0.append(-1)
            v2.append({"ams_id": 255, "slot_id": 255})
            continue
        n_ams += 1
        v0.append(target)
        v2.append({"ams_id": ams_id, "slot_id": sid})
    if not v0:
        return {"use_ams": bool(use_ams), "ams_mapping": [0] if use_ams else [], "ams_mapping2": [], "cfg": "0"}
    return {"use_ams": n_ams > 0, "ams_mapping": v0, "ams_mapping2": v2, "cfg": "0"}


def _merge_unit(dst, src):
    for k, v in src.items():
        if k == "tray" and isinstance(v, list) and isinstance(dst.get("tray"), list):
            trays = {t.get("id"): t for t in dst["tray"] if isinstance(t, dict)}
            for t in v:
                if isinstance(t, dict) and t.get("id") in trays:
                    cur = trays[t["id"]]
                    if "tray_type" not in t:        # empty slot: only id/state come, drop the old spool
                        cur.clear()
                    cur.update(t)
                else:
                    dst["tray"].append(t)
        else:
            dst[k] = v


def merge(dst, src):
    """Deep-merge a status delta (P1 printers send partial updates). The AMS unit list replaces the old one,
    so an unplugged unit disappears, as in Bambu Studio."""
    for k, v in src.items():
        if isinstance(v, dict) and isinstance(dst.get(k), dict):
            merge(dst[k], v)
        elif k == "ams" and isinstance(v, list) and isinstance(dst.get(k), list):
            by_id = {u.get("id"): u for u in dst[k] if isinstance(u, dict)}
            out = []
            for u in v:
                if not isinstance(u, dict):
                    continue
                if u.get("id") in by_id:
                    _merge_unit(by_id[u["id"]], u)
                    out.append(by_id[u["id"]])
                else:
                    out.append(u)
            dst[k] = out
        else:
            dst[k] = v


def now_slot(v):
    """tray_now as the printer reports it -> PrintView slot number (AMS HT comes as its unit id, 128-135)."""
    try:
        v = int(v)
    except (TypeError, ValueError):
        return None
    if v == 255 or v < 0:
        return None
    return v * 4 if 128 <= v < 254 else v


def _mid_temp(self, slot):
    """Middle of the nozzle range of the filament in a slot, as Studio computes it; None if not known."""
    p = self.print
    tray = None
    if slot == 254:
        tray = p.get("vt_tray")
    elif slot is not None:
        _t, ams_id, sid = slot_ids(slot)
        for u in (p.get("ams") or {}).get("ams") or []:
            if str(u.get("id")) == str(ams_id):
                tray = next((t for t in u.get("tray") or [] if str(t.get("id")) == str(sid)), None)
    try:
        lo, hi = int(tray["nozzle_temp_min"]), int(tray["nozzle_temp_max"])
    except (TypeError, KeyError, ValueError):
        return None
    return (lo + hi) // 2 if 150 <= lo <= hi <= 320 else None


def _ams_load(self, tray):
    target, ams_id, sid = slot_ids(tray)
    new = _mid_temp(self, int(tray) if int(tray) == 254 or int(tray) < 128 else ams_id * 4) or 220
    old = _mid_temp(self, now_slot((self.print.get("ams") or {}).get("tray_now"))) or new
    cmd = {"sequence_id": self._next_seq(), "command": "ams_change_filament",
           "target": target, "curr_temp": old, "tar_temp": new}
    if target != 254:
        cmd.update({"ams_id": ams_id, "slot_id": sid})
    log.info("ams load: %s", json.dumps(cmd))
    return self._publish({"print": cmd})


def _ams_unload(self):
    slot = now_slot((self.print.get("ams") or {}).get("tray_now"))
    t = _mid_temp(self, slot) or 220
    cmd = {"sequence_id": self._next_seq(), "command": "ams_change_filament",
           "target": 255, "curr_temp": t, "tar_temp": t}
    if slot is not None:
        cmd.update({"ams_id": slot_ids(slot)[1], "slot_id": 255})
    log.info("ams unload: %s", json.dumps(cmd))
    return self._publish({"print": cmd})


def _wrap_ams(orig):
    def _ams(p):
        out = orig(p)
        raw = p.get("ams") if isinstance(p.get("ams"), dict) else {}
        now = now_slot(raw.get("tray_now"))
        try:
            exist = int(str(raw.get("tray_exist_bits") or "0"), 16)
        except ValueError:
            exist = 0
        for t in out.get("trays") or []:
            t["active"] = now is not None and t.get("slot") == now
            # a spool is in the slot but nobody told the printer what it is (no RFID tag, type never set):
            # it comes without a type like an empty slot does, only this bit tells them apart (as in Studio)
            uid = (t.get("slot") or 0) // 4
            bit = 16 + uid - 128 if uid >= 128 else t.get("slot") or 0
            t["unset"] = bool(t.get("empty") and exist >> bit & 1)
        out["loaded"] = now
        return out
    _ams.fixed = True
    return _ams


def check_slots(p, mapping):
    """Refuse AMS slots that aren't connected (an old queued print, an unplugged AMS) with a clear message,
    instead of the printer's "Failed to get AMS mapping table"."""
    ams = p.get("ams")
    if not isinstance(ams, dict) or not isinstance(ams.get("ams"), list):
        return                                       # no AMS report yet: let the printer decide
    have = {(int(u["id"]), int(t["id"])) for u in ams["ams"] if isinstance(u, dict) and "id" in u
            for t in u.get("tray") or [] if isinstance(t, dict) and "id" in t}
    for m in mapping["ams_mapping2"]:
        if m["ams_id"] != 255 and (m["ams_id"], m["slot_id"]) not in have:
            unit = "The AMS HT" if m["ams_id"] >= 128 else f"AMS {m['ams_id'] + 1} slot {m['slot_id'] + 1}"
            raise ValueError(f"{unit} isn't connected right now. Pick another slot for this print")


def _ams_setting(self, slot, tray_type, color, tmin, tmax, info_idx=""):
    target, ams_id, tray_id = slot_ids(slot)
    if target == 254:
        ams_id, tray_id = 255, 254
    color = (color or "").lstrip("#").upper()
    if not re.fullmatch(r"[0-9A-F]{6}", color):
        raise ValueError("color must be RRGGBB")
    if not re.fullmatch(r"[A-Za-z0-9 +._/-]{1,16}", str(tray_type)[:16]) or not re.fullmatch(r"[A-Za-z0-9]{0,16}", str(info_idx or "")):
        raise ValueError("unknown filament type")
    tmin, tmax = int(tmin), int(tmax)
    if not (150 <= tmin <= tmax <= 300):
        raise ValueError("nozzle temps must be 150-300 and min <= max")
    return self._publish({"print": {"sequence_id": self._next_seq(), "command": "ams_filament_setting",
                                    "ams_id": ams_id, "slot_id": 0 if target == 254 else tray_id,
                                    "tray_id": tray_id, "tray_info_idx": info_idx or "",
                                    "tray_color": color + "FF", "nozzle_temp_min": tmin,
                                    "nozzle_temp_max": tmax, "tray_type": str(tray_type).upper()[:16],
                                    "setting_id": ""}})


def _ams_read_rfid(self, slot):
    _t, ams_id, sid = slot_ids(slot)
    return self._publish({"print": {"sequence_id": self._next_seq(), "command": "ams_get_rfid",
                                    "ams_id": ams_id, "slot_id": sid}})


def _start_print(self, path, plate, ams_mapping, use_ams, timelapse, bed_leveling, flow_cali, vibration_cali):
    if self.busy:
        raise PermissionError("a print is already running")
    if time.time() - getattr(self, "_start_sent", 0) < START_GAP_S:
        raise PermissionError("a print was just started, the printer is still getting ready")
    name = path.lstrip("/")
    title = re.sub(r"(\.gcode)?\.3mf$", "", os.path.basename(name), flags=re.I)
    payload = {"print": {
        "sequence_id": self._next_seq(), "command": "project_file",
        "param": f"Metadata/plate_{int(plate)}.gcode",
        "url": f"file:///sdcard/{name}",
        "bed_type": "auto",
        "timelapse": bool(timelapse), "bed_leveling": bool(bed_leveling), "bed_levelling": bool(bed_leveling),
        "flow_cali": bool(flow_cali), "vibration_cali": bool(vibration_cali), "layer_inspect": False,
        "subtask_name": title, "profile_id": "0", "project_id": "0", "subtask_id": "0", "task_id": "0",
    }}
    mapping = build_mapping(ams_mapping, use_ams)
    check_slots(self.print, mapping)
    payload["print"].update(mapping)
    log.info("start print: %s", json.dumps({k: payload["print"][k] for k in
             ("url", "param", "use_ams", "ams_mapping", "ams_mapping2", "cfg")}))
    if timelapse:
        self._publish({"camera": {"sequence_id": self._next_seq(), "command": "ipcam_timelapse",
                                  "control": "enable"}})
        time.sleep(0.5)
    ok = self._publish(payload)
    if ok:
        self._start_sent = time.time()
    return ok


def apply():
    cls = _p.BambuPrinter
    _p._merge = merge
    cls._slot_ids = staticmethod(slot_ids)
    cls.ams_load = _ams_load
    cls.ams_unload = _ams_unload
    if not getattr(_p._ams, "fixed", False):
        _p._ams = _wrap_ams(_p._ams)
    cls.ams_setting = _ams_setting
    cls.ams_read_rfid = _ams_read_rfid
    cls.start_print = _start_print
    # main.py logs VERSION once logging is set up (this runs at import, before that)
