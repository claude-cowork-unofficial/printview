/* PrintView bridge for the slicer: adds "Send to printer" next to "Export plate sliced file".
   It takes the same .gcode.3mf the export would download and uploads it to the printer's SD card
   through PrintView, then offers to open it in PrintView to pick filament slots and start it. */
(function () {
  "use strict";
  var BASE = location.pathname.replace(/\/slicer\/?$/, "");
  var sendMode = false;
  var origClick = HTMLAnchorElement.prototype.click;
  HTMLAnchorElement.prototype.click = function () {
    if (sendMode && this.download && /\.gcode\.3mf$/i.test(this.download)) {
      sendMode = false;
      var name = this.download, href = this.href;
      fetch(href).then(function (r) { return r.blob(); }).then(function (b) { upload(b, name); })
        .catch(function () { show("Couldn't read the sliced file. Slice again and retry.", true); });
      return;
    }
    return origClick.call(this);
  };

  var box;
  function show(html, isErr, actions) {
    if (!box) {
      box = document.createElement("div");
      box.style.cssText = "position:fixed;left:50%;top:70px;transform:translateX(-50%);z-index:99999;max-width:min(460px,92vw);" +
        "background:var(--panel,#fff);color:var(--text,#222);border:1px solid var(--line,#ccc);border-radius:8px;" +
        "box-shadow:0 8px 30px rgba(0,0,0,.35);padding:14px 16px;font:14px/1.45 system-ui,sans-serif";
      document.body.appendChild(box);
    }
    box.innerHTML = "";
    var t = document.createElement("div");
    t.textContent = html;
    if (isErr) t.style.color = "var(--err,#d33)";
    box.appendChild(t);
    var row = document.createElement("div");
    row.style.cssText = "display:flex;gap:8px;justify-content:flex-end;margin-top:12px";
    (actions || []).forEach(function (a) {
      var b = document.createElement("button");
      b.textContent = a[0];
      if (a[2]) b.className = "pri";
      b.onclick = a[1];
      row.appendChild(b);
    });
    var c = document.createElement("button");
    c.textContent = "Close";
    c.onclick = function () { box.remove(); box = null; };
    row.appendChild(c);
    box.appendChild(row);
  }

  function upload(blob, name) {
    var x = new XMLHttpRequest();
    x.open("POST", BASE + "/api/upload?name=" + encodeURIComponent(name));
    x.withCredentials = true;
    x.setRequestHeader("Content-Type", "application/octet-stream");
    x.setRequestHeader("X-PW", "1");
    x.upload.onprogress = function (e) {
      if (e.lengthComputable) show("Sending " + name + " to the printer... " + Math.round(e.loaded / e.total * 100) + "%");
    };
    x.onload = function () {
      var j = {};
      try { j = JSON.parse(x.responseText); } catch (e) { }
      if (x.status === 200 && j.ok) {
        show("Sent. The Pi is copying " + j.name + " to the printer's SD card now (a big file can take a few minutes). Then open it in PrintView to pick the filament slots and start, schedule or queue it.", false,
          [["Open in PrintView", function () { location.href = BASE + "/?open=" + encodeURIComponent(j.path); }, true]]);
      } else if (x.status === 401) {
        show("Sending to the printer needs the general code. Open PrintView, tap Enter code, then come back and send again.", true,
          [["Open PrintView", function () { window.open(BASE + "/", "_blank"); }, true]]);
      } else if (x.status === 423) {
        show("Controls are frozen by the owner, so nothing can be sent right now.", true);
      } else {
        show("Couldn't send: " + (j.error || ("HTTP " + x.status)), true);
      }
    };
    x.onerror = function () { show("Couldn't send: connection lost.", true); };
    show("Sending " + name + " to the printer... 0%");
    x.send(blob);
  }

  function addButton() {
    var exp = document.getElementById("export3mf");
    if (!exp || document.getElementById("pvSend")) return;
    var wrap = document.createElement("div");
    wrap.className = "sbtn";
    wrap.style.marginLeft = "6px";
    var b = document.createElement("button");
    b.id = "pvSend";
    b.className = "pri";
    b.textContent = "Send to printer";
    b.title = "Put the sliced file on the printer's SD card through PrintView";
    b.disabled = exp.disabled;
    b.onclick = function () {
      if (exp.disabled) return;
      sendMode = true;
      exp.click();
      setTimeout(function () { sendMode = false; }, 15000);
    };
    wrap.appendChild(b);
    exp.parentNode.parentNode.insertBefore(wrap, exp.parentNode.nextSibling);
    new MutationObserver(function () { b.disabled = exp.disabled; }).observe(exp, {attributes: true, attributeFilter: ["disabled"]});
    var back = document.createElement("a");
    back.href = BASE + "/";
    back.textContent = "PrintView";
    back.title = "Back to PrintView";
    back.style.cssText = "margin-left:10px;align-self:center;color:var(--acc,#009688);font-weight:600;text-decoration:none";
    exp.parentNode.parentNode.insertBefore(back, wrap.nextSibling);
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", addButton); else addButton();

  // Orca's "detect narrow internal solid infill" crashes this build of the engine on curved models (spheres,
  // rounded parts) at "Generating infill toolpath" with "memory access out of bounds", on phones, PCs and the Pi
  // alike. Slice with it off; narrow spots then get the normal solid infill pattern instead of concentric.
  if (typeof window.flatConfig === "function") {
    var origFlat = window.flatConfig;
    window.flatConfig = function () {
      var o = origFlat.apply(this, arguments);
      if (o && "detect_narrow_internal_solid_infill" in o) o.detect_narrow_internal_solid_infill = "0";
      return o;
    };
  }

  // ---------------------------------------------------------------- Slice on the Pi
  // Phones run out of memory slicing big models ("memory access out of bounds"). In Pi mode the slicer page
  // works exactly the same, but the Orca engine runs on the Pi: the plate is sent there, the Pi slices it with
  // the same engine, and the finished G-code comes back for the preview, export and Send to printer.
  var PI_KEY = "pv_slice_on_pi";
  function piWanted() {
    try { var v = localStorage.getItem(PI_KEY); if (v === "1" || v === "0") return v === "1"; } catch (e) { }
    return /Android|iPhone|iPad|iPod|Mobile/i.test(navigator.userAgent) || (navigator.deviceMemory || 8) <= 4;
  }
  var piMode = piWanted();
  var lastPiBody = null;
  var piNote = "";   // what was sent for the last Pi slice, so a failure can be saved and looked at
  var localLoadEngine = window.loadEngine;
  /* global engineDone, engineStatusCb */
  function piStatus(o) { try { if (engineStatusCb) engineStatusCb(o); } catch (e) { } }
  function piDone(m) { try { if (engineDone) { var f = engineDone; engineDone = null; f(m); } } catch (e) { } }
  function piWorker() {
    return {
      terminate: function () { this.dead = true; },
      postMessage: function (msg) {
        if (!msg || msg.cmd !== "slice") return;
        var self = this, enc = new TextEncoder();
        var head = enc.encode(JSON.stringify({ config: msg.config, names: msg.names, places: msg.places, thumbDir: msg.thumbDir || "",
          files: msg.files.map(function (f) { return { path: f.path, size: f.data.byteLength }; }) }));
        var len = new Uint8Array(4); new DataView(len.buffer).setUint32(0, head.length, true);
        var body = new Blob([len, head].concat(msg.files.map(function (f) { return f.data; })));
        lastPiBody = body;
        var fail = function (t) { piDone({ t: "done", ok: false, err: "Slice on Pi: " + t }); };
        var x = new XMLHttpRequest();
        x.open("POST", BASE + "/api/pislice/start");
        x.withCredentials = true;
        x.setRequestHeader("Content-Type", "application/octet-stream");
        x.setRequestHeader("X-PW", "1");
        x.upload.onprogress = function (e) {
          if (e.lengthComputable) piStatus({ percent: Math.round(e.loaded / e.total * 8), text: "sending the plate to the Pi " + Math.round(e.loaded / e.total * 100) + "%" });
        };
        x.onerror = function () { fail("connection lost while sending the plate"); };
        x.onload = function () {
          var j = {}; try { j = JSON.parse(x.responseText); } catch (e) { }
          if (x.status === 401) return fail("needs the general code. Open PrintView, tap Enter code, then come back and slice again.");
          if (x.status === 423) return fail("controls are frozen by the owner.");
          if (x.status !== 200 || !j.ok) return fail(j.error || ("HTTP " + x.status));
          poll(j.id, 0);
        };
        x.send(body);
        function poll(id, misses) {
          if (self.dead) return;
          fetch(BASE + "/api/pislice/status?id=" + id, { credentials: "same-origin", cache: "no-store" })
            .then(function (r) { return r.json(); })
            .then(function (s) {
              if (!s.ok) return fail(s.error || "lost the slice");
              if (s.state === "queued") piStatus({ percent: 8, text: s.ahead ? "waiting for the Pi (" + s.ahead + " ahead)" : (s.text || "waiting for the Pi") });
              else if (s.state === "running") piStatus({ percent: Math.max(8, s.percent || 0), text: (s.text || "slicing") + " (on the Pi)" });
              if (s.state === "error") return fail(s.err || "the engine stopped");
              if (s.state === "done") { if (s.note) piNote = s.note; return fetchResult(id); }
              setTimeout(function () { poll(id, 0); }, 1000);
            })
            .catch(function () {
              if (misses > 20) return fail("lost the connection to the Pi");
              setTimeout(function () { poll(id, misses + 1); }, 2000);
            });
        }
        function part(id, p) {
          return fetch(BASE + "/api/pislice/result?id=" + id + "&part=" + p, { credentials: "same-origin", cache: "no-store" })
            .then(function (r) { if (!r.ok) throw new Error("HTTP " + r.status); return r.arrayBuffer(); })
            .then(function (b) { return new Uint8Array(b); });
        }
        function fetchResult(id) {
          piStatus({ percent: 98, text: "downloading the result from the Pi" });
          Promise.all([part(id, "gcode"), part(id, "m3f")])
            .then(function (a) {
              piDone({ t: "done", ok: true, gcode: a[0], m3f: a[1] });
              if (piNote) { var n = piNote; piNote = ""; setTimeout(function () { show(n); }, 300); }
            })
            .catch(function (e) { fail("couldn't download the result (" + e.message + ")"); });
        }
      }
    };
  }
  // ---------------------------------------------------------------- light page
  // The website leaves the two big engines out of the page (slicing engine and STEP reader, ~26 MB of text).
  // Slicing and STEP reading run on the Pi. A part is only downloaded when this device does that job itself.
  var parts = {};
  function partMissing(id) { var e = document.getElementById(id); return !!e && !e.textContent.trim(); }
  function fetchPart(id) {
    if (!partMissing(id)) return Promise.resolve();
    if (!parts[id]) {
      parts[id] = fetch(BASE + "/slicer/part/" + id, { credentials: "same-origin" })
        .then(function (r) { if (!r.ok) throw new Error("couldn't download the " + (id === "ssWasm" ? "slicing engine" : "STEP reader") + " (HTTP " + r.status + ")"); return r.text(); })
        .then(function (t) { document.getElementById(id).textContent = t; })
        .catch(function (e) { parts[id] = null; throw e; });
    }
    return parts[id];
  }
  if (typeof localLoadEngine === "function") {
    window.loadEngine = function () {
      if (piMode) return Promise.resolve(piWorker());
      var self = this, args = arguments;
      if (partMissing("ssWasm")) { try { status("Downloading the slicing engine (16 MB) to slice on this device..."); } catch (e) { } }
      return fetchPart("ssWasm").then(function () { return localLoadEngine.apply(self, args); });
    };
  }
  var localParseSTEP = window.parseSTEP;
  if (typeof localParseSTEP === "function") {
    window.parseSTEP = function (buf) {
      var self = this, args = arguments;
      var local = function () {
        if (partMissing("occtWasm")) { try { status("Downloading the STEP reader (10 MB)..."); } catch (e) { } }
        return fetchPart("occtWasm").then(function () { return localParseSTEP.apply(self, args); });
      };
      if (!partMissing("occtWasm")) return local();
      try { status("Reading the STEP file on the Pi..."); } catch (e) { }
      return fetch(BASE + "/api/pislice/step", { method: "POST", credentials: "same-origin",
        headers: { "Content-Type": "application/octet-stream", "X-PW": "1" }, body: buf })
        .then(function (r) {
          if (r.ok) return r.arrayBuffer().then(function (b) { return new Float32Array(b); });
          return r.json().catch(function () { return {}; }).then(function (j) {
            if (r.status === 422) throw new Error(j.error || "The Pi couldn't read this STEP file");
            throw new Error("pi");     // no code, Pi slicer not running, busy: read it here instead
          });
        })
        .catch(function (e) { if (e && e.message !== "pi" && !/fetch|network/i.test(e.message)) throw e; return local(); });
    };
  }
  function addPiSwitch() {
    var sl = document.getElementById("slice");
    if (!sl || document.getElementById("pvOnPi")) return;
    var lab = document.createElement("label");
    lab.title = "Slice with the same Orca engine on the Pi instead of this device. Use it on phones and for big models.";
    lab.style.cssText = "display:flex;align-items:center;gap:5px;margin-right:8px;font:600 13px system-ui,sans-serif;white-space:nowrap;cursor:pointer;align-self:center";
    var cb = document.createElement("input");
    cb.type = "checkbox"; cb.id = "pvOnPi"; cb.checked = piMode;
    cb.onchange = function () {
      piMode = cb.checked;
      try { localStorage.setItem(PI_KEY, piMode ? "1" : "0"); } catch (e) { }
      if (!piMode) { try { localLoadEngine().catch(function () { }); } catch (e) { } }
    };
    lab.appendChild(cb);
    lab.appendChild(document.createTextNode("Slice on Pi"));
    sl.parentNode.parentNode.insertBefore(lab, sl.parentNode);
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", addPiSwitch); else addPiSwitch();
  // When this device runs out of memory, offer the Pi.
  var origAlert2 = window.alert;
  window.alert = function (msg) {
    var r = origAlert2.apply(window, arguments);
    if (piMode && lastPiBody && /Slice on Pi:/.test(String(msg)) && !/general code|frozen|connection lost/.test(String(msg))) {
      show("The engine failed on this plate. Save the slice data (your models and settings) and send that file to Claude to find out why.", true,
        [["Save slice data", function () {
          var a = document.createElement("a");
          a.href = URL.createObjectURL(lastPiBody);
          a.download = "failed-slice-" + new Date().toISOString().slice(0, 19).replace(/[:T]/g, "-") + ".bin";
          document.body.appendChild(a); origClick.call(a); a.remove();
          setTimeout(function () { URL.revokeObjectURL(a.href); }, 60000);
        }, true]]);
    }
    if (!piMode && /memory access out of bounds|out of memory|Aborted/i.test(String(msg))) {
      show("This device ran out of memory slicing this plate. Slice on the Pi instead? It uses the same Orca engine.", true,
        [["Slice on Pi", function () { var cb = document.getElementById("pvOnPi"); if (cb) { cb.checked = true; cb.onchange(); }
          box && box.remove(); box = null; var b = document.getElementById("slice"); if (b && !b.disabled) b.click(); }, true]]);
    }
    return r;
  };

  // If the engine tried to start before the whole page had arrived, start it again now that it has.
  window.addEventListener("load", function () {
    try {
      /* global enginePromise, engineW, loadEngine */
      if (typeof loadEngine === "function" && !engineW && !piMode) { enginePromise = null; loadEngine().catch(function () { }); }
    } catch (e) { }
  });
})();
