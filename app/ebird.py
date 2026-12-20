"""eBird links for bird tags: "Baya Weaver" -> https://ebird.org/species/baywea1.

Names are matched against eBird's taxonomy (downloaded once from the public eBird API,
cached on the data volume and refreshed monthly). Every name resolved is added to a small
database, `ebird_species.json` on the data volume, which grows as pictures are tagged:

    {"baya weaver": {"name": "Baya Weaver", "code": "baywea1", "added": 1797773958.0}, ...}

Lookups never wait on the network: until the taxonomy has loaded, only names already in
the database get a link.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import os
import re
import threading
import time
from pathlib import Path

import httpx

log = logging.getLogger("bird-tagger.ebird")

TAXONOMY_URL = "https://api.ebird.org/v2/ref/taxonomy/ebird?fmt=csv&locale=en"
REFRESH_AFTER = 30 * 24 * 3600  # re-download the taxonomy monthly
RETRY_AFTER = 3600  # after a failed download
SPECIES_URL = "https://ebird.org/species/{code}"

# British spellings Claude may use, as eBird (American English) writes them.
_SPELLING = [(r"\bgrey\b", "gray"), (r"\bcolour", "color"), (r"\bharbour\b", "harbor")]


def _norm(name: str) -> str:
    s = name.lower().replace("’", "'")
    for pat, rep in _SPELLING:
        s = re.sub(pat, rep, s)
    s = re.sub(r"[-'.,]", " ", s)
    return " ".join(s.split())


class EBird:
    def __init__(self, data_dir: Path):
        self.db_path = data_dir / "ebird_species.json"
        self.taxonomy_path = data_dir / "ebird_taxonomy.csv"
        self._lock = threading.Lock()
        self._db: dict[str, dict] = {}
        self._index: dict[str, tuple[str, str]] | None = None  # normalised name -> (name, code)
        self._loading = False
        self._failed_at = 0.0
        if self.db_path.exists():
            try:
                self._db = json.loads(self.db_path.read_text())
            except ValueError:
                log.warning("ignoring unreadable %s", self.db_path.name)

    # ------------------------------------------------------------ taxonomy

    def start(self) -> None:
        """Load (or download) the taxonomy in the background."""
        with self._lock:
            if self._loading or (self._failed_at and time.time() - self._failed_at < RETRY_AFTER):
                return
            self._loading = True
        threading.Thread(target=self._load, daemon=True).start()

    def _load(self) -> None:
        try:
            p = self.taxonomy_path
            if not p.exists() or time.time() - p.stat().st_mtime > REFRESH_AFTER:
                try:
                    resp = httpx.get(TAXONOMY_URL, timeout=60, follow_redirects=True)
                    resp.raise_for_status()
                    tmp = p.with_suffix(".tmp")
                    tmp.write_bytes(resp.content)
                    tmp.replace(p)
                    log.info("downloaded the eBird taxonomy")
                except httpx.HTTPError as e:
                    if not p.exists():
                        raise
                    log.warning("couldn't refresh the eBird taxonomy (%s); using the cached copy", e)
            index: dict[str, tuple[str, str]] = {}
            # Species first, so a species wins over a subspecies group or hybrid of the same name.
            rows = list(csv.DictReader(io.StringIO(p.read_text(encoding="utf-8"))))
            for row in sorted(rows, key=lambda r: r.get("CATEGORY") != "species"):
                name, code = row.get("COMMON_NAME", ""), row.get("SPECIES_CODE", "")
                if name and code:
                    index.setdefault(_norm(name), (name, code))
            with self._lock:
                self._index = index
                self._failed_at = 0.0
        except Exception as e:  # noqa: BLE001 - links are a nice-to-have; never break the app
            log.warning("eBird taxonomy unavailable: %s", e)
            with self._lock:
                self._failed_at = time.time()
        finally:
            with self._lock:
                self._loading = False

    # ------------------------------------------------------------ lookups

    def links(self, names: list[str]) -> dict[str, str]:
        """{name: eBird species page} for the names eBird knows; adds new ones to the database."""
        out: dict[str, str] = {}
        added = False
        with self._lock:
            index = self._index
            for name in names:
                key = name.strip().lower()
                if not key:
                    continue
                entry = self._db.get(key)
                if entry is None and index is not None:
                    hit = index.get(_norm(name))
                    if hit:
                        entry = {"name": hit[0], "code": hit[1], "added": time.time()}
                        self._db[key] = entry
                        added = True
                if entry:
                    out[name] = SPECIES_URL.format(code=entry["code"])
            if added:
                self._save()
        if index is None and len(out) < len({n for n in names if n.strip()}):
            self.start()
        return out

    def _save(self) -> None:
        tmp = self.db_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._db, indent=1, sort_keys=True))
        os.replace(tmp, self.db_path)
