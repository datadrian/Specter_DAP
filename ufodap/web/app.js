"use strict";
/* UFO DAP mission-control UI. Polls /api/state; video arrives as MJPEG per camera. */

const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const esc = s => String(s ?? "").replace(/[&<>"]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
const fx = (v, d = 1) => (v === null || v === undefined || isNaN(v)) ? "—" : Number(v).toFixed(d);
const CAMCOL = ["#3cc8f5", "#b394ff", "#ffd166", "#06d6a0"];
let S = null, view = "ops", camsBuilt = null, lastSweep = -1, mapHalfKm = 12, selEvent = null;
const subEvents = new Set();
let autoWizard = false;
const WALL = new URLSearchParams(location.search).has("wall");  // display-only window for a second screen
if (WALL) document.documentElement.classList.add("wall");

// ---------------------------------------------------------------- utils
function toast(msg) {
  const t = $("#toast"); t.textContent = msg; t.style.display = "block";
  clearTimeout(toast.h); toast.h = setTimeout(() => t.style.display = "none", 2600);
}
async function api(cmd, body = {}) {
  const r = await fetch("/api/cmd", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ cmd, ...body }) });
  const j = await r.json().catch(() => ({ ok: false, error: "bad response" }));
  if (!j.ok) toast(j.error || "command failed");
  return j;
}
/** Click-to-identify: what is at this point of the picture (the SKY overlay must be on). */
async function identify(box, cam, x, y) {
  const r = await api("identify_at", { cam, x, y });
  if (!r.ok) return;
  let card = $(".idcard", box);
  if (!card) { card = document.createElement("div"); card.className = "idcard"; box.appendChild(card); }
  const m = r.matches || [], top = m[0];
  const sep = o => o.sep_arcmin < 1 ? "<1'" : `${fx(o.sep_arcmin, 0)}'`;
  const row = o => o.kind === "star"
    ? `<b>${esc(o.name)}</b>${o.proper ? ` <span class="dim">${esc(o.designations[0])}</span>` : ""}<br>
       <span class="dim">${esc(o.constellation)} · mag ${fx(o.mag, 2)} · ${esc(o.designations.slice(-1)[0])} · ${sep(o)} away</span>`
    : `<b>${esc(o.name)}</b> <span class="dim">${o.kind === "sat" ? "satellite" : o.kind}${o.mag != null ? " · mag " + fx(o.mag, 1) : ""} · ${sep(o)} away</span>`;
  const p = r.point;
  card.innerHTML = `<span class="x" title="Close">×</span>
    ${top ? row(top) : `<b>Nothing catalogued here</b><br><span class="dim">No star brighter than mag ${r.faintest} within reach${r.dot ? ` (there is a ${r.dot.sigma}σ dot: possibly fainter, or not a star)` : ""}</span>`}
    ${m.slice(1).map(o => `<div class="alt">${row(o)}</div>`).join("")}
    <div class="dim foot">AZ ${fx(p.az, 2)}° EL ${fx(p.el, 2)}° · ${r.fix ? `matched to ${r.fix.n} stars, pointing off ${fx(r.fix.offset_deg, 2)}°` : "pointing not yet star-matched"}</div>`;
  card.style.display = "block";
  $(".x", card).onclick = e => { e.stopPropagation(); card.style.display = "none"; };
  clearTimeout(card.h); card.h = setTimeout(() => card.style.display = "none", 20000);
}
function fit(c) {
  const dpr = window.devicePixelRatio || 1, w = c.clientWidth, h = c.clientHeight;
  if (c.width !== Math.round(w * dpr) || c.height !== Math.round(h * dpr)) { c.width = Math.round(w * dpr); c.height = Math.round(h * dpr); }
  const g = c.getContext("2d"); g.setTransform(dpr, 0, 0, dpr, 0, 0); return [g, w, h];
}
/** Live video URL. Video is served on its own port so it never uses up the browser's connections for commands. */
const streamUrl = (id, fps) => `${location.protocol}//${location.hostname}:${S.stream_port || location.port}/stream/${id}.mjpg?fps=${fps}&m=${S.mission_id}`;
const camColor = i => CAMCOL[i % CAMCOL.length];
// Per-camera picture choices, kept in this browser: night view (black sky) and full resolution.
const VIEWPREF = JSON.parse(localStorage.getItem("ufodapView") || "{}");
const viewPref = id => VIEWPREF[id] || (VIEWPREF[id] = { night: false, hq: false });
const camUrl = id => streamUrl(id, 20) + (viewPref(id).night ? "&night=1" : "") + (viewPref(id).hq ? "&hq=1" : "");

// ---------------------------------------------------------------- navigation
function setView(v) {
  view = v;
  $$("nav button").forEach(b => b.classList.toggle("active", b.dataset.view === v));
  $$(".view").forEach(s => s.classList.toggle("active", s.id === "v-" + v));
  // Only pull live video while it is on screen.
  $$(".cam img").forEach(img => { img.src = v === "ops" && !$("#wiz").classList.contains("on") ? img.dataset.src : ""; });
  if (v === "events") loadSubmissions();
  if (v === "setup") loadSettings();
  requestAnimationFrame(() => {
    if (v === "ops") redrawWaterfall($("#wfMini"), 2);
    if (v === "sensors") redrawWaterfall($("#rfWf"), 24);
  });
  render();
}
$$("nav button").forEach(b => b.onclick = () => setView(b.dataset.view));
document.addEventListener("keydown", e => {
  if (WALL) return;
  if (e.target.matches("input, textarea, select") || document.body.classList.contains("modal-open")) return;
  const k = e.key.toLowerCase();
  if ("1234".includes(k)) setView(["ops", "sensors", "events", "setup"][+k - 1]);
  if (k === "r") api("record");
  if (k === "m") mark();
});

// ---------------------------------------------------------------- alert tones and spoken callouts
const Snd = { ctx: null, quiet: true,   // the wall display stays silent: the main window makes the sound
  tones: !WALL && localStorage.getItem("ufodapTones") !== "0", voice: !WALL && localStorage.getItem("ufodapVoice") !== "0" };
const TONES = {
  acquire: [[880, .07], [0, .03], [1320, .09]],
  unid: [[740, .16, "square", .11], [0, .05], [988, .16, "square", .11], [0, .05], [740, .16, "square", .11], [0, .05], [988, .24, "square", .11]],
  known: [[660, .09], [0, .02], [523, .14]],
  turn: [[1760, .06, "square", .09], [0, .04], [1760, .06, "square", .09], [0, .04], [1760, .06, "square", .09]],
  rec: [[1568, .05]], sensor: [[440, .12, "triangle"], [0, .04], [554, .18, "triangle"]],
  warn: [[220, .25, "sawtooth", .1], [0, .08], [220, .25, "sawtooth", .1]],
  live: [[523, .1], [659, .1], [784, .1], [1047, .24]], end: [[784, .12], [523, .26]],
};
function beep(name) {
  if (!Snd.tones || Snd.quiet) return;
  try {
    Snd.ctx = Snd.ctx || new (window.AudioContext || window.webkitAudioContext)();
    if (Snd.ctx.state === "suspended") Snd.ctx.resume();
    let t = Snd.ctx.currentTime + 0.02;
    for (const [f, d, type = "sine", v = 0.16] of TONES[name]) {
      if (f) {
        const o = Snd.ctx.createOscillator(), g = Snd.ctx.createGain();
        o.type = type; o.frequency.value = f;
        g.gain.setValueAtTime(0, t); g.gain.linearRampToValueAtTime(v, t + 0.008); g.gain.setValueAtTime(v, t + d - 0.02); g.gain.linearRampToValueAtTime(0, t + d);
        o.connect(g).connect(Snd.ctx.destination); o.start(t); o.stop(t + d + 0.01);
      }
      t += d;
    }
  } catch (e) { /* no audio device */ }
}
function say(text) {
  if (!Snd.voice || Snd.quiet || !window.speechSynthesis) return;
  const u = new SpeechSynthesisUtterance(text); u.rate = 1.05; u.pitch = 0.9; u.volume = 0.9;
  speechSynthesis.speak(u);
}
const spokenBearing = az => String(Math.round(az) % 360).padStart(3, "0").split("").map(c => c === "0" ? "zero" : c).join(" ");
const seen = { lock: {}, turns: {}, conn: {}, unid: new Set(), known: new Set(), rec: false, rf: false, sens: false, live: null, reports: null, mission: null };
function alerts() {
  if (seen.mission !== S.mission_id) { seen.mission = S.mission_id; seen.conn = {}; seen.lock = {}; }
  S.daus.forEach(d => {
    const l = d.lock, k = d.id;
    if (l && seen.lock[k] !== l.id) { seen.lock[k] = l.id; seen.turns[k] = 0; beep("acquire"); }
    if (!l) seen.lock[k] = null;
    if (l) {
      const uid = S.mission_id + k + l.id;
      if (l.classification === "UNIDENTIFIED" && l.duration > 4 && !seen.unid.has(uid)) {
        seen.unid.add(uid); beep("unid");
        say(`Unidentified target. ${d.name.replace("-", " ")}. Bearing ${spokenBearing(l.az)}, elevation ${Math.round(l.el)}.`);
        if (!Snd.quiet) { document.body.classList.add("flash"); setTimeout(() => document.body.classList.remove("flash"), 1600); }
      } else if (l.classification !== "UNIDENTIFIED" && !seen.known.has(uid) && /^(AIRCRAFT|PLANET|STAR|SATELLITE|MOON|SUN)/.test(l.classification)) {
        seen.known.add(uid); beep("known");
      }
      if (l.turns.length > (seen.turns[k] || 0)) { seen.turns[k] = l.turns.length; beep("turn"); say("Sharp turn."); }
    }
    if (seen.conn[k] === true && !d.connected) { beep("warn"); say(`${d.name.replace("-", " ")} video lost.`); }
    seen.conn[k] = d.connected;
  });
  if (S.recording && !seen.rec) beep("rec");
  seen.rec = S.recording;
  if (S.rf.active && !seen.rf) { beep("sensor"); say("R F anomaly."); }
  seen.rf = !!S.rf.active;
  if (S.sensors.active && !seen.sens) { beep("sensor"); say("Sensor anomaly."); }
  seen.sens = !!S.sensors.active;
  if (seen.live !== null && seen.live !== S.live) beep(S.live ? "live" : "end");
  seen.live = S.live;
  // a session report appears a moment after END SESSION
  if (seen.reports !== null && S.reports.length > seen.reports && !WALL) reportReady(S.reports.at(-1));
  seen.reports = S.reports.length;
  Snd.quiet = false;
}
function reportReady(r) {
  $("#goTitle").textContent = "SESSION REPORT READY";
  $("#goBody").innerHTML = `<div class="pfsum ok">${esc(r.id)}</div><div class="dim" style="font-size:13px;margin-top:10px">A one-page summary of the session —
    every event with its thumbnail, what was tracked, and your log notes. It is saved in the project folder and listed under EVENTS.</div>`;
  $("#goFoot").innerHTML = `<button class="btn big" data-close>CLOSE</button><a class="gobtn" href="/data/${r.path}" target="_blank" id="repOpen">OPEN REPORT</a>`;
  $$("#goFoot [data-close]").forEach(b => b.onclick = () => modal(false));
  $("#repOpen").onclick = () => modal(false);
  modal(true);
}
// two independent switches: alert tones, and spoken callouts
function sndLabel() {
  $("#toneBtn").classList.toggle("on", Snd.tones);
  $("#voiceBtn").classList.toggle("on", Snd.voice);
  $("#toneBtn").textContent = Snd.tones ? "TONES ON" : "TONES OFF";
  $("#voiceBtn").textContent = Snd.voice ? "VOICE ON" : "VOICE OFF";
}
$("#toneBtn").onclick = () => {
  Snd.tones = !Snd.tones; localStorage.setItem("ufodapTones", Snd.tones ? "1" : "0"); sndLabel();
  if (Snd.tones) beep("acquire");
};
$("#voiceBtn").onclick = () => {
  Snd.voice = !Snd.voice; localStorage.setItem("ufodapVoice", Snd.voice ? "1" : "0"); sndLabel();
  if (Snd.voice) say("Voice callouts on."); else if (window.speechSynthesis) speechSynthesis.cancel();
};
sndLabel();
// night mode: an all-red display keeps eyes dark-adapted in the field
const setNight = on => { document.documentElement.classList.toggle("night", on); $("#nightBtn").classList.toggle("on", on); localStorage.setItem("ufodapNight", on ? "1" : ""); };
$("#nightBtn").onclick = () => setNight(!document.documentElement.classList.contains("night"));
setNight(!!localStorage.getItem("ufodapNight"));
$("#wallBtn").onclick = () => {
  const w = window.open("/?wall=1", "ufodap_wall", "popup,width=1600,height=900");
  if (!w) toast("The wall display was blocked. Open http://127.0.0.1:" + location.port + "/?wall=1 in a new window.");
};
if (WALL) setTimeout(() => toast("Wall display — drag this window to the second screen and press F11 for full screen"), 800);
async function setRehearsal(on) {
  if (S.live) return toast("End the live session first.");
  toast(on ? "Starting rehearsal — everything simulated…" : "Ending rehearsal — back to your real setup…");
  await fetch("/api/rehearsal", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ on }) });
  if (on) setView("ops");
}
$("#rehPill").onclick = () => { if (confirm("End the rehearsal and return to your real cameras and sensors?")) setRehearsal(false); };

