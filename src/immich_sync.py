#!/usr/bin/env python3
"""
Immich → Amazon Photos sync.

Backs up photos (and optionally videos) from Immich to Amazon Photos using the
(unofficial) Amazon Drive v1 API directly. Zero external dependencies -
stdlib only.

Features:
  - One-way sync from Immich albums and/or the whole Immich library
    (IMMICH_LIBRARY=true) into Amazon Photos, optionally into a target album
    (AP_ALBUM_NAME), a destination folder (AP_PARENT_FOLDER) and one mirrored
    Amazon album per Immich album (MIRROR_ALBUMS=true)
  - Two sync modes: 'mirror' (Amazon follows Immich) and 'accumulate'
    (photos stay after they leave Immich, e.g. a larger Echo Show pool)
  - Deletion: in mirror mode assets that left every source are removed from
    the album and (optionally) trashed - guarded by a deletion brake and by
    completeness checks of every Immich listing. In accumulate mode nothing is
    deleted unless an explicit PRUNE_MODE policy selects it.
  - Favorites (FAVORITES=add_only|mirror), Apple Live Photo pairs
    (LIVE_PHOTO_MODE=original_pair), an upload bandwidth cap, a video budget
    and optional parallel uploads
  - State tracking: maps Immich asset IDs → Amazon node IDs in a JSON file,
    with first-added / last-seen timestamps for age- and count-based pruning
  - Deduplication: skips assets already synced (by ID); upload conflicts are
    resolved by MD5 so existing Amazon nodes are adopted, not duplicated
  - Region aware: amazon.de by default, any TLD via AP_TLD
  - Device login (optional): register once as a device of the Amazon account and
    get fresh cookies before every run, instead of copying browser cookies
"""

import base64
import getpass
import gzip
import hashlib
import json
import logging
import logging.handlers
import math
import mimetypes
import os
import posixpath
import random
import re
import stat
import zlib
import sys
import tempfile
import threading
import time
import uuid
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from urllib.error import HTTPError
from urllib.parse import parse_qs, quote, urlencode, urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from urllib.request import HTTPRedirectHandler, Request, build_opener, install_opener, urlopen

# Constants

AMAZON_BASE_PARAMS = "asset=ALL&tempLink=false&resourceVersion=V2&ContentType=JSON"
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36"
)

# Upload hosts per region, taken from the amazon-photos library
# (trevorhobenshield/amazon_photos, AmazonPhotos.determine_cdproxy).
AMAZON_CONTENT_NA = "https://content-na.drive.amazonaws.com/cdproxy"
AMAZON_CONTENT_EU = "https://content-eu.drive.amazonaws.com/cdproxy"
NA_TLDS = {"com", "ca"}
EU_TLDS = {
    "at", "be", "bg", "hr", "ch", "cy", "cz", "dk", "ee", "fi", "fr", "de",
    "gr", "hu", "is", "ie", "it", "li", "lv", "lt", "lu", "mt", "no", "nl",
    "pl", "pt", "ro", "sk", "si", "es", "se", "uk", "co.uk",
}

MIN_IMMICH_VERSION = (3, 2)
IMMICH_PAGE_SIZE = 1000  # max allowed by POST /search/metadata
AMAZON_PAGE_SIZE = 200  # max nodes per GET /nodes request
AMAZON_MAX_OFFSET = 9999  # Amazon refuses offset + limit > 9999
# Amazon caps the `value` array of an album-children PATCH at 25 members
# ("Member must have length less than or equal to 25"). Exceeding it returns
# HTTP 400 and forces a slow one-by-one fallback, so stay at the real limit.
AMAZON_BATCH_SIZE = 25  # nodes per album/trash PATCH (Amazon hard cap is 25)
DOWNLOAD_CHUNK = 1024 * 1024
STATE_VERSION = 4

SYNC_MODES = ("mirror", "accumulate")
FAVORITE_MODES = ("off", "add_only", "mirror")
LIVE_PHOTO_MODES = ("still_only", "original_pair")
MAX_UPLOAD_WORKERS = 8

# Camera RAW extensions skipped with SKIP_RAW=true (Echo Show cannot display them)
RAW_EXTENSIONS = frozenset({
    ".3fr", ".ari", ".arw", ".bay", ".cr2", ".cr3", ".crw", ".dcr", ".dng", ".erf",
    ".fff", ".gpr", ".iiq", ".k25", ".kdc", ".mef", ".mos", ".mrw", ".nef", ".nrw",
    ".orf", ".pef", ".raf", ".raw", ".rw2", ".rwl", ".sr2", ".srf", ".srw", ".x3f",
})

# Amazon calls that are safe to repeat (reads, and set-style PATCHes on album
# children / trash) are retried on these statuses with exponential backoff.
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
RETRY_MAX_DELAY = 300.0  # longest single wait while Amazon is busy
BUSY_GIVE_UP_SECONDS = 20 * 60  # Amazon busy this long without a single answer: stop the run
NO_ACCESS_CODE = "APP_ID_DOES_NOT_HAVE_ACCESS"
PRUNE_MODES = ("none", "max_count", "keep_recent", "both")

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_DELETE_BLOCKED = 2
EXIT_AUTH = 3

UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)

# Runtime config (populated by _configure())

IMMICH_URL: str = ""
ALBUMS_TO_SYNC: list[str] = []
AP_HEADERS: dict[str, str] = {}
IMMICH_HEADERS: dict[str, str] = {}
AMAZON_DRIVE_URL: str = ""
AMAZON_CONTENT_URL: str = ""
AP_ALBUM_NAME: str = ""
DELETE_MODE: str = "trash"
SYNC_MODE: str = "mirror"
PRUNE_MODE: str = "none"
PRUNE_MAX_COUNT: int = 0
PRUNE_KEEP_RECENT_DAYS: float = 0
DRY_RUN: bool = False
MAX_DELETE_FRACTION: float = 0.2
# The fraction limit only applies once more than this many deletions are planned, so
# deleting a few files from a small library is never held back by the percentage.
# Removing *everything* that is tracked is always checked against the fraction.
DELETE_FRACTION_MIN_COUNT = 10
MAX_DELETE_COUNT: int = 50
MAX_FILE_BYTES: int = 200 * 1024 * 1024
SYNC_TYPES: set[str] = {"IMAGE"}
HEALTHCHECK_URL: str = ""
STATE_DIR: Path = Path("/data")
STATE_FILE: Path = Path("/data/state.json")
AMAZON_TLD: str = "de"
DEVICE_FILE: Path = Path("/data/amazon_device.json")
AUTH_MODE: str = "cookies"  # "cookies" (copied from the browser) or "device" (device login)
ALL_ALBUMS: bool = False  # IMMICH_ALBUMS=* syncs every album the API key can read
SKIP_RAW: bool = False
INCLUDE_ARCHIVED: bool = True
EXCLUDED_TAGS: list[str] = []  # tag names, values ("Parent/Child") or UUIDs
TRANSFER_WINDOW: tuple[int, int] | None = None  # (start, end) in minutes after local midnight
TRANSFER_TZ: ZoneInfo | None = None
DIRECT_ROOTS: list[tuple[str, str]] = []  # (Immich path prefix, local dir), longest first
AMAZON_MAX_RETRIES: int = 3
LIBRARY_MODE: bool = False  # IMMICH_LIBRARY=true backs up every asset the API key's user owns
MIRROR_ALBUMS: bool = False  # one Amazon album per Immich source album
MIRROR_ALBUM_PREFIX: str = ""
AP_PARENT_FOLDER: str = ""  # upload into this folder under the Amazon root instead of the root
FAVORITES: str = "off"
LIVE_PHOTO_MODE: str = "still_only"
MAX_UPLOAD_BYTES_PER_SEC: float = 0  # 0 = unlimited
VIDEO_USAGE_LIMIT_BYTES: int = 0  # 0 = no video budget
UPLOAD_WORKERS: int = 1

SOURCE_COUNTS: dict[str, int] = {}  # where originals came from this run: direct / api
_SOURCE_LOCK = threading.Lock()

# Values that must never show up in logs (see _RedactingFormatter)
_SECRETS: set[str] = set()

log = logging.getLogger("immich_sync")


class ConfigError(Exception):
    """Invalid or missing configuration."""


class FatalError(Exception):
    """Unrecoverable problem - abort the run before touching anything."""


class SkipAsset(Exception):
    """Asset is deliberately not synced in this run (e.g. too large)."""


class AmazonError(Exception):
    """Non-2xx response from Amazon. `body` holds (a prefix of) the response."""

    def __init__(self, code: int, body: str = ""):
        self.code = code
        self.body = body
        super().__init__(f"HTTP {code}: {body[:200]}")


class AmazonNoAccess(AmazonError):
    """403 APP_ID_DOES_NOT_HAVE_ACCESS: the item belongs to another Amazon app (for example an
    album made by Alexa, a Fire TV, Kindle or a family vault) that Amazon Photos' web app may
    not open. The sign-in is fine; only that item is skipped."""

    def __init__(self, code: int, body: str = ""):
        super().__init__(code, body)
        self.args = (f"HTTP {code}: Amazon doesn't let Amazon Photos open this item "
                     "(it belongs to another Amazon app)",)


class AmazonUnavailable(BaseException):
    """Amazon kept answering "busy" (HTTP 429/5xx) for BUSY_GIVE_UP_SECONDS. A BaseException
    so that the per-asset error handling doesn't swallow it: the run stops (everything done so
    far is kept) and the next run carries on."""


class AmazonAuthError(AmazonError):
    """401/403 from Amazon - cookies expired or invalid, or the device login was revoked."""


# Configuration


def _env(name: str, default: str | None = None) -> str | None:
    """Read NAME, or the contents of the file named by NAME_FILE (Docker secrets)."""
    file_path = os.getenv(f"{name}_FILE")
    if file_path:
        try:
            return Path(file_path).read_text(encoding="utf-8").strip()
        except OSError as e:
            raise ConfigError(f"cannot read {name}_FILE: {e.strerror}") from None
    value = os.getenv(name)
    return value if value else default


def _require_env(name: str) -> str:
    """Get a required setting or raise with a clear message."""
    value = _env(name)
    if not value:
        raise ConfigError(f"required environment variable {name} (or {name}_FILE) is not set")
    return value


def _secret(name: str) -> str:
    """Required setting that must never be logged and must be a safe header value."""
    value = _require_env(name)
    if any(ch in value for ch in "\r\n;") or not value.isprintable():
        raise ConfigError(f"{name} contains characters that are not allowed in a cookie/header")
    _SECRETS.add(value)
    return value


def _env_bool(name: str, default: bool = False) -> bool:
    value = _env(name)
    if value is None:
        return default
    if value.lower() in ("1", "true", "yes", "on"):
        return True
    if value.lower() in ("0", "false", "no", "off"):
        return False
    raise ConfigError(f"{name} must be true or false")


def _env_number(name: str, default: float, cast=float):
    value = _env(name)
    if value is None:
        return default
    try:
        number = cast(value)
    except ValueError:
        raise ConfigError(f"{name} must be a number") from None
    if not math.isfinite(number) or number < 0:
        raise ConfigError(f"{name} must be a finite, non-negative number")
    return number


def _http_url(name: str, value: str, *, https_only: bool = False) -> str:
    parts = urlsplit(value)
    allowed = ("https",) if https_only else ("http", "https")
    if parts.scheme not in allowed or not parts.netloc:
        raise ConfigError(f"{name} must be an {' or '.join(allowed)} URL")
    return value.rstrip("/")


def region_settings(tld: str) -> dict[str, str | None]:
    """Derive Amazon hosts and cookie names from a TLD such as 'de' or 'co.uk'."""
    tld = tld.strip().lower().lstrip(".")
    if not re.fullmatch(r"[a-z]{2,3}(\.[a-z]{2,3})?", tld):
        raise ConfigError(f"AP_TLD '{tld}' is not a valid Amazon top-level domain")
    # amazon.com uses "-main", every other marketplace "-acb<country>"
    # (e.g. amazon.de → ubid-acbde / at-acbde, amazon.co.uk → ubid-acbuk / at-acbuk)
    suffix = "main" if tld == "com" else "acb" + tld.rsplit(".", 1)[-1]
    if tld in NA_TLDS:
        content_url = AMAZON_CONTENT_NA
    elif tld in EU_TLDS:
        content_url = AMAZON_CONTENT_EU
    else:
        content_url = None
    return {
        "tld": tld,
        "drive_url": f"https://www.amazon.{tld}/drive/v1",
        "content_url": content_url,
        "ubid_key": f"ubid-{suffix}",
        "at_key": f"at-{suffix}",
    }


def _parse_transfer_window(value: str | None, tz_name: str):
    """'23:00-06:00' → ((1380, 360), ZoneInfo). Start inclusive, end exclusive."""
    if not value:
        return None, None
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*", value)
    if not m:
        raise ConfigError("TRANSFER_WINDOW must look like 23:00-06:00")
    h1, m1, h2, m2 = (int(g) for g in m.groups())
    if h1 > 23 or h2 > 23 or m1 > 59 or m2 > 59:
        raise ConfigError("TRANSFER_WINDOW times must be between 00:00 and 23:59")
    start, end = h1 * 60 + m1, h2 * 60 + m2
    if start == end:
        raise ConfigError("TRANSFER_WINDOW start and end must differ")
    try:
        tz = ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError):
        raise ConfigError(f"TRANSFER_TIMEZONE '{tz_name}' is not a known time zone") from None
    return (start, end), tz


def transfer_window_open(now: datetime | None = None) -> bool:
    """True when uploads may start. Windows may cross midnight (23:00-06:00)."""
    if TRANSFER_WINDOW is None:
        return True
    local = (now or datetime.now(timezone.utc)).astimezone(TRANSFER_TZ)
    minute = local.hour * 60 + local.minute
    start, end = TRANSFER_WINDOW
    if start < end:
        return start <= minute < end
    return minute >= start or minute < end


def _parse_direct_roots(value: str) -> list[tuple[str, str]]:
    """'/data=/immich,/ext=/photos' → [(immich prefix, local dir)], longest prefix first."""
    roots: dict[str, str] = {}
    for entry in (e.strip() for e in value.split(",")):
        if not entry:
            continue
        immich_path, sep, local_path = (p.strip() for p in entry.partition("="))
        if not sep:
            raise ConfigError(f"DIRECT_ROOTS entry '{entry}' must look like /immich/path=/local/path")
        for path in (immich_path, local_path):
            if not path.startswith("/") or posixpath.normpath(path) != path:
                raise ConfigError(f"DIRECT_ROOTS path '{path}' must be absolute and clean")
        if immich_path in roots:
            raise ConfigError(f"DIRECT_ROOTS lists '{immich_path}' twice")
        roots[immich_path] = local_path
    return sorted(roots.items(), key=lambda r: len(r[0]), reverse=True)


