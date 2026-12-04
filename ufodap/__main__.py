"""UFO DAP entry point.

    python -m ufodap                 run with config/system.json in its own app window
    python -m ufodap --no-browser    engine only (open http://127.0.0.1:8040/ yourself)
    python -m ufodap --run-for 60    run headless for N seconds, print stats, exit
"""
import argparse
import logging
import logging.handlers
import os
import subprocess
import sys
import threading
import time
import webbrowser

from . import config as cfgmod
from .app import App
from .server import serve


def open_app_window(url, data_dir):
    """Open the UI as a standalone app window (Edge/Chrome app mode, own profile).
    Returns the window process, or None if it fell back to the default browser."""
    cands = [
        os.path.expandvars(r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe"),
        os.path.expandvars(r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe"),
        os.path.expandvars(r"%ProgramFiles%\Google\Chrome\Application\chrome.exe"),
        os.path.expandvars(r"%LocalAppData%\Google\Chrome\Application\chrome.exe"),
    ]
    exe = next((c for c in cands if os.path.exists(c)), None)
    if not exe:
        webbrowser.open(url)
        return None
    profile = os.path.join(data_dir, "ui-profile")
    return subprocess.Popen([exe, f"--app={url}", f"--user-data-dir={profile}", "--window-size=1920,1080",
                             "--start-maximized", "--no-first-run", "--no-default-browser-check",
                             "--autoplay-policy=no-user-gesture-required",
                             "--disable-features=Translate"])


def main():
    ap = argparse.ArgumentParser(prog="ufodap")
    ap.add_argument("--config", default=cfgmod.DEFAULT_PATH)
    ap.add_argument("--port", type=int)
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--run-for", type=float, default=0)
    args = ap.parse_args()

    cfg = cfgmod.load(args.config)
    ddir = cfgmod.data_dir(cfg)
    port0 = args.port or cfg["system"]["http_port"]
    import socket
    with socket.socket() as s:
        s.settimeout(0.3)
        if s.connect_ex(("127.0.0.1", port0)) == 0:
            # Already running: just bring up another window on it.
            if not args.no_browser:
                open_app_window(f"http://127.0.0.1:{port0}/", ddir)
            return
    os.makedirs(os.path.join(ddir, "logs"), exist_ok=True)
    if sys.stdout is None:  # started with pythonw (no console): send prints nowhere
        sys.stdout = sys.stderr = open(os.devnull, "w")
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        handlers=[logging.StreamHandler(sys.stdout),
                  logging.handlers.RotatingFileHandler(os.path.join(ddir, "logs", "ufodap.log"), maxBytes=5_000_000,
                                                       backupCount=5, encoding="utf-8")])
    app = App(cfg, args.config)
    app.start()
    if os.name == "nt":  # a laptop must not go to sleep in the middle of a watch
        try:
            import ctypes
            ctypes.windll.kernel32.SetThreadExecutionState(0x80000000 | 0x00000001 | 0x00000002)
        except Exception:
            pass
    host, port = cfg["system"]["http_host"], args.port or cfg["system"]["http_port"]
    if cfg.get("remote", {}).get("enabled") and cfg["remote"].get("pin"):
        host = "0.0.0.0"  # phones and tablets on the local network may connect (PIN required)
    httpd = serve(app, host, port)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    url = f"http://{'127.0.0.1' if host in ('0.0.0.0', '') else host}:{port}/"
    print(f"\n  UFO DAP mission control: {url}\n")
    window = None
    if not args.no_browser and not args.run_for:
        window = open_app_window(url, ddir)
    try:
        if window is not None:
            window.wait()  # closing the UFO DAP window shuts the whole program down
        elif args.run_for:
            t_end = time.time() + args.run_for
            while time.time() < t_end:
                time.sleep(5)
                mission = app.mission
                for d in mission.daus:
                    s = d.state()
                    print(f"{d.id}: fps {s['fps']} proc {s['proc_ms']}ms mode {s['mode']} "
                          f"cand {s['candidates']} conf {s['confirmed']} az {s['pose']['az']:.1f} "
                          f"el {s['pose']['el']:.1f} z {s['pose']['zoom']:.1f} "
                          f"lock {s['lock']['classification'] if s['lock'] else '-'}")
                if mission.tri and mission.tri.get("fresh"):
                    tr = mission.tri
                    print(f"TRI: alt {tr['alt_agl_m']:.0f}m AGL miss {tr['miss_m']:.1f}m "
                          f"speed {tr['speed_mps']:.0f}m/s {tr['quality']}")
        else:
            while True:
                time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        app.stop()
        httpd.shutdown()
        time.sleep(1.5)


if __name__ == "__main__":
    main()
