"""Find cameras on the local network and test them.

Discovery uses ONVIF WS-Discovery (a multicast probe every ONVIF camera answers) and,
as a fallback for cameras with discovery switched off, a quick TCP check for RTSP
(554) on the local private subnets. Probing logs in over ONVIF, reads the model,
asks the camera for its real RTSP address, checks PTZ, and grabs one frame.
"""
import base64
import concurrent.futures as cf
import ipaddress
import json
import logging
import os
import re
import socket
import time
import urllib.request
import uuid

from .onvif import OnvifClient, OnvifError

log = logging.getLogger("ufodap.discovery")

PROBE = ('<?xml version="1.0" encoding="UTF-8"?>'
         '<e:Envelope xmlns:e="http://www.w3.org/2003/05/soap-envelope" '
         'xmlns:w="http://schemas.xmlsoap.org/ws/2004/08/addressing" '
         'xmlns:d="http://schemas.xmlsoap.org/ws/2005/04/discovery" '
         'xmlns:dn="http://www.onvif.org/ver10/network/wsdl">'
         '<e:Header><w:MessageID>uuid:{id}</w:MessageID>'
         '<w:To e:mustUnderstand="true">urn:schemas-xmlsoap-org:ws:2005:04:discovery</w:To>'
         '<w:Action e:mustUnderstand="true">http://schemas.xmlsoap.org/ws/2005/04/discovery/Probe</w:Action>'
         '</e:Header><e:Body><d:Probe><d:Types>dn:NetworkVideoTransmitter</d:Types></d:Probe></e:Body></e:Envelope>')


def local_ipv4():
    """Private IPv4 addresses of this machine (skips link-local and VPN/CGNAT ranges)."""
    ips = set()
    try:
        for ip in socket.gethostbyname_ex(socket.gethostname())[2]:
            ips.add(ip)
    except OSError:
        pass
    try:  # the interface used for the default route
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))
            ips.add(s.getsockname()[0])
    except OSError:
        pass
    out = []
    for ip in ips:
        a = ipaddress.ip_address(ip)
        if a.is_private and not a.is_link_local and not a.is_loopback \
                and a not in ipaddress.ip_network("100.64.0.0/10"):
            out.append(ip)
    return sorted(out)


def ws_discover(timeout=3.0):
    found = {}
    socks = []
    for ip in local_ipv4():
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
            s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
            s.bind((ip, 0))
            s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(ip))
            s.setblocking(False)
            s.sendto(PROBE.format(id=uuid.uuid4()).encode(), ("239.255.255.250", 3702))
            socks.append(s)
        except OSError as e:
            log.info("ws-discovery on %s failed: %s", ip, e)
    end = time.time() + timeout
    while time.time() < end and socks:
        for s in socks:
            try:
                data, (src, _) = s.recvfrom(65535)
            except (BlockingIOError, OSError):
                continue
            x = data.decode("utf-8", "replace")
            xaddrs = re.findall(r"XAddrs>([^<]+)<", x)
            scopes = " ".join(re.findall(r"Scopes[^>]*>([^<]+)<", x))
            sc = lambda key: urllib.request.unquote((re.search(rf"onvif://www\.onvif\.org/{key}/(\S+)", scopes) or [None, ""])[1])
            port = 80
            if xaddrs:
                m = re.search(r"https?://[^/:]+:(\d+)/", xaddrs[0].split()[0])
                port = int(m[1]) if m else 80
            found[src] = {"ip": src, "onvif": True, "onvif_port": port, "name": sc("name"),
                          "hardware": sc("hardware"), "location": sc("location"), "rtsp": None, "via": "ONVIF"}
        time.sleep(0.05)
    for s in socks:
        s.close()
    return found


def _open(ip, port, timeout=0.5):
    with socket.socket() as s:
        s.settimeout(timeout)
        return s.connect_ex((ip, port)) == 0


def port_scan(timeout=0.5):
    """RTSP hosts on each local /24."""
    hosts = []
    for ip in local_ipv4():
        net = ipaddress.ip_network(ip + "/24", strict=False)
        hosts += [str(h) for h in net.hosts() if str(h) != ip]
    found = {}
    with cf.ThreadPoolExecutor(128) as ex:
        res = ex.map(lambda h: (h, _open(h, 554, timeout)), hosts)
        for h, ok in res:
            if ok:
                found[h] = {"ip": h, "onvif": None, "onvif_port": 80, "name": "", "hardware": "", "location": "",
                            "rtsp": True, "via": "RTSP port"}
    return found


