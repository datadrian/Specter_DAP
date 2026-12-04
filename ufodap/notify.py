"""Push alerts to phones through ntfy (https://ntfy.sh): free, no account, no API key.

The operator picks a hard-to-guess topic name, installs the ntfy app and subscribes to
that topic. UFO DAP then posts a short text message to it. Off unless a topic is set.
Only the alert text is sent (camera name, classification, direction) - never video or
the site position.
"""
import logging
import secrets
import threading
import time
import urllib.request

log = logging.getLogger("ufodap.notify")


def new_topic():
    return "ufodap-" + secrets.token_urlsafe(9).replace("_", "x").replace("-", "y")


class Notifier:
    def __init__(self, cfg):
        self.c = cfg.get("notify", {})
        self.last = {}
        self.sent = 0
        self.error = ""

    @property
    def enabled(self):
        return bool(self.c.get("ntfy_topic", "").strip())

    def send(self, kind, title, body, priority="default", tags="", min_gap=20.0):
        """kind: unidentified | event | session | test. Returns True if queued."""
        if not self.enabled or (kind != "test" and not self.c.get(kind, True)):
            return False
        now = time.time()
        if kind != "test" and now - self.last.get(kind, 0) < min_gap:
            return False
        self.last[kind] = now
        threading.Thread(target=self._post, args=(title, body, priority, tags), daemon=True).start()
        return True

    def _post(self, title, body, priority, tags):
        url = self.c.get("ntfy_server", "https://ntfy.sh").rstrip("/") + "/" + self.c["ntfy_topic"].strip()
        hdr = {"Title": title.encode("ascii", "replace").decode(), "Priority": priority}
        if tags:
            hdr["Tags"] = tags
        try:
            req = urllib.request.Request(url, body.encode("utf-8"), hdr, method="POST")
            urllib.request.urlopen(req, timeout=8).read()
            self.sent += 1
            self.error = ""
        except Exception as e:
            self.error = str(e)[:100]
            log.warning("push alert failed: %s", self.error)
