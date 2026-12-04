"use strict";
/* UFO DAP setup wizard: project -> mode -> cameras -> GPS -> aim & align -> sensors -> review. */

const WSTEPS = [
  ["project", "PROJECT"], ["mode", "MODE"], ["cameras", "CAMERAS"], ["gps", "LOCATIONS"],
  ["aim", "AIM & ALIGN"], ["sensors", "SENSORS & RECORDING"], ["review", "REVIEW"],
];
let W = null;  // wizard draft

const post = async (url, body) => {
  const r = await fetch(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  return r.json().catch(() => ({ ok: false, error: "bad response" }));
};
const R = 6371008.8, rad = Math.PI / 180;
function baseline(a, b) {
  const dlat = (b.lat - a.lat) * rad, dlon = (b.lon - a.lon) * rad;
  const h = Math.sin(dlat / 2) ** 2 + Math.cos(a.lat * rad) * Math.cos(b.lat * rad) * Math.sin(dlon / 2) ** 2;
  const d = 2 * R * Math.asin(Math.sqrt(h));
  const y = Math.sin(dlon) * Math.cos(b.lat * rad);
  const x = Math.cos(a.lat * rad) * Math.sin(b.lat * rad) - Math.sin(a.lat * rad) * Math.cos(b.lat * rad) * Math.cos(dlon);
  return { d, brg: (Math.atan2(y, x) / rad + 360) % 360 };
}
const validLL = s => isFinite(s.lat) && isFinite(s.lon) && Math.abs(s.lat) <= 90 && Math.abs(s.lon) <= 180 && !(s.lat === 0 && s.lon === 0);
const isPlaceholder = s => Math.abs(s.lat - 36.2) < 0.05 && Math.abs(s.lon + 115.38) < 0.05;

/** Parse "36.1234, -115.1234", "36.1234 N 115.1234 W" or DMS like 36°07'24.4"N 115°10'12.1"W. */
function parseLatLon(txt) {
  const t = txt.trim().replace(/[′’]/g, "'").replace(/[″”]/g, '"');
  const dms = [...t.matchAll(/(-?\d+(?:\.\d+)?)\s*°\s*(?:(\d+(?:\.\d+)?)\s*'\s*)?(?:(\d+(?:\.\d+)?)\s*"\s*)?([NSEW])?/gi)];
  if (dms.length >= 2) {
    const v = m => { let x = Math.abs(+m[1]) + (+m[2] || 0) / 60 + (+m[3] || 0) / 3600; if (+m[1] < 0 || /[SW]/i.test(m[4] || "")) x = -x; return x; };
    return { lat: v(dms[0]), lon: v(dms[1]) };
  }
  const nums = [...t.matchAll(/(-?\d+(?:\.\d+)?)\s*([NSEW])?/gi)];
  if (nums.length >= 2) {
    const v = m => (/[SW]/i.test(m[2] || "") ? -1 : 1) * +m[1];
    return { lat: v(nums[0]), lon: v(nums[1]) };
  }
  return null;
}

// ------------------------------------------------------------------ open / close
async function openWizard() {
  const cfg = await (await fetch("/api/config")).json();
  const sys = cfg.system;
  W = {
    step: 0, cfg, applied: "",
    project: { name: sys.project?.name === "Untitled Project" ? "" : (sys.project?.name || ""), operator: sys.project?.operator || "",
      location: sys.project?.location || "", notes: sys.project?.notes || "" },
    mode: sys.mode || "dual",
    cams: cfg.cameras.slice(0, 2).map(c => ({
      id: c.id, name: c.name, site: c.site, source: c.source, host: c.rtsp.host, user: c.rtsp.user,
      password: "", saved_pw: !!c.rtsp.password, rtsp_port: c.rtsp.port, path: c.rtsp.path, onvif_port: c.onvif.port,
      profile: c.onvif.profile, model: c.model, probe: null, testing: false })),
    sites: Object.fromEntries(Object.entries(cfg.sites).map(([k, s]) => [k, { name: s.name, lat: s.lat, lon: s.lon, alt_m: s.alt_m, mount: 2, paste: "", msg: "" }])),
    mod: {
      adsb: cfg.adsb.source, adsb_url: cfg.adsb.url, rf: cfg.rf.source, sensors: cfg.sensors.source, serial: cfg.sensors.serial_port,
      weather: cfg.weather.source, pre: cfg.record.pre_s, post: cfg.record.post_s,
      sens: cfg.detect.k_sigma >= 5.5 ? "low" : cfg.detect.k_sigma <= 4.5 ? "high" : "normal",
      release: cfg.follow.release_identified_s, rf_rec: cfg.rf.trigger_records, sens_rec: cfg.sensors.trigger_records,
    },
    found: null, scanning: false,
  };
  $("#wiz").classList.add("on");
  document.body.classList.add("modal-open");
  $("#wizClose").style.display = sys.setup_done ? "" : "none";
  wizRender();
}
function closeWizard() {
  $("#wiz").classList.remove("on");
  document.body.classList.toggle("modal-open", $("#goModal").classList.contains("on"));
  $("#wizBody").innerHTML = "";  // drops any live preview streams
  W = null;
}
$("#wizClose").onclick = closeWizard;

const usedCams = () => W.mode === "single" ? W.cams.slice(0, 1) : W.cams;
const usedSites = () => [...new Set(usedCams().map(c => c.site))];

// ------------------------------------------------------------------ payload / apply
function payload(finish = false) {
  const sens = { low: 6, normal: 5, high: 4 }[W.mod.sens];
  return {
    project: W.project, mode: W.mode, finish,
    sites: Object.fromEntries(Object.entries(W.sites).map(([k, s]) => [k, { name: s.name, lat: s.lat, lon: s.lon, alt_m: s.alt_m }])),
    cameras: W.cams.map(c => ({ id: c.id, source: c.source, site: c.site, host: c.host, user: c.user, password: c.password,
      rtsp_port: c.rtsp_port, onvif_port: c.onvif_port, path: c.path, profile: c.profile, name: c.name, model: c.model })),
    modules: {
      adsb: { source: W.mod.adsb, url: W.mod.adsb_url }, rf: { source: W.mod.rf, trigger_records: W.mod.rf_rec },
      sensors: { source: W.mod.sensors, serial_port: W.mod.serial, trigger_records: W.mod.sens_rec },
      weather: { source: W.mod.weather }, record: { pre_s: +W.mod.pre, post_s: +W.mod.post },
      detect: { k_sigma: sens }, follow: { release_identified_s: +W.mod.release },
    },
  };
}
async function applyDraft(why) {
  const p = payload(false), sig = JSON.stringify(p);
  if (sig === W.applied) return true;
  wizMsg(`${why}… restarting engine`);
  const r = await post("/api/setup/apply", p);
  if (!r.ok) { wizMsg(r.error || "apply failed", true); return false; }
  W.applied = sig;
  // wait for the new engine to report in
  const old = S?.mission_id;
  for (let k = 0; k < 40 && S?.mission_id === old; k++) await new Promise(r => setTimeout(r, 150));
  wizMsg("");
  return true;
}
function wizMsg(t, bad) { const m = $("#wizMsg"); m.textContent = t; m.style.color = bad ? "var(--red)" : ""; }

// ------------------------------------------------------------------ render
function wizRender() {
  if (!W) return;
  const [key] = WSTEPS[W.step];
  $("#wizSteps").innerHTML = WSTEPS.map(([k, n], i) => `<div class="ws ${i === W.step ? "cur" : i < W.step ? "done" : ""}" data-i="${i}">
    <i>${i < W.step ? "✓" : i + 1}</i><span>${n}</span></div>`).join("");
  $$("#wizSteps .ws.done").forEach(el => el.onclick = () => go(+el.dataset.i));
  $("#wizBack").style.visibility = W.step ? "visible" : "hidden";
  $("#wizNext").textContent = W.step === WSTEPS.length - 1 ? "✓ FINISH SETUP" : "NEXT ▶";
  wizMsg("");
  ({ project: stepProject, mode: stepMode, cameras: stepCameras, gps: stepGps, aim: stepAim, sensors: stepSensors, review: stepReview })[key]();
}
async function go(i) {
  if (i > W.step) {
    const err = validate(WSTEPS[W.step][0]);
    if (err) return wizMsg(err, true);
  }
  // Aim/align and review need the cameras actually running with the new settings.
  if (["aim", "review"].includes(WSTEPS[i]?.[0])) {
    $("#wizNext").disabled = true;
    const ok = await applyDraft("Applying cameras and locations");
    $("#wizNext").disabled = false;
    if (!ok) return;
  }
  W.step = i; wizRender();
}
$("#wizBack").onclick = () => go(W.step - 1);
$("#wizNext").onclick = async () => {
  if (W.step < WSTEPS.length - 1) return go(W.step + 1);
  $("#wizNext").disabled = true;
  const ok = await applyDraft("Applying settings");
  if (ok) await post("/api/setup/apply", { finish_only: true });
  $("#wizNext").disabled = false;
  if (!ok) return;
  closeWizard();
  toast("Setup complete. Press GO LIVE when you're ready.");
  $("#goBtn").classList.add("nudge"); setTimeout(() => $("#goBtn").classList.remove("nudge"), 6000);
  setView("ops");
};

function validate(key) {
  if (key === "project" && !W.project.name.trim()) return "Give the project a name.";
  if (key === "cameras") {
    for (const c of usedCams()) {
      if (c.source === "rtsp" && !c.host.trim()) return `${c.name}: enter the camera's IP address, or choose Simulator.`;
      if (c.source === "rtsp" && !c.user.trim()) return `${c.name}: enter the camera's username.`;
    }
    if (W.mode === "dual" && W.cams[0].source === "rtsp" && W.cams[1].source === "rtsp" && W.cams[0].host.trim() === W.cams[1].host.trim())
      return "Both cameras have the same IP address.";
  }
  if (key === "gps") {
    for (const sid of usedSites()) {
      const s = W.sites[sid];
      if (!validLL(s)) return `Site ${sid}: latitude/longitude is not valid.`;
      if (!isFinite(s.alt_m)) return `Site ${sid}: enter an altitude.`;
    }
  }
  return "";
}

// bind helper: inputs with data-w="path.to.value"
function bind(root) {
  $$("[data-w]", root).forEach(inp => {
    const path = inp.dataset.w.split("."), last = path.pop();
    const obj = path.reduce((o, k) => o[k], W);
    if (inp.type === "checkbox") inp.checked = !!obj[last]; else inp.value = obj[last] ?? "";
    inp.oninput = inp.onchange = () => {
      let v = inp.type === "checkbox" ? inp.checked : inp.value;
      if (inp.type === "number") v = inp.value === "" ? NaN : +inp.value;
      obj[last] = v;
      if (inp.dataset.re !== undefined) wizRender();
      else if (inp.dataset.live) liveCheck();
    };
  });
}
let liveCheck = () => {};

// ------------------------------------------------------------------ 1 project
function stepProject() {
  $("#wizBody").innerHTML = `<div class="wcol">
    <h2>Name this project</h2>
    <p class="lead">Every recording, log and submission package is filed under the project name, by date.</p>
    <div class="form wform">
      <label>PROJECT NAME</label><input data-w="project.name" placeholder="e.g. Skinwalker Ridge — Night 3" autofocus>
      <div class="row"><div><label>OPERATOR</label><input data-w="project.operator" placeholder="Who is running the system"></div>
        <div><label>LOCATION (DESCRIPTION)</label><input data-w="project.location" placeholder="e.g. North ridge, Uinta Basin"></div></div>
      <label>NOTES</label><textarea data-w="project.notes" placeholder="Anything worth knowing later: crew, conditions, what you're watching for…"></textarea>
    </div>
    <div class="hintbox">Recordings will be saved to <span class="mono" id="slugPrev"></span></div>
  </div>`;
  bind($("#wizBody"));
  const prev = () => $("#slugPrev").textContent = `data/projects/${(W.project.name || "project").replace(/[^A-Za-z0-9]+/g, "-").replace(/^-|-$/g, "") || "project"}/<date>/`;
  liveCheck = prev; $$("#wizBody [data-w]").forEach(i => i.dataset.live = 1); prev();
}

// ------------------------------------------------------------------ 2 mode
function stepMode() {
  const card = (m, title, sub, pts) => `<div class="mcard ${W.mode === m ? "sel" : ""}" data-m="${m}">
    <div class="mic">${m === "single" ? `<svg viewBox="0 0 120 70"><circle cx="60" cy="58" r="6"/><path d="M60 58 30 8M60 58 90 8"/><circle cx="66" cy="18" r="3" class="t"/></svg>`
      : `<svg viewBox="0 0 120 70"><circle cx="22" cy="60" r="6"/><circle cx="98" cy="60" r="6"/><path d="M22 60 64 14M98 60 64 14"/><path d="M22 60H98" class="b"/><circle cx="64" cy="14" r="4" class="t"/></svg>`}</div>
    <b>${title}</b><span>${sub}</span><ul>${pts.map(p => `<li>${p}</li>`).join("")}</ul></div>`;
  $("#wizBody").innerHTML = `<div class="wcol wide">
    <h2>How many cameras?</h2>
    <p class="lead">Pick single-camera to get going fast. Two sites lets UFO DAP measure how far away, how high and how fast an object is.</p>
    <div class="mcards">
      ${card("single", "SINGLE CAMERA", "One PTZ camera, one site", ["Detects, tracks and records", "Rules out aircraft, stars, Moon, birds, satellites", "Direction only — no range or altitude"])}
      ${card("dual", "TWO-SITE TRIANGULATION", "Two PTZ cameras at two sites", ["Everything in single mode", "Range, altitude, speed and 3D path of the object", "Second camera is cued automatically"])}
    </div>
    <div class="hintbox ${W.mode === "dual" ? "" : "faded"}"><b>How far apart for triangulation?</b> There is no hard minimum, but accuracy falls off fast when the
      cameras are close. Aim for a separation of at least <b>10%</b> of the distance to the objects you expect — <b>500 m or more</b> for objects a few km out,
      <b>1–3 km</b> is better. Both cameras must see the same patch of sky.</div>
  </div>`;
  $$(".mcard").forEach(c => c.onclick = () => { W.mode = c.dataset.m; wizRender(); });
}

// ------------------------------------------------------------------ 3 cameras
function stepCameras() {
  const cams = usedCams();
  const dev = d => `<div class="dev"><div><b class="mono">${esc(d.ip)}</b><span>${esc([d.name, d.hardware].filter(Boolean).join(" · ") || (d.onvif ? "ONVIF device" : "RTSP device"))}</span>
      <small class="dim">${d.onvif ? "ONVIF" : ""} ${d.rtsp ? "· RTSP" : ""} · found by ${esc(d.via)}</small></div>
      <div class="r">${cams.map((c, i) => `<button class="btn" data-use="${i}" data-ip="${esc(d.ip)}" data-port="${d.onvif_port || 80}">USE AS ${esc(c.name)}</button>`).join("")}</div></div>`;
  const found = W.found === null ? `<div class="dim">Press <b>SCAN NETWORK</b> to look for cameras, or type an IP address below.</div>`
    : W.found.devices.length ? W.found.devices.map(dev).join("")
    : `<div class="warnbox">No cameras found on ${W.found.interfaces.map(i => esc(i.ip || i)).join(", ") || "this network"}. Check the camera has power and its
       network cable is in the same switch as this PC, then scan again — or enter the IP address by hand below.</div>`;
  const step = s => `<div class="pf"><i class="ck ${s.ok ? "ok" : "bad"}">${s.ok ? "✓" : "✕"}</i><b>${esc(s.name)}</b><span>${esc(s.detail)}</span></div>`;
  const camCard = (c, i) => `<div class="wcam" style="--cc:${camColor(i)}">
    <div class="wch"><b>${esc(c.name)}</b><span>SITE ${esc(c.site)}</span>
      <div class="seg r"><button class="${c.source === "rtsp" ? "on" : ""}" data-src="${i}" data-v="rtsp">IP CAMERA</button><button class="${c.source === "sim" ? "on" : ""}" data-src="${i}" data-v="sim">SIMULATOR</button></div></div>
    ${c.source === "sim" ? `<div class="dim" style="padding:14px 4px">Uses the built-in sky simulator (aircraft, stars, satellites and a test anomaly). Good for rehearsal and training.
      Recordings are tagged <span class="tag amber">SIM</span>.</div>` : `
    <div class="form"><div class="row3"><div><label>IP ADDRESS</label><input data-w="cams.${W.cams.indexOf(c)}.host" placeholder="192.168.1.108"></div>
      <div><label>USERNAME</label><input data-w="cams.${W.cams.indexOf(c)}.user" placeholder="admin"></div>
      <div><label>PASSWORD</label><input type="password" data-w="cams.${W.cams.indexOf(c)}.password" placeholder="${c.saved_pw ? "saved — leave blank to keep" : "camera password"}"></div></div>
      <div class="row"><div><label>CAMERA NAME</label><input data-w="cams.${W.cams.indexOf(c)}.name"></div><div><label>MODEL</label><input data-w="cams.${W.cams.indexOf(c)}.model"></div></div></div>
    <div style="display:flex;gap:8px;align-items:center;margin-top:10px">
      <button class="btn big" data-test="${i}" ${c.testing ? "disabled" : ""}>${c.testing ? "TESTING…" : "TEST CONNECTION"}</button>
      ${c.probe ? `<span class="tag ${c.probe.ok ? "green" : "red"}">${c.probe.ok ? "CAMERA OK" : "NOT WORKING"}</span>` : `<span class="dim">Not tested yet</span>`}</div>
    ${c.probe ? `<div class="probe ${c.probe.snapshot ? "snap" : ""}"><div class="pflist">${c.probe.steps.map(step).join("")}</div>
      ${c.probe.snapshot ? `<img src="${c.probe.snapshot}" alt="snapshot">` : ""}</div>` : ""}`}
  </div>`;
  $("#wizBody").innerHTML = `<div class="wcol wide">
    <h2>Connect your camera${cams.length > 1 ? "s" : ""}</h2>
    <p class="lead">UFO DAP looks for ONVIF PTZ cameras on this PC's network. Pick one, enter its login, and test it.</p>
    <div class="scanbar"><button class="btn big primary" id="scanBtn" ${W.scanning ? "disabled" : ""}>${W.scanning ? "SCANNING…" : "⌕ SCAN NETWORK"}</button>
      <span class="dim">${W.found ? `${W.found.devices.length} device(s) · ${W.found.seconds}s · ${W.found.interfaces.map(i => esc(i.ip || i)).join(", ")}` : ""}</span></div>
    <div class="devs">${found}</div>
    <div class="wcams ${cams.length > 1 ? "two" : ""}">${cams.map(camCard).join("")}</div>
  </div>`;
  bind($("#wizBody"));
  $("#scanBtn").onclick = async () => {
    W.scanning = true; wizRender();
    try { W.found = await post("/api/discover", {}); } catch (e) { W.found = { devices: [], interfaces: [], seconds: 0 }; }
    W.scanning = false; wizRender();
  };
  $$("[data-use]").forEach(b => b.onclick = () => {
    const c = cams[+b.dataset.use]; c.source = "rtsp"; c.host = b.dataset.ip; c.onvif_port = +b.dataset.port; c.probe = null;
    if (!c.user) c.user = "admin"; wizRender();
  });
  $$("[data-src]").forEach(b => b.onclick = () => { cams[+b.dataset.src].source = b.dataset.v; wizRender(); });
  $$("[data-test]").forEach(b => b.onclick = async () => {
    const c = cams[+b.dataset.test];
    if (!c.host.trim()) return wizMsg("Enter the camera's IP address first.", true);
    c.testing = true; c.probe = null; wizRender();
    const r = await post("/api/probe", { ip: c.host, user: c.user, password: c.password, onvif_port: c.onvif_port });
    c.testing = false; c.probe = r;
    if (r.rtsp_path) c.path = r.rtsp_path;
    if (r.rtsp_port) c.rtsp_port = r.rtsp_port;
    if (r.profile) c.profile = r.profile;
    if (r.info?.Model) c.model = `${r.info.Manufacturer || ""} ${r.info.Model}`.trim();
    wizRender();
  });
}

// ------------------------------------------------------------------ 4 GPS
function stepGps() {
  const sites = usedSites();
  const siteCard = sid => {
    const s = W.sites[sid], cam = usedCams().find(c => c.site === sid);
    const ok = validLL(s), ph = ok && isPlaceholder(s);
    return `<div class="wcam" style="--cc:${camColor(W.cams.indexOf(cam))}">
      <div class="wch"><b>SITE ${sid}</b><span>${esc(cam?.name || "")}</span>
        <span class="r tag ${!ok ? "red" : ph ? "amber" : "green"}">${!ok ? "INVALID" : ph ? "PLACEHOLDER" : "SET"}</span></div>
      <div class="form">
        <label>SITE NAME</label><input data-w="sites.${sid}.name">
        <label>PASTE COORDINATES <span class="dim">(from a phone GPS app or Google Maps — any common format)</span></label>
        <div style="display:flex;gap:6px"><input data-w="sites.${sid}.paste" placeholder="36.12345, -115.12345"><button class="btn" data-paste="${sid}">USE</button></div>
        <div class="row3"><div><label>LATITUDE °</label><input type="number" step="0.00001" data-w="sites.${sid}.lat" data-live="1"></div>
          <div><label>LONGITUDE °</label><input type="number" step="0.00001" data-w="sites.${sid}.lon" data-live="1"></div>
          <div><label>ALTITUDE M (MSL)</label><input type="number" step="0.1" data-w="sites.${sid}.alt_m" data-live="1"></div></div>
        <div class="row"><div><label>CAMERA HEIGHT ABOVE GROUND (M)</label><input type="number" step="0.1" data-w="sites.${sid}.mount"></div>
          <div style="display:flex;align-items:flex-end;gap:6px"><button class="btn" data-elev="${sid}" title="Looks up ground height at these coordinates on api.open-meteo.com">LOOK UP GROUND HEIGHT</button></div></div>
        <div style="display:flex;gap:6px;margin-top:10px;flex-wrap:wrap">
          <button class="btn" data-here="${sid}">◎ USE THIS PC'S LOCATION</button>
          ${ok ? `<a class="btn" target="_blank" href="https://www.openstreetmap.org/?mlat=${s.lat}&mlon=${s.lon}#map=17/${s.lat}/${s.lon}">VIEW ON MAP ↗</a>` : ""}
        </div>
        <div class="smsg" data-msg="${sid}">${esc(s.msg)}</div>
      </div></div>`;
  };
  $("#wizBody").innerHTML = `<div class="wcol wide">
    <h2>Where ${sites.length > 1 ? "are the cameras" : "is the camera"}?</h2>
    <p class="lead">Accurate positions matter: they turn camera angles into real directions and, with two sites, into range and altitude.
      Stand next to each camera and read its GPS position from a phone — 5 decimal places is about 1 m.</p>
    <div class="wcams ${sites.length > 1 ? "two" : ""}">${sites.map(siteCard).join("")}</div>
    <div id="geoCheck"></div>
  </div>`;
  bind($("#wizBody"));
  liveCheck = geoCheck; geoCheck();
  const flash = (sid, t) => { W.sites[sid].msg = t; const el = $(`[data-msg="${sid}"]`); if (el) el.textContent = t; };
  $$("[data-paste]").forEach(b => b.onclick = () => {
    const s = W.sites[b.dataset.paste], ll = parseLatLon(s.paste || "");
    if (!ll || !validLL(ll)) return flash(b.dataset.paste, "Couldn't read that. Try: 36.12345, -115.12345");
    s.lat = +ll.lat.toFixed(6); s.lon = +ll.lon.toFixed(6); s.msg = "Coordinates set from paste."; s.paste = ""; wizRender();
  });
  $$("[data-here]").forEach(b => b.onclick = () => {
    const sid = b.dataset.here;
    if (!navigator.geolocation) return flash(sid, "This PC can't report its location.");
    flash(sid, "Asking Windows for this PC's location…");
    navigator.geolocation.getCurrentPosition(p => {
      const s = W.sites[sid]; s.lat = +p.coords.latitude.toFixed(6); s.lon = +p.coords.longitude.toFixed(6);
      if (p.coords.altitude != null) s.alt_m = +p.coords.altitude.toFixed(1);
      s.msg = `Set from this PC (accuracy ±${Math.round(p.coords.accuracy)} m${p.coords.accuracy > 30 ? " — rough; a phone GPS reading is better" : ""}).`;
      wizRender();
    }, e => flash(sid, `No location: ${e.message}. Turn on Windows location services, or paste coordinates.`), { enableHighAccuracy: true, timeout: 15000 });
  });
  $$("[data-elev]").forEach(b => b.onclick = async () => {
    const sid = b.dataset.elev, s = W.sites[sid];
    if (!validLL(s)) return flash(sid, "Set latitude and longitude first.");
    flash(sid, "Looking up ground height…");
    const r = await post("/api/elevation", { lat: s.lat, lon: s.lon });
    if (!r.ok) return flash(sid, "Lookup failed (needs internet): " + (r.error || ""));
    s.alt_m = +(r.elevation + (+s.mount || 0)).toFixed(1);
    s.msg = `Ground ${r.elevation.toFixed(0)} m + camera ${(+s.mount || 0).toFixed(1)} m = ${s.alt_m} m.`; wizRender();
  });
}
function geoCheck() {
  const box = $("#geoCheck"); if (!box) return;
  const sites = usedSites().map(k => W.sites[k]);
  const notes = [];
  sites.forEach((s, i) => { if (validLL(s) && isPlaceholder(s)) notes.push(["warn", `Site ${usedSites()[i]} still has the example coordinates. Enter the real position.`]); });
  sites.forEach((s, i) => { if (validLL(s) && (s.alt_m < -450 || s.alt_m > 6000)) notes.push(["warn", `Site ${usedSites()[i]}: altitude ${s.alt_m} m looks wrong.`]); });
  let html = "";
  if (W.mode === "dual" && sites.length === 2 && sites.every(validLL)) {
    const { d, brg } = baseline(sites[0], sites[1]);
    const err = R => R * R * (0.1 * rad) / Math.max(d, 1);  // ±0.1° pointing -> range error
    const q = d < 100 ? ["bad", "TOO CLOSE"] : d < 300 ? ["warn", "SHORT"] : d > 30000 ? ["warn", "VERY FAR"] : ["ok", "GOOD"];
    if (d < 100) notes.push(["bad", "The sites are less than 100 m apart: triangulated ranges will be close to meaningless."]);
    else if (d < 300) notes.push(["warn", "Short baseline: ranges beyond about 3 km will be rough. 500 m+ is recommended."]);
    if (d > 30000) notes.push(["warn", "Over 30 km apart: the two cameras will rarely see the same object."]);
    const fmt = m => m >= 1000 ? `±${(m / 1000).toFixed(1)} km` : `±${Math.round(m)} m`;
    html += `<div class="baseline ${q[0]}"><div><small>BASELINE</small><b>${d >= 1000 ? (d / 1000).toFixed(2) + " km" : Math.round(d) + " m"}</b></div>
      <div><small>BEARING A → B</small><b>${brg.toFixed(1)}°</b></div><div><small>HEIGHT DIFFERENCE</small><b>${(sites[1].alt_m - sites[0].alt_m).toFixed(0)} m</b></div>
      <div><small>EXPECTED RANGE ACCURACY (±0.1° POINTING)</small><b>1 km ${fmt(err(1000))} · 3 km ${fmt(err(3000))} · 10 km ${fmt(err(10000))}</b></div>
      <span class="tag ${q[0] === "ok" ? "green" : q[0] === "warn" ? "amber" : "red"}">${q[1]}</span></div>`;
  }
  html += notes.map(([c, t]) => `<div class="${c === "bad" ? "badbox" : "warnbox"}">${t}</div>`).join("");
  box.innerHTML = html;
}

// ------------------------------------------------------------------ 5 aim & align
let aimTimer = null;
function stepAim() {
  const daus = S.daus;
  const card = (d, i) => `<div class="wcam" style="--cc:${camColor(i)}" data-cam="${d.id}">
    <div class="wch"><b>${esc(d.name)}</b><span>${d.simulated ? "SIMULATOR" : esc(d.ptz_kind) + " PTZ"}</span>
      <span class="r tag ${d.connected ? "green" : "red"}">${d.connected ? "VIDEO OK" : "NO VIDEO"}</span></div>
    <div class="aimvid"><img src="/stream/${d.id}.mjpg?fps=12&m=${S.mission_id}&w=1" alt=""></div>
    <div class="aimctl">
      <div class="jog"><span></span><button class="btn" data-j="0,1">▲</button><span></span>
        <button class="btn" data-j="-1,0">◀</button><button class="btn" data-j="0,-1">▼</button><button class="btn" data-j="1,0">▶</button></div>
      <button class="btn" data-z="-1">ZOOM −</button><button class="btn" data-z="1">ZOOM +</button>
      <span class="mono pose" data-pose></span>
      <button class="btn primary" data-sethome style="margin-left:auto">SET AS HOME</button>
    </div>
    ${d.simulated ? `<div class="dim" style="padding:8px 2px">Simulated cameras are already aligned to true north. Point it at the part of the sky you want to watch and press SET AS HOME.</div>` : `
    <div class="align">
      <b>ALIGN TO TRUE NORTH</b>
      <p>Point the camera exactly at the Moon (centre it, zoom in), then press ALIGN. UFO DAP works out the camera's north and level offsets from where the Moon really is.
        ${S.sky.moon.el < 3 ? `<span class="amber">The Moon is below the horizon now (${S.sky.moon.el.toFixed(0)}°)</span> — use a landmark with a known bearing instead.` : ""}</p>
      <div class="arow"><button class="btn" data-align="moon" ${S.sky.moon.el < 3 ? "disabled" : ""}>ALIGN TO MOON <span class="dim">(az ${S.sky.moon.az.toFixed(1)}° el ${S.sky.moon.el.toFixed(1)}°)</span></button>
        <span class="dim">or a landmark at</span><input type="number" step="0.01" placeholder="az °" data-caz><input type="number" step="0.01" placeholder="el °" data-cel>
        <button class="btn" data-align="custom">ALIGN TO LANDMARK</button></div>
      <p class="dim" style="font-size:11px">Never point at the Sun for long: it can damage the camera sensor.</p>
    </div>`}
  </div>`;
  $("#wizBody").innerHTML = `<div class="wcol wide">
    <h2>Aim and align</h2>
    <p class="lead">Your camera${daus.length > 1 ? "s are" : " is"} now live with the settings so far. Use the arrows to point at the sky you want to watch, then SET AS HOME — that's where
      the camera returns after each track. If it's a real camera, align it to true north so directions and aircraft matching are correct.</p>
    <div class="wcams ${daus.length > 1 ? "two" : ""}">${daus.map(card).join("")}</div>
  </div>`;
  daus.forEach(d => {
    const el = $(`[data-cam="${d.id}"]`);
    const hold = (btn, payload) => {
      let h = null; const go = () => api("jog", { cam: d.id, hold: 0.35, ...payload });
      btn.onpointerdown = e => { e.preventDefault(); go(); h = setInterval(go, 220); };
      btn.onpointerup = btn.onpointerleave = () => { clearInterval(h); h = null; };
    };
    $$("[data-j]", el).forEach(b => { const [p, t] = b.dataset.j.split(",").map(Number); hold(b, { pan: p, tilt: t, speed: 0.2 }); });
    $$("[data-z]", el).forEach(b => hold(b, { zoom: +b.dataset.z }));
    $("[data-sethome]", el).onclick = async () => { const r = await api("set_home", { cam: d.id }); if (r.ok !== false) toast(`${d.name}: home position saved`); };
    $$("[data-align]", el).forEach(b => b.onclick = async () => {
      const ref = b.dataset.align, body = { cam: d.id, ref };
      if (ref === "custom") {
        body.az = parseFloat($("[data-caz]", el).value); body.el = parseFloat($("[data-cel]", el).value);
        if (!isFinite(body.az) || !isFinite(body.el)) return toast("Enter the landmark's azimuth and elevation");
      }
      const r = await api("align", body);
      if (r.ok) toast(`${d.name}: aligned (corrected ${r.correction[0].toFixed(2)}° az, ${r.correction[1].toFixed(2)}° el)`);
    });
  });
  clearInterval(aimTimer);
  aimTimer = setInterval(() => {
    if (!W || WSTEPS[W.step][0] !== "aim") return clearInterval(aimTimer);
    S.daus.forEach(d => { const p = $(`[data-cam="${d.id}"] [data-pose]`); if (p) p.textContent = `AZ ${d.pose.az.toFixed(1)}°  EL ${d.pose.el.toFixed(1)}°  ${d.pose.zoom.toFixed(1)}×`; });
  }, 250);
}

// ------------------------------------------------------------------ 6 sensors & recording
function stepSensors() {
  const seg = (key, opts) => `<div class="seg">${opts.map(([v, n]) => `<button class="${W.mod[key] === v ? "on" : ""}" data-seg="${key}" data-v="${v}">${n}</button>`).join("")}</div>`;
  const row = (title, sub, ctl, extra = "") => `<div class="srow"><div><b>${title}</b><span>${sub}</span></div><div>${ctl}${extra}</div></div>`;
  $("#wizBody").innerHTML = `<div class="wcol wide">
    <h2>Sensors and recording</h2>
    <p class="lead">Extra sensors help explain what the cameras see. Anything you don't have can stay on Simulated for rehearsal, or Off.</p>
    <div class="slist">
      ${row("AIRCRAFT (ADS-B)", "Identifies airliners and planes so they're ruled out automatically.", seg("adsb", [["sim", "SIMULATED"], ["dump1090", "RECEIVER"], ["off", "OFF"]]),
        W.mod.adsb === "dump1090" ? `<div class="form" style="margin-top:6px"><label>RECEIVER URL (readsb / dump1090 / tar1090 aircraft.json)</label><input data-w="mod.adsb_url"></div>` : "")}
      ${row("RF SPECTRUM (SDR)", "Watches 24–1700 MHz for unusual radio activity.", seg("rf", [["sim", "SIMULATED"], ["rtl_power", "RTL-SDR"], ["off", "OFF"]]),
        `<label class="chk"><input type="checkbox" data-w="mod.rf_rec"> An RF anomaly starts a recording</label>`)}
      ${row("SENSOR PACKAGE", "Magnetometer, EMF, radiation, temperature from a USB microcontroller.", seg("sensors", [["sim", "SIMULATED"], ["serial", "USB / SERIAL"], ["off", "OFF"]]),
        (W.mod.sensors === "serial" ? `<div class="form" style="margin-top:6px"><label>COM PORT</label><input data-w="mod.serial" placeholder="COM3"></div>` : "")
        + `<label class="chk"><input type="checkbox" data-w="mod.sens_rec"> A sensor anomaly starts a recording</label>`)}
      ${row("WEATHER", "Cloud, wind and visibility, saved with every event.", seg("weather", [["sim", "SIMULATED"], ["open-meteo", "ONLINE"]]),
        W.mod.weather === "open-meteo" ? `<div class="dim" style="font-size:11px;margin-top:4px">Sends Site A's position to api.open-meteo.com.</div>` : "")}
      ${row("DETECTION SENSITIVITY", "Higher finds fainter objects but triggers on more noise.", seg("sens", [["low", "LOW"], ["normal", "NORMAL"], ["high", "HIGH"]]))}
      ${row("RECORDING", "Video before and after each detection is kept.",
        `<div class="form"><div class="row" style="max-width:360px"><div><label>SECONDS BEFORE</label><input type="number" min="0" max="30" data-w="mod.pre"></div>
         <div><label>SECONDS AFTER</label><input type="number" min="0" max="120" data-w="mod.post"></div></div></div>`)}
      ${row("KNOWN AIRCRAFT", "Once an object is matched to a real aircraft, stop following it after this many seconds (0 = keep following).",
        `<div class="form" style="max-width:170px"><input type="number" min="0" data-w="mod.release"></div>`)}
    </div></div>`;
  bind($("#wizBody"));
  $$("[data-seg]").forEach(b => b.onclick = () => { W.mod[b.dataset.seg] = b.dataset.v; wizRender(); });
}

// ------------------------------------------------------------------ 7 review
async function stepReview() {
  const cams = usedCams();
  const line = (k, v) => `<div class="rv"><small>${k}</small><span>${v}</span></div>`;
  const srcName = { sim: "Simulated", dump1090: "Receiver", rtl_power: "RTL-SDR", serial: "USB/serial", off: "Off", "open-meteo": "Online" };
  $("#wizBody").innerHTML = `<div class="wcol wide">
    <h2>Ready to go</h2>
    <p class="lead">Check the summary. When you finish, the main screen opens in <b>STANDBY</b> — nothing records until you press the big <b>GO LIVE</b> button.</p>
    <div class="review">
      <div class="rbox"><h4>PROJECT</h4>${line("NAME", esc(W.project.name))}${line("OPERATOR", esc(W.project.operator || "—"))}
        ${line("LOCATION", esc(W.project.location || "—"))}${line("MODE", W.mode === "single" ? "Single camera" : "Two-site triangulation")}</div>
      <div class="rbox"><h4>CAMERAS</h4>${cams.map(c => line(esc(c.name), `${c.source === "sim" ? "Simulator" : esc(c.host)} · site ${c.site} ·
        ${fx(W.sites[c.site].lat, 5)}, ${fx(W.sites[c.site].lon, 5)}, ${fx(W.sites[c.site].alt_m, 0)} m`)).join("")}</div>
      <div class="rbox"><h4>SENSORS</h4>${line("ADS-B", srcName[W.mod.adsb])}${line("RF", srcName[W.mod.rf])}${line("SENSORS", srcName[W.mod.sensors])}
        ${line("WEATHER", srcName[W.mod.weather])}${line("SENSITIVITY", W.mod.sens.toUpperCase())}${line("RECORD", `${W.mod.pre}s before · ${W.mod.post}s after`)}</div>
    </div>
    <h4 style="margin-top:16px">SYSTEM CHECK</h4><div id="rvChecks" class="pflist"><div class="dim">Waiting for cameras to settle…</div></div>
  </div>`;
  await new Promise(r => setTimeout(r, 2500));  // let the restarted cameras reach full frame rate
  if (!W || WSTEPS[W.step][0] !== "review") return;
  const checks = await (await fetch("/api/preflight")).json();
  const icon = ok => ok === true ? `<i class="ck ok">✓</i>` : ok === false ? `<i class="ck bad">✕</i>` : `<i class="ck warn">!</i>`;
  $("#rvChecks").innerHTML = checks.map(c => `<div class="pf">${icon(c.ok)}<b>${esc(c.name)}</b><span>${esc(c.detail)}</span></div>`).join("");
}