// ---------------------------------------------------------------- cameras
function buildCams(daus) {
  const slot = $("#camSlots");
  const solo = daus.length === 1;
  $("#v-ops").classList.toggle("solo", solo);
  slot.innerHTML = daus.slice(0, 2).map((d, i) => `
    <div class="panel cam c${i + 1} ${solo ? "solo" : ""}" id="cam-${d.id}" style="grid-column:${solo ? "1 / 3" : i + 1};grid-row:1">
      <div class="ph"><b>${esc(d.name)}</b><span>${esc(d.site_name)}</span>
        <div class="r"><span class="mode" data-f="mode"></span><span class="dim" data-f="src"></span></div></div>
      <div class="video"><img data-src="${camUrl(d.id)}" alt="">
        <div class="hint" data-f="hint">CLICK TO DESIGNATE TARGET</div></div>
      <div class="telem">
        <div><small>AZIMUTH</small><span data-f="az"></span></div><div><small>ELEVATION</small><span data-f="el"></span></div>
        <div><small>ZOOM</small><span data-f="zoom"></span></div><div><small>FOV H</small><span data-f="fov"></span></div>
        <div><small>VIDEO</small><span data-f="fps"></span></div><div><small>DETECTOR</small><span data-f="det"></span></div>
      </div>
      <div class="ctrl">
        <button class="btn" data-c="manual" title="Steer the camera yourself with the mouse: drag to pan, scroll to zoom. Tracking is paused while this is on">MANUAL</button>
        <span class="sep"></span>
        <button class="btn" data-c="arm" title="Automatic detection and lock">AUTO-DETECT</button>
        <button class="btn" data-c="follow" title="Move the camera to keep the target centred">FOLLOW</button>
        <button class="btn" data-c="auto_zoom" title="Zoom in on a held target">AUTO-ZOOM</button>
        <button class="btn" data-c="debug" title="Show the detector's difference image">DIFF</button>
        <button class="btn" data-c="sky" title="Label stars (9,000 to magnitude 6.5, matched to the dots in the picture), planets, the Moon and satellites. While on, click a dot to identify it; Shift+click designates a target">SKY</button>
        <button class="btn" data-c="sky_const" title="Constellation stick figures and names, aligned to the stars in the picture">CONST</button>
        <button class="btn" data-c="sky_all" title="Name every catalogued star in view (to magnitude 6.5, more as you zoom in), not just the named and brightest ones">ALL STARS</button>
        <span class="sep"></span>
        <button class="btn" data-v="night" title="Night view: black sky, stars and anything moving stand out (your screen only: detection and recordings use the normal picture)">NIGHT</button>
        <button class="btn" data-v="hq" title="Full resolution: the camera's own picture size instead of 1280×720 (more network and processing)">FULL RES</button>
        <button class="btn" data-v="fs" title="Fill the screen with this camera (Esc to leave)">⛶</button>
        <button class="btn" data-c="star_check" title="Are the dots stars or the sensor? Watches the sky, nudges the camera a little and watches again: stars move with the sky, hot pixels stay put, grain comes and goes. Then sets the night view so the grain stays dark and masks the hot pixels (about 20 s, standby only)">STAR CHECK</button>
        <button class="btn" data-c="star_align" title="Calibrate from the stars in view: north, level and this zoom's true field of view, measured by matching 10+ stars (turn SKY on and hold still on clear sky first)">STAR ALIGN</button>
        <button class="btn" data-c="align_aircraft" disabled title="Calibrate north and level from the planes this camera has followed: ADS-B says exactly where each one is, so how far off the camera saw it is the camera's alignment error">ALIGN TO AIRCRAFT</button>
        <button class="btn" data-sv title="Full-screen sky: the whole picture with nothing on it. Move the mouse for the controls: overlays, labels, night view, and the long exposures as they build up">SKY VIEW</button>
        <span class="sep"></span>
        <select class="btn" data-phdur title="How long the exposure runs">
          <option value="60">1 min</option><option value="300" selected>5 min</option><option value="900">15 min</option>
          <option value="1800">30 min</option><option value="3600">60 min</option></select>
        <button class="btn" data-ph="exposure" title="Long exposure of what the camera sees now: frames stacked and lined up on the stars as the sky turns">EXPOSE</button>
        <button class="btn" data-ph="survey" title="Photograph the whole sky above 15 deg in tiles and join them into one all-sky picture (about 2-3 min; the camera moves)">SURVEY</button>
        <button class="btn" data-ph="program" title="All night on this section, with a whole-sky survey every 15 minutes, until dawn. A target the detector locks onto takes priority; the photos resume after">ALL NIGHT</button>
        <button class="btn warn" data-ph="stop" title="Stop the photography (what is stacked so far is saved)">STOP PHOTO</button>
        <span class="sep"></span>
        <button class="btn warn" data-c="release" title="Drop the current target">RELEASE</button>
        ${solo ? "" : `<button class="btn" data-c="cue" title="Point the other camera at this target">CUE ▸ ${esc(daus[1 - i]?.name || "")}</button>
        <span class="sep"></span>
        <select class="btn" data-pair title="How the two cameras work together. INDEPENDENT: each on its own. LINKED: both point the same way and move together. SPLIT SKY: each watches its own part of the sky (twice the coverage). In LINKED and SPLIT SKY, whatever either camera locks onto, the other turns to as well">
          <option value="independent">INDEPENDENT</option><option value="linked">LINKED</option><option value="split">SPLIT SKY</option></select>
        <button class="btn" data-match title="Make both cameras point exactly the same way: both go to the same spot, the pictures are compared (scenery by day, star patterns at night) and the second camera's north and level are corrected (cameras at the same site; at different sites use STAR ALIGN on each)">MATCH CAMERAS</button>`}
        <span class="sep"></span>
        <div class="jog">
          <span></span><button class="btn" data-j="0,1">▲</button><span></span>
          <button class="btn" data-j="-1,0">◀</button><button class="btn" data-j="0,-1">▼</button><button class="btn" data-j="1,0">▶</button>
        </div>
        <button class="btn" data-z="-1" title="Zoom out">−</button><button class="btn" data-z="1" title="Zoom in">+</button>
        ${d.simulated ? "" : `<span class="sep"></span>
        <button class="btn" data-fo="auto" title="Focus once on what the camera sees now (aim at a bright star or distant lights)">AF</button>
        <button class="btn" data-fh="near" title="Hold to focus nearer">◁ NEAR</button><button class="btn" data-fh="far" title="Hold to focus farther (towards infinity)">FAR ▷</button>
        <button class="btn" data-fo="lock" title="On: manual focus, the lens never hunts on a dark sky. Off: semi-auto, it refocuses after each zoom">FOCUS LOCK</button>`}
        <span class="sep"></span>
        <button class="btn" data-c="home" title="Return to home position">HOME</button>
        <button class="btn" data-c="set_home" title="Save the current position as home">SET HOME</button>
      </div>
    </div>`).join("");
  daus.slice(0, 2).forEach((d, i) => {
    const el = $("#cam-" + d.id);
    const img = $("img", el);
    if (view === "ops") img.src = img.dataset.src;
    // Mouse on the picture. Scroll zooms. In MANUAL: drag pans (the sky follows the mouse), a click centres
    // that point. Otherwise a click designates a target.
    const live = () => S.daus.find(x => x.id === d.id) || d;
    const geom = () => {
      const r = img.getBoundingClientRect(), [W, H] = d.proc_res;
      const s = Math.min(r.width / W, r.height / H);
      return { r, s, W, H, ox: (r.width - W * s) / 2, oy: (r.height - H * s) / 2 };
    };
    let lastAim = 0, aimTimer = null, drag = null, dragged = false, zt = null, ztTimer = null;
    const aim = body => {                                   // at most ~8 commands a second, the last one always sent
      clearTimeout(aimTimer);
      const send = () => { lastAim = Date.now(); api("aim", { cam: d.id, ...body }); };
      const wait = 120 - (Date.now() - lastAim);
      if (wait <= 0) send(); else aimTimer = setTimeout(send, wait);
    };
    img.draggable = false;
    img.addEventListener("wheel", ev => {
      ev.preventDefault();
      const n = live();
      if (n.calibrating) return;
      zt = Math.max(1, Math.min(n.max_zoom || 25, (zt ?? n.pose.zoom) * (ev.deltaY < 0 ? 1.2 : 1 / 1.2)));
      clearTimeout(ztTimer); ztTimer = setTimeout(() => { zt = null; }, 2500);
      aim({ zoom: +zt.toFixed(2) });
    }, { passive: false });
    img.onpointerdown = ev => {
      const n = live();
      if (!n.manual || ev.button !== 0) return;
      const g = geom();
      drag = { x: ev.clientX, y: ev.clientY, az: n.pose.az, el: n.pose.el, dpp: n.pose.hfov / (g.W * g.s) };
      dragged = false;
      img.setPointerCapture(ev.pointerId);
      ev.preventDefault();
    };
    img.onpointermove = ev => {
      if (!drag) return;
      const dx = ev.clientX - drag.x, dy = ev.clientY - drag.y;
      if (!dragged && Math.hypot(dx, dy) < 4) return;
      dragged = true;
      img.style.cursor = "grabbing";
      const c = Math.max(0.17, Math.cos(drag.el * Math.PI / 180));
      aim({ az: drag.az - dx * drag.dpp / c, el: drag.el + dy * drag.dpp });
    };
    img.onpointerup = img.onpointercancel = () => { drag = null; img.style.cursor = ""; };
    img.onclick = ev => {
      const n = live(), g = geom();
      const x = (ev.clientX - g.r.left - g.ox) / g.s, y = (ev.clientY - g.r.top - g.oy) / g.s;
      if (!n.manual && (n.sky || n.sky_all || n.sky_const) && !ev.shiftKey) return identify($(".video", el), d.id, x, y);   // sky labels on: click names, Shift+click designates
      if (!n.manual) return api("lock_at", { cam: d.id, x, y });
      if (dragged) { dragged = false; return; }
      const dpp = n.pose.hfov / g.W, c = Math.max(0.17, Math.cos(n.pose.el * Math.PI / 180));
      aim({ az: n.pose.az + (x - g.W / 2) * dpp / c, el: n.pose.el - (y - g.H / 2) * dpp });
    };
    $$("[data-c]", el).forEach(b => b.onclick = () => {
      const c = b.dataset.c;
      if (c === "cue") return api("cue", { from: d.id, to: daus[1 - i].id });
      if (c === "star_align") return api(c, { cam: d.id }).then(r => r.ok && toast(r.message));
      if (c === "align_aircraft") {
        const a = (S.air_align || {})[d.id];
        if (!a) return;
        const msg = `${a.planes} aircraft say this camera reads ${Math.abs(a.d_el).toFixed(2)}° ${a.d_el > 0 ? "high" : "low"} and ` +
          `${Math.abs(a.d_az).toFixed(2)}° ${a.d_az > 0 ? "right" : "left"}` + (a.planes > 1 ? ` (they agree within ${a.spread.toFixed(2)}°)` : "") +
          `.\n\n${a.flights.join("\n")}\n\nCorrect north and level by that much?`;
        if (!confirm(msg)) return;
        return api(c, { cam: d.id }).then(r => r && (r.ok ? toast(r.message) : toast(r.error)));
      }
      if (c === "star_check") return api(c, { cam: d.id }).then(r => r.ok && toast("Star check: the camera nudges and comes back (~20 s). The result goes to the log."));
      if (["arm", "follow", "auto_zoom", "debug", "manual", "sky", "sky_all", "sky_const"].includes(c)) return api(c, { cam: d.id, value: !b.classList.contains("on") });
      api(c, { cam: d.id });
    });
    $("[data-sv]", el).onclick = () => openSkyView(d.id);
    const pm = $("[data-pair]", el);
    if (pm) pm.onchange = () => api("pair_mode", { value: pm.value }).then(r => r && r.ok === false ? toast(r.error) : toast("Cameras: " + pm.options[pm.selectedIndex].text));
    const mb = $("[data-match]", el);
    if (mb) mb.onclick = () => api("match_cameras").then(r => r && r.ok === false ? toast(r.error) : toast("Matching the cameras: both point at the same spot, compare pictures and correct (~20 s). Progress goes to the log."));
    $$("[data-ph]", el).forEach(b => b.onclick = () => photoCmd(d.id, b.dataset.ph, +$("[data-phdur]", el).value));
    const hold = (btn, payload) => {
      let h = null;
      const go = () => api("jog", { cam: d.id, hold: 0.35, ...payload });
      btn.onpointerdown = e => { e.preventDefault(); go(); h = setInterval(go, 220); };
      btn.onpointerup = btn.onpointerleave = () => { clearInterval(h); h = null; };
    };
    $$("[data-j]", el).forEach(b => { const [p, t] = b.dataset.j.split(",").map(Number); hold(b, { pan: p, tilt: t, speed: 0.25 }); });
    $$("[data-z]", el).forEach(b => hold(b, { zoom: +b.dataset.z }));
    // Picture: night view and full resolution are separate streams from the engine; fullscreen is the browser's.
    const showPref = () => $$("[data-v]", el).forEach(b => b.classList.toggle("on", !!viewPref(d.id)[b.dataset.v]));
    showPref();
    $$("[data-v]", el).forEach(b => b.onclick = () => {
      if (b.dataset.v === "fs") return document.fullscreenElement ? document.exitFullscreen() : $(".video", el).requestFullscreen();
      viewPref(d.id)[b.dataset.v] = !viewPref(d.id)[b.dataset.v];
      localStorage.setItem("ufodapView", JSON.stringify(VIEWPREF));
      img.dataset.src = camUrl(d.id);
      if (view === "ops") img.src = img.dataset.src;
      showPref();
    });
    // Focus: held buttons repeat the move; the engine stops the lens 0.4 s after the last one.
    $$("[data-fh]", el).forEach(b => {
      let h = null;
      const go = () => api("focus", { cam: d.id, action: b.dataset.fh, hold: 0.4, speed: 3 });
      const end = () => { if (!h) return; clearInterval(h); h = null; api("focus", { cam: d.id, action: "stop" }); };
      b.onpointerdown = e => { e.preventDefault(); go(); h = setInterval(go, 250); };
      b.onpointerup = b.onpointerleave = b.onpointercancel = end;
    });
    $$("[data-fo]", el).forEach(b => b.onclick = async () => {
      const a = b.dataset.fo === "lock" ? (live().focus_locked ? "unlock" : "lock") : "auto";
      const r = await api("focus", { cam: d.id, action: a });
      if (r && r.ok) toast({ auto: "Focusing once…", lock: "Focus locked (manual)", unlock: "Focus unlocked (semi-auto)" }[a]);
    });
  });
  camsBuilt = S.mission_id;
}