def discover():
    t0 = time.time()
    with cf.ThreadPoolExecutor(2) as ex:
        f1, f2 = ex.submit(ws_discover), ex.submit(port_scan)
        a, b = f1.result(), f2.result()
    for ip, d in b.items():
        if ip in a:
            a[ip]["rtsp"] = True
            a[ip]["via"] = "ONVIF + RTSP"
        else:
            a[ip] = d
    out = sorted(a.values(), key=lambda d: tuple(int(p) for p in d["ip"].split(".")))
    return {"devices": out, "interfaces": local_ipv4(), "seconds": round(time.time() - t0, 1)}


def probe(ip, user, password, onvif_port=80):
    """Log in, read model, get the RTSP address, check PTZ, grab a frame."""
    r = {"ip": ip, "ok": False, "steps": []}
    step = lambda name, ok, detail="": r["steps"].append({"name": name, "ok": ok, "detail": detail})
    if not _open(ip, onvif_port, 1.5) and not _open(ip, 554, 1.5):
        step("Network", False, f"{ip} does not answer on ports {onvif_port} or 554")
        return r
    step("Network", True, f"{ip} reachable")
    c = OnvifClient(ip, onvif_port, user, password, timeout=4)
    rtsp_path = "/cam/realmonitor?channel=1&subtype=0"
    try:
        info = c.device_info()
        r["info"] = info
        step("ONVIF login", True, f"{info.get('Manufacturer', '')} {info.get('Model', '')} "
                                  f"fw {info.get('FirmwareVersion', '')}")
        profs = c.profiles()
        r["profile"] = profs[0] if profs else None
        if profs:
            x = c.call("media_service",
                       '<GetStreamUri xmlns="http://www.onvif.org/ver10/media/wsdl"><StreamSetup>'
                       '<Stream xmlns="http://www.onvif.org/ver10/schema">RTP-Unicast</Stream>'
                       '<Transport xmlns="http://www.onvif.org/ver10/schema"><Protocol>RTSP</Protocol></Transport>'
                       f'</StreamSetup><ProfileToken>{profs[0]}</ProfileToken></GetStreamUri>')
            m = re.search(r"Uri>([^<]+)<", x)
            if m:
                uri = m[1].replace("&amp;", "&")
                pm = re.match(r"rtsp://[^/]+(/.*)", uri)
                if pm:
                    rtsp_path = pm[1]
                    r["rtsp_port"] = int((re.match(r"rtsp://[^/:]+:(\d+)", uri) or [0, 554])[1])
        try:
            x, y, z, _ = c.ptz_status(r["profile"])
            r["ptz"] = True
            r["ptz_raw"] = [x, y, z]
            step("PTZ control", True, f"position {x:.3f}, {y:.3f}, zoom {z:.3f}")
        except OnvifError as e:
            r["ptz"] = False
            step("PTZ control", False, f"no PTZ ({str(e)[:60]})")
    except OnvifError as e:
        msg = str(e)
        hint = " (check username/password)" if "401" in msg or "NotAuthorized" in msg else ""
        step("ONVIF login", False, msg[:120] + hint)
    r["rtsp_path"] = rtsp_path
    os.environ.setdefault("OPENCV_FFMPEG_CAPTURE_OPTIONS", "rtsp_transport;tcp")
    import cv2
    auth = f"{user}:{password}@" if user else ""
    url = f"rtsp://{auth}{ip}:{r.get('rtsp_port', 554)}{rtsp_path}"
    cap = cv2.VideoCapture(url, cv2.CAP_FFMPEG, [cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, 6000,
                                                  cv2.CAP_PROP_READ_TIMEOUT_MSEC, 6000])
    ok, frame = (cap.read() if cap.isOpened() else (False, None))
    cap.release()
    if ok:
        h, w = frame.shape[:2]
        r["resolution"] = [w, h]
        small = cv2.resize(frame, (640, int(640 * h / w)))
        r["snapshot"] = "data:image/jpeg;base64," + base64.b64encode(cv2.imencode(".jpg", small)[1]).decode()
        step("Video stream", True, f"{w}x{h}")
    else:
        step("Video stream", False, "could not read video (credentials or stream path)")
    r["ok"] = all(s["ok"] for s in r["steps"] if s["name"] != "PTZ control")
    return r


def ground_elevation(lat, lon):
    """Ground elevation (m) from api.open-meteo.com; only called when the operator asks."""
    url = f"https://api.open-meteo.com/v1/elevation?latitude={lat:.5f}&longitude={lon:.5f}"
    with urllib.request.urlopen(url, timeout=8) as r:
        return float(json.load(r)["elevation"][0])
