"""HTTPS transport backend for JAXA temporary/alternative Himawari L2 endpoints.

Implements the same surface as :class:`FTPClient` (``listdir``, ``download``,
``close``, context manager) using Python's stdlib ``urllib.request`` so no
extra runtime dependencies are required.

Directory listings expect standard nginx/Apache HTML autoindex pages such as
``https://ghrsst.jaxa.jp/nrt/himawari/himawari/L2/PAR/021/202612/11/04/``.
"""
from __future__ import annotations

import http.client
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable, Optional, Union

from loguru import logger
from tenacity import (
    retry,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential,
)

from .config import settings
from .ftp_client import FTPClient, RemoteNotFound


_USER_AGENT = "hima-download/0.1"
_MAX_RESUME_SEGMENTS = 16

# Standard nginx autoindex line:
# <a href="H09_20261211_0400_RFL021_FLDK.02801_02401.nc">...</a>  11-Dec-2026 04:21  49002401
_AUTOINDEX_RE = re.compile(
    r'<a\s+href="([^"]+)"[^>]*>.*?</a>\s+\S+\s+\S+\s+(\d+)\s*$',
    re.IGNORECASE,
)
_CONTENT_RANGE_RE = re.compile(r"^bytes\s+(\d+)-(\d+)/(\d+|\*)$", re.IGNORECASE)

_RETRYABLE_HTTP_CODES = {408, 425, 429, 500, 502, 503, 504}


class _TransientHTTPError(OSError):
    """Retryable HTTP status (408/425/429/5xx)."""


_TRANSIENT = (
    _TransientHTTPError,
    urllib.error.URLError,
    http.client.HTTPException,
    socket.timeout,
    TimeoutError,
    ConnectionError,
    EOFError,
    OSError,
)


def _is_transient(exc: BaseException) -> bool:
    # HTTPError inherits from URLError; non-retryable 4xx must NOT be retried.
    if isinstance(exc, urllib.error.HTTPError):
        return False
    return isinstance(exc, _TRANSIENT)


def parse_autoindex_html(html: str) -> list[tuple[str, int]]:
    """Parse an nginx/HTTP autoindex page into ``[(filename, size_bytes), ...]``.

    Directories (trailing ``/`` or ``-`` size) and parent links are skipped.
    """
    out: list[tuple[str, int]] = []
    for line in html.splitlines():
        m = _AUTOINDEX_RE.search(line.strip())
        if not m:
            continue
        href, size_str = m.group(1), m.group(2)
        if not href or href.endswith("/") or href.startswith(("?", "/", "http://", "https://")):
            continue
        name = urllib.parse.unquote(href)
        if "/" in name or name in (".", ".."):
            continue
        out.append((name, int(size_str)))
    return out


def remote_path_to_url(base_url: str, remote_path: str, *, is_dir: bool = False) -> str:
    """Map a catalog remote path (``/pub/himawari/L2/...``) onto ``base_url``.

    ``/pub/himawari`` is stripped so the same catalog paths work against
    ``https://ghrsst.jaxa.jp/nrt/himawari/himawari`` without duplicating catalog logic.
    """
    base = base_url.strip().rstrip("/")
    rel = remote_path.strip()
    if rel == "/pub/himawari":
        rel = ""
    elif rel.startswith("/pub/himawari/"):
        rel = rel[len("/pub/himawari/"):]
    rel = rel.lstrip("/")
    url = f"{base}/{rel}" if rel else f"{base}/"
    if is_dir and not url.endswith("/"):
        url += "/"
    return url


def _build_opener(proxy: str) -> urllib.request.OpenerDirector:
    p = proxy.strip()
    if p.lower() in {"direct", "none"}:
        return urllib.request.build_opener(urllib.request.ProxyHandler({}))
    if p:
        return urllib.request.build_opener(urllib.request.ProxyHandler({"http": p, "https": p}))
    return urllib.request.build_opener()