function updateCams() {
  S.daus.slice(0, 2).forEach(d => {
    const el = $("#cam-" + d.id); if (!el) return;
    const p = d.pose, f = k => $(`[data-f="${k}"]`, el);
    f("mode").textContent = d.mode; f("mode").className = "mode " + d.mode;
    f("src").textContent = d.simulated ? "SIM" : (d.connected ? `${d.native_res[0]}×${d.native_res[1]}` : "NO SIGNAL");
    f("az").textContent = fx(p.az, 2) + "°"; f("el").textContent = fx(p.el, 2) + "°";
    f("zoom").textContent = fx(p.zoom, 1) + "×"; f("fov").textContent = fx(p.hfov, 1) + "°";
    f("fps").textContent = `${fx(d.fps, 0)} fps`; f("det").textContent = `${d.candidates} / ${d.confirmed}`;
    f("det").title = `candidates / confirmed · noise σ ${d.noise_sigma} · threshold ${d.threshold}`;
    const set = (c, on) => $(`[data-c="${c}"]`, el).classList.toggle("on", on);
    set("manual", d.manual); el.classList.toggle("manual", !!d.manual);
    const ph = (S.photo || {})[d.id], phOn = ph && ph.state !== "done";
    f("hint").textContent = phOn ? `PHOTO · ${photoLine(ph)}` :
      d.manual ? "MANUAL · DRAG TO PAN · SCROLL TO ZOOM · CLICK TO CENTRE" : "CLICK TO DESIGNATE TARGET · SCROLL TO ZOOM";
    $$("[data-ph]", el).forEach(b => b.disabled = b.dataset.ph === "stop" ? !phOn : !!phOn);
    set("arm", d.armed); set("follow", d.follow); set("auto_zoom", d.auto_zoom); set("debug", d.debug); set("sky", !!d.sky); set("sky_all", !!d.sky_all); set("sky_const", !!d.sky_const);
    const aa = (S.air_align || {})[d.id], ab = $('[data-c="align_aircraft"]', el);
    if (ab) {
      const big = aa && Math.hypot(aa.d_az * Math.cos(d.pose.el * Math.PI / 180), aa.d_el) >= 0.3;
      ab.disabled = !aa;
      ab.classList.toggle("on", !!big);
      ab.textContent = aa ? `ALIGN TO AIRCRAFT (${aa.planes})` : "ALIGN TO AIRCRAFT";    }
    const fl = $('[data-fo="lock"]', el);
    if (fl) { fl.classList.toggle("on", d.focus_locked === true); fl.textContent = d.focus_locked == null ? "FOCUS LOCK ?" : "FOCUS LOCK"; }
    $('[data-c="release"]', el).disabled = !d.lock;
    const cue = $('[data-c="cue"]', el); if (cue) cue.disabled = !d.lock;
    const pr = S.pair || {}, pm = $("[data-pair]", el), mb = $("[data-match]", el);
    if (pm && document.activeElement !== pm && pr.mode) pm.value = pr.mode;
    if (pm) pm.classList.toggle("on", !!pr.mode && pr.mode !== "independent");
    if (mb) { const run = pr.match?.state === "running"; mb.disabled = run; mb.classList.toggle("on", run); mb.textContent = run ? "MATCHING…" : "MATCH CAMERAS"; }
    const from = (pr.slaved || {})[d.id];
    if (from && !phOn) f("hint").textContent = `TURNING TO ${(S.daus.find(x => x.id === from) || {}).name || from}'S TARGET`;
  });
}

// ---------------------------------------------------------------- targets
const RO = [["aircraft", "AIRCRAFT · ADS-B"], ["moon_sun", "MOON / SUN"], ["celestial", "STAR / PLANET"], ["bird", "BIRD"], ["satellite", "SATELLITE"]];
function roTag(r) {
  if (!r) return `<span class="tag dim">NO DATA</span>`;
  return { CLEAR: `<span class="tag green">✓ RULED OUT</span>`, MATCH: `<span class="tag amber">● MATCH</span>`,
    PROBABLE: `<span class="tag amber">◐ PROBABLE</span>`, UNKNOWN: `<span class="tag dim">? NO DATA</span>` }[r.result] || r.result;
}
function clsClass(c) { return c === "UNIDENTIFIED" ? "unid" : c.startsWith("AIRCRAFT") ? "known" : "other"; }
function renderTargets() {
  const html = S.daus.map((d, i) => {
    const l = d.lock;
    if (!l) return `<div class="tcard"><div class="th"><b style="color:${camColor(i)}">${esc(d.name)}</b>
      <span class="dim mono">${d.armed ? "SEARCHING" : "STANDBY"} · ${d.candidates} candidates · ${d.confirmed} confirmed</span></div></div>`;
    const ro = l.ruleouts || {};
    return `<div class="tcard"><div class="th"><b style="color:${camColor(i)}">${esc(d.name)}</b><b>TGT-${String(l.id).padStart(3, "0")}</b>
        <span class="dim mono">${l.source.toUpperCase()} · T+${fx(l.duration, 1)}s</span>
        <span class="cls ${clsClass(l.classification)}">${esc(l.classification)}</span></div>
      <div class="kv">
        <div><small>AZIMUTH</small><span>${fx(l.az, 3)}°</span></div><div><small>ELEVATION</small><span>${fx(l.el, 3)}°</span></div>
        <div><small>ANG. RATE</small><span>${fx(l.rate[2], 2)}°/s</span></div><div><small>OFF CENTRE</small><span>${d.track_err ? fx(100 * Math.hypot(d.track_err[0], d.track_err[1]), 1) + "% of view" : "—"}</span></div><div><small>SHARP TURNS</small><span style="color:${l.turns.length ? "var(--red)" : ""}">${l.turns.length}</span></div>
      </div>
      <div class="ro">${RO.map(([k, n]) => `<span class="k">${n}</span>${roTag(ro[k])}<span class="d" title="${esc(ro[k]?.detail)}">${esc(ro[k]?.detail || "")}</span>`).join("")}</div>
    </div>`;
  }).join("");
  $("#targets").innerHTML = html;
}

// ---------------------------------------------------------------- triangulation
function renderTri() {
  const t = S.tri, live = t && t.fresh;
  const ids = Object.keys(S.sites);
  const cell = (label, val, unit, cls = "") => `<div class="big ${cls}"><small>${label}</small><span>${val}</span><em>${unit}</em></div>`;
  const single = S.mode === "single" || S.daus.length < 2;
  $("#triPanel").classList.toggle("single", single);
  $("#triPanel .ph b").textContent = single ? "SKY & RADIO" : "TRIANGULATION";
  $("#rfMiniCap").textContent = `RF ${fx(S.rf.f_start, 0)}–${fx(S.rf.f_stop, 0)} MHz`;
  if (single) {
    const l = S.daus[0]?.lock;
    $("#triSub").textContent = l ? `TGT-${String(l.id).padStart(3, "0")} · AZ ${fx(l.az, 2)}° · EL ${fx(l.el, 2)}° · ${fx(l.rate[2], 2)}°/s`
      : "CLICK THE SKY TO POINT THE CAMERA · ONE CAMERA GIVES DIRECTION, NOT RANGE";
    $("#triQ").innerHTML = `<span class="tag dim">BEARING ONLY</span>`; return;
  }
  $("#triSub").textContent = "2-SITE FIX";
  if (!t) {
    $("#tri").innerHTML = cell("ALTITUDE AGL", "—", "m", "mag") + cell(`RANGE ${ids[0]}`, "—", "km") + cell(`RANGE ${ids[1] || "B"}`, "—", "km")
      + cell("SPEED", "—", "m/s") + cell("MISS DISTANCE", "—", "m") + cell("CONVERGENCE", "—", "°");
    $("#triQ").innerHTML = `<span class="tag dim">AWAITING 2-SITE LOCK</span>`; return;
  }
  const rk = Object.keys(t.range_m);
  $("#tri").innerHTML =
    cell("ALTITUDE AGL", fx(t.alt_agl_m, 0), `m · ${fx(t.alt_agl_m * 3.28084, 0)} ft`, "mag")
    + cell(`RANGE ${rk[0]}`, fx(t.range_m[rk[0]] / 1000, 2), "km") + cell(`RANGE ${rk[1]}`, fx(t.range_m[rk[1]] / 1000, 2), "km")
    + cell("SPEED", fx(t.speed_mps, 0), `m/s · ${fx(t.speed_mps * 1.94384, 0)} kt`)
    + cell("MISS DISTANCE", fx(t.miss_m, 1), "m") + cell("CONVERGENCE", fx(t.convergence_deg, 1), "°")
    + `<div class="big" style="grid-column:1/4"><small>POSITION · BASELINE ${fx(t.baseline_m / 1000, 2)} km · ${t.targets.join(" ⇄ ")}</small>
       <span style="font-size:14px">${fx(t.lat, 5)}, ${fx(t.lon, 5)} · ${fx(t.alt_msl_m, 0)} m MSL</span></div>`;
  const q = { GOOD: "green", FAIR: "amber", POOR: "red" }[t.quality];
  $("#triQ").innerHTML = live ? `<span class="tag ${q}">${t.quality} FIX</span>` : `<span class="tag dim">LAST FIX ${fx(t.age_s, 0)}s AGO</span>`;
}