def _configure() -> None:
    """Read env vars and set up module-level config. Called once from main()."""
    global IMMICH_URL, ALBUMS_TO_SYNC, AP_HEADERS, IMMICH_HEADERS
    global AMAZON_DRIVE_URL, AMAZON_CONTENT_URL, AP_ALBUM_NAME, DELETE_MODE, DRY_RUN
    global SYNC_MODE, PRUNE_MODE, PRUNE_MAX_COUNT, PRUNE_KEEP_RECENT_DAYS
    global MAX_DELETE_FRACTION, MAX_DELETE_COUNT, MAX_FILE_BYTES, SYNC_TYPES
    global HEALTHCHECK_URL, STATE_DIR, STATE_FILE, AMAZON_TLD, DEVICE_FILE, AUTH_MODE
    global ALL_ALBUMS, SKIP_RAW, INCLUDE_ARCHIVED, EXCLUDED_TAGS
    global TRANSFER_WINDOW, TRANSFER_TZ, DIRECT_ROOTS, AMAZON_MAX_RETRIES
    global LIBRARY_MODE, MIRROR_ALBUMS, MIRROR_ALBUM_PREFIX, AP_PARENT_FOLDER, FAVORITES
    global LIVE_PHOTO_MODE, MAX_UPLOAD_BYTES_PER_SEC, VIDEO_USAGE_LIMIT_BYTES, UPLOAD_WORKERS
    global _UPLOAD_LIMITER

    _SECRETS.clear()

    IMMICH_URL = _http_url("IMMICH_URL", _require_env("IMMICH_URL"))
    immich_api_key = _secret("IMMICH_API_KEY")
    LIBRARY_MODE = _env_bool("IMMICH_LIBRARY")
    MIRROR_ALBUMS = _env_bool("MIRROR_ALBUMS")
    albums_value = _env("IMMICH_ALBUMS") if LIBRARY_MODE else _require_env("IMMICH_ALBUMS")
    ALBUMS_TO_SYNC = [a.strip() for a in (albums_value or "").split(",") if a.strip()]
    if not ALBUMS_TO_SYNC and (albums_value or not LIBRARY_MODE):
        raise ConfigError("IMMICH_ALBUMS does not contain any album name")
    if MIRROR_ALBUMS and not ALBUMS_TO_SYNC:
        raise ConfigError("MIRROR_ALBUMS needs IMMICH_ALBUMS (album names or *)")
    MIRROR_ALBUM_PREFIX = _env("MIRROR_ALBUM_PREFIX", "") or ""
    if not MIRROR_ALBUM_PREFIX.isprintable():
        raise ConfigError("MIRROR_ALBUM_PREFIX contains control characters")
    ALL_ALBUMS = "*" in ALBUMS_TO_SYNC
    if ALL_ALBUMS and len(ALBUMS_TO_SYNC) > 1:
        raise ConfigError("IMMICH_ALBUMS=* cannot be combined with album names")

    region = region_settings(_env("AP_TLD", "de"))
    AMAZON_TLD = region["tld"]
    AMAZON_DRIVE_URL = region["drive_url"]
    content_override = _env("AP_CONTENT_URL")
    if content_override:
        content_override = _http_url("AP_CONTENT_URL", content_override, https_only=True)
        AMAZON_CONTENT_URL = re.sub(r"/nodes$", "", content_override)
    elif region["content_url"]:
        AMAZON_CONTENT_URL = region["content_url"]
    else:
        raise ConfigError(
            f"no known upload host for AP_TLD={_env('AP_TLD')}; set AP_CONTENT_URL"
        )

    STATE_DIR = Path(_env("STATE_DIR", "/data"))
    STATE_FILE = STATE_DIR / "state.json"
    DEVICE_FILE = STATE_DIR / DEVICE_FILE_NAME

    user_agent = _env("AP_USER_AGENT", DEFAULT_USER_AGENT)
    if not user_agent.isprintable():
        raise ConfigError("AP_USER_AGENT contains control characters")
    AP_HEADERS = {"User-Agent": user_agent}

    if DEVICE_FILE.exists():
        # device login: the cookies are fetched fresh at the start of every run
        AUTH_MODE = "device"
        device = load_device(DEVICE_FILE)
        if device["tld"] != AMAZON_TLD:
            raise ConfigError(
                f"{DEVICE_FILE} belongs to amazon.{device['tld']}, but AP_TLD is {AMAZON_TLD}"
            )
    else:
        AUTH_MODE = "cookies"
        ubid_key = _env("AP_UBID_KEY", region["ubid_key"])
        at_key = _env("AP_AT_KEY", region["at_key"])
        for key_name, key in (("AP_UBID_KEY", ubid_key), ("AP_AT_KEY", at_key)):
            if not re.fullmatch(r"[A-Za-z0-9_-]+", key):
                raise ConfigError(f"{key_name} is not a valid cookie name")
        session_id = _secret("AP_SESSION_ID")
        ubid_value = _secret("AP_UBID_VALUE")
        at_value = _secret("AP_AT_VALUE")
        AP_HEADERS.update({
            "Cookie": f"session-id={session_id}; {ubid_key}={ubid_value}; {at_key}={at_value}",
            "x-amzn-sessionid": session_id,
        })
    IMMICH_HEADERS = {"x-api-key": immich_api_key, "Accept": "application/json"}

    # In library or album-mirror mode a single target album is optional (files only)
    if LIBRARY_MODE or MIRROR_ALBUMS:
        AP_ALBUM_NAME = amazon_album_name(_env("AP_ALBUM_NAME") or "")
    else:
        AP_ALBUM_NAME = amazon_album_name(_require_env("AP_ALBUM_NAME"))
    AP_PARENT_FOLDER = (_env("AP_PARENT_FOLDER") or "").strip()
    if AP_PARENT_FOLDER and (
            "/" in AP_PARENT_FOLDER or "\\" in AP_PARENT_FOLDER or AP_PARENT_FOLDER in (".", "..")
            or not AP_PARENT_FOLDER.isprintable() or len(AP_PARENT_FOLDER) > 200):
        raise ConfigError("AP_PARENT_FOLDER must be a single folder name (no slashes)")
    DELETE_MODE = _env("AP_DELETE_MODE", "trash").lower()
    if DELETE_MODE not in ("trash", "album_only"):
        raise ConfigError("AP_DELETE_MODE must be 'trash' or 'album_only'")

    SYNC_MODE = _env("SYNC_MODE", "mirror").lower()
    if SYNC_MODE not in SYNC_MODES:
        raise ConfigError("SYNC_MODE must be 'mirror' or 'accumulate'")

    PRUNE_MODE = _env("PRUNE_MODE", "none").lower()
    if PRUNE_MODE not in PRUNE_MODES:
        raise ConfigError(
            "PRUNE_MODE must be 'none', 'max_count', 'keep_recent' or 'both'"
        )
    PRUNE_MAX_COUNT = _env_number("PRUNE_MAX_COUNT", 0, int)
    PRUNE_KEEP_RECENT_DAYS = _env_number("PRUNE_KEEP_RECENT_DAYS", 0)
    if PRUNE_MODE in ("max_count", "both") and PRUNE_MAX_COUNT < 1:
        raise ConfigError("PRUNE_MODE needs PRUNE_MAX_COUNT >= 1")
    if PRUNE_MODE in ("keep_recent", "both") and PRUNE_KEEP_RECENT_DAYS <= 0:
        raise ConfigError("PRUNE_MODE needs PRUNE_KEEP_RECENT_DAYS > 0")
    if PRUNE_MODE != "none" and SYNC_MODE != "accumulate":
        # in mirror mode PRUNE_* would silently do nothing - say so instead
        raise ConfigError("PRUNE_MODE requires SYNC_MODE=accumulate")

    DRY_RUN = _env_bool("DRY_RUN")
    MAX_DELETE_FRACTION = _env_number("MAX_DELETE_FRACTION", 0.2)
    MAX_DELETE_COUNT = _env_number("MAX_DELETE_COUNT", 50, int)
    MAX_FILE_BYTES = int(_env_number("MAX_FILE_MB", 200) * 1024 * 1024)

    SYNC_TYPES = {t.strip().upper() for t in _env("SYNC_TYPES", "IMAGE").split(",") if t.strip()}
    if not SYNC_TYPES or not SYNC_TYPES <= {"IMAGE", "VIDEO"}:
        raise ConfigError("SYNC_TYPES must be IMAGE, VIDEO or IMAGE,VIDEO")

    SKIP_RAW = _env_bool("SKIP_RAW")
    INCLUDE_ARCHIVED = _env_bool("INCLUDE_ARCHIVED", True)
    EXCLUDED_TAGS = list(dict.fromkeys(
        t.strip() for t in (_env("EXCLUDED_TAGS", "") or "").split(",") if t.strip()
    ))
    TRANSFER_WINDOW, TRANSFER_TZ = _parse_transfer_window(
        _env("TRANSFER_WINDOW"), _env("TRANSFER_TIMEZONE") or _env("TZ") or "UTC"
    )
    DIRECT_ROOTS = _parse_direct_roots(_env("DIRECT_ROOTS", "") or "")
    AMAZON_MAX_RETRIES = _env_number("AMAZON_MAX_RETRIES", 3, int)
    if AMAZON_MAX_RETRIES > 10:
        raise ConfigError("AMAZON_MAX_RETRIES must be between 0 and 10")

    FAVORITES = (_env("FAVORITES", "off") or "off").lower()
    if FAVORITES not in FAVORITE_MODES:
        raise ConfigError("FAVORITES must be 'off', 'add_only' or 'mirror'")
    LIVE_PHOTO_MODE = (_env("LIVE_PHOTO_MODE", "still_only") or "still_only").lower()
    if LIVE_PHOTO_MODE not in LIVE_PHOTO_MODES:
        raise ConfigError("LIVE_PHOTO_MODE must be 'still_only' or 'original_pair'")
    MAX_UPLOAD_BYTES_PER_SEC = _env_number("MAX_UPLOAD_KBPS", 0) * 1024
    _UPLOAD_LIMITER = _RateLimiter(MAX_UPLOAD_BYTES_PER_SEC) if MAX_UPLOAD_BYTES_PER_SEC else None
    video_limit_gb = _env_number("VIDEO_USAGE_LIMIT_GB", 0)
    if _env("VIDEO_USAGE_LIMIT_GB") is not None and video_limit_gb <= 0:
        raise ConfigError("VIDEO_USAGE_LIMIT_GB must be greater than 0 (leave it unset to disable)")
    VIDEO_USAGE_LIMIT_BYTES = int(video_limit_gb * 1024 ** 3)
    UPLOAD_WORKERS = _env_number("UPLOAD_WORKERS", 1, int)
    if not 1 <= UPLOAD_WORKERS <= MAX_UPLOAD_WORKERS:
        raise ConfigError(f"UPLOAD_WORKERS must be between 1 and {MAX_UPLOAD_WORKERS}")

    HEALTHCHECK_URL = _env("HEALTHCHECK_URL", "")
    if HEALTHCHECK_URL:
        HEALTHCHECK_URL = _http_url("HEALTHCHECK_URL", HEALTHCHECK_URL)
        _SECRETS.add(HEALTHCHECK_URL)  # ping URLs usually embed a token


# Logging


class _RedactingFormatter(logging.Formatter):
    """Formatter that masks every configured secret, including in tracebacks."""

    def format(self, record: logging.LogRecord) -> str:
        text = super().format(record)
        for secret in _SECRETS:
            if len(secret) >= 4:
                text = text.replace(secret, "***")
        return text


def _setup_logging() -> None:
    _teardown_logging()
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    log_file = STATE_DIR / "immich-sync.log"
    # create the log file 0600 before the handler opens it
    os.close(os.open(log_file, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600))
    os.chmod(log_file, 0o600)
    formatter = _RedactingFormatter("%(asctime)s [%(levelname)s] %(message)s")
    handlers = [
        logging.StreamHandler(sys.stdout),
        logging.handlers.RotatingFileHandler(
            log_file, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8"
        ),
    ]
    for handler in handlers:
        handler.setFormatter(formatter)
        log.addHandler(handler)
    log.setLevel(logging.INFO)
    log.propagate = False


def _teardown_logging() -> None:
    for handler in list(log.handlers):
        if isinstance(handler.formatter, _RedactingFormatter):
            log.removeHandler(handler)
            handler.close()


# HTTP helpers


