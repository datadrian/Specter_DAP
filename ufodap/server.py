"""HTTP server for the UFO DAP UI: static files, MJPEG video, JSON API, data files."""
import copy
import hashlib
import hmac
import io
import json
import logging
import mimetypes
import os
import posixpath
import secrets
import time
import threading
import urllib.parse
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import config as cfgmod, msdau
from . import discovery, notify, sdr, submission
from .recorder import _redact

log = logging.getLogger("ufodap.http")
WEB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")
mimetypes.add_type("text/javascript", ".js")
mimetypes.add_type("video/mp4", ".mp4")

LIVE_SECTIONS = ("detect", "track", "follow", "record", "adsb", "rf", "sensors", "sim", "catalog", "satellites",
                 "notify")
SETUP_SECTIONS = LIVE_SECTIONS + ("weather", "remote", "msdau")
LOCAL = ("127.0.0.1", "::1", "::ffff:127.0.0.1")
SECRET = secrets.token_bytes(16)   # remote sign-ins last until UFO DAP restarts
LOGIN_TRIES = {}
WRONG_PINS = []                    # every wrong PIN from any device: too many and remote sign-in pauses for all
REMOTE_SEEN = {}                   # address -> last time a remote device sent a command

PIN_PAGE = """<!DOCTYPE html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>UFO DAP</title><meta name="referrer" content="no-referrer"><style>body{background:#04070b;color:#d3e4ef;font:16px system-ui,sans-serif;display:flex;flex-direction:column;
align-items:center;justify-content:center;height:100vh;margin:0;gap:14px}b{letter-spacing:6px;font-size:24px}
input{font:28px monospace;width:190px;text-align:center;background:#050c13;border:1px solid #1f3d55;color:#fff;padding:10px;border-radius:4px;letter-spacing:6px}
button{font:600 16px system-ui;padding:12px 30px;background:#159a50;border:0;border-radius:4px;color:#02150a;letter-spacing:2px}
small{color:#ff4d5e;min-height:18px}</style></head><body><b>UFO DAP</b><span style="color:#6d879b">Remote access &middot; enter the PIN</span>
<input id="p" inputmode="numeric" autocomplete="off" autofocus><button onclick="go()">CONNECT</button><small id="m"></small>
<script>async function go(){const r=await fetch('/api/remote/login',{method:'POST',headers:{'Content-Type':'application/json'},
body:JSON.stringify({pin:document.getElementById('p').value})});if(r.ok)location.href='/';else document.getElementById('m').textContent=
r.status==429?'Too many tries. Wait and try again.':'Wrong PIN';}
document.getElementById('p').addEventListener('keydown',e=>{if(e.key==='Enter')go()});</script></body></html>"""