// ---------------------------------------------------------------- tactical map
// Map background. Tiles come straight from the map service to this browser, so the service sees roughly
// where the site is. GRID needs no internet and sends nothing.
const MAP_LAYERS = {
  streets: { name: "STREETS", max: 19, by: "© OpenStreetMap contributors", url: (z, x, y) => `https://tile.openstreetmap.org/${z}/${x}/${y}.png` },
  satellite: { name: "SATELLITE", max: 18, by: "Imagery © Esri and its sources", url: (z, x, y) => `https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/${z}/${y}/${x}` },
  terrain: { name: "TERRAIN", max: 16, by: "© OpenTopoMap (CC-BY-SA), © OpenStreetMap contributors", url: (z, x, y) => `https://tile.opentopomap.org/${z}/${x}/${y}.png` },
  grid: { name: "GRID" },
};
let mapLayer = MAP_LAYERS[localStorage.getItem("ufodapMap")] ? localStorage.getItem("ufodapMap") : "streets";
const mapTiles = new Map();
function mapTile(layer, z, x, y) {
  const key = `${layer}/${z}/${x}/${y}`;
  let t = mapTiles.get(key);
  if (!t) {
    if (mapTiles.size > 400) for (const k of [...mapTiles.keys()].slice(0, 150)) mapTiles.delete(k);
    t = new Image(); t.referrerPolicy = "origin"; t.src = MAP_LAYERS[layer].url(z, x, y);
    mapTiles.set(key, t);
  }
  return t.complete && t.naturalWidth ? t : null;
}
// Draws the tiles behind the tactical overlay. Returns true if any tile was drawn.
function drawMapTiles(g, W, H, P, sc, cx0, cy0) {
  const L = MAP_LAYERS[mapLayer], o = Object.values(S.sites).find(s => !s.enu[0] && !s.enu[1]) || Object.values(S.sites)[0];
  if (!L.url || !o) return false;
  const mLat = 110574, mLon = 111320 * Math.cos(o.lat * Math.PI / 180);
  const toE = lon => o.enu[0] + (lon - o.lon) * mLon, toN = lat => o.enu[1] + (lat - o.lat) * mLat;
  const lat = o.lat + (cy0 - o.enu[1]) / mLat, lon = o.lon + (cx0 - o.enu[0]) / mLon;
  const dpr = window.devicePixelRatio || 1;
  const z = Math.max(2, Math.min(L.max, Math.round(Math.log2(156543.03 * Math.cos(lat * Math.PI / 180) * sc * dpr))));
  const n = 2 ** z, halfE = W / 2 / sc, halfN = H / 2 / sc;
  const tx = ln => (ln + 180) / 360 * n, ty = la => (1 - Math.asinh(Math.tan(la * Math.PI / 180)) / Math.PI) / 2 * n;
  const lonOf = x => x / n * 360 - 180, latOf = y => Math.atan(Math.sinh(Math.PI * (1 - 2 * y / n))) * 180 / Math.PI;
  const x0 = Math.floor(tx(lon - halfE / mLon)), x1 = Math.floor(tx(lon + halfE / mLon));
  const y0 = Math.floor(ty(lat + halfN / mLat)), y1 = Math.floor(ty(lat - halfN / mLat));
  if ((x1 - x0 + 1) * (y1 - y0 + 1) > 80) return false;
  let any = false;
  for (let x = x0; x <= x1; x++) for (let y = Math.max(0, y0); y <= Math.min(n - 1, y1); y++) {
    const im = mapTile(mapLayer, z, ((x % n) + n) % n, y); if (!im) continue;
    const [px0, py0] = P(toE(lonOf(x)), toN(latOf(y))), [px1, py1] = P(toE(lonOf(x + 1)), toN(latOf(y + 1)));
    g.drawImage(im, px0, py0, px1 - px0 + 0.6, py1 - py0 + 0.6); any = true;
  }
  if (any) {
    g.fillStyle = mapLayer === "satellite" ? "rgba(3,8,13,.35)" : "rgba(3,8,13,.55)"; g.fillRect(0, 0, W, H);   // keep the overlay readable
    g.font = "9px Consolas"; const tw = g.measureText(L.by).width;
    g.fillStyle = "rgba(0,0,0,.6)"; g.fillRect(W - tw - 8, H - 13, tw + 8, 13);
    g.fillStyle = "#9db2c2"; g.fillText(L.by, W - tw - 4, H - 3);
  }
  return any;
}
function setMapLayer(k) {
  mapLayer = k; localStorage.setItem("ufodapMap", k);
  $("#mapLayer").textContent = "MAP: " + MAP_LAYERS[k].name;
}

function renderMap() {
  const c = $("#map"); const [g, W, H] = fit(c);
  g.fillStyle = "#050b11"; g.fillRect(0, 0, W, H);
  const siteEntries = Object.entries(S.sites).filter(([id]) => S.mode !== "single" || S.daus.some(d => d.site === id));
  const sites = siteEntries.map(([, s]) => s);
  const cx0 = sites.reduce((a, s) => a + s.enu[0], 0) / sites.length, cy0 = sites.reduce((a, s) => a + s.enu[1], 0) / sites.length;
  const sc = Math.min(W, H) / 2 / (mapHalfKm * 1000);
  const P = (e, n) => [W / 2 + (e - cx0) * sc, H / 2 - (n - cy0) * sc];
  const tiled = drawMapTiles(g, W, H, P, sc, cx0, cy0);
  // grid + rings
  g.strokeStyle = tiled ? "rgba(120,170,200,.10)" : "#0e1f2c"; g.lineWidth = 1;
  const step = mapHalfKm > 30 ? 10000 : mapHalfKm > 12 ? 5000 : mapHalfKm > 5 ? 2000 : 1000;
  for (let x = Math.floor((cx0 - mapHalfKm * 1500) / step) * step; x < cx0 + mapHalfKm * 1500; x += step) { const [px] = P(x, 0); g.beginPath(); g.moveTo(px, 0); g.lineTo(px, H); g.stroke(); }
  for (let y = Math.floor((cy0 - mapHalfKm * 1500) / step) * step; y < cy0 + mapHalfKm * 1500; y += step) { const [, py] = P(0, y); g.beginPath(); g.moveTo(0, py); g.lineTo(W, py); g.stroke(); }
  g.strokeStyle = "#173247"; g.fillStyle = "#3c5366"; g.font = "10px Consolas";
  for (let k = 1; k <= 4; k++) { const r = mapHalfKm * 1000 * k / 4 * sc; g.beginPath(); g.arc(W / 2, H / 2, r, 0, 7); g.stroke(); g.fillText(`${fx(mapHalfKm * k / 4, mapHalfKm < 4 ? 1 : 0)} km`, W / 2 + 3, H / 2 - r + 11); }
  // sweep (cosmetic)
  const a = (performance.now() / 4000) % 1 * Math.PI * 2;
  const grd = g.createConicGradient(a - Math.PI / 2, W / 2, H / 2);
  grd.addColorStop(0, "rgba(60,200,245,0.16)"); grd.addColorStop(0.12, "rgba(60,200,245,0)"); grd.addColorStop(1, "rgba(60,200,245,0)");
  g.save(); g.scale(1, 1); g.fillStyle = grd; g.beginPath(); g.arc(W / 2, H / 2, Math.max(W, H), 0, 7); g.fill(); g.restore();
  // camera wedges & bearings
  S.daus.forEach((d, i) => {
    const s = S.sites[d.site]; const [sx, sy] = P(s.enu[0], s.enu[1]); const col = camColor(i);
    const R = mapHalfKm * 2000 * sc, az = d.pose.az * Math.PI / 180, hf = d.pose.hfov * Math.PI / 360;
    g.fillStyle = col + "14"; g.strokeStyle = col + "66"; g.beginPath(); g.moveTo(sx, sy);
    g.arc(sx, sy, R, az - hf - Math.PI / 2, az + hf - Math.PI / 2); g.closePath(); g.fill(); g.stroke();
    if (d.lock) {
      const la = d.lock.az * Math.PI / 180; g.strokeStyle = col; g.lineWidth = 1.6; g.setLineDash([6, 4]);
      g.beginPath(); g.moveTo(sx, sy); g.lineTo(sx + Math.sin(la) * R, sy - Math.cos(la) * R); g.stroke(); g.setLineDash([]); g.lineWidth = 1;
    }
  });
  // aircraft
  g.font = "10px Consolas";
  S.aircraft.forEach(ac => {
    g.strokeStyle = "rgba(61,220,132,.35)"; g.beginPath();
    ac.trail.forEach(([e, n], k) => { const [x, y] = P(e, n); k ? g.lineTo(x, y) : g.moveTo(x, y); }); g.stroke();
    const [x, y] = P(ac.e, ac.n); const t = ac.track * Math.PI / 180;
    g.save(); g.translate(x, y); g.rotate(t); g.fillStyle = "#3ddc84";
    g.beginPath(); g.moveTo(0, -7); g.lineTo(5, 6); g.lineTo(0, 3); g.lineTo(-5, 6); g.closePath(); g.fill(); g.restore();
    g.fillStyle = "#3ddc84"; g.fillText(ac.flight, x + 8, y - 2);
    g.fillStyle = "#2a8c57"; g.fillText(`FL${String(Math.round(ac.alt_ft / 100)).padStart(3, "0")} ${Math.round(ac.gs_kt)}kt`, x + 8, y + 9);
  });
  // triangulated target
  if (S.tri) {
    const t = S.tri; g.strokeStyle = "rgba(224,108,255,.6)"; g.lineWidth = 1.5; g.beginPath();
    (t.trail || []).forEach(([e, n], k) => { const [x, y] = P(e, n); k ? g.lineTo(x, y) : g.moveTo(x, y); }); g.stroke(); g.lineWidth = 1;
    const [x, y] = P(t.enu[0], t.enu[1]); const pulse = 6 + 4 * Math.sin(performance.now() / 200);
    g.strokeStyle = "#e06cff"; g.beginPath(); g.arc(x, y, pulse, 0, 7); g.stroke();
    g.fillStyle = "#e06cff"; g.beginPath(); g.arc(x, y, 3, 0, 7); g.fill();
    g.font = "bold 11px Consolas"; g.fillText(`TGT ${fx(t.alt_agl_m, 0)}m AGL`, x + 10, y - 6);
    g.font = "10px Consolas"; g.fillText(`${fx(t.speed_mps, 0)} m/s ${t.fresh ? "" : "(last)"}`, x + 10, y + 6);
  }
  // sites
  siteEntries.forEach(([id, s]) => {
    const [x, y] = P(s.enu[0], s.enu[1]); const i = S.daus.findIndex(d => d.site === id);
    g.fillStyle = i >= 0 ? camColor(i) : "#d3e4ef"; g.fillRect(x - 4, y - 4, 8, 8);
    g.font = "bold 10px Bahnschrift"; g.fillText(s.name, x + 7, y + 13);
  });
  // north + scale
  g.fillStyle = "#6d879b"; g.font = "bold 11px Bahnschrift"; g.fillText("N", W - 18, 18);
  g.strokeStyle = "#6d879b"; g.beginPath(); g.moveTo(W - 14, 34); g.lineTo(W - 14, 22); g.stroke();
}
$("#mapZoomIn").onclick = () => { mapHalfKm = Math.max(0.5, mapHalfKm / 1.5); $("#mapRange").textContent = fx(mapHalfKm * 2, mapHalfKm < 2 ? 1 : 0) + " km"; };
$("#mapZoomOut").onclick = () => { mapHalfKm = Math.min(80, mapHalfKm * 1.5); $("#mapRange").textContent = fx(mapHalfKm * 2, mapHalfKm < 2 ? 1 : 0) + " km"; };
$("#mapRange").textContent = mapHalfKm * 2 + " km";
$("#mapLayer").onclick = () => { const k = Object.keys(MAP_LAYERS); setMapLayer(k[(k.indexOf(mapLayer) + 1) % k.length]); };
setMapLayer(mapLayer);
$("#map").addEventListener("wheel", e => { e.preventDefault(); $(e.deltaY < 0 ? "#mapZoomIn" : "#mapZoomOut").click(); }, { passive: false });