class _NoRedirect(HTTPRedirectHandler):
    """Never follow redirects: an expired Amazon session redirects to the sign-in
    page, and following it would forward the Cookie header to another URL."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


install_opener(build_opener(_NoRedirect))


def _url_with_params(base: str, extra_params: str = "") -> str:
    params = AMAZON_BASE_PARAMS
    if extra_params:
        params += f"&{extra_params}"
    return f"{base}?{params}"


def _request(
    url: str,
    *,
    headers: dict | None = None,
    data=None,
    method: str | None = None,
    timeout: int = 30,
) -> bytes:
    """Make an HTTP request and return the decoded response body. Raises on non-2xx.

    Amazon's edge intermittently returns a gzip body (``Content-Encoding: gzip``)
    even when the request did not advertise ``Accept-Encoding``. urllib does not
    decompress, so without this the caller sees the raw ``\x1f\x8b`` magic and
    fails with "'utf-8' codec can't decode byte 0x8b" while parsing JSON.
    """
    req = Request(url, data=data, headers=headers or {}, method=method)
    with urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
        encoding = (resp.headers.get("Content-Encoding") or "").lower().strip()
        return _decode_body(raw, encoding)


def _decode_body(raw: bytes, encoding: str = "") -> bytes:
    """Transparently undo Content-Encoding and sniff gzip/deflate by magic bytes."""
    if not raw:
        return raw
    if encoding in ("gzip", "x-gzip") or raw[:2] == b"\x1f\x8b":
        try:
            return gzip.decompress(raw)
        except (OSError, EOFError, zlib.error):
            if encoding:
                raise
    if encoding == "deflate" or raw[:1] == b"\x78":
        try:
            return zlib.decompress(raw)
        except zlib.error:
            try:
                return zlib.decompress(raw, -zlib.MAX_WBITS)
            except zlib.error:
                if encoding:
                    raise
    return raw


def _json_request(
    url: str,
    *,
    headers: dict | None = None,
    data=None,
    method: str | None = None,
    timeout: int = 30,
) -> dict:
    body = _request(url, headers=headers, data=data, method=method, timeout=timeout)
    return json.loads(body) if body.strip() else {}


def _error_body(e: HTTPError, limit: int = 4096) -> str:
    """Error payload as text. Amazon gzips some error bodies, so decode first."""
    try:
        raw = e.read()
    except Exception:
        return ""
    try:
        raw = _decode_body(raw, (e.headers.get("Content-Encoding") if e.headers else "") or "")
    except Exception:
        pass
    return raw[:limit].decode("utf-8", "replace")


# Streaming multipart form-data encoder


class _RateLimiter:
    """Caps the combined upload rate of every upload stream (MAX_UPLOAD_KBPS).

    A shared "free at" timeline: each chunk reserves len/rate seconds on it and
    the reading thread sleeps until its reservation ends. Idle time is not
    banked, so a pause between files never turns into a burst.
    """

    def __init__(self, bytes_per_sec: float):
        self.rate = float(bytes_per_sec)
        self._free_at = 0.0
        self._lock = threading.Lock()

    def consume(self, n: int) -> None:
        if n <= 0:
            return
        with self._lock:
            now = time.monotonic()
            self._free_at = max(self._free_at, now) + n / self.rate
            delay = self._free_at - now
        if delay > 0:
            time.sleep(delay)


_UPLOAD_LIMITER: _RateLimiter | None = None


class _MultipartStream:
    """File-like multipart body that streams file parts instead of loading them."""

    def __init__(self, parts: list, limiter: _RateLimiter | None = None):
        self._parts = parts
        self._limiter = limiter
        self._length = 0
        for part in parts:
            if isinstance(part, bytes):
                self._length += len(part)
            else:
                self._length += os.fstat(part.fileno()).st_size - part.tell()

    def __len__(self) -> int:
        return self._length

    def read(self, size: int = -1) -> bytes:
        out = bytearray()
        while self._parts and (size < 0 or len(out) < size):
            part = self._parts[0]
            want = -1 if size < 0 else size - len(out)
            if isinstance(part, bytes):
                chunk = part if want < 0 else part[:want]
                rest = part[len(chunk):]
                if rest:
                    self._parts[0] = rest
                else:
                    self._parts.pop(0)
            else:
                chunk = part.read(want)
                if not chunk:
                    self._parts.pop(0)
                    continue
            out += chunk
        if self._limiter is not None:
            self._limiter.consume(len(out))
        return bytes(out)


def _encode_multipart(fields: dict, limiter: _RateLimiter | None = None) -> tuple[_MultipartStream, str]:
    """Encode fields as a streaming multipart/form-data body.

    Each field value is a tuple of (filename | None, bytes | binary file, content_type).
    Returns (body_stream, content_type_header); len(body_stream) is the exact size.
    """
    boundary = f"----FormBoundary{uuid.uuid4().hex[:16]}"
    parts: list = []

    for field_name, (filename, data, content_type) in fields.items():
        disposition = f'form-data; name="{field_name}"'
        if filename:
            disposition += f'; filename="{filename}"'

        parts.append(
            (
                f"--{boundary}\r\n"
                f"Content-Disposition: {disposition}\r\n"
                f"Content-Type: {content_type}\r\n"
                f"\r\n"
            ).encode()
        )
        parts.append(data)
        parts.append(b"\r\n")

    parts.append(f"--{boundary}--\r\n".encode())
    return _MultipartStream(parts, limiter), f"multipart/form-data; boundary={boundary}"


# File names


def safe_filename(raw: str | None, asset_id: str, mime_type: str | None = None) -> str:
    """Turn an untrusted Immich file name into a harmless display name.

    Strips directories, control characters and quotes. Falls back to
    <asset_id>.<ext> when nothing usable is left.
    """
    name = PurePosixPath((raw or "").replace("\\", "/")).name
    name = "".join(ch for ch in name if ch.isprintable() and ch != '"').strip()
    if name in ("", ".", ".."):
        ext = ""
        if raw:
            ext = PurePosixPath(raw.replace("\\", "/")).suffix
        if not re.fullmatch(r"\.[A-Za-z0-9]{1,10}", ext or ""):
            ext = mimetypes.guess_extension(mime_type or "") or ".jpg"
        return f"{asset_id}{ext}"
    if len(name) > 200:
        stem, dot, ext = name.rpartition(".")
        name = f"{stem[:190]}.{ext[:9]}" if dot and len(ext) <= 9 else name[:200]
    return name


def _disambiguated_name(name: str, asset_id: str) -> str:
    path = PurePosixPath(name)
    return f"{path.stem}_{asset_id[:8]}{path.suffix}"


# State
# state.json schema (v4):
# {"version": 4, "album_node_id": "<amazon album id>" | null,
#  "synced": {"<immich_asset_id>": "<amazon_node_id>", ...},
#  "pending_album_add": ["<amazon_node_id>", ...],
#  "adopted_nodes": ["<amazon_node_id>", ...],
#  "first_added": {"<immich_asset_id>": "<iso8601 utc>", ...},
#  "last_seen": {"<immich_asset_id>": "<iso8601 utc>", ...},
#  "parent_folder": {"name": "<AP_PARENT_FOLDER>", "id": "<folder node id>"} | null,
#  "mirror_albums": {"<immich_album_id>": {"node_id": "<amazon album id>",
#                    "name": "<name this tool gave it>", "members": ["<node id>", ...]}},
#  "favorites": {"<amazon_node_id>": "applied" | "observed"},
#  "live_pairs": {"<still asset id>": {"video_id": "<immich id>", "node_id": "<node id>"}}}
#
# `last_seen` is refreshed on every run for assets still in a source, so
# "how long ago did this photo leave Immich" is known in accumulate mode.
# `first_added` is retained as a migration fallback and audit timestamp.
# `mirror_albums` and `favorites` record what this tool created or set, so it
# never changes Amazon albums or stars it does not own.


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _parse_iso(value) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _empty_state() -> dict:
    return {"version": STATE_VERSION, "album_node_id": None, "synced": {},
            "pending_album_add": [], "adopted_nodes": [],
            "first_added": {}, "last_seen": {},
            "parent_folder": None, "mirror_albums": {}, "favorites": {}, "live_pairs": {}}


def _dict_field(data: dict, key: str) -> dict:
    value = data.get(key)
    return dict(value) if isinstance(value, dict) else {}


def load_state() -> dict:
    """Load the state file, migrating older formats. Raises FatalError if unreadable."""
    if not STATE_FILE.exists():
        return _empty_state()
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("not a JSON object")
    except (OSError, ValueError) as e:
        raise FatalError(
            f"State file {STATE_FILE} is unreadable ({e}). Fix or remove it - "
            "refusing to continue so tracked photos are not lost."
        ) from None

    version = data.get("version", 1)
    if version in (3, STATE_VERSION):
        state = _empty_state()
        state.update(
            album_node_id=data.get("album_node_id"),
            synced=dict(data.get("synced") or {}),
            pending_album_add=list(data.get("pending_album_add") or []),
            adopted_nodes=list(data.get("adopted_nodes") or []),
            first_added=dict(data.get("first_added") or {}),
            last_seen=dict(data.get("last_seen") or {}),
        )
        if version == 3:
            # v3 → v4 only adds the new, empty sections: nothing is re-uploaded
            log.info(f"Migrating state v3 → v{STATE_VERSION} ({len(state['synced'])} tracked assets, no re-upload)")
            return state
        folder = data.get("parent_folder")
        if isinstance(folder, dict) and isinstance(folder.get("id"), str) and isinstance(folder.get("name"), str):
            state["parent_folder"] = {"name": folder["name"], "id": folder["id"]}
        for album_id, entry in _dict_field(data, "mirror_albums").items():
            if isinstance(entry, dict) and isinstance(entry.get("node_id"), str):
                state["mirror_albums"][album_id] = {
                    "node_id": entry["node_id"],
                    "name": str(entry.get("name") or ""),
                    "members": [n for n in entry.get("members") or [] if isinstance(n, str)],
                }
        state["favorites"] = {n: v for n, v in _dict_field(data, "favorites").items()
                              if v in ("applied", "observed")}
        for still_id, pair in _dict_field(data, "live_pairs").items():
            if isinstance(pair, dict) and isinstance(pair.get("node_id"), str):
                state["live_pairs"][still_id] = {"video_id": str(pair.get("video_id") or ""),
                                                 "node_id": pair["node_id"]}
        return state
    if version not in (1, 2):
        raise FatalError(f"State file version {version} is newer than this tool supports.")

    state = _empty_state()
    if isinstance(data.get("synced_ids"), list):
        log.info(
            "Migrating state from old format (synced_ids list). "
            "Previously synced photos will be matched again by upload conflict."
        )
        return state
    state["synced"] = dict(data.get("synced") or {})
    state["album_node_id"] = data.get("album_node_id")
    state["pending_album_add"] = list(data.get("pending_album_add") or [])
    state["adopted_nodes"] = list(data.get("adopted_nodes") or [])
    # v1/v2 carry no timestamps. Treat their age as unknown/new for retention
    # purposes so keep_recent cannot immediately delete legacy Amazon copies.
    stamp = _now_iso()
    for asset_id in state["synced"]:
        state["first_added"].setdefault(asset_id, stamp)
    log.info(
        f"Migrating state v{version} → v{STATE_VERSION} "
        f"({len(state['synced'])} tracked assets, no re-upload)"
    )
    return state


def save_state(state: dict) -> None:
    """Atomically write the state file (0600). No-op in dry-run mode."""
    if DRY_RUN:
        return
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=STATE_FILE.parent, prefix=".state-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, STATE_FILE)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise


# Amazon Drive API


def _retry_after(e: HTTPError) -> float | None:
    value = (e.headers.get("Retry-After") if e.headers else None) or ""
    try:
        return max(0.0, float(value.strip()))
    except ValueError:
        return None


_clock = time.monotonic  # the busy governor's clock (tests drive it)


class _Busy:
    """When Amazon answers "busy" (HTTP 429 or 5xx) the whole run slows down, not just the one
    request: every request waits until Amazon's cool-down is over, the waits grow while it
    stays busy (5 s, 10 s, 20 s … up to 5 minutes, or what Amazon's Retry-After asks), requests
    are spaced out for a while afterwards, and after BUSY_GIVE_UP_SECONDS without a single
    answer the run stops cleanly (AmazonUnavailable)."""

    def __init__(self):
        self.lock = threading.Lock()
        self.reset()

    def reset(self):
        self.level = 0          # how busy: 0 = fine
        self.until = 0.0        # no request before this (monotonic)
        self.since = None       # first "busy" answer of this stretch (monotonic)
        self.calm = 0           # answers in a row since the last "busy"
        self.last = 0.0         # time of the last request (for spacing)
        self.shown = False

    def before(self) -> None:
        while True:
            with self.lock:
                now = _clock()
                gap = 0.5 * self.level  # space requests out while Amazon recovers
                wait = max(self.until - now, self.last + gap - now if self.level else 0.0)
                if wait <= 0:
                    self.last = now
                    return
            time.sleep(min(wait, 5.0))

    def busy(self, code: int, retry_after: float | None) -> float:
        with self.lock:
            now = _clock()
            if self.since is None:
                self.since = now
            if now - self.since >= BUSY_GIVE_UP_SECONDS:
                raise AmazonUnavailable()
            self.level = min(self.level + 1, 8)
            self.calm = 0
            if retry_after is not None:  # Amazon said how long
                delay = min(RETRY_MAX_DELAY, retry_after)
            else:  # 5 s, 10 s, 20 s … spread a little so parallel uploads don't return together
                delay = min(RETRY_MAX_DELAY, 5.0 * 2 ** (self.level - 1)) * random.uniform(0.85, 1.15)
            self.until = max(self.until, now + delay)
            self.shown = True
        status_update(force=True, amazon_busy={"code": code, "wait": round(delay), "since": _now_iso()})
        return delay

    def ok(self) -> None:
        if not self.level and not self.shown:
            return
        with self.lock:
            self.since = None
            self.calm += 1
            if self.calm >= 25 and self.level:  # calm again: space requests less and less
                self.level -= 1
                self.calm = 0
            clear, self.shown = self.shown, False
        if clear:  # the dashboard's "Amazon is busy" notice goes; the slower pace stays a while
            status_update(force=True, amazon_busy=None)


BUSY = _Busy()


def _amazon_call(url: str, *, data=None, method: str | None = None,
                 headers: dict | None = None, timeout: int = 30) -> bytes:
    # Only requests that are safe to repeat are retried: reads, and PATCHes that
    # add/remove a set of members. Uploads and album creation are never repeated
    # here (a lost reply may hide a write that already happened). A "busy" answer
    # slows the whole run down either way (see _Busy).
    repeatable = method in (None, "GET") or (method == "PATCH" and isinstance(data, bytes))
    attempt = 0
    while True:
        BUSY.before()
        try:
            raw = _request(url, headers={**AP_HEADERS, **(headers or {})},
                           data=data, method=method, timeout=timeout)
            BUSY.ok()
            return raw
        except HTTPError as e:
            body = _error_body(e)
            if e.code == 403 and NO_ACCESS_CODE in body:
                raise AmazonNoAccess(e.code, body) from None  # another Amazon app's item, not the sign-in
            if e.code in (401, 403) or 300 <= e.code < 400:
                # 3xx: Amazon sends expired sessions to the sign-in page
                raise AmazonAuthError(e.code, body) from None
            if e.code in RETRY_STATUSES:
                delay = BUSY.busy(e.code, _retry_after(e))  # the whole run waits
                if repeatable and attempt < AMAZON_MAX_RETRIES:
                    attempt += 1
                    log.warning(f"Amazon is busy (HTTP {e.code}); waiting {delay:.0f}s, then retry "
                                f"{attempt}/{AMAZON_MAX_RETRIES}")
                    continue
            raise AmazonError(e.code, body) from None


def ap_get(path: str, extra_params: str = "") -> dict:
    url = _url_with_params(f"{AMAZON_DRIVE_URL}/{path.lstrip('/')}", extra_params)
    raw = _amazon_call(url)
    return json.loads(raw) if raw.strip() else {}


def ap_write(method: str, path: str, body: dict) -> dict:
    """JSON write request, shaped like the amazon-photos library sends it."""
    payload = json.dumps({**body, "resourceVersion": "V2", "ContentType": "JSON"}).encode()
    raw = _amazon_call(
        f"{AMAZON_DRIVE_URL}/{path.lstrip('/')}",
        data=payload,
        method=method,
        headers={"Content-Type": "application/json"},
    )
    return json.loads(raw) if raw.strip() else {}


def list_nodes(filters: str) -> list[dict]:
    """GET /nodes with an Amazon filter expression, following offset pagination."""
    nodes: list[dict] = []
    offset = 0
    while offset < AMAZON_MAX_OFFSET:
        limit = min(AMAZON_PAGE_SIZE, AMAZON_MAX_OFFSET - offset)
        page = ap_get("nodes", f"filters={quote(filters, safe='')}&limit={limit}&offset={offset}")
        data = page.get("data") or []
        nodes.extend(data)
        offset += len(data)
        if not data or offset >= int(page.get("count") or 0):
            break
    return nodes


def _escape_filter(value: str) -> str:
    return "".join("\\" + ch if ch in '+-&|!(){}[]^"~*?:\\/\' ' else ch for ch in value)


def get_root_id() -> str:
    data = ap_get("nodes", "filters=isRoot%3Atrue")
    return data["data"][0]["id"]


def find_or_create_album(name: str, known_id: str | None, exclude: set | frozenset = frozenset()) -> str | None:
    """Return the node ID of the Amazon Photos album called `name`, creating it if needed.

    `exclude` holds album IDs that must never be picked by name (the albums
    MIRROR_ALBUMS manages). Returns None only in dry-run mode when the album
    would have to be created.
    """
    if known_id:
        try:
            node = ap_get(f"nodes/{quote(known_id, safe='')}")
        except AmazonAuthError:
            raise
        except AmazonError as e:
            if e.code != 404:
                raise
            node = {}
        if (node.get("kind") == "VISUAL_COLLECTION" and node.get("status", "AVAILABLE") == "AVAILABLE"
                and node.get("name") == name):
            return known_id
        log.info(f"Stored album node {known_id} is gone or renamed - looking up '{name}'")

    candidates = [
        n for n in list_nodes("kind:VISUAL_COLLECTION AND status:(AVAILABLE*)")
        if n.get("name") == name and n.get("status", "AVAILABLE") == "AVAILABLE"
        and n.get("id") not in exclude
    ]
    # Amazon's search lags behind: an album moved to the trash a moment ago can still be listed
    # as available (or without a status), and photos added to it would never be seen. Each
    # candidate is read on its own; an album of another Amazon app (Alexa, Fire TV …) is skipped.
    matches = []
    for n in candidates:
        try:
            node = get_node(n["id"])
        except AmazonNoAccess:
            log.info(f"Album '{name}' ({n['id']}) belongs to another Amazon app - not used")
            continue
        if _available(node, "VISUAL_COLLECTION") and node.get("name") == name:
            matches.append({**n, **node})
        else:
            log.info(f"Album '{name}' ({n['id']}) is in the trash or gone - not used")
    if matches:
        matches.sort(key=lambda n: n.get("createdDate", ""))
        if len(matches) > 1:
            log.warning(f"{len(matches)} Amazon albums are named '{name}' - using the oldest")
        return matches[0]["id"]

    if DRY_RUN:
        log.info(f"[dry-run] Would create Amazon Photos album '{name}'")
        return None
    created = ap_write("POST", "nodes", {"kind": "VISUAL_COLLECTION", "name": name})
    log.info(f"Created Amazon Photos album '{name}' → {created['id']}")
    return created["id"]


def get_node(node_id: str) -> dict | None:
    """GET a node; None when Amazon answers 404."""
    try:
        node = ap_get(f"nodes/{quote(node_id, safe='')}")
    except AmazonAuthError:
        raise
    except AmazonError as e:
        if e.code == 404:
            return None
        raise
    return node if isinstance(node, dict) else None


def _available(node: dict | None, kind: str) -> bool:
    return bool(node) and node.get("kind") == kind and node.get("status", "AVAILABLE") == "AVAILABLE"


def create_album(name: str) -> str:
    """POST a new album (never retried: a lost reply may hide a created album)."""
    created = ap_write("POST", "nodes", {"kind": "VISUAL_COLLECTION", "name": name})
    if not isinstance(created.get("id"), str) or not created["id"]:
        raise AmazonError(200, "album creation reply without node id")
    return created["id"]


def rename_node(node_id: str, name: str) -> None:
    """PATCH /nodes/{id} {"name": ...} (amazon-photos RenameNode). Idempotent."""
    ap_write("PATCH", f"nodes/{quote(node_id, safe='')}", {"name": name})


def resolve_parent_folder(state: dict, root_id: str) -> str | None:
    """Node ID of AP_PARENT_FOLDER directly under the Amazon root, created if missing.

    The stored ID is re-read first: Amazon's node search can lag behind a
    fresh create, so looking up by name alone could create a second folder.
    Refuses (FatalError) when several folders with that name exist. Returns
    None only in dry-run mode when the folder would have to be created.
    """
    name = AP_PARENT_FOLDER
    known = state.get("parent_folder") or {}
    if known.get("name") == name and known.get("id"):
        node = get_node(known["id"])
        if _available(node, "FOLDER") and node.get("name") == name and root_id in (node.get("parents") or []):
            return known["id"]
        log.info(f"Stored folder {known['id']} is gone, moved or renamed - looking up '{name}'")
    matches = [
        n for n in list_nodes(f"kind:FOLDER AND parents:{root_id} AND name:{_escape_filter(name)}")
        if _available(n, "FOLDER") and n.get("name") == name and n.get("id")
        and root_id in (n.get("parents") or [root_id])
    ]
    if len(matches) > 1:
        raise FatalError(f"AP_PARENT_FOLDER: {len(matches)} folders named '{name}' exist in the Amazon "
                         "root - rename or remove the extra ones; nothing was uploaded")
    if matches:
        folder_id = matches[0]["id"]
    elif DRY_RUN:
        log.info(f"[dry-run] Would create folder '{name}' in the Amazon root")
        return None
    else:
        created = ap_write("POST", "nodes", {"kind": "FOLDER", "name": name, "parents": [root_id]})
        folder_id = created.get("id")
        if not isinstance(folder_id, str) or not folder_id:
            raise AmazonError(200, "folder creation reply without node id")
        log.info(f"Created folder '{name}' → {folder_id}")
    state["parent_folder"] = {"name": name, "id": folder_id}
    save_state(state)
    return folder_id


def node_favorite(node: dict) -> bool | None:
    """Amazon's star on a node: True/False, or None when the reply does not say.

    Amazon omits the whole `settings` object on a node nobody ever changed a
    setting on, which means "not a favorite". A `settings` object without a
    boolean `favorite` is treated as unknown.
    """
    if "settings" not in node or node["settings"] is None:
        return False
    settings = node["settings"]
    if isinstance(settings, dict) and isinstance(settings.get("favorite"), bool):
        return settings["favorite"]
    return None


def set_favorite(node_id: str, value: bool) -> bool:
    """Star/unstar a node and verify by re-reading it. Returns True if verified."""
    ap_write("PATCH", f"nodes/{quote(node_id, safe='')}", {"settings": {"favorite": value}})
    node = get_node(node_id)
    if not node:
        return False
    settings = node.get("settings")
    return isinstance(settings, dict) and settings.get("favorite") is value


def album_children(album_id: str, op: str, node_ids: list[str]) -> None:
    ap_write("PATCH", f"nodes/{quote(album_id, safe='')}/children", {"op": op, "value": node_ids})


def trash_nodes(node_ids: list[str]) -> None:
    ap_write("PATCH", "trash", {
        "recurse": "true",
        "op": "add",
        "filters": "",
        "conflictResolution": "RENAME",
        "value": node_ids,
    })


def _apply_in_batches(action, node_ids: list[str], what: str) -> tuple[set, set, set]:
    """Run `action(batch)` in batches; on failure retry nodes one by one.

    Returns (done, gone, failed) node ID sets. "gone" means Amazon answered 404.
    """
    done: set[str] = set()
    gone: set[str] = set()
    failed: set[str] = set()
    for i in range(0, len(node_ids), AMAZON_BATCH_SIZE):
        batch = node_ids[i:i + AMAZON_BATCH_SIZE]
        try:
            action(batch)
            done.update(batch)
            continue
        except AmazonAuthError:
            raise
        except Exception as e:
            if len(batch) > 1:
                log.warning(f"  {what} failed for a batch of {len(batch)} ({e}); retrying one by one")
        for node_id in batch:
            try:
                action([node_id])
                done.add(node_id)
            except AmazonAuthError:
                raise
            except AmazonError as e:
                if e.code == 404:
                    gone.add(node_id)
                else:
                    log.error(f"  {what} failed for node {node_id}: {e}")
                    failed.add(node_id)
            except Exception as e:
                log.error(f"  {what} failed for node {node_id}: {e}")
                failed.add(node_id)
    return done, gone, failed


def upload_to_amazon(local_path: Path, name: str, parent_id: str) -> str:
    """Stream a file into an Amazon folder (the root or AP_PARENT_FOLDER) and return its node ID.

    Raises AmazonError (code 409 on name/content conflict).
    """
    metadata = json.dumps({"name": name, "kind": "FILE", "parents": [parent_id]}).encode()
    with open(local_path, "rb") as f:
        body, content_type = _encode_multipart(
            {
                "metadata": (None, metadata, "application/json"),
                "content": (name, f, "application/octet-stream"),
            },
            _UPLOAD_LIMITER,
        )
        raw = _amazon_call(
            _url_with_params(f"{AMAZON_CONTENT_URL}/nodes"),
            data=body,
            method="POST",
            headers={"Content-Type": content_type, "Content-Length": str(len(body))},
            timeout=120,
        )
    return json.loads(raw)["id"]


def _conflict_node_id(body: str) -> str | None:
    try:
        data = json.loads(body)
    except ValueError:
        data = {}
    if isinstance(data, dict):
        info = data.get("info") if isinstance(data.get("info"), dict) else {}
        for candidate in (data.get("id"), info.get("nodeId")):
            if isinstance(candidate, str) and candidate:
                return candidate
    match = re.search(r"NodeId:?\s*([A-Za-z0-9_-]{8,})", body)
    return match.group(1) if match else None


def find_existing_node(conflict_body: str, name: str, md5: str, parent_id: str) -> str | None:
    """After a 409, find an AVAILABLE node with identical content (MD5).

    `parent_id` is the folder the upload went to: a name conflict can only
    happen there. The MD5 lookup is account-wide, so a copy elsewhere (e.g.
    the phone's own backup in the root) is adopted, not duplicated.
    """
    candidates: list[dict] = []
    node_id = _conflict_node_id(conflict_body)
    if node_id:
        try:
            candidates.append(ap_get(f"nodes/{quote(node_id, safe='')}"))
        except AmazonAuthError:
            raise
        except AmazonError:
            pass
    for label, filters in (
        ("md5", f"kind:FILE AND contentProperties.md5:{md5}"),
        ("name", f"kind:FILE AND parents:{parent_id} AND name:{_escape_filter(name)}"),
    ):
        try:
            candidates.extend(list_nodes(filters))
        except AmazonAuthError:
            raise
        except AmazonError as e:
            log.info(f"  Conflict lookup by {label} failed: {e}")
    for node in candidates:
        props = node.get("contentProperties") or {}
        if (props.get("md5", "").lower() == md5 and node.get("status", "AVAILABLE") == "AVAILABLE"
                and node.get("id")):
            return node["id"]
    return None


# Amazon device login
#
# Browser cookies die as soon as the browser (or Amazon) rotates the session: at-acbde is
# replaced together with x-acbde/session-token, and the copy the sync holds becomes invalid,
# sometimes after minutes, sometimes after days. Instead, the sync can register itself once as
# a device of the Amazon account, the way Amazon's mobile apps sign in (OAuth with PKCE, then
# /auth/register). That yields a refresh token which stays valid until the device is removed
# from the account. At the start of every run the sync trades it for a fresh set of ordinary
# amazon.<tld> website cookies (/ap/exchangetoken/cookies), so nothing has to be copied by hand.
#
# Flow and parameters follow the "external login" of the audible library (mkb79/Audible),
# which registers as the Audible iOS app. The device then shows up in the Amazon account under
# "Manage Content and Devices" → "Devices" (as "<first name>'s Audible for iPhone") and can be
# removed there at any time; `amazon-logout` removes it too.

DEVICE_FILE_NAME = "amazon_device.json"
DEVICE_TYPE = "A2CZJZGLK2JJVM"
DEVICE_APP = {
    "app_name": "Audible",
    "app_version": "3.56.2",
    "software_version": "35602678",
    "os_version": "15.0.0",
    "device_model": "iPhone",
}
DEVICE_NAME = "%FIRST_NAME%%FIRST_NAME_POSSESSIVE_STRING%%DUPE_STRATEGY_1ST%Audible for iPhone"
DEVICE_USER_AGENT = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 15_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148"
)
# Amazon TLD → (country code of the sign-in page, marketplace id), from the audible library
DEVICE_MARKETPLACES = {
    "de": ("de", "AN7V1F1VY261K"),
    "com": ("us", "AF2M0KC94RCEA"),
    "co.uk": ("uk", "A2I9A3Q2GNFNGQ"),
    "fr": ("fr", "A2728XDNODOQ8T"),
    "it": ("it", "A2N7FU2W2BU2ZC"),
    "es": ("es", "ALMIKO4SZCSAR"),
    "ca": ("ca", "A2CQZ5RBY40XE"),
}
LOGIN_COMMAND = "docker exec -it immich-sync python3 /app/immich_sync.py amazon-login"
_COOKIE_NAME_RE = re.compile(r"[A-Za-z0-9_.-]+")
_AUTH_CODE_RE = re.compile(r"[A-Za-z0-9_-]{8,1024}")


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _device_marketplace(tld: str) -> tuple[str, str]:
    try:
        return DEVICE_MARKETPLACES[tld]
    except KeyError:
        raise ConfigError(
            f"device login is not available for amazon.{tld} "
            f"(known: {', '.join(sorted(DEVICE_MARKETPLACES))}); use cookies"
        ) from None


def device_client_id(serial: str) -> str:
    return (f"{serial}#{DEVICE_TYPE}").encode().hex()


def device_login_url(tld: str, serial: str, code_verifier: str) -> str:
    """Amazon sign-in page that ends on /ap/maplanding with an authorization code."""
    country, marketplace = _device_marketplace(tld)
    challenge = _b64url(hashlib.sha256(code_verifier.encode()).digest())
    params = {
        "openid.oa2.response_type": "code",
        "openid.oa2.code_challenge_method": "S256",
        "openid.oa2.code_challenge": challenge,
        "openid.return_to": f"https://www.amazon.{tld}/ap/maplanding",
        "openid.assoc_handle": f"amzn_audible_ios_{country}",
        "openid.identity": "http://specs.openid.net/auth/2.0/identifier_select",
        "pageId": "amzn_audible_ios",
        "accountStatusPolicy": "P1",
        "openid.claimed_id": "http://specs.openid.net/auth/2.0/identifier_select",
        "openid.mode": "checkid_setup",
        "openid.ns.oa2": "http://www.amazon.com/ap/ext/oauth/2",
        "openid.oa2.client_id": f"device:{device_client_id(serial)}",
        "openid.ns.pape": "http://specs.openid.net/extensions/pape/1.0",
        "marketPlaceId": marketplace,
        "openid.oa2.scope": "device_auth_access",
        "forceMobileLayout": "true",
        "openid.ns": "http://specs.openid.net/auth/2.0",
        "openid.pape.max_auth_age": "0",
    }
    return f"https://www.amazon.{tld}/ap/signin?{urlencode(params)}"


def parse_authorization_code(pasted: str, tld: str) -> str:
    """Take the address Amazon ended on after sign-in (or just the code) and return the code."""
    text = pasted.strip()
    if "://" in text:
        parts = urlsplit(text)
        if parts.scheme != "https" or parts.netloc != f"www.amazon.{tld}" \
                or parts.path != "/ap/maplanding":
            raise ValueError(
                f"expected the address https://www.amazon.{tld}/ap/maplanding?... "
                "from the browser's address bar after signing in"
            )
        values = parse_qs(parts.query).get("openid.oa2.authorization_code") or []
        if not values:
            raise ValueError("the address contains no openid.oa2.authorization_code")
        text = values[0]
    if not _AUTH_CODE_RE.fullmatch(text):
        raise ValueError("the authorization code has an unexpected format")
    return text


def _identity_error(text: str) -> str:
    """Amazon's error code and message from an identity reply, never the whole body."""
    try:
        err = json.loads(text)["response"]["error"]
        return f"{err.get('code')}: {err.get('message')}"[:300]
    except (ValueError, KeyError, TypeError):
        return text[:300]


def _identity_call(url: str, *, json_body: dict | None = None, form: dict | None = None,
                   headers: dict | None = None) -> dict:
    """POST to Amazon's identity endpoints. A 3xx/4xx (except 429) means the login is not valid."""
    if json_body is not None:
        data, content_type = json.dumps(json_body).encode(), "application/json"
    else:
        data, content_type = urlencode(form or {}).encode(), "application/x-www-form-urlencoded"
    all_headers = {"Content-Type": content_type, "Accept": "application/json",
                   "User-Agent": DEVICE_USER_AGENT, **(headers or {})}
    try:
        body = _request(url, headers=all_headers, data=data, method="POST")
    except HTTPError as e:
        text = _identity_error(_error_body(e))
        if e.code != 429 and 300 <= e.code < 500:
            raise AmazonAuthError(e.code, text) from None
        raise AmazonError(e.code, text) from None
    try:
        reply = json.loads(body) if body.strip() else {}
    except ValueError:
        raise AmazonError(200, f"unreadable reply from {urlsplit(url).path}") from None
    return reply if isinstance(reply, dict) else {}


def _cookie_dict(items) -> dict[str, str]:
    """[{"Name": ..., "Value": ...}, ...] → {name: value}; every value is treated as a secret."""
    cookies: dict[str, str] = {}
    for item in items or []:
        if not isinstance(item, dict):
            continue
        name, value = item.get("Name"), item.get("Value")
        if not isinstance(name, str) or not isinstance(value, str):
            continue
        if not _COOKIE_NAME_RE.fullmatch(name) or any(ch in value for ch in "\r\n;") \
                or not value.isprintable():
            raise AmazonError(200, f"Amazon returned an unusable cookie ({name[:40]!r})")
        cookies[name] = value
        _SECRETS.add(value)
    return cookies


def register_device(tld: str, authorization_code: str, code_verifier: str, serial: str) -> dict:
    """Register this sync as a device. Returns refresh token, device name and first cookies."""
    body = {
        "requested_token_type": ["bearer", "mac_dms", "website_cookies",
                                 "store_authentication_cookie"],
        "cookies": {"website_cookies": [], "domain": f".amazon.{tld}"},
        "registration_data": {
            "domain": "Device",
            "app_version": DEVICE_APP["app_version"],
            "device_serial": serial,
            "device_type": DEVICE_TYPE,
            "device_name": DEVICE_NAME,
            "os_version": DEVICE_APP["os_version"],
            "software_version": DEVICE_APP["software_version"],
            "device_model": DEVICE_APP["device_model"],
            "app_name": DEVICE_APP["app_name"],
        },
        "auth_data": {
            "client_id": device_client_id(serial),
            "authorization_code": authorization_code,
            "code_verifier": code_verifier,
            "code_algorithm": "SHA-256",
            "client_domain": "DeviceLegacy",
        },
        "requested_extensions": ["device_info", "customer_info"],
    }
    reply = _identity_call(f"https://api.amazon.{tld}/auth/register", json_body=body)
    response = reply.get("response") or {}
    if "success" not in response:
        raise AmazonAuthError(200, _identity_error(json.dumps(reply)))
    success = response["success"] or {}
    tokens = success.get("tokens") or {}
    refresh_token = (tokens.get("bearer") or {}).get("refresh_token")
    if not isinstance(refresh_token, str) or not refresh_token:
        raise AmazonError(200, f"registration reply without refresh token (parts: {sorted(tokens)})")
    _SECRETS.add(refresh_token)
    info = (success.get("extensions") or {}).get("device_info") or {}
    return {
        "refresh_token": refresh_token,
        "device_name": str(info.get("device_name") or "")[:100],
        "cookies": _cookie_dict(tokens.get("website_cookies")),
    }


def exchange_cookies(tld: str, refresh_token: str) -> dict[str, str]:
    """Trade the refresh token for a fresh set of amazon.<tld> website cookies."""
    reply = _identity_call(
        f"https://www.amazon.{tld}/ap/exchangetoken/cookies",
        form={
            "app_name": DEVICE_APP["app_name"],
            "app_version": DEVICE_APP["app_version"],
            "source_token": refresh_token,
            "source_token_type": "refresh_token",
            "requested_token_type": "auth_cookies",
            "domain": f".amazon.{tld}",
        },
        headers={"x-amzn-identity-auth-domain": f"api.amazon.{tld}"},
    )
    jar = ((reply.get("response") or {}).get("tokens") or {}).get("cookies") or {}
    cookies = _cookie_dict(jar.get(f".amazon.{tld}") if isinstance(jar, dict) else None)
    if not cookies:
        raise AmazonAuthError(200, f"Amazon returned no cookies for .amazon.{tld}")
    return cookies


def deregister_device(tld: str, refresh_token: str) -> None:
    """Remove the device from the account (the refresh token stops working)."""
    reply = _identity_call(
        f"https://api.amazon.{tld}/auth/token",
        form={
            "app_name": DEVICE_APP["app_name"],
            "app_version": DEVICE_APP["app_version"],
            "source_token": refresh_token,
            "source_token_type": "refresh_token",
            "requested_token_type": "access_token",
        },
    )
    access_token = reply.get("access_token")
    if not isinstance(access_token, str) or not access_token:
        raise AmazonError(200, "no access token to deregister with")
    _SECRETS.add(access_token)
    _identity_call(
        f"https://api.amazon.{tld}/auth/deregister",
        json_body={"deregister_all_existing_accounts": False},
        headers={"Authorization": f"Bearer {access_token}"},
    )


def device_session_headers(cookies: dict[str, str], tld: str) -> dict[str, str]:
    """Cookie and session headers for the Drive API from a set of website cookies."""
    at_key = region_settings(tld)["at_key"]
    if at_key not in cookies:
        raise AmazonAuthError(200, f"Amazon returned no {at_key} cookie")
    headers = {"Cookie": "; ".join(f"{k}={v}" for k, v in cookies.items())}
    if cookies.get("session-id"):
        headers["x-amzn-sessionid"] = cookies["session-id"]
    return headers


def load_device(path: Path) -> dict:
    """Read the device file written by amazon-login. Raises ConfigError if it is unusable."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise ConfigError(f"device file {path} is unreadable ({e}); run amazon-login again") from None
    if not isinstance(data, dict) or data.get("version") != 1 \
            or not isinstance(data.get("refresh_token"), str) or not data["refresh_token"] \
            or data.get("tld") not in DEVICE_MARKETPLACES:
        raise ConfigError(f"device file {path} is incomplete; run amazon-login again")
    base = data.get("base_cookies")
    if not isinstance(base, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in base.items()):
        data["base_cookies"] = {}
    _SECRETS.add(data["refresh_token"])
    _SECRETS.update(data["base_cookies"].values())
    return data


def save_device(path: Path, data: dict) -> None:
    """Atomically write the device file (0600)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".device-", suffix=".tmp")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise


def refresh_device_session() -> None:
    """Start of a run in device mode: fresh website cookies from the refresh token."""
    device = load_device(DEVICE_FILE)
    cookies = {**device["base_cookies"], **exchange_cookies(AMAZON_TLD, device["refresh_token"])}
    AP_HEADERS.pop("x-amzn-sessionid", None)
    AP_HEADERS.update(device_session_headers(cookies, AMAZON_TLD))
    log.info(f"Amazon session: {len(cookies)} fresh cookies from the device login "
             f"({device.get('device_name') or 'device'}, registered {device.get('registered_at', '?')})")


def _redact(text: str) -> str:
    for secret in _SECRETS:
        if len(secret) >= 4:
            text = text.replace(secret, "***")
    return text


class DeviceLoginError(Exception):
    """A device login step failed; the message is safe to show (no secrets).

    `amazon` is True when Amazon refused (exit code 3), False for bad input or config.
    """

    def __init__(self, message: str, amazon: bool = False):
        super().__init__(message)
        self.amazon = amazon


def start_device_login(tld_setting: str | None) -> dict:
    """Step 1: a fresh serial and PKCE verifier, and the Amazon sign-in address.

    The returned dict holds the verifier: keep it server-side until finish.
    """
    try:
        tld = region_settings(tld_setting or "de")["tld"]
        _device_marketplace(tld)
    except ConfigError as e:
        raise DeviceLoginError(str(e)) from None
    serial = uuid.uuid4().hex.upper()
    code_verifier = _b64url(os.urandom(32))
    return {"tld": tld, "serial": serial, "code_verifier": code_verifier,
            "url": device_login_url(tld, serial, code_verifier)}


def finish_device_login(pending: dict, pasted: str, device_file: Path, user_agent: str) -> dict:
    """Step 2: register the device with the code from the pasted address and save it.

    Checks access to Amazon Photos before saving; if that fails the device is
    removed from the account again and nothing is saved. Replaces (and
    deregisters) an older device login. Returns {"device_name", "notes": [..]}.
    Raises DeviceLoginError with a message that contains no secrets.
    """
    global AMAZON_DRIVE_URL, AP_HEADERS
    tld = pending["tld"]
    try:
        code = parse_authorization_code(pasted, tld)
    except ValueError as e:
        message = str(e) or "that is not the address Amazon showed after sign-in"
        raise DeviceLoginError(message[:1].upper() + message[1:]) from None
    _SECRETS.add(code)
    try:
        registration = register_device(tld, code, pending["code_verifier"], pending["serial"])
    except AmazonError as e:
        raise DeviceLoginError(f"Registration failed (HTTP {e.code}): {_redact(e.body)}", amazon=True) from None
    refresh_token = registration["refresh_token"]
    _SECRETS.add(refresh_token)
    name = registration["device_name"] or "Audible for iPhone"

    region = region_settings(tld)
    base_cookies = {k: v for k, v in registration["cookies"].items()
                    if k in ("session-id", region["ubid_key"])}
    try:
        cookies = {**base_cookies, **exchange_cookies(tld, refresh_token)}
        AMAZON_DRIVE_URL = region["drive_url"]
        AP_HEADERS = {"User-Agent": user_agent, **device_session_headers(cookies, tld)}
        get_root_id()
    except (AmazonError, KeyError, IndexError, TypeError, ValueError) as e:
        message = f"Amazon Photos did not accept the new session: {_redact(str(e))}."
        try:
            deregister_device(tld, refresh_token)
            message += " The device was removed from the account again. Nothing was saved."
        except AmazonError as e2:
            message += (f" Could not remove the device ({_redact(str(e2))}): remove \"{name}\" under "
                        "Manage Content and Devices → Devices. Nothing was saved.")
        raise DeviceLoginError(message, amazon=True) from None

    previous = None
    if device_file.exists():
        try:
            previous = load_device(device_file)
        except ConfigError:
            previous = None
    save_device(device_file, {
        "version": 1,
        "tld": tld,
        "device_serial": pending["serial"],
        "device_name": name,
        "registered_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "refresh_token": refresh_token,
        "base_cookies": base_cookies,
    })
    notes = []
    if previous and previous["refresh_token"] != refresh_token and previous["tld"] == tld:
        old = previous.get("device_name") or "?"
        try:
            deregister_device(tld, previous["refresh_token"])
            notes.append(f"Removed the previous device \"{old}\" from the account.")
        except AmazonError:
            notes.append(f"The previous device \"{old}\" could not be removed (probably gone already). "
                         "If it is still listed under Manage Content and Devices → Devices, remove it there.")
    return {"device_name": name, "notes": notes}


def remove_device_login(device_file: Path) -> tuple[bool, str]:
    """Remove the device from the Amazon account and delete the device file.

    Returns (removed_from_account, message). The file is deleted either way.
    """
    if not device_file.exists():
        return True, "There is no device login."
    try:
        device = load_device(device_file)
    except ConfigError as e:
        raise DeviceLoginError(str(e)) from None
    name = device.get("device_name") or "Audible for iPhone"
    try:
        deregister_device(device["tld"], device["refresh_token"])
        ok, message = True, f"Removed device \"{name}\" from the Amazon account."
    except AmazonError as e:
        ok, message = False, (f"Could not remove the device ({_redact(str(e))}). Remove \"{name}\" under "
                              "Manage Content and Devices → Devices.")
    device_file.unlink()
    return ok, message + " The sync uses the cookie settings again."


def device_login_status(device_file: Path) -> dict:
    """What the dashboard shows: whether a device login exists, its name and date (no secrets)."""
    if not device_file.exists():
        return {"active": False}
    try:
        device = load_device(device_file)
    except ConfigError:
        return {"active": True, "valid": False}
    return {"active": True, "valid": True, "device_name": device.get("device_name") or "",
            "registered_at": device.get("registered_at") or "", "tld": device.get("tld") or ""}


def amazon_login() -> int:
    """Interactive: sign in once in a browser, register the device, save the refresh token."""
    try:
        pending = start_device_login(_env("AP_TLD", "de"))
        device_file = Path(_env("STATE_DIR", "/data")) / DEVICE_FILE_NAME
        user_agent = _env("AP_USER_AGENT", DEFAULT_USER_AGENT)
    except (ConfigError, DeviceLoginError) as e:
        print(f"Error: {e}", file=sys.stderr)
        return EXIT_ERROR
    tld = pending["tld"]
    print(
        "Amazon device login\n\n"
        "1. Open this address in a browser (a private window is fine) and sign in with the\n"
        "   Amazon account to back up to, including the second factor if asked:\n\n"
        f"{pending['url']}\n\n"
        f"2. Amazon then shows an error page (\"page not found\") at https://www.amazon.{tld}/ap/maplanding?...\n"
        "   That is expected. Copy the complete address from the address bar.\n"
        "3. Paste it below and press Enter. The input stays hidden. The code in it is valid for a few minutes.\n"
        "   (Easier: the dashboard's \"Sign in to Amazon\" button does the same in the browser.)\n"
    )
    try:
        pasted = getpass.getpass("Address after sign-in: ")
    except (EOFError, KeyboardInterrupt) as e:
        print(f"\nAborted: {e or 'no input'}", file=sys.stderr)
        return EXIT_ERROR
    try:
        result = finish_device_login(pending, pasted, device_file, user_agent)
    except DeviceLoginError as e:
        print(str(e), file=sys.stderr)
        return EXIT_AUTH if e.amazon else EXIT_ERROR
    print(f"Registered as device \"{result['device_name']}\" and checked access to Amazon Photos.")
    print(f"Saved to {device_file}. From the next run on the sync signs in with it; the cookie "
          "secrets (AP_SESSION_ID, AP_UBID_VALUE, AP_AT_VALUE) are no longer used.")
    for note in result["notes"]:
        print(note)
    print("Start a run now with: docker restart immich-sync (or the Sync now button)")
    return EXIT_OK


def amazon_logout() -> int:
    """Remove the device from the Amazon account and delete the device file."""
    try:
        device_file = Path(_env("STATE_DIR", "/data")) / DEVICE_FILE_NAME
        if not device_file.exists():
            print(f"No device login ({device_file} does not exist).")
            return EXIT_OK
        ok, message = remove_device_login(device_file)
    except (ConfigError, DeviceLoginError) as e:
        print(f"Error: {e}", file=sys.stderr)
        return EXIT_ERROR
    print(message, file=sys.stdout if ok else sys.stderr)
    return EXIT_OK if ok else EXIT_AUTH


# Immich API


def immich_request(path: str, body: dict | None = None) -> dict | list:
    url = f"{IMMICH_URL}/api/{path.lstrip('/')}"
    if body is None:
        return _json_request(url, headers=IMMICH_HEADERS)
    return _json_request(
        url,
        headers={**IMMICH_HEADERS, "Content-Type": "application/json"},
        data=json.dumps(body).encode(),
        method="POST",
    )


def immich_get(path: str) -> dict | list:
    return immich_request(path)


def check_immich_version() -> str:
    v = immich_get("server/version")
    version = (int(v.get("major", 0)), int(v.get("minor", 0)))
    text = f"{v.get('major')}.{v.get('minor')}.{v.get('patch')}"
    if version < MIN_IMMICH_VERSION:
        raise FatalError(
            f"Immich {text} is too old - this tool needs Immich >= "
            f"{MIN_IMMICH_VERSION[0]}.{MIN_IMMICH_VERSION[1]} (cursor-based album search)."
        )
    return text


def search_assets(extra_filter: dict | None = None) -> list[dict]:
    """All non-trashed, visible assets matching a filter via POST /search/metadata.

    Uses the structured search shape (Immich >= 3.2): flat `albumIds`/`page`
    are deprecated and cannot be combined with `cursor`.
    `visibility in [archive, timeline]` mirrors the album's assetCount and the
    statistics used for the library completeness check.
    """
    body: dict = {
        "filter": {
            "visibility": {"in": ["archive", "timeline"]},
            "trashedAt": {"eq": None},
            **(extra_filter or {}),
        },
        "size": IMMICH_PAGE_SIZE,
    }
    items: list[dict] = []
    seen_cursors: set[str] = set()
    while True:
        resp = immich_request("search/metadata", body)
        assets = resp.get("assets") if isinstance(resp, dict) else None
        if not isinstance(assets, dict) or "nextCursor" not in assets:
            raise FatalError(
                "Immich search response has no 'nextCursor' - Immich >= 3.2 is required."
            )
        page = assets.get("items")
        if not isinstance(page, list):
            raise ValueError("Immich search response has no 'items' list")
        items.extend(page)
        cursor = assets["nextCursor"]
        if not cursor:
            return items
        if cursor in seen_cursors:
            raise ValueError("Immich returned the same search cursor twice")
        seen_cursors.add(cursor)
        body = {**body, "cursor": cursor}


def search_album_assets(album_id: str, extra_filter: dict | None = None) -> list[dict]:
    """All non-trashed, visible assets of an album (see search_assets)."""
    return search_assets({"albumIds": {"any": [album_id]}, **(extra_filter or {})})


def immich_user_id() -> str:
    """ID of the user the API key belongs to (GET /users/me, permission user.read)."""
    try:
        me = immich_get("users/me")
    except HTTPError as e:
        raise FatalError(f"Immich answered HTTP {e.code} for GET /users/me - IMMICH_LIBRARY needs "
                         "the user.read permission on the API key") from None
    user_id = me.get("id") if isinstance(me, dict) else None
    if not isinstance(user_id, str) or not UUID_RE.fullmatch(user_id):
        raise FatalError("Immich returned no user id for GET /users/me - IMMICH_LIBRARY needs user.read")
    return user_id


def library_asset_count() -> int:
    """Non-trashed timeline + archive assets the user owns (GET /assets/statistics)."""
    total = 0
    for visibility in ("timeline", "archive"):
        stats = immich_get(f"assets/statistics?visibility={visibility}&isTrashed=false")
        if not isinstance(stats, dict) or not isinstance(stats.get("total"), int):
            raise ValueError("Immich statistics reply has no 'total'")
        total += stats["total"]
    return total


def fetch_companion(video_id: str) -> dict:
    """The hidden video of a Live Photo (GET /assets/{id}); SkipAsset if unusable."""
    try:
        asset = immich_get(f"assets/{video_id}")
    except HTTPError as e:
        raise SkipAsset(f"Immich answered HTTP {e.code} for the Live Photo video") from None
    if not isinstance(asset, dict) or asset.get("id") != video_id:
        raise SkipAsset("Immich returned a different asset for the Live Photo video")
    if asset.get("type") != "VIDEO" or asset.get("isTrashed"):
        raise SkipAsset("Live Photo video is not an available video")
    return asset


def get_album_asset_count(album_id: str) -> int:
    return int(immich_get(f"albums/{album_id}")["assetCount"])


def download_asset(asset_id: str, dest: Path) -> tuple[str, int]:
    """Stream an original into `dest`. Returns (md5 hex, size). Enforces MAX_FILE_MB."""
    url = f"{IMMICH_URL}/api/assets/{asset_id}/original"
    req = Request(url, headers=IMMICH_HEADERS)
    limit_mb = MAX_FILE_BYTES / 1024 / 1024
    md5 = hashlib.md5(usedforsecurity=False)
    size = 0
    with urlopen(req, timeout=60) as resp:
        length = resp.headers.get("Content-Length")
        if length and length.isdigit() and int(length) > MAX_FILE_BYTES:
            raise SkipAsset(f"{int(length) / 1024 / 1024:.0f} MB exceeds MAX_FILE_MB={limit_mb:g}")
        fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            while chunk := resp.read(DOWNLOAD_CHUNK):
                size += len(chunk)
                if size > MAX_FILE_BYTES:
                    raise SkipAsset(f"exceeds MAX_FILE_MB={limit_mb:g}")
                md5.update(chunk)
                f.write(chunk)
    return md5.hexdigest(), size


class DirectReadError(Exception):
    """A mapped original exists but must not be read (escapes its root, not a regular file)."""


def direct_source_path(asset: dict) -> Path | None:
    """Local file for an asset's Immich originalPath, or None to use the Immich API.

    Raises DirectReadError when the path is unsafe: a mapping that points
    outside its approved root must never silently read some other file.
    """
    original = asset.get("originalPath")
    if not DIRECT_ROOTS or not isinstance(original, str) or not original:
        return None
    for immich_prefix, local_root in DIRECT_ROOTS:
        if original != immich_prefix and not original.startswith(immich_prefix.rstrip("/") + "/"):
            continue
        if not original.startswith("/") or posixpath.normpath(original) != original:
            raise DirectReadError("unclean originalPath")
        candidate = os.path.join(local_root, original[len(immich_prefix):].lstrip("/"))
        real_root = os.path.realpath(local_root)
        real = os.path.realpath(candidate)
        if os.path.commonpath([real, real_root]) != real_root:
            raise DirectReadError("path escapes its DIRECT_ROOTS directory")
        try:
            mode = os.stat(real).st_mode
        except OSError:
            return None  # not mounted, missing or no permission: fall back to the API
        if not stat.S_ISREG(mode):
            raise DirectReadError("not a regular file")
        return Path(real)
    return None


def read_direct_original(src: Path, dest: Path, checksum: str) -> tuple[str, int] | None:
    """Copy a local original into `dest`, verifying Immich's SHA-1 checksum.

    Returns (md5 hex, size), or None when the bytes do not match (caller falls back).
    The source is opened read-only and never modified.
    """
    try:
        expected = base64.b64decode(checksum, validate=True)
    except (ValueError, TypeError):
        return None
    if len(expected) != 20:
        return None  # not a SHA-1 (e.g. path-based checksum): cannot verify
    limit_mb = MAX_FILE_BYTES / 1024 / 1024
    md5 = hashlib.md5(usedforsecurity=False)
    sha1 = hashlib.sha1(usedforsecurity=False)
    size = 0
    with open(src, "rb") as f_in:
        if os.fstat(f_in.fileno()).st_size > MAX_FILE_BYTES:
            raise SkipAsset(f"exceeds MAX_FILE_MB={limit_mb:g}")
        fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f_out:
            while chunk := f_in.read(DOWNLOAD_CHUNK):
                size += len(chunk)
                if size > MAX_FILE_BYTES:
                    raise SkipAsset(f"exceeds MAX_FILE_MB={limit_mb:g}")
                md5.update(chunk)
                sha1.update(chunk)
                f_out.write(chunk)
    if sha1.digest() != expected:
        return None
    return md5.hexdigest(), size


def fetch_original(asset: dict, dest: Path) -> tuple[str, int, str]:
    """Stage an original from the DIRECT_ROOTS mount if possible, else from Immich.

    Returns (md5 hex, size, source) with source in direct/api.
    """
    asset_id = asset["id"]
    try:
        src = direct_source_path(asset)
    except DirectReadError as e:
        raise SkipAsset(f"direct read refused ({e}); fix DIRECT_ROOTS or the mount") from None
    if src is not None:
        try:
            result = read_direct_original(src, dest, asset.get("checksum") or "")
        except OSError as e:
            log.info(f"  Direct read of {asset_id} failed ({type(e).__name__}), using the Immich API")
        else:
            if result is not None:
                return (*result, "direct")
            log.warning(f"  Local copy of {asset_id} does not match Immich's checksum, using the Immich API")
    md5, size = download_asset(asset_id, dest)
    return md5, size, "api"


def sync_asset(asset: dict, name: str, tmp_dir: str, parent_id: str) -> tuple[str, str, int]:
    """Stage one asset and upload it into `parent_id`.

    Returns (node_id, how, size) with how in uploaded/adopted. Safe to call
    from several threads at once: each asset has its own staging file and the
    caller applies the result to the state.
    """
    asset_id = asset["id"]
    local_path = Path(tmp_dir) / asset_id  # asset_id is a validated UUID
    try:
        md5, size, source = fetch_original(asset, local_path)
        with _SOURCE_LOCK:
            SOURCE_COUNTS[source] = SOURCE_COUNTS.get(source, 0) + 1
        upload_name = name
        for attempt in range(2):
            try:
                return upload_to_amazon(local_path, upload_name, parent_id), "uploaded", size
            except AmazonError as e:
                if isinstance(e, AmazonAuthError) or e.code != 409:
                    raise
                existing = find_existing_node(e.body, upload_name, md5, parent_id)
                if existing:
                    return existing, "adopted", size
                if attempt == 0:
                    upload_name = _disambiguated_name(name, asset_id)
                    log.info(f"  Name conflict with different content, retrying as {upload_name}")
        raise AmazonError(409, "conflict persists after renaming")
    finally:
        local_path.unlink(missing_ok=True)


def ping_healthcheck() -> None:
    if not HEALTHCHECK_URL:
        return
    try:
        _request(HEALTHCHECK_URL, headers={"User-Agent": "immich-amazon-sync"}, timeout=10)
    except Exception as e:
        log.warning(f"Healthcheck ping failed: {type(e).__name__}")


# Run status for the dashboard (STATE_DIR/status.json, shape documented in docs/dashboard.md)

STATUS_FILE_NAME = "status.json"
STATUS_VERSION = 1
_STATUS: dict = {}
_status_written = 0.0


def status_update(force: bool = False, **fields) -> None:
    """Merge fields into the run status and write it atomically (0600).

    Unforced writes are throttled to one every 2 s so per-asset progress costs
    nothing. Also written in dry-run mode. Never raises: the status file is
    informational and must not break a sync.
    """
    global _status_written
    _STATUS.update(fields)
    now = time.monotonic()
    if not force and now - _status_written < 2:
        return
    _status_written = now
    tmp_name = None
    try:
        fd, tmp_name = tempfile.mkstemp(dir=STATE_DIR, prefix=".status-", suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"version": STATUS_VERSION, "updated_at": _now_iso(), **_STATUS}, f)
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, STATE_DIR / STATUS_FILE_NAME)
    except Exception as e:  # noqa: BLE001 - informational only
        if tmp_name:
            Path(tmp_name).unlink(missing_ok=True)
        log.warning(f"Could not write {STATUS_FILE_NAME}: {type(e).__name__}")