def make_handler(app):
    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            pass

        @property
        def m(self):
            return app.mission

        # ------------------------------------------------------------ helpers
        def _json(self, obj, code=200):
            body = json.dumps(obj, default=str).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _body(self):
            n = int(self.headers.get("Content-Length") or 0)
            return json.loads(self.rfile.read(n) or b"{}") if n else {}

        def _file(self, path, download=False):
            if not path or not os.path.isfile(path):
                return self.send_error(404)
            size = os.path.getsize(path)
            ctype = mimetypes.guess_type(path)[0] or "application/octet-stream"
            rng = self.headers.get("Range")
            start, end = 0, size - 1
            if rng and rng.startswith("bytes="):
                a, _, b = rng[6:].partition("-")
                if a:
                    start = int(a)
                    end = int(b) if b else size - 1
                else:
                    start = max(0, size - int(b))
                end = min(end, size - 1)
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            else:
                self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(end - start + 1))
            if download:
                self.send_header("Content-Disposition", f'attachment; filename="{os.path.basename(path)}"')
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            with open(path, "rb") as f:
                f.seek(start)
                left = end - start + 1
                while left > 0:
                    chunk = f.read(min(left, 1 << 16))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)

        @staticmethod
        def _safe_join(root, rel):
            rel = posixpath.normpath(urllib.parse.unquote(rel)).lstrip("/")
            if rel.startswith(".."):
                return None
            p = os.path.abspath(os.path.join(root, rel))
            return p if p.startswith(os.path.abspath(root)) else None

        # ------------------------------------------------------------ remote access
        def _token(self):
            pin = str(app.cfg.get("remote", {}).get("pin", ""))
            return hmac.new(SECRET, pin.encode(), hashlib.sha256).hexdigest()

        def _remote(self):
            return self.client_address[0] not in LOCAL

        def _remote_ok(self):
            """Remote devices need remote access switched on and the PIN cookie."""
            rc = app.cfg.get("remote", {})
            if not rc.get("enabled") or not str(rc.get("pin", "")):
                return False
            cookie = self.headers.get("Cookie") or ""
            tok = next((c.split("=", 1)[1] for c in cookie.replace(" ", "").split(";") if c.startswith("ufodap=")), "")
            return hmac.compare_digest(tok, self._token())

        def _remote_control(self):
            """A signed-in remote device may do everything the local screen can, if control is switched on."""
            rc = app.cfg.get("remote", {})
            # a PIN that can steer the cameras must be at least 6 digits
            return bool(rc.get("control")) and len(str(rc.get("pin", ""))) >= 6 and self._remote_ok()

        def _phone(self):
            ua = self.headers.get("User-Agent") or ""
            return any(k in ua for k in ("Mobi", "Android", "iPhone", "iPad"))

        def _html(self, text, code=200, headers=()):
            body = text.encode()
            self.send_response(code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            for k, v in headers:
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        # ------------------------------------------------------------ GET
        def do_GET(self):
            url = urllib.parse.urlparse(self.path)
            path, qs = url.path, urllib.parse.parse_qs(url.query)
            m = self.m
            try:
                if self._remote():
                    if not app.cfg.get("remote", {}).get("enabled"):
                        return self.send_error(403)
                    if not self._remote_ok():
                        return self._html(PIN_PAGE) if not path.startswith("/api/") else self.send_error(401)
                    if self._remote_control():
                        # full control: the whole dashboard; phones start on the phone page (it links to the
                        # dashboard, which then stays put with ?full=1)
                        if path in ("/", "/index.html") and self._phone() and "full" not in qs:
                            path = "/m"
                    else:
                        if path in ("/", "/index.html"):
                            path = "/m"
                        if not (path == "/m" or path.startswith(("/static/", "/stream/", "/snapshot/", "/api/event/",
                                                                 "/data/")) or path == "/api/state"):
                            return self.send_error(403)
                if path == "/m":
                    return self._file(os.path.join(WEB, "mobile.html"))
                if path in ("/", "/index.html"):
                    return self._file(os.path.join(WEB, "index.html"))
                if path.startswith("/static/"):
                    return self._file(self._safe_join(WEB, path[len("/static/"):]))
                if path.startswith("/stream/"):
                    return self._mjpeg(path.split("/")[-1].split(".")[0], float(qs.get("fps", ["20"])[0]),
                                       qs.get("night", ["0"])[0] == "1", qs.get("hq", ["0"])[0] == "1",
                                       qs.get("clean", ["0"])[0] == "1")
                if path.startswith("/snapshot/"):
                    d = m.dau(path.split("/")[-1].split(".")[0])
                    _, jpg = d.wait_jpeg(0, 0.1)
                    self.send_response(200)
                    self.send_header("Content-Type", "image/jpeg")
                    self.send_header("Content-Length", str(len(jpg or b"")))
                    self.end_headers()
                    return self.wfile.write(jpg or b"")
                if path == "/api/state":
                    remote = self._remote()
                    return self._json({**m.state(), "stream_port": getattr(app, "stream_port", None),
                                       "client": {"remote": remote, "control": not remote or self._remote_control()}})
                if path == "/api/rf/waterfall":
                    return self._json(m.rf.waterfall(int(qs.get("since", ["0"])[0] or 0)))
                if path == "/api/config":
                    return self._json(_redact(app.cfg, deep=False))
                if path == "/api/netinfo":
                    return self._json({"ips": discovery.local_ipv4(), "port": self.server.server_address[1],
                                       "bound_all": self.server.server_address[0] in ("0.0.0.0", "")})
                if path == "/api/diagnostics":
                    return self._diagnostics()
                if path == "/api/preflight":
                    return self._json(m.preflight())
                if path == "/api/submissions":
                    return self._json(submission.list_all(m.data_dir))
                if path.startswith("/api/event/"):
                    ev = next((e for e in m.events if e["id"] == path.split("/")[-1]), None)
                    if not ev:
                        return self.send_error(404)
                    with open(os.path.join(m.data_dir, ev["dir"], "event.json"), encoding="utf-8") as f:
                        return self._json(json.load(f))
                if path.startswith("/data/"):
                    return self._file(self._safe_join(m.data_dir, path[len("/data/"):]), download="dl" in qs)
                return self.send_error(404)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

        def _mjpeg(self, cam, fps, night=False, hq=False, clean=False):
            d = self.m.dau(cam)
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=ufodapframe")
            self.send_header("Cache-Control", "no-cache, no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            seq, vseq, period, last = 0, 0, 1.0 / max(1.0, fps), 0.0
            special = night or hq or clean
            while d.running:  # ends when the engine is reloaded; the UI reconnects
                if special and not d.debug_view:
                    vseq, jpg = d.viewer.wait(night, hq, vseq, 2.0, clean)
                    if jpg is None:              # the renderer has not produced one yet: show the normal picture
                        seq, jpg = d.wait_jpeg(seq, 0.5)
                else:
                    seq, jpg = d.wait_jpeg(seq, 2.0)
                now = time.time()
                if not jpg or now - last < period:
                    continue
                last = now
                self.wfile.write(b"--ufodapframe\r\nContent-Type: image/jpeg\r\nContent-Length: "
                                 + str(len(jpg)).encode() + b"\r\n\r\n" + jpg + b"\r\n")

        # ------------------------------------------------------------ POST
        def do_POST(self):
            path = urllib.parse.urlparse(self.path).path
            m = self.m
            try:
                body = self._body()
                if self._remote():
                    ip, now = self.client_address[0], time.time()
                    if path == "/api/remote/login":
                        tries = [t for t in LOGIN_TRIES.get(ip, []) if now - t < 60]
                        WRONG_PINS[:] = [t for t in WRONG_PINS if now - t < 900]
                        # 5 a minute from one device; 15 in 15 minutes from all of them together pauses every
                        # remote sign-in until the oldest of those is 15 minutes old (a PIN that can steer the
                        # camera must not be guessable by trying from many addresses)
                        if len(tries) >= 5 or len(WRONG_PINS) >= 15:
                            return self.send_error(429)
                        rc = app.cfg.get("remote", {})
                        if rc.get("enabled") and str(rc.get("pin", "")) and \
                                hmac.compare_digest(str(body.get("pin", "")), str(rc["pin"])):
                            m.say("REMOTE", f"device {ip} connected")
                            return self._html("ok", headers=[("Set-Cookie", f"ufodap={self._token()}; Path=/; "
                                                                           f"HttpOnly; SameSite=Strict")])
                        LOGIN_TRIES[ip] = tries + [now]
                        WRONG_PINS.append(now)
                        if len(WRONG_PINS) == 15:
                            m.say("REMOTE", "15 wrong PINs in 15 minutes: remote sign-in is paused for 15 minutes",
                                  level="warn")
                        return self.send_error(401)
                    if self._remote_control():
                        if now - REMOTE_SEEN.get(ip, 0) > 600:
                            m.say("REMOTE", f"device {ip} is controlling UFO DAP")
                        REMOTE_SEEN[ip] = now
                        if path == "/api/cmd" and body.get("cmd") == "mark":
                            body = dict(body, text="[remote] " + str(body.get("text", ""))[:200])
                    else:
                        # View only: a signed-in remote device may only add a note to the log.
                        if not (self._remote_ok() and path == "/api/cmd" and body.get("cmd") == "mark"):
                            return self.send_error(403)
                        body = {"cmd": "mark", "text": "[remote] " + str(body.get("text", ""))[:200]}
                if path == "/api/cmd":
                    try:
                        res = m.command(body)
                        ok = res.get("ok", True)
                        if body.get("cmd") in ("align", "set_home") and ok and not app.rehearsal:
                            self._persist_pointing(m, body.get("cam"))
                        if body.get("cmd") == "calibrate" and body.get("action") == "apply" and ok and not app.rehearsal:
                            cfgmod.save(app.cfg, app.cfg_path)
                        return self._json(res)
                    except (KeyError, ValueError, TypeError) as e:
                        return self._json({"ok": False, "error": str(e)}, 400)
                if path == "/api/config":
                    return self._json(self._set_config(body))
                if path == "/api/discover":
                    return self._json(discovery.discover())
                if path == "/api/msdau/scan":
                    return self._json({"ok": True, "hosts": msdau.scan(discovery.local_ipv4())})
                if path == "/api/dongles":
                    return self._json(sdr.list_dongles())
                if path == "/api/rehearsal":
                    app.reload(rehearsal=bool(body.get("on")))
                    return self._json({"ok": True, "rehearsal": app.rehearsal})
                if path == "/api/notify/topic":
                    return self._json({"ok": True, "topic": notify.new_topic()})
                if path == "/api/probe":
                    return self._json(discovery.probe(body["ip"].strip(), body.get("user", ""),
                                                      body.get("password") or self._known_password(body["ip"]),
                                                      int(body.get("onvif_port") or 80)))
                if path == "/api/elevation":
                    try:
                        return self._json({"ok": True, "elevation": discovery.ground_elevation(
                            float(body["lat"]), float(body["lon"]))})
                    except Exception as e:
                        return self._json({"ok": False, "error": str(e)[:100]})
                if path == "/api/setup/apply":
                    return self._json(self._apply_setup(body))
                if path == "/api/submission":
                    ids = set(body.get("events", []))
                    evs = [e for e in m.events if e["id"] in ids]
                    if not evs:
                        return self._json({"ok": False, "error": "select at least one event"}, 400)
                    ident, out = submission.build(m.data_dir, evs, body, m.ffmpeg)
                    m.say("MC", f"submission package {ident} created ({len(evs)} events)")
                    return self._json({"ok": True, "identifier": ident,
                                       "zip": "/data/submissions/" + os.path.basename(out)})
                if path == "/api/submission/withdraw":
                    n = submission.withdraw(m.data_dir, body.get("identifier", ""))
                    m.say("MC", f"submission {body.get('identifier')} withdrawn")
                    return self._json({"ok": True, "removed": n})
                return self.send_error(404)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

        def _persist_pointing(self, m, cam_id):
            """Save alignment offsets / home position so they survive a restart."""
            try:
                d = m.dau(cam_id)
                h = getattr(d.ptz, "home", None)
                c = next(x for x in app.cfg["cameras"] if x["id"] == cam_id)
                if h:
                    c["ptz"]["home"].update({"az": round(float(h[0]), 2), "el": round(float(h[1]), 2),
                                             "zoom": round(float(h[2]), 2)})
                for k in ("north_offset_deg", "level_offset_deg", "tilt_offset"):
                    if k in d.cam["ptz"]:
                        c["ptz"][k] = d.cam["ptz"][k]
                cfgmod.save(app.cfg, app.cfg_path)
            except Exception:
                log.exception("could not persist pointing for %s", cam_id)

        def _known_password(self, ip):
            for c in app.cfg["cameras"]:
                if c["rtsp"]["host"] == ip.strip():
                    return c["rtsp"].get("password", "")
            return ""

        def _apply_setup(self, body):
            """Apply the setup wizard: project, mode, cameras, sites, modules. Restarts the engine."""
            if body.get("finish_only"):  # everything already applied: just mark setup complete
                app.cfg["system"]["setup_done"] = True
                cfgmod.save(app.cfg, app.cfg_path)
                self.m.say("SYS", "setup complete")
                return {"ok": True}
            cfg = copy.deepcopy(app.cfg)
            s = cfg["system"]
            if "project" in body:
                s["project"].update({k: str(v) for k, v in body["project"].items()})
            if body.get("mode") in ("single", "dual"):
                s["mode"] = body["mode"]
            for sid, site in (body.get("sites") or {}).items():
                if sid in cfg["sites"]:
                    for k in ("lat", "lon", "alt_m"):
                        if site.get(k) not in (None, ""):
                            cfg["sites"][sid][k] = float(site[k])
                    if site.get("name"):
                        cfg["sites"][sid]["name"] = str(site["name"])
            for cam in body.get("cameras") or []:
                c = next((x for x in cfg["cameras"] if x["id"] == cam.get("id")), None)
                if not c:
                    continue
                if cam.get("source") in ("sim", "rtsp"):
                    c["source"] = cam["source"]
                if cam.get("site") in cfg["sites"]:
                    c["site"] = cam["site"]
                for k in ("host", "user", "path"):
                    if cam.get(k):
                        c["rtsp"][k] = str(cam[k]).strip()
                if cam.get("password"):
                    c["rtsp"]["password"] = cam["password"]
                if cam.get("rtsp_port"):
                    c["rtsp"]["port"] = int(cam["rtsp_port"])
                if cam.get("onvif_port"):
                    c["onvif"]["port"] = int(cam["onvif_port"])
                if cam.get("profile"):
                    c["onvif"]["profile"] = cam["profile"]
                for k in ("name", "model"):
                    if cam.get(k):
                        c[k] = str(cam[k]).strip()
                if "ptz" in cam and isinstance(cam["ptz"], dict):
                    for k in ("hfov_wide_deg", "max_zoom"):
                        if cam["ptz"].get(k):
                            c["ptz"][k] = float(cam["ptz"][k])
                    if cam["ptz"].get("home"):
                        c["ptz"]["home"].update({k: float(v) for k, v in cam["ptz"]["home"].items()})
            for sec, keys in (body.get("modules") or {}).items():
                if sec in SETUP_SECTIONS:
                    for k, v in keys.items():
                        if k in cfg[sec]:
                            old = cfg[sec][k]
                            if isinstance(old, bool):
                                v = bool(v)
                            elif isinstance(old, (int, float)) and not isinstance(v, bool):
                                try:
                                    v = type(old)(float(v))
                                except (TypeError, ValueError):
                                    continue
                            cfg[sec][k] = v
            if body.get("finish"):
                s["setup_done"] = True
            app.reload(cfg)
            return {"ok": True}

        def _diagnostics(self):
            """Zip of logs, settings (no secrets) and live state: everything needed to debug a hardware problem."""
            m = self.m
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
                z.writestr("config.json", json.dumps(_redact(app.cfg), indent=2))
                z.writestr("state.json", json.dumps(m.state(), indent=2, default=str))
                z.writestr("preflight.json", json.dumps(m.preflight(), indent=2))
                z.writestr("dongles.json", json.dumps(sdr.list_dongles(), indent=2))
                logdir = os.path.join(m.data_dir, "logs")
                for name in sorted(os.listdir(logdir)) if os.path.isdir(logdir) else []:
                    fp = os.path.join(logdir, name)
                    if os.path.isfile(fp) and name.startswith("ufodap.log"):
                        with open(fp, "rb") as f:
                            f.seek(max(0, os.path.getsize(fp) - 2_000_000))
                            z.writestr("logs/" + name, f.read())
            body = buf.getvalue()
            self.send_response(200)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Disposition", f'attachment; filename="ufodap-diagnostics-{time.strftime("%Y%m%d-%H%M%S")}.zip"')
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _set_config(self, body):
            """Live-tune one setting: {"path": "detect.k_sigma", "value": 5.5}."""
            keys = body.get("path", "").split(".")
            if not keys or keys[0] not in LIVE_SECTIONS:
                return {"ok": False, "error": "setting not editable live"}
            node = app.cfg
            for k in keys[:-1]:
                node = node[k]
            if keys[-1] not in node:
                return {"ok": False, "error": "unknown setting"}
            old = node[keys[-1]]
            val = body.get("value")
            if isinstance(old, bool):
                val = bool(val)
            elif isinstance(old, (int, float)):
                val = type(old)(float(val))
            node[keys[-1]] = val
            if self.m.cfg is not app.cfg:  # rehearsal runs on a copy: tune that too
                n2 = self.m.cfg
                for k in keys[:-1]:
                    n2 = n2[k]
                n2[keys[-1]] = val
            cfgmod.save(app.cfg, app.cfg_path)
            self.m.say("CFG", f"{body['path']} = {val}")
            return {"ok": True, "value": val}

    return H


def serve(app, host, port):
    handler = make_handler(app)
    httpd = ThreadingHTTPServer((host, port), handler)
    httpd.daemon_threads = True
    # Live video goes out on a second port. Browsers allow only six connections to one address,
    # and every video stream holds one open; with the wall display or the wizard preview running,
    # video on the main port would leave none for commands.
    app.stream_port = port
    try:
        vid = ThreadingHTTPServer((host, port + 1), handler)
        vid.daemon_threads = True
        vid.handle_error = lambda request, client_address: None
        threading.Thread(target=vid.serve_forever, daemon=True, name="http-video").start()
        app.stream_port = port + 1
    except OSError as e:
        log.warning("video port %d not available (%s); video shares the main port", port + 1, e)

    def quiet_errors(request, client_address):
        import sys
        if not isinstance(sys.exc_info()[1], (ConnectionError, TimeoutError)):
            log.exception("http error from %s", client_address)

    httpd.handle_error = quiet_errors
    log.info("UI at http://%s:%d/", host, port)
    return httpd