// ---------------------------------------------------------------- sky dome
function renderSky(c, compact) {
  const [g, W, H] = fit(c);
  g.fillStyle = "#050b11"; g.fillRect(0, 0, W, H);
  const R = Math.min(W, H) / 2 - (compact ? 14 : 22), cx = W / 2, cy = H / 2;
  if (R < 10) return;  // panel not laid out yet
  const P = (az, el) => { const r = R * (90 - Math.max(-5, el)) / 90, a = az * Math.PI / 180; return [cx + r * Math.sin(a), cy - r * Math.cos(a)]; };
  c._sky = { R, cx, cy };
  g.strokeStyle = "#15293a";
  [0, 30, 60].forEach(e => { g.beginPath(); g.arc(cx, cy, R * (90 - e) / 90, 0, 7); g.stroke(); });
  for (let a = 0; a < 360; a += 30) { const [x, y] = P(a, 0); g.beginPath(); g.moveTo(cx, cy); g.lineTo(x, y); g.stroke(); }
  g.fillStyle = "#6d879b"; g.font = "bold 11px Bahnschrift"; g.textAlign = "center";
  [["N", 0], ["E", 90], ["S", 180], ["W", 270]].forEach(([n, a]) => { const [x, y] = P(a, compact ? -9 : -12); g.fillText(n, x, y + 4); });
  g.font = "9px Consolas"; g.fillStyle = "#3c5366"; [30, 60].forEach(e => g.fillText(e + "°", cx + 2, cy - R * (90 - e) / 90 + 10));
  g.textAlign = "left";
  const sun = S.sky.sun, moon = S.sky.moon;
  if (compact) g.font = "9px Consolas";
  if (sun.el > -5) { const [x, y] = P(sun.az, sun.el); g.fillStyle = "#ffd166"; g.beginPath(); g.arc(x, y, 7, 0, 7); g.fill(); g.fillText("SUN", x + 9, y + 3); }
  if (moon.el > -5) { const [x, y] = P(moon.az, moon.el); g.fillStyle = "#cfd8dc"; g.beginPath(); g.arc(x, y, 6, 0, 7); g.fill(); g.fillText(`MOON ${fx(moon.illum * 100, 0)}%`, x + 9, y + 3); }
  (S.sky.objects || []).forEach(o => {
    if (o.el < 0) return;
    const [x, y] = P(o.az, o.el), pl = o.kind === "planet";
    g.fillStyle = pl ? "#ffcf8a" : "#8fa9bd"; g.beginPath(); g.arc(x, y, pl ? 3 : Math.max(1.2, 2.6 - o.mag * 0.7), 0, 7); g.fill();
    if (pl || (!compact && o.mag < 1.0)) { g.fillStyle = pl ? "#ffcf8a" : "#5d7890"; g.fillText(o.name, x + 5, y + 3); }
  });
  (S.sky.sats || []).forEach(o => {
    if (o.el < 0) return;
    const [x, y] = P(o.az, o.el);
    g.strokeStyle = "#e06cff"; g.strokeRect(x - 2, y - 2, 4, 4);
    if (!compact && (o.sunlit !== false)) { g.fillStyle = "#b07cc4"; g.fillText(o.name, x + 5, y + 3); }
  });
  S.aircraft.forEach(ac => {
    const s = ac.sites.A; if (!s || s.el < -2) return;
    const [x, y] = P(s.az, s.el); g.fillStyle = "#3ddc84"; g.fillRect(x - 2.5, y - 2.5, 5, 5); g.fillText(ac.flight, x + 6, y + 3);
  });
  S.daus.forEach((d, i) => {
    const col = camColor(i), p = d.pose, [x, y] = P(p.az, p.el), r = Math.max(4, R * p.hfov / 2 / 90);
    g.strokeStyle = col; g.lineWidth = 1.5; g.strokeRect(x - r, y - r * 0.56, 2 * r, 1.12 * r); g.lineWidth = 1;
    g.fillStyle = col; g.fillText(`${d.name}${d.site !== "A" ? " (site " + d.site + ")" : ""}`, x - r, y - r * 0.56 - 4);
    if (d.lock) {
      g.strokeStyle = "#ff4d5e"; g.beginPath(); d.lock.track.forEach(([a, e], k) => { const [px, py] = P(a, e); k ? g.lineTo(px, py) : g.moveTo(px, py); }); g.stroke();
      const [tx, ty] = P(d.lock.az, d.lock.el); g.fillStyle = "#ff4d5e"; g.beginPath(); g.arc(tx, ty, 4, 0, 7); g.fill();
    }
  });
  if (c._hover) {                                   // where a click would send the camera
    const [x, y] = P(c._hover.az, c._hover.el);
    g.strokeStyle = "#ffffff"; g.globalAlpha = 0.7; g.beginPath(); g.arc(x, y, 6, 0, 7); g.moveTo(x - 10, y); g.lineTo(x + 10, y); g.moveTo(x, y - 10); g.lineTo(x, y + 10); g.stroke(); g.globalAlpha = 1;
    g.fillStyle = "#e8f1f7"; g.font = "10px Consolas";
    g.fillText(`AZ ${fx(c._hover.az, 1)}° EL ${fx(c._hover.el, 1)}°`, Math.min(x + 10, W - 120), Math.max(12, y - 10));
  }
  if (!compact) $("#skySub").textContent = `SUN ${fx(sun.el, 0)}° · MOON ${fx(moon.el, 0)}° · SATELLITES: ${S.sky.sat_status || "off"}`;
}

// Click the sky to point a camera there. With two cameras: click = first camera, shift-click = second.
function skyAzEl(c, ev) {
  const k = c._sky; if (!k) return null;
  const r = c.getBoundingClientRect();
  const dx = ev.clientX - r.left - k.cx, dy = k.cy - (ev.clientY - r.top);
  const rr = Math.hypot(dx, dy); if (rr > k.R * 95 / 90) return null;
  return { az: (Math.atan2(dx, dy) * 180 / Math.PI + 360) % 360, el: Math.max(0, 90 - rr / k.R * 90) };
}
function bindSkyAim(c) {
  c.style.cursor = "crosshair";
  c.onmousemove = ev => { c._hover = skyAzEl(c, ev); };
  c.onmouseleave = () => { c._hover = null; };
  c.onclick = ev => {
    const p = skyAzEl(c, ev); if (!p || !S?.daus.length) return;
    const d = S.daus[ev.shiftKey && S.daus[1] ? 1 : 0];
    if (d.calibrating) return toast(`${d.name} is calibrating`);
    api("aim", { cam: d.id, az: +p.az.toFixed(2), el: +p.el.toFixed(2), release: true });
    toast(`${d.name} → AZ ${fx(p.az, 1)}° EL ${fx(p.el, 1)}°`);
  };
}
bindSkyAim($("#skyOps")); bindSkyAim($("#sky"));

// ---------------------------------------------------------------- RF
let DBMIN = -110, DBMAX = -30;
// Receivers report on different scales (a calibrated one in dBm, a bare dongle in relative dB), so the
// plot fits itself to what arrives: 10 dB steps, changing only when the data no longer fits well.
function fitRfScale(rf) {
  let lo = Infinity, hi = -Infinity;
  for (const v of rf.row) { if (v < lo) lo = v; if (v > hi) hi = v; }
  for (const v of rf.baseline || []) if (v < lo) lo = v;
  for (const v of rf.threshold || []) if (v > hi) hi = v;
  if (!isFinite(lo) || !isFinite(hi)) return;
  const wantLo = Math.floor((lo - 8) / 10) * 10, wantHi = Math.max(Math.ceil((hi + 8) / 10) * 10, wantLo + 40);
  const fits = lo >= DBMIN + 2 && hi <= DBMAX - 2, loose = (DBMAX - DBMIN) > (wantHi - wantLo) + 30;
  if (!fits || loose) { DBMIN = wantLo; DBMAX = wantHi; }
}
function wfColor(v) {
  const t = Math.max(0, Math.min(1, (v - DBMIN) / (DBMAX - 10 - DBMIN)));
  const stops = [[4, 8, 20], [10, 40, 110], [20, 150, 200], [240, 220, 60], [255, 80, 40]];
  const p = t * (stops.length - 1), k = Math.min(stops.length - 2, Math.floor(p)), f = p - k;
  return stops[k].map((c, j) => Math.round(c + (stops[k + 1][j] - c) * f));
}
function drawSpectrum(c, rf, compact) {
  const [g, W, H] = fit(c); const pad = compact ? 2 : 24, top = compact ? 2 : 18;
  g.fillStyle = "#040a0f"; g.fillRect(0, 0, W, H);
  const n = rf.row.length; if (!n) return;
  fitRfScale(rf);
  const X = i => pad + (W - pad - 4) * i / (n - 1), Y = v => top + (H - top - (compact ? 2 : 16)) * (1 - (v - DBMIN) / (DBMAX - DBMIN));
  const F = f => pad + (W - pad - 4) * (f - rf.f_start) / (rf.f_stop - rf.f_start);
  if (!compact) {
    g.font = "9px Consolas";
    rf.bands.forEach(([lo, hi, name], k) => {
      g.fillStyle = k % 2 ? "rgba(60,200,245,.05)" : "rgba(179,148,255,.05)"; g.fillRect(F(lo), top, F(hi) - F(lo), H - top - 16);
      g.fillStyle = "#3c5366"; if (F(hi) - F(lo) > 30) g.fillText(name, F(lo) + 2, top + 9);
    });
    g.strokeStyle = "#0f2130"; g.fillStyle = "#3c5366";
    for (let v = DBMIN; v <= DBMAX; v += 10) { g.beginPath(); g.moveTo(pad, Y(v)); g.lineTo(W, Y(v)); g.stroke(); g.fillText(v, 0, Y(v) + 3); }
    const span = rf.f_stop - rf.f_start, fstep = [1, 2, 5, 10, 20, 50, 100, 200].find(x => span / x <= 12) || 500;
    for (let f = Math.ceil(rf.f_start / fstep) * fstep; f < rf.f_stop; f += fstep) g.fillText(f, F(f) - 8, H - 4);
  }
  if (rf.threshold.length) {
    g.strokeStyle = "rgba(255,176,32,.5)"; g.setLineDash([4, 3]); g.beginPath();
    rf.threshold.forEach((v, i) => { const y = Y(v); i ? g.lineTo(X(i), y) : g.moveTo(X(i), y); }); g.stroke(); g.setLineDash([]);
  }
  g.beginPath(); rf.row.forEach((v, i) => i ? g.lineTo(X(i), Y(v)) : g.moveTo(X(i), Y(v)));
  g.strokeStyle = "#3cc8f5"; g.lineWidth = 1.5; g.stroke(); g.lineWidth = 1;
  g.lineTo(X(n - 1), H); g.lineTo(X(0), H); g.closePath(); g.fillStyle = "rgba(60,200,245,.10)"; g.fill();
  if (rf.active) { const x = F(rf.active.f_mhz); g.strokeStyle = "#ff4d5e"; g.beginPath(); g.moveTo(x, top); g.lineTo(x, H); g.stroke();
    if (!compact) { g.fillStyle = "#ff4d5e"; g.font = "bold 10px Consolas"; g.fillText(`ANOMALY ${rf.active.f_mhz} MHz +${rf.active.excess_db} dB`, Math.min(x + 4, W - 200), top + 22); } }
  if (c._hover !== undefined && !compact) {
    const i = Math.round((c._hover - pad) / (W - pad - 4) * (n - 1));
    if (i >= 0 && i < n) { const f = rf.f_start + (rf.f_stop - rf.f_start) * i / (n - 1);
      g.strokeStyle = "rgba(255,255,255,.3)"; g.beginPath(); g.moveTo(X(i), top); g.lineTo(X(i), H - 16); g.stroke();
      g.fillStyle = "#d3e4ef"; g.font = "11px Consolas"; g.fillText(`${fx(f, 1)} MHz  ${fx(rf.row[i], 1)} dB`, Math.min(X(i) + 6, W - 170), Y(rf.row[i]) - 6); }
  }
}
// The engine keeps the waterfall (it fills while no page is open, and survives a restart); the page fetches
// what it has not drawn yet. Rows are whole dB, one signed byte per cell.
const rfRows = [];
let wfSeq = 0, wfBusy = false;
async function fetchWaterfall() {
  if (wfBusy) return; wfBusy = true;
  try {
    const d = await (await fetch(`/api/rf/waterfall?since=${wfSeq}`)).json();
    if (d.seq < wfSeq) { rfRows.length = 0; wfSeq = 0; wfBusy = false; return fetchWaterfall(); }  // engine restarted
    const fresh = d.rows.map(([s, t, b64]) => {
      const bin = atob(b64), row = new Int8Array(bin.length);
      for (let i = 0; i < bin.length; i++) row[i] = bin.charCodeAt(i) << 24 >> 24;
      const prev = rfRows.length ? rfRows[rfRows.length - 1].t : t;
      const r = { t, row, gap: t - prev > 900 };   // over 15 min with no rows: the engine was off
      rfRows.push(r); return r;
    });
    if (rfRows.length > 1000) rfRows.splice(0, rfRows.length - 1000);
    const first = wfSeq === 0; wfSeq = d.seq;
    if (first) { redrawWaterfall($("#wfMini"), 2); redrawWaterfall($("#rfWf"), 24); }
    else fresh.forEach(r => { pushWaterfall($("#wfMini"), r, 2); pushWaterfall($("#rfWf"), r, 24); });
  } catch (e) { /* next state poll tries again */ }
  wfBusy = false;
}
function redrawWaterfall(c, pad) {
  c.width = 0;  // force a fresh canvas, then replay history oldest -> newest
  rfRows.slice(-Math.ceil((c.clientHeight || 300) / 2)).forEach(r => pushWaterfall(c, r, pad));
}
function pushWaterfall(c, r, pad) {
  const row = r.row;
  const dpr = window.devicePixelRatio || 1, w = Math.round(c.clientWidth * dpr), h = Math.round(c.clientHeight * dpr);
  if (!w || !h) return;
  const g = c.getContext("2d");
  if (c.width !== w || c.height !== h) { c.width = w; c.height = h; g.fillStyle = "#040a0f"; g.fillRect(0, 0, w, h); }
  g.setTransform(1, 0, 0, 1, 0, 0);
  g.drawImage(c, 0, 0, w, h - 2 * dpr, 0, 2 * dpr, w, h - 2 * dpr);
  const x0 = pad * dpr, ww = w - x0 - 4 * dpr, img = g.createImageData(Math.max(1, Math.round(ww)), 1), n = row.length;
  for (let x = 0; x < img.width; x++) { const [r, gg, b] = wfColor(row[Math.min(n - 1, Math.floor(x / img.width * n))]); img.data.set([r, gg, b, 255], x * 4); }
  for (let k = 0; k < 2 * dpr; k++) g.putImageData(img, x0, k);
  if (r.gap) { g.fillStyle = "rgba(211,228,239,.35)"; g.fillRect(x0, 0, ww, Math.max(1, dpr)); }
}
$("#rfSpec").onmousemove = e => { e.target._hover = e.offsetX; };
$("#rfSpec").onmouseleave = e => { e.target._hover = undefined; };