# Main


def flush_pending_album_adds(state: dict) -> int:
    """Add uploaded-but-not-yet-linked nodes to the album. Returns number of failures."""
    pending = list(dict.fromkeys(state["pending_album_add"]))  # de-duplicate, keep order
    album_id = state["album_node_id"]
    if not pending or not AP_ALBUM_NAME:
        return 0  # without a target album, pending links wait until one is configured again
    if DRY_RUN or not album_id:
        log.info(f"[dry-run] Would add {len(pending)} node(s) to the Amazon album")
        return 0
    done, gone, failed = _apply_in_batches(
        lambda ids: album_children(album_id, "add", ids), pending, "Add to album"
    )
    if gone:
        # node no longer exists on Amazon → forget it so the asset is uploaded again
        log.warning(f"  {len(gone)} node(s) no longer exist on Amazon; will re-upload")
        state["synced"] = {a: n for a, n in state["synced"].items() if n not in gone}
    if done:
        log.info(f"  Added {len(done)} node(s) to album")
    state["pending_album_add"] = [n for n in pending if n in failed]
    save_state(state)
    return len(failed)


def _resolve_albums() -> tuple[list[tuple[str, str]], bool]:
    """Map IMMICH_ALBUMS names to IDs. Returns (albums, all_found)."""
    if not ALBUMS_TO_SYNC:
        return [], True  # library mode without albums
    albums = immich_get("albums")
    if ALL_ALBUMS:
        targets = []
        for album in albums:
            if isinstance(album.get("id"), str) and UUID_RE.fullmatch(album["id"]):
                targets.append((str(album.get("albumName") or album["id"]), album["id"]))
            else:
                log.error("Ignoring an Immich album with an invalid id")
                return targets, False
        log.info(f"IMMICH_ALBUMS=*: syncing all {len(targets)} album(s) this API key can read")
        return targets, True
    by_name: dict[str, list[str]] = {}
    for album in albums:
        by_name.setdefault(album["albumName"], []).append(album["id"])

    targets: list[tuple[str, str]] = []
    all_found = True
    for name in ALBUMS_TO_SYNC:
        ids = by_name.get(name, [])
        if len(ids) == 1 and UUID_RE.fullmatch(ids[0]):
            targets.append((name, ids[0]))
        elif not ids:
            log.error(f"Album not found in Immich: '{name}'")
            all_found = False
        else:
            log.error(f"Album name '{name}' is ambiguous or invalid in Immich ({len(ids)} matches)")
            all_found = False
    return targets, all_found


