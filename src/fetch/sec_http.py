"""HTTP access to SEC EDGAR: identification header, rate limit and retries.

The SEC asks for a User-Agent with a name and an email (SEC_USER_AGENT in .env) and at
most 10 requests per second; we stay at 5.5 per second for the whole process.
"""
import gzip
import logging
import os
import threading
import time
import urllib.error
import urllib.request
from email.utils import formatdate, parsedate_to_datetime
from pathlib import Path
from typing import Optional

from src.paths import env_file
from src.screening.config.settings import settings

logger = logging.getLogger(__name__)

RATE_PER_SEC = 5.5


class TokenBucketLimiter:
    """Thread-safe limiter: at most rate_per_sec requests per second."""

    def __init__(self, rate_per_sec: float = RATE_PER_SEC) -> None:
        self._min_interval = 1.0 / rate_per_sec
        self._lock = threading.Lock()
        self._next_allowed = 0.0

    def wait(self) -> None:
        with self._lock:
            now = time.monotonic()
            if now < self._next_allowed:
                sleep_s = self._next_allowed - now
                self._next_allowed += self._min_interval
            else:
                sleep_s = 0.0
                self._next_allowed = now + self._min_interval
        if sleep_s > 0:
            time.sleep(sleep_s)


LIMITER = TokenBucketLimiter()


def user_agent() -> str:
    ua = (settings.SEC_USER_AGENT or "").strip()
    low = ua.lower()
    if not ua or "@" not in ua or "example" in low or "ejemplo" in low:
        raise RuntimeError(
            f"SEC_USER_AGENT is not set in {env_file()} (the SEC requires your name and email; "
            "the example value does not count)."
        )
    return ua


def fetch_sec_bytes(url: str, max_retries: int = 4) -> Optional[bytes]:
    """GET url; None on 404 or after max_retries failures."""
    headers = {"User-Agent": user_agent(), "Accept-Encoding": "gzip"}
    for attempt in range(max_retries):
        LIMITER.wait()
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=35) as resp:
                raw = resp.read()
                if resp.headers.get("Content-Encoding") == "gzip":
                    raw = gzip.decompress(raw)
                return raw
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            if e.code in (403, 429, 500, 502, 503, 504) and attempt < max_retries - 1:
                time.sleep(2.0 * (attempt + 1))
                continue
            logger.warning(f"SEC request failed ({e.code}): {url}")
            return None
        except Exception as e:
            if attempt < max_retries - 1:
                time.sleep(2.0 * (attempt + 1))
                continue
            logger.warning(f"SEC request failed ({e}): {url}")
            return None
    return None


def _readable(path: Path) -> bool:
    """A .zip whose central directory opens (a truncated or damaged archive does not); other files: not empty."""
    if path.suffix.lower() != ".zip" and not path.name.lower().endswith(".zip.part"):
        return path.stat().st_size > 0
    import zipfile
    try:
        with zipfile.ZipFile(path) as z:
            return bool(z.infolist())
    except (zipfile.BadZipFile, OSError):
        return False


def download_if_newer(url: str, dest: Path) -> bool:
    """Downloads url to dest when the SEC copy is newer than the local file.

    Uses If-Modified-Since with the local file's modification time and sets the file's
    time to the server's Last-Modified. Returns True when a new file was written.
    """
    headers = {"User-Agent": user_agent()}
    if dest.exists() and dest.stat().st_size > 0 and _readable(dest):
        headers["If-Modified-Since"] = formatdate(dest.stat().st_mtime, usegmt=True)
    elif dest.exists():
        logger.warning(f"{dest} is empty or damaged: downloading it again.")
    LIMITER.wait()
    req = urllib.request.Request(url, headers=headers)
    try:
        resp = urllib.request.urlopen(req, timeout=120)
    except urllib.error.HTTPError as e:
        if e.code == 304:
            logger.info(f"{dest.name} is up to date.")
            return False
        raise
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    total = int(resp.headers.get("Content-Length") or 0)
    logger.info(f"Downloading {url} ({total / 1e6:.0f} MB)...")
    done = 0
    try:
        with resp, open(tmp, "wb") as f:
            while chunk := resp.read(8 * 1024 * 1024):
                f.write(chunk)
                done += len(chunk)
        if total and done != total:
            raise RuntimeError(f"Incomplete download of {url}: {done} of {total} bytes")
        if not _readable(tmp):
            raise RuntimeError(f"Downloaded {dest.name} cannot be read (damaged archive); the previous copy is kept")
    except BaseException:
        tmp.unlink(missing_ok=True)   # never leave a partial file of ~1.4 GB behind
        raise
    os.replace(tmp, dest)
    last_modified = resp.headers.get("Last-Modified")
    if last_modified:
        ts = parsedate_to_datetime(last_modified).timestamp()
        os.utime(dest, (ts, ts))
    logger.info(f"Downloaded {dest} ({done / 1e6:.0f} MB).")
    return True