// ---------------------------------------------------------------- sensors
function spark(c, vals, thr) {
  const [g, W, H] = fit(c); g.clearRect(0, 0, W, H); if (vals.length < 2) return;
  let lo = Math.min(...vals), hi = Math.max(...vals); if (hi - lo < 1e-6) { hi += 1; lo -= 1; }
  g.strokeStyle = "#3cc8f5"; g.lineWidth = 1.5; g.beginPath();
  vals.forEach((v, i) => { const x = W * i / (vals.length - 1), y = H - 2 - (H - 4) * (v - lo) / (hi - lo); i ? g.lineTo(x, y) : g.moveTo(x, y); }); g.stroke();
}
function renderSensors() {
  const s = S.sensors; $("#sensStatus").textContent = s.status;
  const box = $("#tiles");
  if (!box.children.length) box.innerHTML = s.fields.map(([k, n, u]) => `<div class="tile" id="t-${k}"><small><span>${n}</span><span>${u}</span></small><span>—</span><canvas></canvas></div>`).join("");
  const trig = s.active?.sensor;
  s.fields.forEach(([k]) => {
    const el = $("#t-" + k); if (!el) return; const v = s.latest[k];
    el.children[1].textContent = v === undefined ? "—" : fx(v, Math.abs(v) < 10 ? 2 : 1);
    el.classList.toggle("trig", trig === k); spark(el.children[2], s.series[k] || []);
  });
  const w = S.weather;
  $("#wxLine").textContent = w.temp_c !== undefined ? `${w.status} · ${fx(w.temp_c, 1)}°C · WIND ${fx(w.wind_dir, 0)}°/${fx(w.wind_kt, 0)}kt · CLOUD ${fx(w.cloud_pct, 0)}% · VIS ${fx(w.visibility_km, 0)}km` : w.status;
  $("#adsbStatus").textContent = `${S.adsb_status} · ${S.aircraft.length} AIRCRAFT`;
  $("#acTable").innerHTML = S.aircraft.slice().sort((a, b) => (a.sites.A?.range_m || 0) - (b.sites.A?.range_m || 0)).map(a => {
    const s = a.sites.A || {}; const hit = S.daus.some(d => d.lock?.classification === "AIRCRAFT " + a.flight);
    return `<tr class="${hit ? "sel" : ""}"><td style="color:var(--green)">${esc(a.flight)}</td><td class="dim">${esc(a.src || "")}</td><td>${a.hex}</td><td>${Math.round(a.alt_ft).toLocaleString()}</td><td>${fx(a.gs_kt, 0)}</td>
      <td>${fx(a.track, 0)}</td><td>${fx(s.az, 1)}</td><td>${fx(s.el, 1)}</td><td>${fx(s.range_m / 1000, 1)}</td></tr>`;
  }).join("");
  $("#rfStatus").textContent = `${S.rf.status} · ${fx(S.rf.f_start, 0)}–${fx(S.rf.f_stop, 0)} MHz · TRIGGER +${S.rf.trigger_db} dB`;
  $("#rfPeak").textContent = `PEAK ${S.rf.peak.f_mhz} MHz ${S.rf.peak.dbm} dB · SWEEP ${S.rf.sweeps}`;
}

// ---------------------------------------------------------------- header, log
function renderHeader() {
  const chip = (name, cls, val) => `<div class="chip ${cls}"><i></i>${name}${val ? " " + val : ""}</div>`;
  let h = S.daus.map(d => chip(d.name, d.connected && d.fps > 3 ? "ok" : "bad", d.simulated ? "SIM" : d.ptz_kind)).join("");
  const down = st => /^no |stopped/i.test(st);
  h += chip("ADS-B", S.adsb_status === "off" ? "" : down(S.adsb_status) ? "bad" : "ok", S.adsb_status === "off" ? "" : S.aircraft.length);
  h += chip("SDR", down(S.rf.status) ? "bad" : S.rf.active ? "warn" : (S.rf.status === "off" ? "" : "ok"));
  h += chip("MSDAU", down(S.sensors.status) ? "bad" : S.sensors.active ? "warn" : (S.sensors.status === "off" ? "" : "ok"));
  if (S.disk_free_gb < 10) h += chip("DISK", S.disk_free_gb < 3 ? "bad" : "warn", fx(S.disk_free_gb, 0) + " GB");
  if (S.notify.error) h += chip("PUSH", "bad", "FAILED");
  h += chip("WX", S.weather.status.includes("error") ? "bad" : "ok");
  if (S.sim.active) h += chip("SIMULATION", "warn", S.sim.mode.toUpperCase());
  if (!S.ffmpeg) h += chip("RECORDER", "bad", "NO FFMPEG");
  $("#chips").innerHTML = h;
  $("#rec").classList.toggle("on", S.recording);
  if (S.event) $("#recText").textContent = `REC ${S.event.id} · ${fx(S.event.elapsed_s, 0)}s`;
  $$("#chips .chip").forEach((c, i) => { c.title = [...S.daus.map(d => d.src_error || d.ptz_error || d.source), S.adsb_status, S.rf.status, S.sensors.status, S.weather.status][i] || ""; });
  document.body.classList.toggle("rehearsal", !!S.rehearsal);
  $("#rehPill").style.display = S.rehearsal ? "" : "none";
  // live / standby
  document.body.classList.toggle("live", S.live);
  $("#standbyPill").style.display = S.live ? "none" : "";
  $("#liveBadge").classList.toggle("on", S.live);
  const go = $("#goBtn");
  go.classList.toggle("end", S.live);
  go.textContent = S.live ? "■ END SESSION" : "▶ GO LIVE";
  go.title = S.live ? "Stop the session: disarm detection and automatic recording" : "Arm detection, tracking and recording on every camera";
  if (S.live && S.session) {
    const s = S.session.elapsed_s, p = n => String(n).padStart(2, "0");
    $("#liveTimer").textContent = `${p(Math.floor(s / 3600))}:${p(Math.floor(s / 60) % 60)}:${p(s % 60)}`;
    $("#liveEv").textContent = `${S.session.events} EVENT${S.session.events === 1 ? "" : "S"}`;
  }
  const pj = S.project?.name ? `PROJECT · ${S.project.name.toUpperCase()}` : "OPTICAL TRACKING · MULTI-SENSOR ACQUISITION";
  $("#projLine").textContent = pj + (S.mode === "single" ? " · SINGLE CAMERA" : " · TWO-SITE");
}
function tickClock() {
  const d = new Date();
  $("#utc").textContent = d.toISOString().slice(11, 19) + "Z";
  $("#clockSub").textContent = d.toISOString().slice(0, 10) + " · LOCAL " + d.toLocaleTimeString([], { hour12: false });
}
setInterval(tickClock, 250);
let logSig = "";
function renderLog() {
  const sig = S.log.length + (S.log.at(-1)?.t || 0); if (sig === logSig) return; logSig = sig;
  const el = $("#log"), atBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 30;
  el.innerHTML = S.log.map(l => `<div class="${l.level === "warn" ? "warn" : ""}"><span class="t">${l.utc.slice(11, 19)}</span> <span class="s">${esc(l.src)}</span> ${esc(l.msg)}</div>`).join("");
  if (atBottom) el.scrollTop = el.scrollHeight;
}
function mark() { const t = prompt("Log note:", "Visual sighting by operator"); if (t) api("mark", { text: t }); }
$("#markBtn").onclick = mark;