def resolve_excluded_tags() -> list[str]:
    """Turn EXCLUDED_TAGS (names, "Parent/Child" values or UUIDs) into Immich tag IDs.

    An unknown or ambiguous tag stops the run: silently ignoring it could upload
    photos the user meant to keep off the Echo Show.
    """
    if not EXCLUDED_TAGS:
        return []
    tags = immich_get("tags")
    if not isinstance(tags, list):
        raise FatalError("Immich returned no tag list for EXCLUDED_TAGS")
    ids: list[str] = []
    for wanted in EXCLUDED_TAGS:
        if UUID_RE.fullmatch(wanted):
            matches = [t["id"] for t in tags if str(t.get("id", "")).lower() == wanted.lower()]
        else:
            matches = [t["id"] for t in tags if t.get("value") == wanted]
            if not matches:
                matches = [t["id"] for t in tags
                           if str(t.get("name", "")).casefold() == wanted.casefold()]
        if len(matches) != 1 or not UUID_RE.fullmatch(str(matches[0])):
            problem = "not found" if not matches else f"ambiguous ({len(matches)} tags)"
            raise FatalError(f"EXCLUDED_TAGS: tag '{wanted}' is {problem} in Immich - nothing synced. "
                             "Use the full tag path (Parent/Child) or its ID.")
        ids.append(matches[0])
    return list(dict.fromkeys(ids))


