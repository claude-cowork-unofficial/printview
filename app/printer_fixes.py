"""Printer-command fixes that must reach every Pi.

The Pi keeps its own copy of printer.py (it has local changes that are not on GitHub), so updates
used to leave it untouched and printer fixes never arrived. This module is always updated and,
at startup, puts the fixed versions of these commands onto the printer class, whatever printer.py
the Pi has. Each command matches what Bambu Studio / Orca send:

- AMS HT slots (PrintView numbers the HT tray unit_id*4, e.g. 512) are sent as ams_id 128+, slot 0
- start print: ams_mapping + ams_mapping2 like Studio, external spool mixed with the AMS
- AMS units that are unplugged disappear (the status list replaces, like Studio)
"""
import json
import logging
import os
import re
import time

from . import printer as _p

log = logging.getLogger("printer")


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
                    trays[t["id"]].update(t)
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


def _ams_load(self, tray):
    target, ams_id, sid = slot_ids(tray)
    cmd = {"sequence_id": self._next_seq(), "command": "ams_change_filament",
           "target": target, "curr_temp": 220, "tar_temp": 220}
    if target != 254:
        cmd.update({"ams_id": ams_id, "slot_id": sid})
    return self._publish({"print": cmd})


def _ams_setting(self, slot, tray_type, color, tmin, tmax, info_idx=""):
    target, ams_id, tray_id = slot_ids(slot)
    if target == 254:
        ams_id, tray_id = 255, 254
    color = (color or "").lstrip("#").upper()
    if not re.fullmatch(r"[0-9A-F]{6}", color):
        raise ValueError("color must be RRGGBB")
    tmin, tmax = int(tmin), int(tmax)
    if not (150 <= tmin <= tmax <= 300):
        raise ValueError("nozzle temps must be 150-300 and min <= max")
    return self._publish({"print": {"sequence_id": self._next_seq(), "command": "ams_filament_setting",
                                    "ams_id": ams_id, "tray_id": tray_id, "tray_info_idx": info_idx or "",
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
    payload["print"].update(build_mapping(ams_mapping, use_ams))
    log.info("start print: %s", json.dumps({k: payload["print"][k] for k in
             ("url", "param", "use_ams", "ams_mapping", "ams_mapping2", "cfg")}))
    if timelapse:
        self._publish({"camera": {"sequence_id": self._next_seq(), "command": "ipcam_timelapse",
                                  "control": "enable"}})
        time.sleep(0.5)
    return self._publish(payload)


def apply():
    cls = _p.BambuPrinter
    _p._merge = merge
    cls._slot_ids = staticmethod(slot_ids)
    cls.ams_load = _ams_load
    cls.ams_setting = _ams_setting
    cls.ams_read_rfid = _ams_read_rfid
    cls.start_print = _start_print
    log.info("printer command fixes applied (AMS HT, start mapping, AMS list)")
