"""HTTP server for the UFO DAP UI: static files, MJPEG video, JSON API, data files."""
import copy
import json
import logging
import mimetypes
import os
import posixpath
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import config as cfgmod
from . import discovery, submission
from .recorder import _redact

log = logging.getLogger("ufodap.http")
WEB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")
mimetypes.add_type("text/javascript", ".js")
mimetypes.add_type("video/mp4", ".mp4")

LIVE_SECTIONS = ("detect", "track", "follow", "record", "adsb", "rf", "sensors", "sim")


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

        # ------------------------------------------------------------ GET
        def do_GET(self):
            url = urllib.parse.urlparse(self.path)
            path, qs = url.path, urllib.parse.parse_qs(url.query)
            m = self.m
            try:
                if path in ("/", "/index.html"):
                    return self._file(os.path.join(WEB, "index.html"))
                if path.startswith("/static/"):
                    return self._file(self._safe_join(WEB, path[len("/static/"):]))
                if path.startswith("/stream/"):
                    return self._mjpeg(path.split("/")[-1].split(".")[0], float(qs.get("fps", ["20"])[0]))
                if path.startswith("/snapshot/"):
                    d = m.dau(path.split("/")[-1].split(".")[0])
                    _, jpg = d.wait_jpeg(0, 0.1)
                    self.send_response(200)
                    self.send_header("Content-Type", "image/jpeg")
                    self.send_header("Content-Length", str(len(jpg or b"")))
                    self.end_headers()
                    return self.wfile.write(jpg or b"")
                if path == "/api/state":
                    return self._json(m.state())
                if path == "/api/config":
                    return self._json(_redact(app.cfg))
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

        def _mjpeg(self, cam, fps):
            d = self.m.dau(cam)
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=ufodapframe")
            self.send_header("Cache-Control", "no-cache, no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            seq, period, last = 0, 1.0 / max(1.0, fps), 0.0
            while d.running:  # ends when the engine is reloaded; the UI reconnects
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
                if path == "/api/cmd":
                    try:
                        res = m.command(body)
                        if body.get("cmd") in ("align", "set_home") and res.get("ok", True):
                            self._persist_pointing(m, body.get("cam"))
                        return self._json(res)
                    except (KeyError, ValueError, TypeError) as e:
                        return self._json({"ok": False, "error": str(e)}, 400)
                if path == "/api/config":
                    return self._json(self._set_config(body))
                if path == "/api/discover":
                    return self._json(discovery.discover())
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
                for k in ("north_offset_deg", "tilt_offset"):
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
                if sec in LIVE_SECTIONS + ("weather",):
                    for k, v in keys.items():
                        if k in cfg[sec]:
                            cfg[sec][k] = v
            if body.get("finish"):
                s["setup_done"] = True
            app.reload(cfg)
            return {"ok": True}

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
            cfgmod.save(app.cfg, app.cfg_path)
            self.m.say("CFG", f"{body['path']} = {val}")
            return {"ok": True, "value": val}

    return H


def serve(app, host, port):
    httpd = ThreadingHTTPServer((host, port), make_handler(app))
    httpd.daemon_threads = True

    def quiet_errors(request, client_address):
        import sys
        if not isinstance(sys.exc_info()[1], (ConnectionError, TimeoutError)):
            log.exception("http error from %s", client_address)

    httpd.handle_error = quiet_errors
    log.info("UI at http://%s:%d/", host, port)
    return httpd