def exclusion_reason(asset: dict, tagged: set[str]) -> str | None:
    """Why an asset is not uploaded, or None if it is eligible.

    Filters only decide what gets uploaded. An excluded asset still counts as
    present in its album, so it is never deleted from Amazon because of a filter.
    """
    if asset.get("type") not in SYNC_TYPES:
        return "type"
    if not INCLUDE_ARCHIVED and (asset.get("visibility") == "archive" or asset.get("isArchived") is True):
        return "archived"
    if SKIP_RAW and PurePosixPath(str(asset.get("originalFileName") or "")).suffix.lower() in RAW_EXTENSIONS:
        return "raw"
    if asset["id"] in tagged:
        return "tag"
    return None


def _fmt_bytes(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n} B"


def log_storage_usage() -> None:
    """Log what Amazon reports as used, by category. Informational only, never fails the run."""
    try:
        usage = ap_get("account/usage")
    except Exception as e:
        log.info(f"Amazon storage usage unavailable ({type(e).__name__})")
        return
    parts = []
    for category in ("photo", "video", "other"):
        total = (usage.get(category) or {}).get("total") or {}
        if isinstance(total.get("bytes"), (int, float)) and isinstance(total.get("count"), int):
            parts.append(f"{category}s {total['count']} ({_fmt_bytes(total['bytes'])})")
            status_update(storage={**_STATUS.get("storage", {}), category: {
                "count": total["count"], "bytes": total["bytes"]}})
    if parts:
        when = usage.get("lastCalculated")
        log.info("Amazon storage: " + ", ".join(parts) + (f" [as of {when}]" if when else ""))


def _retired_timestamp(state: dict, asset_id: str) -> datetime:
    """When this asset was last known to be part of an Immich album."""
    for key in ("last_seen", "first_added"):
        parsed = _parse_iso(state[key].get(asset_id))
        if parsed:
            return parsed
    return datetime.min.replace(tzinfo=timezone.utc)


def select_prune_candidates(state: dict, retired: list[str]) -> list[str]:
    """Pick retired assets to recycle according to PRUNE_MODE, oldest first.

    Only assets that already left the Immich albums are candidates. Pruning a
    photo that is still in an Immich album would just re-add it on the next run
    and defeat the whole point of pruning.
    """
    if PRUNE_MODE == "none":
        return []
    ordered = sorted(retired, key=lambda a: (_retired_timestamp(state, a), a))
    chosen: set[str] = set()
    if PRUNE_MODE in ("max_count", "both"):
        # The limit applies to the whole accumulated Amazon set, not just this
        # run's retired assets. Never prune assets still present in Immich.
        overflow = max(0, len(state["synced"]) - PRUNE_MAX_COUNT)
        prune_count = min(overflow, len(ordered))
        if prune_count:
            chosen.update(ordered[:prune_count])
        if prune_count < overflow:
            active_count = len(state["synced"]) - len(ordered)
            log.warning(
                f"PRUNE_MAX_COUNT={PRUNE_MAX_COUNT} cannot be met: {active_count} asset(s) "
                "are still in Immich albums and will not be pruned"
            )
    if PRUNE_MODE in ("keep_recent", "both"):
        cutoff = datetime.now(timezone.utc) - timedelta(days=PRUNE_KEEP_RECENT_DAYS)
        chosen.update(a for a in ordered if _retired_timestamp(state, a) < cutoff)
    return sorted(chosen, key=lambda a: (_retired_timestamp(state, a), a))


class _Sources:
    """Everything one run learned from Immich."""

    def __init__(self):
        self.present: dict[str, dict] = {}  # every asset in a source (filters do not matter)
        self.wanted: dict[str, dict] = {}  # present and eligible for upload
        self.excluded: dict[str, int] = {}  # filter reason -> count (never deletion evidence)
        self.album_members: dict[str, set[str]] = {}  # immich album id -> present asset ids
        self.album_complete: dict[str, bool] = {}
        self.complete = True
        self.errors = 0

    def consider(self, asset: dict, tagged: set) -> bool:
        asset_id = asset["id"]
        self.present[asset_id] = asset
        reason = exclusion_reason(asset, tagged)
        if reason is None:
            self.wanted[asset_id] = asset
            return True
        if reason != "type":
            self.excluded[reason] = self.excluded.get(reason, 0) + 1
        return False


def _valid_asset(asset) -> bool:
    return isinstance(asset, dict) and isinstance(asset.get("id"), str) and bool(UUID_RE.fullmatch(asset["id"]))


def collect_sources(target_albums: list[tuple[str, str]], my_id: str | None,
                    excluded_tag_ids: list[str]) -> _Sources:
    """List every configured album and (IMMICH_LIBRARY) the user's library.

    A listing counts as complete only when its size matches what Immich
    reports separately (album assetCount, library statistics). Anything else
    makes the run incomplete, which blocks every deletion.
    """
    src = _Sources()
    for album_name, immich_album_id in target_albums:
        src.album_complete[immich_album_id] = False
        try:
            assets = search_album_assets(immich_album_id)
            expected = get_album_asset_count(immich_album_id)
            tagged = set()
            if excluded_tag_ids:
                tagged = {a.get("id") for a in search_album_assets(
                    immich_album_id, {"tagIds": {"any": excluded_tag_ids}})}
        except FatalError:
            raise
        except Exception as e:
            log.error(f"Immich query for album '{album_name}' failed: {e}")
            src.complete = False
            src.errors += 1
            continue

        complete = True
        unique = {}
        for a in assets:
            if not _valid_asset(a):
                log.error(f"Album '{album_name}': ignoring asset with invalid id")
                complete = False
                continue
            unique[a["id"]] = a
        if len(unique) != expected:
            log.warning(
                f"Album '{album_name}': search returned {len(unique)} assets but album "
                f"reports assetCount={expected} - no deletions this run"
            )
            complete = False
        src.album_complete[immich_album_id] = complete
        src.complete &= complete

        members = src.album_members.setdefault(immich_album_id, set())
        album_wanted = 0
        for asset_id, a in unique.items():
            if a.get("isTrashed"):
                continue
            members.add(asset_id)
            album_wanted += src.consider(a, tagged)
        log.info(f"Album '{album_name}': {len(unique)} assets, {album_wanted} eligible "
                 f"({'/'.join(sorted(SYNC_TYPES))})")

    if LIBRARY_MODE:
        try:
            items = search_assets()
            expected = library_asset_count()
            tagged = set()
            if excluded_tag_ids:
                tagged = {a.get("id") for a in search_assets({"tagIds": {"any": excluded_tag_ids}})}
        except FatalError:
            raise
        except Exception as e:
            log.error(f"Immich library query failed: {e}")
            src.complete = False
            src.errors += 1
            return src
        owned: dict[str, dict] = {}
        others = 0
        complete = True
        for a in items:
            if not _valid_asset(a):
                log.error("Library: ignoring asset with invalid id")
                complete = False
                continue
            if a.get("ownerId") != my_id:
                others += 1  # partner assets: only through albums
                continue
            owned[a["id"]] = a
        if len(owned) != expected:
            log.warning(
                f"Library: search returned {len(owned)} of your assets but Immich's statistics "
                f"report {expected} - no deletions this run"
            )
            complete = False
        src.complete &= complete
        library_wanted = sum(src.consider(a, tagged) for a in owned.values() if not a.get("isTrashed"))
        log.info(f"Library: {len(owned)} assets, {library_wanted} eligible ({'/'.join(sorted(SYNC_TYPES))})"
                 + (f"; {others} partner asset(s) ignored (add them through an album)" if others else ""))
    return src