class HTTPClient:
    """HTTPS client matching :class:`FTPClient`'s ``listdir`` / ``download`` contract."""

    def __init__(
        self,
        base_url: str | None = None,
        timeout: int | None = None,
        proxy: str | None = None,
    ) -> None:
        self.base_url = (base_url if base_url is not None else settings.http_base_url).strip().rstrip("/")
        if not self.base_url:
            raise RuntimeError("HIMA_HTTP_BASE_URL is empty")
        self.timeout = timeout if timeout is not None else settings.http_timeout
        self.proxy = proxy if proxy is not None else settings.http_proxy
        self._opener = _build_opener(self.proxy)

    def _open(self, url: str, headers: dict[str, str] | None = None):
        hdrs = {"User-Agent": _USER_AGENT}
        if headers:
            hdrs.update(headers)
        req = urllib.request.Request(url, headers=hdrs)
        return self._opener.open(req, timeout=self.timeout)

    def close(self) -> None:
        return None

    def listdir(self, path: str) -> list[tuple[str, int]]:
        url = remote_path_to_url(self.base_url, path, is_dir=True)

        @retry(
            retry=retry_if_exception(_is_transient),
            stop=stop_after_attempt(settings.max_retries),
            wait=wait_exponential(multiplier=settings.retry_backoff_sec, max=120),
            reraise=True,
        )
        def _fetch() -> list[tuple[str, int]]:
            try:
                with self._open(url) as resp:
                    body = resp.read().decode("utf-8", errors="replace")
            except urllib.error.HTTPError as e:
                if e.code == 404:
                    return []
                if e.code in _RETRYABLE_HTTP_CODES:
                    raise _TransientHTTPError(f"HTTP {e.code} listing {url}") from e
                raise
            return parse_autoindex_html(body)

        return _fetch()

    def download(
        self,
        remote: str,
        dest: Path,
        expected_size: int | None = None,
        on_bytes: Optional[Callable[[int], None]] = None,
    ) -> None:
        """Download ``remote`` to ``dest`` atomically with HTTP Range resume.

        Writes to ``.part`` and renames on exact size match. If a CDN/upstream
        proxy (such as Volterra ADC in front of ``ghrsst.jaxa.jp``) truncates a
        slow stream mid-file, subsequent segments resume from the existing
        ``.part`` byte offset via ``Range: bytes=<offset>-`` instead of
        discarding already-transferred data.
        """
        url = remote_path_to_url(self.base_url, remote, is_dir=False)
        dest.parent.mkdir(parents=True, exist_ok=True)
        part = dest.with_suffix(dest.suffix + ".part")

        target_size: int | None = expected_size
        offset = 0
        if part.exists():
            existing = part.stat().st_size
            if existing > 0 and (target_size is None or existing < target_size):
                offset = existing
                if on_bytes is not None:
                    on_bytes(offset)
            else:
                part.unlink(missing_ok=True)

        retried_416 = False
        for seg in range(1, _MAX_RESUME_SEGMENTS + 1):
            req_headers = {"Range": f"bytes={offset}-"} if offset > 0 else None
            before = offset
            range_ignored = False
            try:
                with self._open(url, headers=req_headers) as resp:
                    status = getattr(resp, "status", 200)
                    if offset > 0 and status == 206:
                        cr = resp.headers.get("Content-Range", "").strip()
                        m = _CONTENT_RANGE_RE.match(cr)
                        if not m or int(m.group(1)) != offset:
                            raise OSError(f"Unexpected Content-Range {cr!r} for {remote} at offset {offset}")
                        if m.group(3).isdigit():
                            total = int(m.group(3))
                            if target_size is None:
                                target_size = total
                            elif total != target_size:
                                part.unlink(missing_ok=True)
                                raise OSError(f"Size mismatch for {remote}: server total {total}, expected {target_size}")
                        mode = "ab"
                    else:
                        # Fresh 200 response (either offset == 0 or server ignored Range).
                        if offset > 0:
                            range_ignored = True
                            if on_bytes is not None:
                                on_bytes(-offset)
                            offset = 0
                            before = 0
                        cl = resp.headers.get("Content-Length")
                        if cl and cl.isdigit():
                            cl_int = int(cl)
                            if target_size is None:
                                target_size = cl_int
                            elif cl_int != target_size:
                                part.unlink(missing_ok=True)
                                raise OSError(
                                    f"Size mismatch for {remote}: Content-Length {cl_int}, expected {target_size}"
                                )
                        mode = "wb"

                    with part.open(mode) as f:
                        while True:
                            chunk = resp.read(1 << 16)
                            if not chunk:
                                break
                            f.write(chunk)
                            offset += len(chunk)
                            if on_bytes is not None:
                                on_bytes(len(chunk))
            except urllib.error.HTTPError as e:
                if e.code == 404:
                    part.unlink(missing_ok=True)
                    raise RemoteNotFound(remote) from e
                if e.code == 416 and offset > 0 and not retried_416:
                    # Stale/corrupt .part offset — discard and restart from 0 once.
                    retried_416 = True
                    part.unlink(missing_ok=True)
                    if on_bytes is not None:
                        on_bytes(-offset)
                    offset = 0
                    continue
                if e.code in _RETRYABLE_HTTP_CODES:
                    raise _TransientHTTPError(f"HTTP {e.code} downloading {url}") from e
                raise
            except _TRANSIENT as e:
                # Preserve .part if we made forward progress and resume cleanly.
                actual = part.stat().st_size if part.exists() else 0
                if (
                    not range_ignored
                    and actual > before
                    and (target_size is None or actual < target_size)
                    and seg < _MAX_RESUME_SEGMENTS
                ):
                    offset = actual
                    logger.warning(
                        f"Interrupted stream for {remote} at {actual}/{target_size} ({e}); "
                        f"resuming via Range (segment {seg + 1}/{_MAX_RESUME_SEGMENTS})"
                    )
                    continue
                raise

            actual = part.stat().st_size if part.exists() else 0
            if target_size is not None and actual > target_size:
                part.unlink(missing_ok=True)
                raise OSError(f"Size mismatch for {remote}: got {actual}, expected {target_size}")
            if target_size is not None and actual < target_size:
                if not range_ignored and actual > before and seg < _MAX_RESUME_SEGMENTS:
                    offset = actual
                    logger.warning(
                        f"Truncated stream for {remote} at {actual}/{target_size}; "
                        f"resuming via Range (segment {seg + 1}/{_MAX_RESUME_SEGMENTS})"
                    )
                    continue
                if actual == 0 or range_ignored:
                    part.unlink(missing_ok=True)
                raise OSError(f"Size mismatch for {remote}: got {actual}, expected {target_size}")
            part.replace(dest)
            return

        raise OSError(f"Exceeded max Range resume segments ({_MAX_RESUME_SEGMENTS}) for {remote}")

    def __enter__(self) -> "HTTPClient":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


RemoteClient = Union[FTPClient, HTTPClient]


def create_client() -> RemoteClient:
    """Return an HTTPClient when ``settings.use_http`` is enabled, else FTPClient."""
    if settings.use_http:
        return HTTPClient()
    return FTPClient()
