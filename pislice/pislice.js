#!/usr/bin/env node
// Slice on Pi: runs the slicer page's own Orca engine (WebAssembly) on the Pi, for phones.
// Listens on 127.0.0.1 only; the PrintView website passes requests through after its usual code check.
//
//   POST /start            body: uint32 LE header length, JSON header, then the files' bytes back to back
//                          header = {config, names, places, thumbDir, files: [{path, size}]}
//   GET  /status?id=...    {ok, state: queued|running|done|error, percent, text, ahead, err}
//   GET  /result?id=...&part=gcode|m3f
//
// Safe next to a running print: one slice at a time, each in its own short-lived process at the lowest CPU
// priority that gives all of its memory back when it ends. The plate and results live in a temp folder,
// not in this process. Results are kept 30 minutes. (compose.yml also caps memory and CPU.)
"use strict";
const fs = require("fs");
const path = require("path");

if (process.argv[2] === "--job") return runJob(process.argv[3]);   // the child process side
if (process.argv[2] === "--step") return runStep(process.argv[3]);  // STEP -> triangles, child side

const http = require("http");
const crypto = require("crypto");
const { fork } = require("child_process");
const os = require("os");

const PORT = +(process.env.PISLICE_PORT || 8099);
const MAX_BODY = 400 * 1024 * 1024;
const KEEP_MS = 30 * 60 * 1000;
const LIMIT_MS = 45 * 60 * 1000;
const TMP = path.join(os.tmpdir(), "pislice");
fs.rmSync(TMP, { recursive: true, force: true });
fs.mkdirSync(TMP, { recursive: true });

const jobs = new Map();
const queue = [];
let running = null;

function log(s) { console.log(new Date().toISOString().slice(11, 19), s); }

function finish(job, ok, extra) {
  if (job.state !== "running") return;
  Object.assign(job, extra, { state: ok ? "done" : "error", done: Date.now() });
  if (job.timer) clearTimeout(job.timer);
  if (job.child) { try { job.child.kill("SIGKILL"); } catch (e) { } job.child = null; }
  try { fs.rmSync(path.join(job.dir, "req.bin"), { force: true }); } catch (e) { }
  if (!ok) fs.rmSync(job.dir, { recursive: true, force: true });
  running = null;
  log(job.id.slice(0, 6) + " " + (ok ? "done" : "error: " + job.err) + " in " + ((Date.now() - job.started) / 1000).toFixed(1) + " s");
  setImmediate(next);
}

function freeMB() {
  try { return +fs.readFileSync("/proc/meminfo", "utf8").match(/MemAvailable:\s+(\d+)/)[1] / 1024; } catch (e) { return 1e9; }
}
const NEED_MB = +(process.env.PISLICE_NEED_MB || 2000);   // start with 2 GB free; the container cap and OOM priority keep PrintView safe

function next() {
  if (running || !queue.length) return;
  const free = freeMB();
  if (free < NEED_MB) {   // never squeeze PrintView: wait for memory to free up, give up after 2 minutes
    const job = queue[0];
    job.text = "Waiting for free memory on the Pi (" + (free / 1024).toFixed(1) + " GB free)";
    job.waitSince = job.waitSince || Date.now();
    if (Date.now() - job.waitSince > 120000) {
      queue.shift();
      Object.assign(job, { state: "error", done: Date.now(), err: "The Pi doesn't have enough free memory to slice right now, so it didn't (PrintView comes first). Try again later." });
      fs.rmSync(job.dir, { recursive: true, force: true });
      return setImmediate(next);
    }
    return setTimeout(next, 3000);
  }
  const job = queue.shift();
  running = job;
  job.state = "running"; job.text = job.classic ? "Retrying with Classic walls" : "Starting the Orca engine on the Pi"; job.started = job.started || Date.now();
  const child = fork(__filename, ["--job", job.dir], { execArgv: ["--max-old-space-size=768"], stdio: ["ignore", "inherit", "inherit", "ipc"],
    env: Object.assign({}, process.env, { PISLICE_CLASSIC: job.classic ? "1" : "0" }) });
  job.child = child;
  try { os.setPriority(child.pid, 19); } catch (e) { }
  job.timer = setTimeout(() => finish(job, false, { err: "Slicing on the Pi took over 45 minutes and was stopped" }), LIMIT_MS);
  child.on("message", (m) => {
    if (m.t === "status") { job.percent = m.percent; job.text = m.text; }
    else if (m.t === "done") {
      if (!m.ok && m.arachne && !job.classic) {   // Arachne walls crash this engine build on some models: retry with Classic
        job.classic = true;
        job.note = "Arachne walls crash the engine on this model, so the Pi sliced it with Classic walls instead.";
        job.restart = true;
        try { job.child.kill("SIGKILL"); } catch (e) { }
        return;
      }
      finish(job, !!m.ok, m.ok ? { percent: 100, text: "Done" } : { err: m.err || "The engine reported an error" });
    }
  });
  child.on("exit", (code, sig) => {
    if (job.restart) {   // start the same job again (Classic walls)
      job.restart = false; job.child = null; clearTimeout(job.timer);
      running = null; job.state = "queued"; job.text = "Retrying with Classic walls";
      queue.unshift(job);
      return setImmediate(next);
    }
    if (job.state === "running") finish(job, false, { err: sig === "SIGKILL" || code === 137
      ? "This plate needs more than the 4 GB set aside for slicing on the Pi, so it was stopped (PrintView wasn't touched). Try fewer or simpler models."
      : "Engine stopped (code " + (code ?? sig) + ")" });
  });
}