def companion_id(asset: dict) -> str | None:
    """livePhotoVideoId of a still image, if it is a usable asset ID."""
    video_id = asset.get("livePhotoVideoId")
    if (asset.get("type") == "IMAGE" and isinstance(video_id, str) and UUID_RE.fullmatch(video_id)
            and video_id != asset.get("id")):
        return video_id
    return None


def plan_jobs(state: dict, wanted: dict[str, dict]) -> list[dict]:
    """Upload work for this run: new assets, and Live Photo videos still missing."""
    jobs: list[dict] = []
    synced = state["synced"]
    for asset_id, asset in wanted.items():
        name = safe_filename(asset.get("originalFileName"), asset_id, asset.get("originalMimeType"))
        video_id = companion_id(asset) if LIVE_PHOTO_MODE == "original_pair" else None
        if asset_id not in synced:
            jobs.append({"asset": asset, "still": asset, "name": name, "companion_id": video_id})
        elif video_id:
            pair = state["live_pairs"].get(asset_id)
            if pair is None:
                jobs.append({"asset": None, "still": asset, "name": name, "companion_id": video_id})
            elif pair["video_id"] != video_id:
                log.warning(f"  Live Photo video of {name} changed in Immich; the uploaded one "
                            f"({pair['node_id']}) is kept and the new one is not uploaded")
    return jobs


def amazon_video_usage() -> int | None:
    """Bytes of video Amazon reports (billable, else total), or None if unknown."""
    try:
        usage = ap_get("account/usage")
    except AmazonAuthError:
        raise
    except Exception as e:
        log.info(f"Amazon video usage unavailable ({type(e).__name__})")
        return None
    video = usage.get("video") if isinstance(usage, dict) else None
    if not isinstance(video, dict):
        return None
    for key in ("billable", "total"):
        value = (video.get(key) or {}).get("bytes") if isinstance(video.get(key), dict) else None
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
            return int(value)
    return None


class _VideoBudget:
    """VIDEO_USAGE_LIMIT_GB: hold new video uploads once Amazon's video usage reaches it.

    Usage is read once per run (lazily, only if a video is about to be
    uploaded); videos uploaded during the run are added to it. If the usage
    cannot be read, videos are held for this run rather than risk the budget.
    """

    def __init__(self):
        self.loaded = False
        self.observed: int | None = None
        self.added = 0
        self.announced = False

    def held(self) -> bool:
        if not VIDEO_USAGE_LIMIT_BYTES:
            return False
        if not self.loaded:
            self.loaded = True
            self.observed = amazon_video_usage()
            if self.observed is None:
                log.warning("Amazon video usage unknown - holding new video uploads this run "
                            "(VIDEO_USAGE_LIMIT_GB)")
            else:
                log.info(f"Amazon video usage {_fmt_bytes(self.observed)} of "
                         f"VIDEO_USAGE_LIMIT_GB {_fmt_bytes(VIDEO_USAGE_LIMIT_BYTES)}")
        if self.observed is None:
            return True
        if self.observed + self.added >= VIDEO_USAGE_LIMIT_BYTES:
            if not self.announced:
                self.announced = True
                log.warning("Video budget reached (VIDEO_USAGE_LIMIT_GB): holding new video uploads")
            return True
        return False


def _attempt(fn) -> dict:
    """Run one upload in a worker; turn the outcome into data for the main thread."""
    try:
        node_id, how, size = fn()
    except AmazonAuthError as e:
        return {"auth": e}
    except SkipAsset as e:
        return {"skip": str(e)}
    except Exception as e:
        return {"error": e}
    return {"node": node_id, "how": how, "size": size}


def run_job(job: dict, tmp: str, parent_id: str) -> dict:
    """Upload one asset and/or its Live Photo video. Never raises; touches no state."""
    out = {"job": job, "main": None, "companion": None}
    if job["asset"] is not None:
        out["main"] = _attempt(lambda: sync_asset(job["asset"], job["name"], tmp, parent_id))
        if "node" not in out["main"]:
            return out
    if job["companion_id"]:
        def companion():
            video = fetch_companion(job["companion_id"])
            name = safe_filename(video.get("originalFileName"), video["id"], video.get("originalMimeType"))
            return sync_asset(video, name, tmp, parent_id)
        out["companion"] = _attempt(companion)
    return out


def _admit(job: dict, budget: _VideoBudget, totals: dict) -> dict | None:
    """Main thread, before a job starts: dry-run and video budget."""
    if DRY_RUN:
        if job["asset"] is not None:
            log.info(f"  [dry-run] Would upload {job['name']} ({job['asset']['id']})")
        if job["companion_id"]:
            log.info(f"  [dry-run] Would upload the Live Photo video of {job['name']} ({job['companion_id']})")
        return None
    if job["asset"] is not None and job["asset"].get("type") == "VIDEO" and budget.held():
        totals["deferred"] += 1
        return None
    if job["companion_id"] and budget.held():
        if job["asset"] is None:
            totals["deferred"] += 1
            return None
        job = {**job, "companion_id": None}
    return job


def _apply(state: dict, out: dict, totals: dict, budget: _VideoBudget) -> None:
    """Main thread: record one finished job in the state (saved immediately)."""
    job = out["job"]
    name = job["name"]
    still_id = job["still"]["id"]
    main = out["main"]
    if main is not None:
        if "auth" in main:
            raise main["auth"]
        if "skip" in main:
            log.warning(f"  Skipped {name}: {main['skip']}")
            totals["skipped"] += 1
        elif "error" in main:
            log.error(f"  Failed {name}: {main['error']}")
            totals["errors"] += 1
        else:
            node_id, how = main["node"], main["how"]
            log.info(f"  {how.capitalize()}: {name} → {node_id}")
            state["synced"][still_id] = node_id
            state["first_added"].setdefault(still_id, _now_iso())
            state["last_seen"][still_id] = _now_iso()
            if AP_ALBUM_NAME:
                state["pending_album_add"].append(node_id)
            if how == "adopted" and node_id not in state["adopted_nodes"]:
                # not uploaded by us (could be the user's own backup): never trash it
                state["adopted_nodes"].append(node_id)
            if job["asset"].get("type") == "VIDEO":
                budget.added += main["size"]
            save_state(state)
            totals["uploaded"] += 1
    companion = out["companion"]
    if companion is not None:
        if "auth" in companion:
            raise companion["auth"]
        if "skip" in companion:
            log.warning(f"  Live Photo video of {name} not uploaded ({companion['skip']}) - pair incomplete")
            totals["skipped"] += 1
        elif "error" in companion:
            log.error(f"  Failed Live Photo video of {name}: {companion['error']}")
            totals["errors"] += 1
        else:
            node_id, how = companion["node"], companion["how"]
            log.info(f"  {how.capitalize()} Live Photo video: {name} → {node_id}")
            state["live_pairs"][still_id] = {"video_id": job["companion_id"], "node_id": node_id}
            if how == "adopted" and node_id not in state["adopted_nodes"]:
                state["adopted_nodes"].append(node_id)
            budget.added += companion["size"]
            save_state(state)
            totals["pairs"] += 1
    if AP_ALBUM_NAME and len(state["pending_album_add"]) >= AMAZON_BATCH_SIZE:
        totals["errors"] += flush_pending_album_adds(state)


def transfer(state: dict, jobs: list[dict], parent_id: str | None) -> dict:
    """Run the upload jobs, UPLOAD_WORKERS at a time.

    Workers only stage and upload; every state change, save and album link
    happens on this (main) thread, one result at a time, so the state file
    stays consistent. A rejected Amazon login stops new jobs; the ones
    already running are finished and recorded before the error is raised.
    """
    totals = {"uploaded": 0, "skipped": 0, "deferred": 0, "errors": 0, "pairs": 0}
    budget = _VideoBudget()
    auth_error: AmazonAuthError | None = None

    def progress(done: int) -> None:
        status_update(phase="uploading", progress={
            "done": done, "total": len(jobs), "uploaded": totals["uploaded"],
            "skipped": totals["skipped"], "errors": totals["errors"]})

    with tempfile.TemporaryDirectory(prefix="immich-sync-") as tmp:
        if UPLOAD_WORKERS == 1:
            for index, job in enumerate(jobs):
                progress(index)
                if not transfer_window_open():
                    totals["deferred"] += len(jobs) - index
                    log.info(f"Upload window closed: {len(jobs) - index} upload(s) deferred to a later run")
                    break
                job = _admit(job, budget, totals)
                if job is not None:
                    _apply(state, run_job(job, tmp, parent_id), totals, budget)
        else:
            with ThreadPoolExecutor(max_workers=UPLOAD_WORKERS, thread_name_prefix="upload") as pool:
                queue = iter(enumerate(jobs))
                running: set = set()
                stop = False
                finished = 0
                while True:
                    while not stop and len(running) < UPLOAD_WORKERS:
                        item = next(queue, None)
                        if item is None:
                            stop = True
                            break
                        index, job = item
                        if not transfer_window_open():
                            totals["deferred"] += len(jobs) - index
                            log.info(f"Upload window closed: {len(jobs) - index} upload(s) deferred to a later run")
                            stop = True
                            break
                        try:
                            job = _admit(job, budget, totals)
                        except AmazonAuthError as e:
                            auth_error, stop = e, True
                            break
                        if job is not None:
                            running.add(pool.submit(run_job, job, tmp, parent_id))
                    if not running:
                        break
                    done, running = wait(running, return_when=FIRST_COMPLETED)
                    for future in done:
                        try:
                            _apply(state, future.result(), totals, budget)
                        except AmazonAuthError as e:
                            auth_error = auth_error or e
                            stop = True
                        finished += 1
                        progress(finished)
            if auth_error is not None:
                raise auth_error
        totals["errors"] += flush_pending_album_adds(state)
    return totals


def amazon_album_name(name: str) -> str:
    """Amazon refuses "/" and "\\" in names (HTTP 400 "… is an invalid node name")."""
    return name.replace("/", "-").replace("\\", "-").strip()


def _mirror_album_name(immich_name: str, immich_album_id: str) -> str:
    name = "".join(ch for ch in f"{MIRROR_ALBUM_PREFIX}{immich_name}" if ch.isprintable())
    return amazon_album_name(name)[:200] or f"Immich album {immich_album_id[:8]}"


def _forget_gone_nodes(state: dict, gone: set) -> None:
    """Amazon answered 404 for these nodes: forget them so their assets are uploaded again."""
    if gone:
        log.warning(f"  {len(gone)} node(s) no longer exist on Amazon; will re-upload")
        state["synced"] = {a: n for a, n in state["synced"].items() if n not in gone}


def sync_mirror_albums(state: dict, target_albums: list[tuple[str, str]], src: _Sources) -> tuple[int, bool]:
    """MIRROR_ALBUMS: one Amazon album per Immich album, created and owned by this tool.

    Only albums recorded in state["mirror_albums"] (created here) are ever
    changed, and only memberships this tool added are ever removed. Removals
    need a complete listing of that album and pass the deletion brake.
    Albums that drop out of the sources are left as they are.
    Returns (errors, removals_blocked).
    """
    errors = 0
    blocked = False
    mirrors = state["mirror_albums"]
    current = {aid for _, aid in target_albums}
    left = [aid for aid in mirrors if aid not in current]
    if left:
        log.info(f"{len(left)} mirrored album(s) are not in this run's sources - left unchanged on Amazon")
    for immich_name, immich_album_id in target_albums:
        name = _mirror_album_name(immich_name, immich_album_id)
        entry = mirrors.get(immich_album_id)
        if entry is not None:
            node = get_node(entry["node_id"])
            if not _available(node, "VISUAL_COLLECTION"):
                log.warning(f"Mirrored album '{entry['name']}' ({entry['node_id']}) is gone on Amazon - recreating it")
                entry = None
            elif entry["name"] != name:
                if node.get("name") != entry["name"]:
                    log.info(f"Mirrored album {entry['node_id']} was renamed on Amazon to "
                             f"'{node.get('name')}' - keeping that name")
                    if not DRY_RUN:
                        entry["name"] = name
                        save_state(state)
                elif DRY_RUN:
                    log.info(f"[dry-run] Would rename mirrored album '{entry['name']}' to '{name}'")
                else:
                    try:
                        rename_node(entry["node_id"], name)
                    except AmazonAuthError:
                        raise
                    except Exception as e:
                        log.error(f"Renaming mirrored album '{entry['name']}' failed: {e}")
                        errors += 1
                    else:
                        log.info(f"Renamed mirrored album '{entry['name']}' → '{name}'")
                        entry["name"] = name
                        save_state(state)
        if entry is None:
            if DRY_RUN:
                log.info(f"[dry-run] Would create mirrored album '{name}'")
                entry = {"node_id": None, "name": name, "members": []}
            else:
                try:
                    node_id = create_album(name)
                except AmazonAuthError:
                    raise
                except Exception as e:
                    log.error(f"Creating mirrored album '{name}' failed: {e}")
                    errors += 1
                    continue
                log.info(f"Created mirrored album '{name}' → {node_id}")
                entry = mirrors[immich_album_id] = {"node_id": node_id, "name": name, "members": []}
                save_state(state)

        album_node = entry["node_id"]
        members = set(entry["members"])
        synced = state["synced"]
        desired = {synced[a] for a in src.album_members.get(immich_album_id, ()) if a in synced}
        to_add = sorted(desired - members)
        to_remove = sorted(members - desired)
        if to_remove and not src.album_complete.get(immich_album_id):
            log.error(f"Mirrored album '{name}': not removing {len(to_remove)} photo(s) - "
                      "Immich data for this album is incomplete")
            blocked, to_remove = True, []
        elif to_remove and (len(to_remove) > MAX_DELETE_COUNT
                            or ((len(to_remove) > DELETE_FRACTION_MIN_COUNT or len(to_remove) >= len(members))
                                and len(to_remove) / max(len(members), 1) > MAX_DELETE_FRACTION)):
            log.error(f"Mirrored album '{name}': deletion brake - {len(to_remove)} of {len(members)} "
                      f"photos would be removed (limits: MAX_DELETE_COUNT={MAX_DELETE_COUNT}, "
                      f"MAX_DELETE_FRACTION={MAX_DELETE_FRACTION:g}). Nothing removed.")
            blocked, to_remove = True, []
        if DRY_RUN:
            if to_add or to_remove:
                log.info(f"[dry-run] Mirrored album '{name}': would add {len(to_add)}, remove {len(to_remove)}")
            continue
        if to_add:
            done, gone, failed = _apply_in_batches(
                lambda ids: album_children(album_node, "add", ids), to_add, f"Add to album '{name}'")
            members |= done
            _forget_gone_nodes(state, gone)
            errors += len(failed)
        if to_remove:
            done, gone, failed = _apply_in_batches(
                lambda ids: album_children(album_node, "remove", ids), to_remove, f"Remove from album '{name}'")
            members -= done | gone
            errors += len(failed)
        if to_add or to_remove:
            log.info(f"Mirrored album '{name}': {len(desired)} photo(s), "
                     f"added {len(to_add)}, removed {len(to_remove)}")
        entry["members"] = sorted(members)
        save_state(state)
    return errors, blocked


