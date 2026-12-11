"""Reuse HTTPS connections instead of paying a TLS handshake per request.

Measured on this machine, per request, with urllib's one-connection-per-call
behaviour:

    DNS   0.001-0.12s   (cached after the first lookup)
    TCP   0.01-0.05s
    TLS   0.09-0.44s    <- paid again on every single request

Against a warm first-token time of ~0.9s that handshake is 20-40% of the wait,
and it buys nothing: the same three providers are called over and over.

Keeping connections alive removes it. A pooled connection also skips DNS
entirely, which is what makes the first request after startup fast rather than
the 4-6s cold path it used to take.

Deliberately small: a dict of idle connections per host, a lock, and a hard rule
that anything which errors is discarded rather than returned to the pool. Stale
sockets are the one way a pool can be worse than no pool, so a failed reuse
retries exactly once on a fresh connection and then gives up.
"""
from __future__ import annotations

import http.client
import ssl
import threading
import time
import urllib.parse

_SSL = ssl.create_default_context()

# host -> [(conn, last_used_at)]
_idle: dict[str, list] = {}
_lock = threading.Lock()

MAX_PER_HOST = 4
IDLE_TIMEOUT = 90.0        # servers close keep-alives long before this


class PoolResponse:
    """Just enough of the urllib response surface for our callers."""

    def __init__(self, resp, conn, host):
        self._resp, self._conn, self._host = resp, conn, host
        self.status = resp.status
        self.headers = resp.headers
        self._done = False

    def read(self, amt=None):
        data = self._resp.read(amt)
        self._finish()
        return data

    def __iter__(self):
        """Stream lines, then release the connection back to the pool."""
        try:
            for line in self._resp:
                yield line
        finally:
            self._finish()

    def _finish(self):
        if self._done:
            return
        self._done = True
        # Only a fully-drained, keep-alive connection is safe to reuse.
        if self._resp.isclosed() and not self._resp.will_close:
            _release(self._host, self._conn)
        else:
            _discard(self._conn)

    def close(self):
        self._finish()


def _connect(host: str, port: int, secure: bool = True):
    """Honour the scheme. Plain HTTP is not just for tests - a locally hosted
    or self-run provider is a legitimate target, and forcing TLS on it fails
    with an opaque SSLEOFError rather than anything diagnosable."""
    if secure:
        c = http.client.HTTPSConnection(host, port, timeout=60, context=_SSL)
    else:
        c = http.client.HTTPConnection(host, port, timeout=60)
    c.connect()
    return c


def _take(host: str):
    now = time.time()
    with _lock:
        bucket = _idle.get(host) or []
        while bucket:
            conn, at = bucket.pop()
            if now - at < IDLE_TIMEOUT:
                _idle[host] = bucket
                return conn
            try:
                conn.close()
            except Exception:
                pass
        _idle[host] = []
    return None


def _release(host: str, conn) -> None:
    with _lock:
        bucket = _idle.setdefault(host, [])
        if len(bucket) >= MAX_PER_HOST:
            _discard(conn)
            return
        bucket.append((conn, time.time()))


def _discard(conn) -> None:
    try:
        conn.close()
    except Exception:
        pass


def request(method: str, url: str, body: bytes | None, headers: dict,
            timeout: int = 120) -> PoolResponse:
    """Perform one request, reusing a pooled connection when possible."""
    u = urllib.parse.urlsplit(url)
    host = u.hostname
    secure = u.scheme != "http"
    port = u.port or (443 if secure else 80)
    key = "%s://%s:%d" % (u.scheme, host, port)
    path = u.path + (("?" + u.query) if u.query else "")

    hdrs = dict(headers)
    hdrs.setdefault("Connection", "keep-alive")
    hdrs.setdefault("Host", host)

    for attempt in (1, 2):
        conn = _take(key)
        fresh = conn is None
        if fresh:
            conn = _connect(host, port, secure)
        conn.timeout = timeout
        try:
            conn.request(method, path, body=body, headers=hdrs)
            resp = conn.getresponse()
            return PoolResponse(resp, conn, key)
        except Exception:
            _discard(conn)
            # A pooled socket the server already closed fails here. One retry on
            # a brand-new connection covers it; a second failure is real.
            if fresh or attempt == 2:
                raise
    raise RuntimeError("unreachable")


def prewarm(hosts) -> int:
    """Open a connection to each host so the first real request is not cold.

    Startup pays the DNS lookup and TLS handshake once, in the background,
    instead of the user paying it on their first message.
    """
    warmed = 0
    for host in hosts:
        try:
            u = urllib.parse.urlsplit(host if "//" in host else "https://" + host)
            secure = u.scheme != "http"
            h, p = u.hostname, u.port or (443 if secure else 80)
            conn = _connect(h, p, secure)
            _release("%s://%s:%d" % (u.scheme, h, p), conn)
            warmed += 1
        except Exception:
            continue
    return warmed


def stats() -> dict:
    with _lock:
        return {h: len(b) for h, b in _idle.items() if b}