setInterval(() => {   // forget old results
  const now = Date.now();
  for (const [id, j] of jobs) if (j.done && now - j.done > KEEP_MS) { jobs.delete(id); fs.rmSync(j.dir, { recursive: true, force: true }); }
}, 60000).unref();

function send(res, code, obj) {
  const body = Buffer.from(JSON.stringify(obj));
  res.writeHead(code, { "Content-Type": "application/json", "Content-Length": body.length, "Cache-Control": "no-store" });
  res.end(body);
}

function saveBody(req, file) {   // stream the plate straight to disk
  return new Promise((resolve, reject) => {
    const n = +req.headers["content-length"];
    if (!(n > 4) || n > MAX_BODY) return reject(new Error(n > MAX_BODY ? "Too big for the Pi (400 MB max)" : "Empty request"));
    const out = fs.createWriteStream(file);
    let got = 0;
    req.on("data", (c) => { got += c.length; if (got > n) req.destroy(new Error("Too much data")); });
    req.on("error", reject);
    out.on("error", reject);
    out.on("finish", () => got === n ? resolve() : reject(new Error("The upload was cut off")));
    req.pipe(out);
  });
}

http.createServer(async (req, res) => {
  let dir = null;
  try {
    const u = new URL(req.url, "http://x");
    if (req.method === "POST" && u.pathname === "/start") {
      if (queue.length >= 3) return send(res, 429, { ok: false, error: "The Pi already has 3 slices waiting. Try again in a bit." });
      const id = crypto.randomBytes(12).toString("hex");
      dir = path.join(TMP, id);
      fs.mkdirSync(dir);
      await saveBody(req, path.join(dir, "req.bin"));
      const job = { id, dir, state: "queued", percent: 0, text: "Waiting for the Pi", made: Date.now() };
      jobs.set(id, job);
      queue.push(job);
      setImmediate(next);
      return send(res, 200, { ok: true, id });
    }
    const job = jobs.get(u.searchParams.get("id") || "");
    if (req.method === "GET" && u.pathname === "/status") {
      if (!job) return send(res, 404, { ok: false, error: "That slice isn't on the Pi any more. Slice again." });
      return send(res, 200, { ok: true, state: job.state, percent: job.percent || 0, text: job.text || "",
        ahead: job.state === "queued" ? queue.indexOf(job) + (running ? 1 : 0) : 0, err: job.err || "", note: job.note || "" });
    }
    if (req.method === "GET" && u.pathname === "/result") {
      if (!job || job.state !== "done") return send(res, 404, { ok: false, error: "No result" });
      const f = path.join(job.dir, u.searchParams.get("part") === "m3f" ? "out.gcode.3mf" : "out.gcode");
      const size = fs.statSync(f).size;
      res.writeHead(200, { "Content-Type": "application/octet-stream", "Content-Length": size, "Cache-Control": "no-store" });
      return fs.createReadStream(f).pipe(res);
    }
    if (req.method === "POST" && u.pathname === "/step") return stepRequest(req, res);
    if (req.method === "GET" && u.pathname === "/ping") return send(res, 200, { ok: true, busy: !!running, waiting: queue.length });
    send(res, 404, { ok: false, error: "not found" });
  } catch (e) {
    if (dir) fs.rmSync(dir, { recursive: true, force: true });
    send(res, 400, { ok: false, error: String(e.message || e) });
  }
}).listen(PORT, process.env.PISLICE_HOST || "127.0.0.1", () => log("Slice on Pi listening on " + PORT));

