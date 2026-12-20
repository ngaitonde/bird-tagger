"""Per-browser sessions.

Every browser gets a random session id in a `__Host-` cookie (Secure, HttpOnly, Path=/).
A session may hold a Nextcloud connection (server, login name, app password from
Nextcloud's Login Flow v2). Pictures opened from Nextcloud or a URL belong to the session
that opened them, so other visitors of the app can't see them.

Sessions are kept in a JSON file on the data volume (readable only by the app), so a
restart doesn't sign you out.
"""

from __future__ import annotations

import json
import os
import secrets
import threading
import time
from pathlib import Path

INSECURE = os.environ.get("INSECURE_COOKIES") == "1"  # plain-http local testing only
COOKIE = "session" if INSECURE else "__Host-session"
MAX_AGE = 60 * 60 * 24 * 90  # 90 days


class SessionStore:
    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()
        self._data: dict[str, dict] = {}
        if path.exists():
            try:
                self._data = json.loads(path.read_text())
            except ValueError:
                self._data = {}

    def _save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(self._data, f)
        tmp.replace(self.path)

    def new_id(self) -> str:
        return secrets.token_urlsafe(32)

    def get(self, sid: str) -> dict:
        with self._lock:
            return dict(self._data.get(sid, {}))

    def update(self, sid: str, **values) -> None:
        with self._lock:
            entry = self._data.setdefault(sid, {"created": time.time()})
            for k, v in values.items():
                if v is None:
                    entry.pop(k, None)
                else:
                    entry[k] = v
            entry["seen"] = time.time()
            self._save()

    def nextcloud(self, sid: str) -> dict | None:
        return self.get(sid).get("nextcloud")