// ---------------------------------------------------------------- events
let evSig = "";
function renderEvents() {
  const sig = S.events.map(e => e.id).join() + [...subEvents].join() + S.reports.length; if (sig === evSig) return; evSig = sig;
  $("#repList").innerHTML = S.reports.slice().reverse().map(r => `<a href="/data/${r.path}" target="_blank">${esc(r.id)}${r.events != null ? " · " + r.events + " events" : ""}</a>`).join("")
    || `<span class="dim mono" style="font-size:11px">A report is written each time you end a live session.</span>`;
  $("#evCount").textContent = `${S.events.length} EVENTS`;
  const tagc = t => ({ UNID: "red", SHARPTURN: "red", TRI: "mag", ADSB: "green", SIM: "amber" }[t] || "dim");
  $("#evList").innerHTML = S.events.slice().reverse().map(e => `
    <div class="ev ${selEvent === e.id ? "sel" : ""} ${e.thumb ? "hasthumb" : ""}" data-id="${e.id}">
      ${e.thumb ? `<img class="evthumb" loading="lazy" src="/data/${e.dir}/thumb.jpg" alt="">` : ""}
      <div class="top"><span>${e.id}</span><label class="dim" onclick="event.stopPropagation()"><input type="checkbox" data-sub="${e.id}" ${subEvents.has(e.id) ? "checked" : ""}> SUBMIT</label></div>
      <div class="dim mono" style="font-size:11px">${e.start_utc.replace("T", " ").slice(0, 19)}Z · ${fx(e.duration_s, 0)}s · ${e.targets.length} target(s)</div>
      <div class="tags">${e.tags.map(t => `<span class="tag ${tagc(t)}">${t}</span>`).join("")}</div>
    </div>`).join("") || `<div class="empty">No events recorded yet.</div>`;
  $$("#evList .ev").forEach(el => el.onclick = () => openEvent(el.dataset.id));
  $$("#evList [data-sub]").forEach(cb => cb.onchange = () => { cb.checked ? subEvents.add(cb.dataset.sub) : subEvents.delete(cb.dataset.sub); evSig = ""; renderEvents(); });
  $("#sEvents").textContent = subEvents.size ? [...subEvents].join(", ") : "Tick SUBMIT on events in the library.";
}
async function openEvent(id) {
  selEvent = id; evSig = ""; renderEvents();
  const e = await (await fetch("/api/event/" + id)).json();
  const ev = S.events.find(x => x.id === id); const base = "/data/" + ev.dir + "/";
  $("#evTitle").textContent = e.id; $("#evTags").innerHTML = e.tags.map(t => `<span class="tag cyan">${t}</span>`).join("");
  const vids = e.files.filter(f => f.endsWith(".mp4"));
  const name = f => f.replace(".mp4", "").replace("_", " · ").toUpperCase();
  const tri = e.triangulation;
  $("#evDetail").innerHTML = `
    <div class="player"><video id="evVideo" controls autoplay muted src="${vids[0] ? base + vids[0] : ""}"></video></div>
    <div class="tabs">${vids.map((f, i) => `<button class="btn ${i ? "" : "on"}" data-v="${f}">${name(f)}</button>`).join("")}</div>
    <div class="kv" style="grid-template-columns:repeat(4,1fr);padding:0 0 8px">
      <div><small>START</small><span>${e.start_utc.slice(11, 19)}Z</span></div><div><small>DURATION</small><span>${fx(e.duration_s, 1)}s</span></div>
      <div><small>PRE-TRIGGER</small><span>${e.pre_s}s</span></div><div><small>SOURCE</small><span>${e.simulated ? "SIMULATED" : "LIVE"}</span></div>
      <div><small>TRI FIXES</small><span>${tri ? tri.fixes : "—"}</span></div><div><small>ALT RANGE</small><span>${tri ? tri.alt_msl_m.join("–") + " m" : "—"}</span></div>
      <div><small>MAX SPEED</small><span>${tri ? tri.max_speed_mps + " m/s" : "—"}</span></div><div><small>MOON</small><span>${e.moon.el}° · ${Math.round(e.moon.illum * 100)}%</span></div>
    </div>
    <div class="dim" style="font-size:10px;letter-spacing:1.5px;margin:4px 0">TRIGGER</div><div class="mono" style="font-size:12px">${esc(e.reason)}</div>
    <div class="dim" style="font-size:10px;letter-spacing:1.5px;margin:10px 0 4px">TARGETS</div>
    <table><thead><tr><th>CAM</th><th>TGT</th><th>CLASSIFICATION</th><th>DUR</th><th>MAX RATE</th><th>TURNS</th><th>EL RANGE</th></tr></thead><tbody>
    ${e.targets.map(t => `<tr><td>${t.camera}</td><td>${t.target_id}</td><td>${esc(t.classification)}</td><td>${t.duration_s}s</td><td>${t.max_rate_dps}°/s</td><td>${t.sharp_turns}</td><td>${t.min_el}–${t.max_el}°</td></tr>`).join("")}
    </tbody></table>
    <div class="dim" style="font-size:10px;letter-spacing:1.5px;margin:10px 0 4px">FILES (${e.files.length})</div>
    <div class="files">${e.files.filter(f => !f.startsWith("frames/")).map(f => `<a href="${base + f}?dl=1">${f}</a>`).join("")}
      <span class="dim mono" style="font-size:11px">+ ${e.files.filter(f => f.startsWith("frames/")).length} frame JPEGs in frames/</span></div>`;
  $$("#evDetail [data-v]").forEach(b => b.onclick = () => { $("#evVideo").src = base + b.dataset.v; $$("#evDetail [data-v]").forEach(x => x.classList.toggle("on", x === b)); });
}
async function loadSubmissions() {
  const list = await (await fetch("/api/submissions")).json();
  $("#sList").innerHTML = list.map(s => `<div style="display:flex;justify-content:space-between;align-items:center;gap:6px">
    <a href="/data/submissions/${s.zip}">${s.identifier}.zip</a><span class="dim mono" style="font-size:10px">${(s.size_bytes / 1e6).toFixed(1)} MB</span>
    <button class="btn warn" data-w="${s.identifier}">WITHDRAW</button></div>`).join("") || `<span class="dim mono" style="font-size:11px">None yet.</span>`;
  $$("#sList [data-w]").forEach(b => b.onclick = async () => {
    if (!confirm("Delete package " + b.dataset.w + "?")) return;
    await fetch("/api/submission/withdraw", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ identifier: b.dataset.w }) });
    loadSubmissions();
  });
}
$("#sBuild").onclick = async () => {
  if (!$("#sContrib").value.trim()) return toast("Enter the contributor surname first");
  if (!subEvents.size) return toast("Tick SUBMIT on at least one event");
  toast("Building package…");
  const r = await (await fetch("/api/submission", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({
    contributor: $("#sContrib").value, sensor_locations: $("#sLoc").value, sensor_types: $("#sTypes").value,
    narrative: $("#sNarr").value, start_s: $("#sStart").value, stop_s: $("#sStop").value, events: [...subEvents] }) })).json();
  toast(r.ok ? `Package ${r.identifier} ready` : r.error); loadSubmissions();
};

// ---------------------------------------------------------------- setup
const SETTINGS = [
  ["A", "DETECTION"], ["detect.k_sigma", "Sensitivity (σ)", "Lower finds fainter objects, more false alarms"],
  ["detect.min_threshold", "Minimum contrast", "Grey levels above background"], ["detect.min_area", "Minimum size (px)"],
  ["detect.max_area", "Maximum size (px)"], ["detect.bg_alpha", "Background learning rate", "How fast static scenery is absorbed"],
  ["A", "TRACK QUALIFICATION"], ["track.confirm_hits", "Frames to confirm", "A track must persist this long before lock"],
  ["track.min_travel_px", "Minimum travel (px)", "Rejects flicker at a fixed point"], ["track.lock_max_misses", "Coast frames before lost"],
  ["track.sharp_turn_deg", "Sharp-turn threshold (°)"],
  ["B", "PTZ FOLLOW"], ["follow.kp", "Gain (1/s)", "How hard the camera corrects position error"], ["follow.kff", "Feed-forward", "Lead the target by its own motion"],
  ["follow.auto_zoom_max", "Auto-zoom limit (×)"], ["follow.return_home_s", "Return home after (s)"],
  ["follow.release_identified_s", "Release known aircraft after (s)", "0 keeps following"], ["follow.auto_cue", "Auto-cue second site", "Hand unidentified targets to the other camera"],
  ["B", "RECORDING"], ["record.pre_s", "Pre-trigger (s)"], ["record.post_s", "Post-trigger (s)"], ["record.max_s", "Max event length (s)"],
  ["record.frame_interval", "Save a JPEG every N frames"],
  ["B", "SENSORS"], ["adsb.match_deg", "ADS-B match radius (°)"], ["rf.trigger_db", "RF trigger (dB over baseline)"],
  ["rf.trigger_records", "RF anomaly starts recording"], ["sensors.trigger_records", "Sensor anomaly starts recording"],
];
async function loadSettings() {
  const cfg = await (await fetch("/api/config")).json();
  const get = p => p.split(".").reduce((o, k) => o?.[k], cfg);
  const html = { A: "", B: "" }; let col = "A";
  SETTINGS.forEach(([p, label, help]) => {
    if (p.length === 1) { col = p; html[col] += `<h4>${label}</h4>`; return; }
    const v = get(p);
    html[col] += `<div class="setting"><div>${label}${help ? `<small>${help}</small>` : ""}</div>${typeof v === "boolean"
      ? `<input type="checkbox" data-p="${p}" ${v ? "checked" : ""}>` : `<input type="number" step="any" data-p="${p}" value="${v}">`}</div>`;
  });
  $("#setA").innerHTML = html.A; $("#setB").innerHTML = html.B;
  $$("#v-setup [data-p]").forEach(inp => inp.onchange = async () => {
    const r = await (await fetch("/api/config", { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ path: inp.dataset.p, value: inp.type === "checkbox" ? inp.checked : inp.value }) })).json();
    toast(r.ok ? `Saved ${inp.dataset.p} = ${r.value}` : r.error);
  });
  const pj = cfg.system.project || {}, single = cfg.system.mode === "single";
  const camsUsed = single ? cfg.cameras.slice(0, 1) : cfg.cameras.slice(0, 2);
  const cams = camsUsed.map((c, i) => {
    const d = S?.daus.find(x => x.id === c.id), s = cfg.sites[c.site] || {};
    return `<div class="tcard"><div class="th"><b style="color:${camColor(i)}">${esc(c.name)}</b>
      <span class="dim mono">${c.source === "sim" ? "SIMULATOR" : esc(c.rtsp.host)} · ${esc(d?.ptz_kind || "")} PTZ</span>
      <span class="tag ${d?.connected ? "green" : "red"}" style="margin-left:auto">${d?.connected ? "ONLINE" : "OFFLINE"}</span></div>
      <div class="kv" style="grid-template-columns:1fr 1fr"><div><small>SITE ${esc(c.site)} · ${esc(s.name)}</small><span>${fx(s.lat, 5)}, ${fx(s.lon, 5)}</span></div>
      <div><small>ALTITUDE · NORTH OFFSET</small><span>${fx(s.alt_m, 0)} m · ${fx(c.ptz.north_offset_deg, 2)}°</span></div></div></div>`;
  }).join("");
  $("#setC").innerHTML = `<div class="tcard"><div class="th"><b>${esc(pj.name || "Untitled Project")}</b>
      <span class="tag ${single ? "amber" : "mag"}" style="margin-left:auto">${single ? "SINGLE CAMERA" : "TWO-SITE TRIANGULATION"}</span></div>
      <div class="kv" style="grid-template-columns:1fr 1fr"><div><small>OPERATOR</small><span>${esc(pj.operator || "—")}</span></div>
      <div><small>LOCATION</small><span>${esc(pj.location || "—")}</span></div></div></div>
    ${cams}
    <button class="btn big primary" id="runWiz" style="width:100%;margin:4px 0 2px">RUN SETUP WIZARD</button>
    <div class="director" style="margin-top:6px">
      <button class="btn big" id="toolsBtn" title="Aim, align to north, sky mode, focus and calibration">AIM · CALIBRATE · CAMERA TOOLS</button>
      <button class="btn big" id="alertsBtn" title="Push alerts to phones, phone / tablet view">ALERTS · REMOTE VIEW</button>
      <button class="btn big ${S?.rehearsal ? "warn" : ""}" id="rehBtn" title="Run the whole system on simulated cameras and sensors without touching your real setup">${S?.rehearsal ? "■ END REHEARSAL" : "▶ START REHEARSAL"}</button>
      <a class="btn big" href="/api/diagnostics" title="Logs, settings (no passwords) and live readings in one zip, for troubleshooting">DOWNLOAD DIAGNOSTICS</a>
    </div>
    <div class="dim" style="font-size:11px">Cameras, GPS, project, mode and sensors are all set in the wizard. Rehearsal swaps in a simulated sky so you can practise GO LIVE, tracking and recording; your real settings are untouched.</div>
    ${S?.sim.active ? `<h4>SIMULATION DIRECTOR</h4><div class="director">
      <button class="btn big" data-s="anomaly">SPAWN ANOMALY</button><button class="btn big" data-s="aircraft">SPAWN AIRCRAFT</button>
      <button class="btn big" data-s="bird">SPAWN BIRD</button><button class="btn big" data-s="satellite">SPAWN SATELLITE</button>
      <button class="btn big" id="dRf">RF BURST</button><button class="btn big" id="dMag">MAGNETIC DISTURBANCE</button>
      <button class="btn big" id="dMode">TOGGLE DAY / NIGHT</button><button class="btn big" id="dRec">MANUAL RECORD (R)</button></div>` : ""}`;
  $("#runWiz").onclick = () => openWizard();
  $("#toolsBtn").onclick = () => openWizardAt("aim");
  $("#alertsBtn").onclick = () => openWizardAt("remote");
  $("#rehBtn").onclick = () => setRehearsal(!S.rehearsal).then(() => setTimeout(() => { if (view === "setup") loadSettings(); }, 1500));
  $$("#setC [data-s]").forEach(b => b.onclick = () => api("sim_spawn", { kind: b.dataset.s }).then(() => toast("Spawned " + b.dataset.s)));
  if ($("#dRf")) {
    $("#dRf").onclick = () => api("rf_burst"); $("#dMag").onclick = () => api("sensor_disturb");
    $("#dMode").onclick = () => api("sim_mode", { value: S.sim.mode === "night" ? "day" : "night" });
    $("#dRec").onclick = () => api("record");
  }
}

// ---------------------------------------------------------------- go live / end session
function modal(on) { $("#goModal").classList.toggle("on", on); document.body.classList.toggle("modal-open", on || $("#wiz").classList.contains("on")); }
$$("#goModal [data-close]").forEach(b => b.onclick = () => modal(false));
$("#goBtn").onclick = () => S?.live ? confirmEnd() : preflight();

async function preflight() {
  $("#goTitle").textContent = "PRE-FLIGHT CHECK";
  $("#goBody").innerHTML = `<div class="empty">Checking cameras, recorder and sensors…</div>`;
  $("#goFoot").innerHTML = "";
  modal(true);
  const checks = await (await fetch("/api/preflight")).json();
  const fails = checks.filter(c => c.ok === false).length, warns = checks.filter(c => c.ok === null).length;
  const icon = ok => ok === true ? `<i class="ck ok">✓</i>` : ok === false ? `<i class="ck bad">✕</i>` : `<i class="ck warn">!</i>`;
  $("#goBody").innerHTML = `
    <div class="pfsum ${fails ? "bad" : warns ? "warn" : "ok"}">${fails ? `${fails} PROBLEM${fails > 1 ? "S" : ""} FOUND` : warns ? `READY · ${warns} NOTE${warns > 1 ? "S" : ""}` : "ALL SYSTEMS GO"}</div>
    <div class="pflist">${checks.map(c => `<div class="pf">${icon(c.ok)}<b>${esc(c.name)}</b><span>${esc(c.detail)}</span></div>`).join("")}</div>
    <div class="dim" style="font-size:12px;margin-top:12px">Going live arms automatic detection, tracking, follow and recording on
      ${S.daus.length === 1 ? "the camera" : `all ${S.daus.length} cameras`}. Every detection is recorded to
      <span class="mono">${esc(S.project?.name || "project")}</span> until you end the session.</div>`;
  $("#goFoot").innerHTML = `<button class="btn big" data-close>CANCEL</button>
    ${fails ? `<button class="btn big" id="pfRetry">RE-CHECK</button>` : ""}
    <button class="gobtn ${fails ? "risky" : ""}" id="pfGo">${fails ? "GO LIVE ANYWAY" : "▶ GO LIVE"}</button>`;
  $$("#goFoot [data-close]").forEach(b => b.onclick = () => modal(false));
  if ($("#pfRetry")) $("#pfRetry").onclick = preflight;
  $("#pfGo").onclick = () => { modal(false); countdown(); };
}

