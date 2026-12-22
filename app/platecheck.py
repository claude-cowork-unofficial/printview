"""Clear-plate check: when a print starts, look at the bed and warn if something is still on it.

Two signals, both from the camera:
1. Unchanged since the last print ended. The bed stays where the last print left it until the new print
   homes, so if the bed area looks almost exactly like the photo taken after the last print finished,
   nobody took the part off.
2. Different from your clean plates. Every time you say "the plate was clear" (or a check passes and the
   print then runs fine) that start photo is kept as a clean example. A start photo far from all of them
   (pixels + the detector network's features) is suspicious.
A warning sends a phone notification with the photo; optionally the print is paused.
"""
import io
import json
import logging
import os
import threading
import time

import numpy as np
from PIL import Image, ImageFilter

log = logging.getLogger("platecheck")
STARTS = ("PREPARE", "SLICING", "RUNNING")
IDLE = ("IDLE", "FINISH", "FAILED", "UNKNOWN", None)
MAX_REFS = 30
SAME_T = 7.0        # mean grey difference (0-255) under this = "unchanged since last print"
CLEAN_T = 14.0      # pixel distance to nearest clean plate above this = "looks different"
FEAT_T = 0.10       # feature (cosine) distance above this = "looks different"


def _small(jpeg):
    """Bed area (lower 60 % of the picture) as a small blurred grey image, brightness-normalised."""
    im = Image.open(io.BytesIO(jpeg)).convert("L")
    w, h = im.size
    im = im.crop((int(w * 0.08), int(h * 0.40), int(w * 0.92), h)).resize((128, 64)).filter(ImageFilter.GaussianBlur(1.2))
    a = np.asarray(im, dtype=np.float32)
    return (a - a.mean()) / (a.std() + 1e-3) * 40 + 128


def _diff(a, b):
    return float(np.mean(np.abs(a - b)))