def sync_favorites(state: dict, present: dict[str, dict]) -> int:
    """FAVORITES: star Amazon nodes of Immich favorites (and, in mirror mode, unstar).

    Every write is verified by re-reading the node. Only stars this tool set
    ("applied") are ever removed; a star that was already there is recorded
    as "observed" and never touched.
    Returns the number of errors.
    """
    synced = state["synced"]
    favorites = state["favorites"]
    wishes: dict[str, list] = {}
    for asset_id, asset in present.items():
        node_id = synced.get(asset_id)
        if node_id:
            wishes.setdefault(node_id, []).append(asset.get("isFavorite"))
    errors = starred = unstarred = 0
    changed = False
    for node_id, values in wishes.items():
        if any(v is True for v in values):
            desire = True
        elif all(v is False for v in values):
            desire = False
        else:
            continue  # Immich did not say: never act on missing data
        record = favorites.get(node_id)
        if desire and record:
            continue
        if not desire and (record is None or (record == "applied" and FAVORITES != "mirror")):
            continue
        if not desire and record == "observed":
            if not DRY_RUN:
                del favorites[node_id]
                changed = True
            continue
        if DRY_RUN:
            log.info(f"  [dry-run] Would {'star' if desire else 'unstar'} {node_id}")
            continue
        try:
            node = get_node(node_id)
            if not _available(node, "FILE"):
                if not desire:
                    del favorites[node_id]
                    changed = True
                continue
            current = node_favorite(node)
            if desire:
                if current is True:
                    favorites[node_id] = "observed"  # starred by someone else: never ours to remove
                elif set_favorite(node_id, True):
                    favorites[node_id] = "applied"
                    starred += 1
                else:
                    log.error(f"  Favorite on {node_id} could not be verified")
                    errors += 1
                    continue
            elif current is True:
                if set_favorite(node_id, False):
                    del favorites[node_id]
                    unstarred += 1
                else:
                    log.error(f"  Removing the favorite on {node_id} could not be verified")
                    errors += 1
                    continue
            elif current is False:
                del favorites[node_id]  # already unstarred on Amazon
            else:
                log.warning(f"  Favorite state of {node_id} unknown on Amazon - not unstarring")
                continue
            changed = True
        except AmazonAuthError:
            raise
        except Exception as e:
            log.error(f"  Favorite update for {node_id} failed: {e}")
            errors += 1
    if changed:
        save_state(state)
    if starred or unstarred:
        log.info(f"Favorites: starred {starred}, unstarred {unstarred}")
    return errors


def retire_companions(state: dict, asset_ids: list[str]) -> tuple[list[str], int]:
    """Before stills are deleted, retire their Live Photo videos the same way.

    Returns the stills that may now be deleted (a still whose video could not
    be trashed waits for a later run, so a pair is never split) and the
    number of errors.
    """
    pairs = state["live_pairs"]
    leaving = set(asset_ids)
    with_pair = [a for a in asset_ids if a in pairs]
    if not with_pair:
        return asset_ids, 0
    still_used = {n for a, n in state["synced"].items() if a not in leaving}
    still_used |= {p["node_id"] for a, p in pairs.items() if a not in leaving}
    adopted = set(state["adopted_nodes"])
    retired: set[str] = set()
    to_trash: dict[str, list[str]] = {}
    for asset_id in with_pair:
        node_id = pairs[asset_id]["node_id"]
        if DELETE_MODE == "trash" and node_id not in still_used and node_id not in adopted:
            to_trash.setdefault(node_id, []).append(asset_id)
        else:
            retired.add(asset_id)
    blocked: set[str] = set()
    errors = 0
    if to_trash:
        done, gone, failed = _apply_in_batches(trash_nodes, list(to_trash), "Trash Live Photo video")
        already = {n for n in failed if _is_trashed(n)}
        for node_id, stills in to_trash.items():
            if node_id in done or node_id in gone or node_id in already:
                retired.update(stills)
                log.info(f"  Trashed Live Photo video {node_id}")
            else:
                blocked.update(stills)
                errors += 1
    nodes = {pairs[a]["node_id"] for a in retired}
    for asset_id in retired:
        del pairs[asset_id]
    unused = nodes - still_used
    state["adopted_nodes"] = [n for n in state["adopted_nodes"] if n not in unused]
    for node_id in unused:
        state["favorites"].pop(node_id, None)
    save_state(state)
    return [a for a in asset_ids if a not in blocked], errors


_ACTIVE_STATE: dict | None = None  # the running sync's state (saved if Amazon stays unavailable)


def run() -> int:
    global _ACTIVE_STATE
    log.info("Starting Immich → Amazon Photos sync" + (" [DRY RUN]" if DRY_RUN else ""))
    state = load_state()
    _ACTIVE_STATE = state

    log.info(f"Immich server version {check_immich_version()}")
    target_albums, immich_complete = _resolve_albums()
    if not target_albums and not LIBRARY_MODE:
        log.error("No matching albums found. Check IMMICH_ALBUMS.")
        return EXIT_ERROR
    my_id = immich_user_id() if LIBRARY_MODE else None
    excluded_tag_ids = resolve_excluded_tags()
    SOURCE_COUNTS.clear()
    if TRANSFER_WINDOW is not None:
        start, end = TRANSFER_WINDOW
        log.info(f"Upload window {start // 60:02d}:{start % 60:02d}-{end // 60:02d}:{end % 60:02d} "
                 f"{TRANSFER_TZ.key}: currently {'open' if transfer_window_open() else 'closed'}")

    if AUTH_MODE == "device":
        refresh_device_session()
    root_id = get_root_id()
    log.info(f"Amazon Photos root node: {root_id}")
    parent_id: str | None = root_id
    if AP_PARENT_FOLDER:
        parent_id = resolve_parent_folder(state, root_id)
        log.info(f"Upload folder '{AP_PARENT_FOLDER}': {parent_id or '(to be created)'}")

    if AP_ALBUM_NAME:
        mirror_ids = {e["node_id"] for e in state["mirror_albums"].values()}
        album_id = find_or_create_album(AP_ALBUM_NAME, state["album_node_id"], mirror_ids)
        log.info(f"Amazon Photos album '{AP_ALBUM_NAME}': {album_id or '(to be created)'}")
        if album_id != state["album_node_id"]:
            if state["synced"]:
                log.info(f"Album is new to this state - linking {len(state['synced'])} tracked photo(s)")
                pending = set(state["pending_album_add"])
                state["pending_album_add"] += [n for n in state["synced"].values() if n not in pending]
            state["album_node_id"] = album_id
            save_state(state)

    errors = flush_pending_album_adds(state)

    src = collect_sources(target_albums, my_id, excluded_tag_ids)
    immich_complete = immich_complete and src.complete
    errors += src.errors
    present_ids = set(src.present)
    if src.excluded:
        log.info("Filtered out (not uploaded, not deleted): "
                 + ", ".join(f"{k} {v}" for k, v in sorted(src.excluded.items())))
    jobs = plan_jobs(state, src.wanted)
    new_count = sum(1 for j in jobs if j["asset"] is not None)
    videos = sum(1 for j in jobs if j["companion_id"])
    log.info(f"{len(src.wanted)} assets in sources, {new_count} new to sync"
             + (f", {videos} Live Photo video(s) to add" if videos else ""))

    tracked_before = len(state["synced"])  # deletion brake base, excluding this run's uploads
    totals = transfer(state, jobs, parent_id)
    errors += totals["errors"]
    synced = state["synced"]

    # Refresh the timestamps used by age-based pruning. Assets seen in a source
    # now get a fresh last_seen; new uploads are stamped as first_added.
    stamp = _now_iso()
    for asset_id in present_ids:
        if asset_id in synced:
            state["last_seen"][asset_id] = stamp
            state["first_added"].setdefault(asset_id, stamp)
    save_state(state)

    delete_blocked = False
    if MIRROR_ALBUMS:
        mirror_errors, delete_blocked = sync_mirror_albums(state, target_albums, src)
        errors += mirror_errors
    if FAVORITES != "off":
        errors += sync_favorites(state, src.present)
    synced = state["synced"]

    # Assets that left every source since the last run
    removed = sorted(set(synced) - present_ids)
    if SYNC_MODE == "mirror":
        candidates = removed
    else:
        if removed:
            log.info(
                f"Accumulate mode: keeping {len(removed)} retired asset(s) "
                f"(PRUNE_MODE={PRUNE_MODE})"
            )
        candidates = select_prune_candidates(state, removed)
        if candidates:
            log.info(f"Prune policy {PRUNE_MODE}: {len(candidates)} retired asset(s) selected")

    total_deleted = 0
    if candidates:
        fraction = len(candidates) / max(tracked_before, 1)
        if not immich_complete:
            log.error(f"Not deleting {len(candidates)} asset(s): Immich data incomplete in this run")
            delete_blocked = True
        elif SYNC_MODE == "accumulate" and errors:
            log.error(
                f"Not pruning {len(candidates)} asset(s): {errors} sync error(s) occurred this run"
            )
            delete_blocked = True
        elif len(candidates) > MAX_DELETE_COUNT or (
                (len(candidates) > DELETE_FRACTION_MIN_COUNT or len(candidates) >= tracked_before)
                and fraction > MAX_DELETE_FRACTION):
            log.error(
                f"Deletion brake: {len(candidates)} of {tracked_before} tracked assets "
                f"({fraction:.0%}) would be deleted (limits: MAX_DELETE_COUNT={MAX_DELETE_COUNT}, "
                f"MAX_DELETE_FRACTION={MAX_DELETE_FRACTION:g}). Nothing deleted."
            )
            delete_blocked = True
        elif DRY_RUN:
            where = "from album" if AP_ALBUM_NAME else "from tracking"
            for asset_id in candidates:
                log.info(f"  [dry-run] Would remove {asset_id} ({synced[asset_id]}) "
                         f"{where}{' and trash it' if DELETE_MODE == 'trash' else ''}"
                         + (" with its Live Photo video" if asset_id in state["live_pairs"] else ""))
        else:
            candidates, companion_errors = retire_companions(state, candidates)
            errors += companion_errors
            if candidates:
                total_deleted, delete_errors = delete_assets(state, candidates)
                errors += delete_errors
            synced = state["synced"]

    log_storage_usage()
    status_update(force=True, phase="finishing", summary={
        "uploaded": totals["uploaded"], "deleted": total_deleted, "skipped": totals["skipped"],
        "deferred": totals["deferred"], "errors": errors, "tracked": len(synced),
        "delete_blocked": delete_blocked, "immich_complete": immich_complete})
    sources = ""
    if DIRECT_ROOTS and SOURCE_COUNTS:
        sources = f" (from disk: {SOURCE_COUNTS.get('direct', 0)}, via Immich: {SOURCE_COUNTS.get('api', 0)})"
    log.info(
        f"Done. Uploaded: {totals['uploaded']}{sources}, Deleted: {total_deleted}, Skipped: {totals['skipped']}, "
        + (f"Live Photo videos: {totals['pairs']}, " if totals["pairs"] else "")
        + (f"Deferred: {totals['deferred']}, " if totals["deferred"] else "")
        + f"Errors: {errors}, Tracked: {len(synced)}" + (" [DRY RUN - nothing written]" if DRY_RUN else "")
    )
    if delete_blocked:
        return EXIT_DELETE_BLOCKED
    if errors or not immich_complete:
        return EXIT_ERROR
    return EXIT_OK


def _is_trashed(node_id: str) -> bool:
    try:
        return ap_get(f"nodes/{quote(node_id, safe='')}").get("status") == "TRASH"
    except AmazonAuthError:
        raise
    except Exception:
        return False


def delete_assets(state: dict, asset_ids: list[str]) -> tuple[int, int]:
    """Remove assets' nodes from the album (and trash them). Returns (deleted, errors).

    Nodes adopted from an existing Amazon file are only removed from the album,
    never trashed. Nodes are also taken out of the mirrored albums this tool
    added them to. State is saved after every batch.
    """
    synced = state["synced"]
    album_id = state["album_node_id"] if AP_ALBUM_NAME else None
    leaving = set(asset_ids)
    # identical content can map two Immich assets to one adopted node - keep shared nodes
    still_used = {n for a, n in synced.items() if a not in leaving}
    node_to_assets: dict[str, list[str]] = {}
    for asset_id in asset_ids:
        if synced[asset_id] in still_used:
            log.info(f"  Forgetting {asset_id}: its node is still used by another asset")
            del synced[asset_id]
            state["first_added"].pop(asset_id, None)
            state["last_seen"].pop(asset_id, None)
        else:
            node_to_assets.setdefault(synced[asset_id], []).append(asset_id)
    node_ids = list(node_to_assets)
    log.info(f"Removing {len(node_ids)} asset(s) that left all Immich albums")

    adopted = set(state["adopted_nodes"])
    total_finished = 0
    total_failed = 0
    for i in range(0, len(node_ids), AMAZON_BATCH_SIZE):
        batch = node_ids[i:i + AMAZON_BATCH_SIZE]
        # nodes still waiting for "add to album" are not in the album yet
        pending = set(state["pending_album_add"])
        if album_id:
            in_album = [n for n in batch if n not in pending]
            done, gone, failed = _apply_in_batches(
                lambda ids: album_children(album_id, "remove", ids), in_album, "Remove from album"
            )
            removed_ok = [n for n in batch if n in done or n in gone or n in pending]
        else:
            failed = set()
            removed_ok = list(batch)
        for entry in state["mirror_albums"].values():
            members = set(entry["members"])
            linked = [n for n in removed_ok if n in members]
            if linked:
                m_done, m_gone, _ = _apply_in_batches(
                    lambda ids: album_children(entry["node_id"], "remove", ids), linked,
                    f"Remove from album '{entry['name']}'")
                entry["members"] = sorted(members - m_done - m_gone)

        finished = {n for n in removed_ok if DELETE_MODE != "trash" or n in adopted}
        to_trash = [n for n in removed_ok if n not in finished]
        if to_trash:
            t_done, t_gone, t_failed = _apply_in_batches(trash_nodes, to_trash, "Trash")
            already = {n for n in t_failed if _is_trashed(n)}  # e.g. trashed by an interrupted run
            finished |= t_done | t_gone | already
            failed |= t_failed - already

        for node_id in batch:
            if node_id not in finished:
                continue
            action = "Trashed" if node_id in to_trash else ("Removed from album" if album_id else "Forgotten")
            state["favorites"].pop(node_id, None)
            for asset_id in node_to_assets[node_id]:
                del synced[asset_id]
                state["first_added"].pop(asset_id, None)
                state["last_seen"].pop(asset_id, None)
                log.info(f"  {action}: {asset_id} ({node_id})")
        state["pending_album_add"] = [n for n in state["pending_album_add"] if n not in finished]
        state["adopted_nodes"] = [n for n in state["adopted_nodes"] if n not in finished]
        save_state(state)
        total_finished += len(finished)
        total_failed += len(failed)
    save_state(state)
    return total_finished, total_failed


def main(argv: list[str] | tuple = ()) -> int:
    if list(argv) == ["amazon-login"]:
        return amazon_login()
    if list(argv) == ["amazon-logout"]:
        return amazon_logout()
    if argv:
        print("Usage: immich_sync.py [amazon-login | amazon-logout]", file=sys.stderr)
        return EXIT_ERROR
    try:
        _configure()
    except ConfigError as e:
        print(f"Error: {e}", file=sys.stderr)
        return EXIT_ERROR

    _setup_logging()
    _STATUS.clear()
    status_update(force=True, state="running", phase="starting", pid=os.getpid(),
                  started_at=_now_iso(), dry_run=DRY_RUN, sync_mode=SYNC_MODE)
    code = EXIT_ERROR
    BUSY.reset()
    try:
        code = run()
    except AmazonUnavailable:
        if _ACTIVE_STATE is not None and not DRY_RUN:
            try:
                save_state(_ACTIVE_STATE)
            except Exception as e:  # noqa: BLE001
                log.error(f"Could not save the state: {e}")
        log.error(f"Amazon kept answering \"busy\" for {BUSY_GIVE_UP_SECONDS // 60} minutes, so this run stopped. "
                  "Everything done so far is kept; the next run carries on. If it keeps happening, Amazon may be "
                  "having trouble (or limiting this account for a while): try again later.")
        code = EXIT_ERROR
    except AmazonAuthError as e:
        if AUTH_MODE == "device":
            log.error(
                f"Amazon rejected the request (HTTP {e.code}): device login expired or removed "
                f"({e.body[:200]}). Sign in again: {LOGIN_COMMAND}. Run aborted."
            )
        else:
            log.error(
                f"Amazon rejected the request (HTTP {e.code}): cookies expired or invalid. "
                f"Copy fresh cookies from the browser, or switch to the device login "
                f"({LOGIN_COMMAND}), and restart. Run aborted."
            )
        code = EXIT_AUTH
    except FatalError as e:
        log.error(str(e))
        code = EXIT_ERROR
    except Exception as e:
        log.error(f"Sync failed: {type(e).__name__}: {e}")
        code = EXIT_ERROR
    else:
        if code == EXIT_OK and not DRY_RUN:
            ping_healthcheck()
    finally:
        status_update(force=True, state="finished", phase="done",
                      finished_at=_now_iso(), exit_code=code)
        _teardown_logging()
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
