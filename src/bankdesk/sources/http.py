"""The shared HTTP layer for every public data source.

Fair access is enforced here, in one place, so no caller can skip it:

- **SEC EDGAR** (www.sec.gov, data.sec.gov, efts.sec.gov): every request carries the declared
  SEC_USER_AGENT and nothing else as its identity. All SEC hosts share one rate limit, at most
  SEC_RATE_PER_SECOND (5/s, half of SEC's 10/s ceiling), enforced across threads *and*
  processes on this machine with a file lock. A 403 from SEC means we're blocked or over the
  limit: the client raises SECAccessBlocked, stops all SEC traffic for the process, and never
  retries under another identity. Report it; don't work around it.
- **ClinicalTrials.gov** and **openFDA**: a generic client name, a polite rate limit, and
  retry with backoff on 429/5xx.

Responses are cached on disk under .cache/http so re-runs don't re-hit the sources. Callers
pass max_age to bound staleness; max_age=0 forces a fresh fetch (the checker does this, so it
re-reads the live source rather than trusting what the analyst saw).
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

import httpx

from bankdesk import __version__
from bankdesk.settings import CACHE_DIR, sec_user_agent

SEC_HOSTS = frozenset({"www.sec.gov", "data.sec.gov", "efts.sec.gov"})
SEC_RATE_PER_SECOND = 5.0
SEC_MAX_RATE_PER_SECOND = 10.0  # SEC's published ceiling; never configurable above this

GENERIC_USER_AGENT = f"bankDesk/{__version__}"

# Per-source politeness for the non-SEC public APIs.
HOST_RATES: dict[str, float] = {
    "clinicaltrials.gov": 5.0,
    "api.fda.gov": 3.0,  # openFDA allows 240/min without a key
}

RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
MAX_ATTEMPTS = 4


class SourceError(RuntimeError):
    """A public source returned an error we can't recover from."""


class SECAccessBlocked(SourceError):
    """SEC refused a request (403). Stop all SEC traffic and report; never retry around it."""


class NotFound(SourceError):
    """The source has no such record (404)."""


@dataclass(frozen=True)
class Fetched:
    url: str
    status: int
    body: bytes
    fetched_at: datetime
    from_cache: bool
    content_type: str = ""

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.body).hexdigest()

    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")

    def json(self):
        return json.loads(self.body)

    def evidence(self) -> dict:
        """What a run record keeps about a fetch: where, when, and a hash of what came back."""
        return {
            "url": self.url,
            "status": self.status,
            "fetched_at": self.fetched_at.isoformat(),
            "from_cache": self.from_cache,
            "sha256": self.sha256,
            "bytes": len(self.body),
        }


class IntervalLimiter:
    """At most `per_second` requests, enforced across threads and processes.

    The time of the last request lives in a file; each caller takes an exclusive lock on it,
    sleeps until one interval has passed since that time, then records its own.
    """

    def __init__(self, name: str, per_second: float, lock_dir: Path):
        if per_second <= 0:
            raise ValueError("per_second must be positive")
        self.interval = 1.0 / per_second
        self.path = lock_dir / f"ratelimit-{name}"
        self._thread_lock = threading.Lock()

    def wait(self) -> None:
        with self._thread_lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.path, "a+") as f:
                fcntl.flock(f, fcntl.LOCK_EX)
                try:
                    f.seek(0)
                    raw = f.read().strip()
                    last = float(raw) if raw else 0.0
                    now = time.time()
                    delay = last + self.interval - now
                    if delay > 0:
                        time.sleep(delay)
                        now = time.time()
                    f.seek(0)
                    f.truncate()
                    f.write(repr(now))
                    f.flush()
                finally:
                    fcntl.flock(f, fcntl.LOCK_UN)


class DiskCache:
    """URL-keyed response cache: <sha>.meta.json plus <sha>.body."""

    def __init__(self, root: Path):
        self.root = root

    def _paths(self, url: str) -> tuple[Path, Path]:
        key = hashlib.sha256(url.encode()).hexdigest()
        d = self.root / key[:2]
        return d / f"{key}.meta.json", d / f"{key}.body"

    def get(self, url: str, max_age: timedelta | None) -> Fetched | None:
        if max_age is not None and max_age <= timedelta(0):
            return None
        meta_p, body_p = self._paths(url)
        if not meta_p.exists() or not body_p.exists():
            return None
        meta = json.loads(meta_p.read_text())
        fetched_at = datetime.fromisoformat(meta["fetched_at"])
        if max_age is not None and datetime.now(timezone.utc) - fetched_at > max_age:
            return None
        return Fetched(
            url=url,
            status=meta["status"],
            body=body_p.read_bytes(),
            fetched_at=fetched_at,
            from_cache=True,
            content_type=meta.get("content_type", ""),
        )

    def put(self, f: Fetched) -> None:
        meta_p, body_p = self._paths(f.url)
        meta_p.parent.mkdir(parents=True, exist_ok=True)
        body_p.write_bytes(f.body)
        meta_p.write_text(
            json.dumps(
                {
                    "url": f.url,
                    "status": f.status,
                    "fetched_at": f.fetched_at.isoformat(),
                    "content_type": f.content_type,
                }
            )
        )