// ------------------------------------------------------------------ STEP files, read on the Pi
// The phone sends the STEP file and gets back the triangles (Float32, x y z per corner, little endian),
// so it never has to download the 7.6 MB STEP reader. One at a time, in its own low-priority process.
let stepChain = Promise.resolve(), stepWaiting = 0;
function stepRequest(req, res) {
  // One STEP at a time; others wait their turn (a page can ask twice in a row).
  if (stepWaiting >= 3) return send(res, 429, { ok: false, error: "The Pi is busy reading STEP files. Try again in a moment." });
  stepWaiting++;
  stepChain = stepChain.then(() => new Promise((resolve) => {
    stepWaiting--;
    stepOne(req, res, resolve);
  }));
}

async function stepOne(req, res, finished) {
  const dir = path.join(TMP, "step-" + crypto.randomBytes(8).toString("hex"));
  let cleaned = false;
  const done = () => { if (cleaned) return; cleaned = true; fs.rmSync(dir, { recursive: true, force: true }); finished(); };
  if (freeMB() < 1500) { send(res, 503, { ok: false, error: "The Pi doesn't have enough free memory to read this STEP file right now." }); return done(); }
  try {
    fs.mkdirSync(dir);
    await saveBody(req, path.join(dir, "in.step"));
  } catch (e) { send(res, 400, { ok: false, error: String(e.message || e) }); return done(); }
  const child = fork(__filename, ["--step", dir], { execArgv: ["--max-old-space-size=1024"], stdio: ["ignore", "inherit", "inherit", "ipc"] });
  try { os.setPriority(child.pid, 19); } catch (e) { }
  const timer = setTimeout(() => { try { child.kill("SIGKILL"); } catch (e) { } }, 5 * 60 * 1000);
  let result = null;
  child.on("message", (m) => { result = m; });
  child.on("exit", () => {
    clearTimeout(timer);
    try {
      if (result && result.ok && !res.destroyed) {
        const f = path.join(dir, "out.f32"), size = fs.statSync(f).size;
        res.writeHead(200, { "Content-Type": "application/octet-stream", "Content-Length": size, "Cache-Control": "no-store" });
        const rs = fs.createReadStream(f);
        rs.on("error", () => { res.destroy(); done(); });
        res.on("close", () => { rs.destroy(); done(); });   // finished or the phone hung up: clean up either way
        return rs.pipe(res);
      }
      if (!res.destroyed) send(res, 422, { ok: false, error: (result && result.err) || "The Pi couldn't read this STEP file" });
    } catch (e) { try { send(res, 500, { ok: false, error: String(e.message || e) }); } catch (e2) { } }
    done();
  });
}

function runStep(dir) {
  const say = (m) => { try { process.send(m); } catch (e) { } };
  const fail = (e) => { say({ ok: false, err: String(e && e.message || e) }); setTimeout(() => process.exit(1), 100); };
  process.on("uncaughtException", fail);
  process.on("unhandledRejection", fail);
  try {
    const page = process.env.PISLICE_PAGE || path.join(process.env.HOME || "/root", "camview", "second-slice.html");
    let html = fs.readFileSync(page, "utf8");
    const m = html.match(/<script[^>]*id="occtWasm"[^>]*>/);
    if (!m) throw new Error("The slicer page has no STEP reader");
    const a = m.index + m[0].length;
    const wasm = Buffer.from(html.slice(a, html.indexOf("</script>", a)).trim(), "base64");
    const g = html.indexOf("var occtimportjs");
    if (g < 0) throw new Error("The slicer page has no STEP reader code");
    const glue = html.slice(g, html.indexOf("</script>", g));
    html = null;
    globalThis.require = require; globalThis.module = { exports: {} }; globalThis.__dirname = __dirname; globalThis.__filename = __filename;
    (0, eval)(glue);
    globalThis.occtimportjs({ wasmBinary: new Uint8Array(wasm) }).then((occt) => {
      const r = occt.ReadStepFile(new Uint8Array(fs.readFileSync(path.join(dir, "in.step"))),
        { linearUnit: "millimeter", linearDeflectionType: "bounding_box_ratio", linearDeflection: 0.0005, angularDeflection: 0.3 });
      if (!r.success) return fail("STEP read failed");
      let n = 0;
      for (const mm of r.meshes) n += mm.index.array.length;
      const out = new Float32Array(n * 3);
      let k = 0;
      for (const mm of r.meshes) {
        const p = mm.attributes.position.array, idx = mm.index.array;
        for (let i = 0; i < idx.length; i++) { out[k++] = p[idx[i] * 3]; out[k++] = p[idx[i] * 3 + 1]; out[k++] = p[idx[i] * 3 + 2]; }
      }
      fs.writeFileSync(path.join(dir, "out.f32"), Buffer.from(out.buffer));
      say({ ok: true });
      setTimeout(() => process.exit(0), 100);
    }, fail);
  } catch (e) { fail(e); }
}