class PlateCheck:
    def __init__(self, printer, camera, detector, notifier, events, settings, data_dir):
        self.printer, self.camera, self.detector = printer, camera, detector
        self.notifier, self.events, self.settings = notifier, events, settings
        self.dir = os.path.join(data_dir, "platecheck")
        os.makedirs(os.path.join(self.dir, "clean"), exist_ok=True)
        self.result = self._load("last.json") or None
        self._pending_ok = None
        printer.on_change(self._on_state)

    # ---------------------------------------------------------------- files
    def _p(self, *a):
        return os.path.join(self.dir, *a)

    def _load(self, name):
        try:
            with open(self._p(name)) as f:
                return json.load(f)
        except (OSError, ValueError):
            return None

    def _save(self, name, obj):
        with open(self._p(name + ".tmp"), "w") as f:
            json.dump(obj, f)
        os.replace(self._p(name + ".tmp"), self._p(name))

    def _frame(self, max_age=8):
        jpeg, _, t = self.camera.latest()
        return jpeg if jpeg and time.time() - t < max_age else None

    def _feat(self, jpeg):
        try:
            img = Image.open(io.BytesIO(jpeg)).convert("RGB")
            _, f = self.detector.model.detect(img)
            if f is None:
                return None
            f = np.asarray(f, np.float32)
            return f / (np.linalg.norm(f) + 1e-6)
        except Exception:  # noqa: BLE001
            return None

    def _refs(self):
        out = []
        d = self._p("clean")
        for n in sorted(os.listdir(d)):
            if n.endswith(".jpg"):
                try:
                    with open(os.path.join(d, n), "rb") as f:
                        jp = f.read()
                    fe = os.path.join(d, n[:-4] + ".npy")
                    out.append((n, _small(jp), np.load(fe) if os.path.exists(fe) else None))
                except Exception:  # noqa: BLE001
                    pass
        return out

    def add_clean(self, jpeg):
        """Keep a photo as an example of a clear plate."""
        name = time.strftime("%Y%m%d-%H%M%S") + f"-{int(time.time() * 1000) % 1000:03d}"
        with open(self._p("clean", name + ".jpg"), "wb") as f:
            f.write(jpeg)
        fe = self._feat(jpeg)
        if fe is not None:
            np.save(self._p("clean", name + ".npy"), fe)
        refs = sorted(n for n in os.listdir(self._p("clean")) if n.endswith(".jpg"))
        for n in refs[:-MAX_REFS]:
            for ext in (".jpg", ".npy"):
                try:
                    os.remove(self._p("clean", n[:-4] + ext))
                except OSError:
                    pass
        return len(refs[-MAX_REFS:])

    # ---------------------------------------------------------------- printer events
    def _on_state(self, old, new, snap):
        if old is None:
            return
        if new in ("FINISH", "FAILED"):
            threading.Thread(target=self._grab_end, daemon=True).start()
            if new == "FAILED":             # never learn a clear plate from a print that went wrong
                self._pending_ok = self._warned_jp = None
            if new == "FINISH" and (self._pending_ok or getattr(self, "_warned_jp", None)):
                # the print went fine: that start photo was a clear plate, even if the check had warned
                # (a false alarm the user resumed through), so it's kept as an example and teaches the check
                jp = self._pending_ok or self._warned_jp
                self._pending_ok = self._warned_jp = None
                try:
                    self.add_clean(jp)
                except Exception:  # noqa: BLE001
                    pass
            return
        if new in STARTS and old in IDLE:
            if self.settings.get("plate_check") is False:
                return
            threading.Thread(target=self._check, args=(snap.get("job") or "",), daemon=True).start()

    def _grab_end(self):
        time.sleep(90)                                  # let the end G-code park the toolhead and drop the bed
        jp = self._frame()
        if jp:
            with open(self._p("end.jpg"), "wb") as f:
                f.write(jp)

    def _light_on(self):
        """The camera can't see a dark bed: turn the chamber light on first if it's off."""
        try:
            if self.printer.status().get("light") is False:
                self.printer.light(True)
                time.sleep(4)
        except Exception:  # noqa: BLE001
            pass

    def _evaluate(self, jp):
        """Warn only on real evidence. "Same as when the last print ended" alone gave false alarms (a small or
        flat part barely changes the picture), so it now counts only when the end photo itself didn't look like
        a clear plate, i.e. something was visibly there; and a start photo that matches a clear plate never warns."""
        cur = _small(jp)
        reasons, scores = [], {}
        refs = self._refs()
        fe = self._feat(jp) if refs else None

        def near_clean(small, feat):
            if len(refs) < 2:
                return None                              # not enough examples to say
            d_px = min(_diff(small, r[1]) for r in refs)
            fd = [1 - float(feat @ r[2]) for r in refs
                  if feat is not None and r[2] is not None and r[2].shape == feat.shape]
            return (d_px <= CLEAN_T or (fd and min(fd) <= FEAT_T)), d_px, (min(fd) if fd else None)

        cur_clean = near_clean(cur, fe)
        if cur_clean is not None:
            scores["vs_clean_px"] = round(cur_clean[1], 1)
            if cur_clean[2] is not None:
                scores["vs_clean_ai"] = round(cur_clean[2], 3)
        # 1. unchanged since the last print ended, and the end photo showed something on the plate
        try:
            endp = self._p("end.jpg")
            if os.path.exists(endp) and time.time() - os.path.getmtime(endp) < 14 * 86400:
                with open(endp, "rb") as f:
                    end_jp = f.read()
                end_small = _small(end_jp)
                d_end = _diff(cur, end_small)
                scores["vs_last_end"] = round(d_end, 1)
                end_clean = near_clean(end_small, self._feat(end_jp) if refs else None)
                # with fewer than 2 clear-plate examples there's nothing to compare against: keep the old rule
                part_was_visible = end_clean is None or not end_clean[0]
                if d_end < SAME_T and part_was_visible and not (cur_clean and cur_clean[0]):
                    reasons.append("the bed looks the same as when the last print finished, so the part may still be on it")
        except Exception:  # noqa: BLE001
            pass
        # 2. far from every clean plate (pixels and the detector's features both agree)
        if cur_clean is not None and not cur_clean[0]:
            reasons.append("the bed doesn't look like your clear plates")
        scores["clean_examples"] = len(refs)
        return reasons, scores, len(refs)

    def check_now(self, job=""):
        """Look at the plate right now (before "Start next"). Returns the result; no notification.
        The start-of-print check is skipped for the next few minutes so it doesn't ask twice."""
        self._light_on()
        jp = self._frame(max_age=6)
        if not jp:
            return {"ok": True, "reasons": [], "skipped": "no camera picture"}
        with open(self._p("start.jpg"), "wb") as f:
            f.write(jp)
        reasons, scores, n = self._evaluate(jp)
        ok = not reasons
        self.result = {"t": int(time.time()), "job": job, "ok": ok, "reasons": reasons, "scores": scores,
                       "learning": n < 2, "answered": None, "before_start": True}
        self._save("last.json", self.result)
        self._skip_until = time.time() + 300
        self._pending_ok = jp if ok else None
        return self.result

    def _check(self, job):
        time.sleep(1.5)
        if time.time() < getattr(self, "_skip_until", 0):
            self._skip_until = 0
            return
        self._light_on()
        jp = self._frame()
        if not jp:
            return
        with open(self._p("start.jpg"), "wb") as f:
            f.write(jp)
        reasons, scores, n_refs = self._evaluate(jp)
        refs = range(n_refs)
        ok = not reasons
        self.result = {"t": int(time.time()), "job": job, "ok": ok, "reasons": reasons, "scores": scores,
                       "learning": len(refs) < 2, "answered": None}
        self._save("last.json", self.result)
        log.info("plate check %s %s", "OK" if ok else "WARN", scores)
        if ok:
            self._pending_ok = jp
            return
        self._pending_ok = None
        self._warned_jp = jp
        msg = "Something may still be on the build plate: " + "; ".join(reasons) + "."
        if self.events:
            self.events.add("warn", "Plate check: " + msg)
        paused = False
        if self.settings.get("plate_pause"):
            try:
                paused = bool(self.printer.pause())
            except Exception:  # noqa: BLE001
                paused = False
        if self.notifier:
            self.notifier.send("Check the build plate" + (" (print paused)" if paused else ""),
                               (job + ": " if job else "") + msg + (" The print is paused." if paused else
                               " The print is still starting."), priority="high", tags="warning", image=jp)

    # ---------------------------------------------------------------- feedback / api
    def answer(self, was_clear: bool):
        """You tell it whether the plate really was clear on the last check (it learns from 'clear')."""
        if not self.result:
            raise ValueError("no check yet")
        if was_clear and os.path.exists(self._p("start.jpg")):
            with open(self._p("start.jpg"), "rb") as f:
                self.add_clean(f.read())
        self.result["answered"] = "clear" if was_clear else "not clear"
        self._save("last.json", self.result)
        return self.result

    def save_now_clean(self):
        jp = self._frame()
        if not jp:
            raise ValueError("no camera picture right now")
        return self.add_clean(jp)

    def photo(self):
        p = self._p("start.jpg")
        return p if os.path.exists(p) else None

    def status(self):
        r = dict(self.result or {})
        r["clean_examples"] = len([n for n in os.listdir(self._p("clean")) if n.endswith(".jpg")])
        r["enabled"] = self.settings.get("plate_check") is not False
        r["pause"] = bool(self.settings.get("plate_pause"))
        return r