async function countdown() {
  const cd = $("#countdown"), num = $("#cdNum"), sub = $("#cdSub");
  cd.className = "on";
  const steps = [["3", "ARMING DETECTORS"], ["2", "ARMING RECORDERS"], ["1", "SLAVING PTZ"]];
  for (const [n, s] of steps) {
    num.textContent = n; sub.textContent = s;
    num.classList.remove("pop"); void num.offsetWidth; num.classList.add("pop");
    await new Promise(r => setTimeout(r, 850));
  }
  const r = await api("go_live");
  num.textContent = "LIVE"; sub.textContent = r.ok === false ? "FAILED" : "ALL SYSTEMS ARMED · RECORDING ON DETECTION";
  cd.className = "on live";
  setTimeout(() => cd.className = "", 1500);
  setView("ops");
}

function confirmEnd() {
  const s = S.session || {};
  $("#goTitle").textContent = "END SESSION?";
  $("#goBody").innerHTML = `<div class="pfsum warn">SESSION ${esc(s.id || "")}</div>
    <div class="kv" style="grid-template-columns:repeat(3,1fr);padding:10px 0">
      <div><small>DURATION</small><span>${$("#liveTimer").textContent}</span></div>
      <div><small>EVENTS RECORDED</small><span>${s.events ?? 0}</span></div>
      <div><small>RECORDING NOW</small><span>${S.recording ? "YES — will finish" : "NO"}</span></div></div>
    <div class="dim" style="font-size:12px">Ending the session disarms detection and automatic recording. Anything recording now is
      closed and saved. You can still record manually (R) and review events.</div>`;
  $("#goFoot").innerHTML = `<button class="btn big" data-close>KEEP GOING</button><button class="btn big warn" id="endGo">■ END SESSION</button>`;
  $$("#goFoot [data-close]").forEach(b => b.onclick = () => modal(false));
  $("#endGo").onclick = async () => { modal(false); await api("standby"); toast("Session ended. Standing by."); };
  modal(true);
}

// ---------------------------------------------------------------- star photography and the sky view
function photoLine(ph) {
  const st = ph.stats || {}, parts = [ph.state.toUpperCase()];
  if (st.exposure_s) parts.push(`${fx(st.exposure_s / 60, 1)} min stacked`);
  if (st.subs) parts.push(`${st.subs} subs`);
  if (st.stars != null) parts.push(`${st.stars} stars`);
  if (st.surveys) parts.push(`${st.surveys} surveys`);
  if (ph.msg && ph.state !== "stacking") parts.push(ph.msg);
  return parts.join(" · ");
}
async function photoCmd(cam, mode, dur) {
  if (mode === "stop") return api("photo", { cam, action: "stop" }).then(r => r.ok && toast("Stopping: what has been stacked is being saved."));
  if (mode === "program" && !confirm("Run the all-night program on this section until dawn? A sky survey every 15 minutes moves the camera. Detection keeps running, and a locked target pauses the photos.")) return;
  if (mode === "survey" && !confirm("Survey the whole sky? The camera tours about 19 positions (2-3 minutes) and comes back.")) return;
  const r = await api("photo", { cam, action: "start", mode, duration_s: mode === "exposure" ? dur : 0 });
  if (r.ok) toast(`Photography started -> data/${r.dir}`);
}
const SV = { cam: null, src: "live", overlay: false, hideT: null, shown: {} };
function svUrl() {
  const p = viewPref(SV.cam);
  return streamUrl(SV.cam, 20) + (p.night ? "&night=1" : "") + (p.hq ? "&hq=1" : "") + (SV.overlay ? "" : "&clean=1");
}
function openSkyView(cam) {
  SV.cam = cam; SV.src = "live"; SV.shown = {};
  let box = $("#skyview");
  if (!box) {
    box = document.createElement("div");
    box.id = "skyview";
    box.innerHTML = `<img alt=""><div class="svinfo"></div>
      <div class="svbar">
        <span class="svname"></span>
        <span class="grp"><button class="btn" data-svs="live">LIVE</button><button class="btn" data-svs="section">LONG EXPOSURE</button><button class="btn" data-svs="survey">ALL-SKY</button></span>
        <span class="grp"><button class="btn" data-svo title="Everything the engine draws: tracking, labels, the ruler">OVERLAY</button>
          <button class="btn" data-svc="sky">SKY</button><button class="btn" data-svc="sky_const">CONST</button><button class="btn" data-svc="sky_all">ALL STARS</button></span>
        <span class="grp"><button class="btn" data-svv="night">NIGHT</button><button class="btn" data-svv="hq">FULL RES</button></span>
        <span class="grp"><select class="btn" data-svdur><option value="60">1 min</option><option value="300" selected>5 min</option><option value="900">15 min</option><option value="1800">30 min</option><option value="3600">60 min</option></select>
          <button class="btn" data-svp="exposure">EXPOSE</button><button class="btn" data-svp="survey">SURVEY</button><button class="btn" data-svp="program">ALL NIGHT</button><button class="btn warn" data-svp="stop">STOP</button></span>
        <span class="svstat"></span>
        <button class="btn" data-svx title="Leave (Esc)">✕</button>
      </div>`;
    document.body.appendChild(box);
    const wake = () => {
      box.classList.add("awake");
      clearTimeout(SV.hideT);
      SV.hideT = setTimeout(() => { if (!SV.overBar) box.classList.remove("awake"); }, 2500);
    };
    $(".svbar", box).onmouseenter = () => { SV.overBar = true; };
    $(".svbar", box).onmouseleave = () => { SV.overBar = false; };
    box.addEventListener("mousemove", wake);
    box.addEventListener("touchstart", wake, { passive: true });
    $$("[data-svs]", box).forEach(b => b.onclick = () => { SV.src = b.dataset.svs; SV.shown = {}; svPicture(true); });
    $("[data-svo]", box).onclick = () => { SV.overlay = !SV.overlay; svPicture(true); };
    $$("[data-svc]", box).forEach(b => b.onclick = () => api(b.dataset.svc, { cam: SV.cam, value: !b.classList.contains("on") }));
    $$("[data-svv]", box).forEach(b => b.onclick = () => {
      viewPref(SV.cam)[b.dataset.svv] = !viewPref(SV.cam)[b.dataset.svv];
      localStorage.setItem("ufodapView", JSON.stringify(VIEWPREF)); svPicture(true);
    });
    $$("[data-svp]", box).forEach(b => b.onclick = () => photoCmd(SV.cam, b.dataset.svp, +$("[data-svdur]", box).value));
    $("[data-svx]", box).onclick = closeSkyView;
    $("img", box).onclick = ev => {                    // click a star to name it (live picture, sky labels on)
      const d = S.daus.find(x => x.id === SV.cam);
      if (SV.src !== "live" || !d || !(d.sky || d.sky_all || d.sky_const)) return;
      const img = ev.currentTarget, r = img.getBoundingClientRect(), [W, H] = d.proc_res;
      const sc = Math.min(r.width / W, r.height / H), ox = (r.width - W * sc) / 2, oy = (r.height - H * sc) / 2;
      identify(box, SV.cam, (ev.clientX - r.left - ox) / sc, (ev.clientY - r.top - oy) / sc);
    };
    document.addEventListener("keydown", e => { if (e.key === "Escape" && box.style.display === "block") closeSkyView(); });
    document.addEventListener("fullscreenchange", () => { if (!document.fullscreenElement && box.style.display === "block") closeSkyView(); });
  }
  box.style.display = "block";
  box.classList.add("awake");
  clearTimeout(SV.hideT); SV.hideT = setTimeout(() => box.classList.remove("awake"), 3000);
  box.requestFullscreen?.().catch(() => {});
  svPicture(true);
  updateSkyView();
}
function closeSkyView() {
  const box = $("#skyview"); if (!box) return;
  box.style.display = "none";
  $("img", box).src = "";
  SV.cam = null;
  if (document.fullscreenElement) document.exitFullscreen().catch(() => {});
}
function svPicture(force) {
  const box = $("#skyview"); if (!box || !SV.cam) return;
  const img = $("img", box), ph = (S && S.photo || {})[SV.cam];
  if (SV.src === "live") {
    const u = svUrl();
    if (force || img.dataset.u !== u) { img.dataset.u = u; img.src = u; }
    return;
  }
  const l = ph && ph.latest && ph.latest[SV.src];
  if (!l) { if (force) { img.removeAttribute("src"); img.dataset.u = ""; } return; }
  if (force || SV.shown[SV.src] !== l.t) {           // a new stack or survey has been saved: show it
    SV.shown[SV.src] = l.t;
    const pre = new Image();                         // swap only when loaded, so it never flashes
    pre.onload = () => { img.src = pre.src; img.dataset.u = ""; };
    pre.src = l.url + "?t=" + l.t;
  }
}
function updateSkyView() {
  const box = $("#skyview");
  if (!box || !SV.cam || box.style.display !== "block") return;
  const d = S.daus.find(x => x.id === SV.cam); if (!d) return;
  const ph = (S.photo || {})[SV.cam], on = ph && ph.state !== "done";
  $(".svname", box).textContent = `${d.name} · AZ ${fx(d.pose.az, 1)}° EL ${fx(d.pose.el, 1)}° · FOV ${fx(d.pose.hfov, 1)}°`;
  $$("[data-svs]", box).forEach(b => {
    b.classList.toggle("on", b.dataset.svs === SV.src);
    if (b.dataset.svs !== "live") b.disabled = !(ph && ph.latest && ph.latest[b.dataset.svs]);
  });
  $("[data-svo]", box).classList.toggle("on", SV.overlay);
  $$("[data-svc]", box).forEach(b => b.classList.toggle("on", !!d[b.dataset.svc]));
  $$("[data-svv]", box).forEach(b => b.classList.toggle("on", !!viewPref(SV.cam)[b.dataset.svv]));
  $$("[data-svp]", box).forEach(b => b.disabled = b.dataset.svp === "stop" ? !on : !!on);
  $(".svstat", box).textContent = ph ? photoLine(ph) : "";
  const info = $(".svinfo", box);
  info.textContent = SV.src === "section" && ph ? `LONG EXPOSURE · ${fx((ph.stats.exposure_s || 0) / 60, 1)} min · ${ph.stats.subs} subs · updates every minute`
    : SV.src === "survey" && ph ? `ALL-SKY SURVEY · ${ph.stats.surveys} so far · north up, east left` : "";
  svPicture(false);
}

// ---------------------------------------------------------------- main loop
function render() {
  if (!S) return;
  renderHeader();
  updateSkyView();
  if (view === "ops") { updateCams(); renderTargets(); renderTri(); renderLog(); drawSpectrum($("#rfMini"), S.rf, true); renderSky($("#skyOps"), true); }
  if (view === "sensors") { renderSensors(); drawSpectrum($("#rfSpec"), S.rf, false); renderSky($("#sky"), false); }
  if (view === "events") renderEvents();
  if (S.rf.sweeps !== lastSweep) {
    lastSweep = S.rf.sweeps;
    if (S.rf.row.length) fitRfScale(S.rf);
  }
  if (S.rf.wf_seq !== wfSeq) fetchWaterfall();
}
async function poll() {
  try {
    S = await (await fetch("/api/state")).json();
    if (camsBuilt !== S.mission_id && S.daus.length) buildCams(S.daus);
    if (!S.setup_done && !autoWizard && !WALL && !S.rehearsal) { autoWizard = true; openWizard(); }
    alerts();
    render();
  } catch (e) { $("#chips").innerHTML = `<div class="chip bad"><i></i>ENGINE OFFLINE — retrying</div>`; }
  setTimeout(poll, 250);
}
function animate() { if (S && view === "ops") renderMap(); requestAnimationFrame(animate); }
poll(); animate();