// ------------------------------------------------------------------ one slice, in its own process
function runJob(dir) {
  const say = (m) => { try { process.send(m); } catch (e) { } };
  const fail = (e) => { say({ t: "done", ok: false, err: String(e && e.message || e) }); setTimeout(() => process.exit(1), 200); };
  process.on("uncaughtException", fail);
  process.on("unhandledRejection", fail);
  try {
    const page = process.env.PISLICE_PAGE || path.join(process.env.HOME || "/root", "camview", "second-slice.html");
    let html = fs.readFileSync(page, "utf8");
    const part = (id) => {
      const m = html.match(new RegExp('<script[^>]*id="' + id + '"[^>]*>'));
      if (!m) throw new Error("The slicer page has no " + id + " section");
      const a = m.index + m[0].length;
      return html.slice(a, html.indexOf("</script>", a));
    };
    const src = part("ssGlue") + "\n" + part("ssWorker");
    let wasm = Buffer.from(part("ssWasm").trim(), "base64");
    html = null;

    const buf = fs.readFileSync(path.join(dir, "req.bin"));
    const hl = buf.readUInt32LE(0);
    if (hl > 10 * 1048576 || 4 + hl > buf.length) throw new Error("Bad request");
    const h = JSON.parse(buf.subarray(4, 4 + hl).toString("utf8"));
    if (!h || typeof h.config !== "string" || !Array.isArray(h.files) || !h.files.length || h.files.length > 500) throw new Error("Bad request");
    let off = 4 + hl;
    const files = h.files.map((f) => {
      const size = f.size >>> 0;
      if (typeof f.path !== "string" || !/^\/work\/[\w .()+\-/]{1,200}$/.test(f.path) || f.path.includes("..")) throw new Error("Bad file name");
      if (off + size > buf.length) throw new Error("The upload was cut off");
      const data = new Uint8Array(buf.buffer, buf.byteOffset + off, size);
      off += size;
      return { path: f.path, data };
    });
    // Same engine-crash workaround as the slicer page, applied here too in case a phone has an old page cached.
    const cf = files.find((f) => f.path === h.config);
    let usesArachne = false;
    if (cf) {
      try {
        const c = JSON.parse(Buffer.from(cf.data).toString("utf8"));
        let changed = false;
        if (c.detect_narrow_internal_solid_infill !== undefined && c.detect_narrow_internal_solid_infill !== "0") {
          c.detect_narrow_internal_solid_infill = "0"; changed = true;
        }
        usesArachne = c.wall_generator === "arachne";
        if (usesArachne && process.env.PISLICE_CLASSIC === "1") { c.wall_generator = "classic"; changed = true; }
        if (changed) cf.data = new Uint8Array(Buffer.from(JSON.stringify(c)));
      } catch (e) { }
    }
    let lastStep = "";

    // The page's worker code expects to live in a Web Worker: give it self / postMessage / onmessage.
    globalThis.self = globalThis;
    globalThis.postMessage = (m) => {
      if (m.t === "ready") {
        wasm = null;
        self.onmessage({ data: { cmd: "slice", files, config: h.config, names: String(h.names || ""), places: String(h.places || ""), thumbDir: String(h.thumbDir || "") } });
      } else if (m.t === "status") {
        try { const o = JSON.parse(m.j); lastStep = String(o.text || ""); say({ t: "status", percent: o.percent, text: o.text }); } catch (e) { }
      } else if (m.t === "done") {
        if (!m.ok) {
          say({ t: "done", ok: false, arachne: usesArachne && process.env.PISLICE_CLASSIC !== "1",
                err: (m.err || "The engine reported an error") + (lastStep ? " (while: " + lastStep + ")" : "") });
          return setTimeout(() => process.exit(1), 200);
        }
        fs.writeFileSync(path.join(dir, "out.gcode"), m.gcode);
        fs.writeFileSync(path.join(dir, "out.gcode.3mf"), m.m3f);
        say({ t: "done", ok: true });
        setTimeout(() => process.exit(0), 200);
      }
    };
    globalThis.require = require; globalThis.module = { exports: {} }; globalThis.__dirname = __dirname; globalThis.__filename = __filename;
    (0, eval)(src);
    self.onmessage({ data: { cmd: "init", wasm: new Uint8Array(wasm) } });
  } catch (e) { fail(e); }
}