class PublicHTTP:
    """The one HTTP client every source uses. Thread-safe; share a single instance per run."""

    def __init__(
        self,
        cache_dir: Path | None = None,
        sec_rate: float = SEC_RATE_PER_SECOND,
        transport: httpx.BaseTransport | None = None,
    ):
        if sec_rate > SEC_MAX_RATE_PER_SECOND:
            raise ValueError(f"SEC rate {sec_rate}/s exceeds SEC's {SEC_MAX_RATE_PER_SECOND}/s limit")
        root = cache_dir or CACHE_DIR
        self.cache = DiskCache(root / "http")
        self._limiters: dict[str, IntervalLimiter] = {"sec": IntervalLimiter("sec", sec_rate, root)}
        for host, rate in HOST_RATES.items():
            self._limiters[host] = IntervalLimiter(host, rate, root)
        self._client = httpx.Client(
            timeout=httpx.Timeout(60.0, connect=15.0),
            follow_redirects=True,
            transport=transport,
        )
        self._sec_blocked: str | None = None
        self._lock = threading.Lock()
        self.fetch_log: list[dict] = []  # evidence for the run record

    def close(self) -> None:
        self._client.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    # -- identity and pacing ------------------------------------------------------------

    def _headers_for(self, host: str) -> dict[str, str]:
        if host in SEC_HOSTS:
            return {"User-Agent": sec_user_agent(), "Accept-Encoding": "gzip, deflate"}
        return {"User-Agent": GENERIC_USER_AGENT}

    def _limiter_for(self, host: str) -> IntervalLimiter | None:
        if host in SEC_HOSTS:
            return self._limiters["sec"]
        return self._limiters.get(host)

    # -- the request --------------------------------------------------------------------

    def get(
        self,
        url: str,
        params: dict | None = None,
        max_age: timedelta | None = timedelta(hours=12),
    ) -> Fetched:
        """GET a public URL, from cache when fresh enough. Raises NotFound on 404."""
        full_url = str(httpx.URL(url, params=params)) if params else url
        host = urlparse(full_url).hostname or ""

        cached = self.cache.get(full_url, max_age)
        if cached is not None:
            self._log(cached)
            return cached

        if host in SEC_HOSTS and self._sec_blocked:
            raise SECAccessBlocked(f"SEC access stopped earlier in this run: {self._sec_blocked}")

        headers = self._headers_for(host)
        limiter = self._limiter_for(host)
        last_exc: Exception | None = None
        for attempt in range(1, MAX_ATTEMPTS + 1):
            if limiter:
                limiter.wait()
            try:
                resp = self._client.get(full_url, headers=headers)
            except httpx.TransportError as e:
                last_exc = e
                time.sleep(min(2**attempt, 20))
                continue

            if host in SEC_HOSTS and resp.status_code == 403:
                reason = f"403 from {host} for {full_url}: {resp.text[:300]!r}"
                with self._lock:
                    self._sec_blocked = reason
                raise SECAccessBlocked(reason)
            if resp.status_code == 404:
                raise NotFound(f"404 for {full_url}")
            if resp.status_code in RETRY_STATUSES and attempt < MAX_ATTEMPTS:
                retry_after = resp.headers.get("Retry-After")
                delay = float(retry_after) if retry_after and retry_after.isdigit() else min(2**attempt, 30)
                time.sleep(delay)
                continue
            if resp.status_code >= 400:
                raise SourceError(f"{resp.status_code} for {full_url}: {resp.text[:300]!r}")

            fetched = Fetched(
                url=full_url,
                status=resp.status_code,
                body=resp.content,
                fetched_at=datetime.now(timezone.utc),
                from_cache=False,
                content_type=resp.headers.get("content-type", ""),
            )
            self.cache.put(fetched)
            self._log(fetched)
            return fetched

        raise SourceError(f"giving up on {full_url} after {MAX_ATTEMPTS} attempts: {last_exc}")

    def _log(self, f: Fetched) -> None:
        with self._lock:
            self.fetch_log.append(f.evidence())
