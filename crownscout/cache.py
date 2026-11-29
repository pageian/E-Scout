"""Shared download cache.

Layout (see docs/run-format.md):
    cache/lidar/<product>/<sheet>_<project>.tif   immutable
    cache/hansen/<version>/<tile>/<window>.tif    immutable
    cache/ns/<layer>/<extent-hash>.geojson        + .meta.json with fetched_at

Raw downloads never go in a run directory; runs record which cache entries
they used in their manifest.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path

import requests

ENV_VAR = "CROWNSCOUT_CACHE"
USER_AGENT = "crownscout/0.1 (habitat scouting tool)"


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


class Cache:
    def __init__(self, root: str | os.PathLike | None = None, refresh: bool = False):
        self.root = Path(root or os.environ.get(ENV_VAR) or "cache").resolve()
        self.refresh = refresh
        self.used: list[dict] = []  # entries touched this run, for the manifest
        self.session = requests.Session()
        self.session.headers["User-Agent"] = USER_AGENT

    def path(self, *parts: str) -> Path:
        p = self.root.joinpath(*parts)
        p.parent.mkdir(parents=True, exist_ok=True)
        return p

    @staticmethod
    def key(*parts) -> str:
        return hashlib.sha1(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()[:16]

    def record(self, kind: str, path: Path, source: str, fetched_at: str, hit: bool) -> None:
        self.used.append(
            {
                "kind": kind,
                "path": str(path.relative_to(self.root)),
                "source": source,
                "fetched_at": fetched_at,
                "cache_hit": hit,
            }
        )

    # -- mutable vector layers -------------------------------------------------
    def get_json(self, kind: str, rel: str, source: str, fetch) -> dict:
        """Return cached JSON at cache/<rel>, fetching with `fetch()` when missing or refreshing."""
        p = self.path(rel)
        meta_p = p.with_suffix(p.suffix + ".meta.json")
        if p.exists() and meta_p.exists() and not self.refresh:
            meta = json.loads(meta_p.read_text())
            self.record(kind, p, source, meta["fetched_at"], True)
            return json.loads(p.read_text())
        data = fetch()
        fetched = now_iso()
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(data))
        tmp.replace(p)
        meta_p.write_text(json.dumps({"fetched_at": fetched, "source": source}))
        self.record(kind, p, source, fetched, False)
        return data

    # -- immutable files ---------------------------------------------------------
    def have_file(self, kind: str, p: Path, source: str) -> bool:
        """Immutable entries (LiDAR, Hansen) are never refreshed."""
        meta_p = p.with_suffix(p.suffix + ".meta.json")
        if p.exists() and meta_p.exists():
            self.record(kind, p, source, json.loads(meta_p.read_text())["fetched_at"], True)
            return True
        return False

    def mark_file(self, kind: str, p: Path, source: str) -> None:
        fetched = now_iso()
        p.with_suffix(p.suffix + ".meta.json").write_text(json.dumps({"fetched_at": fetched, "source": source}))
        self.record(kind, p, source, fetched, False)

    def http_get(self, url: str, params: dict | None = None, *, stream: bool = False, timeout: int = 120, tries: int = 4):
        delay = 2.0
        for attempt in range(tries):
            try:
                r = self.session.get(url, params=params, stream=stream, timeout=timeout)
                if r.status_code >= 500:
                    raise requests.HTTPError(f"{r.status_code} from {url}")
                r.raise_for_status()
                return r
            except (requests.ConnectionError, requests.Timeout, requests.HTTPError) as e:
                if attempt == tries - 1 or (isinstance(e, requests.HTTPError) and e.response is not None and e.response.status_code < 500):
                    raise
                time.sleep(delay)
                delay *= 2
