#!/usr/bin/env python3
"""
Local web dashboard and scheduler for immich-amazon-sync.

Runs `immich_sync.py` as a subprocess every SYNC_INTERVAL_HOURS (and on demand),
never two at once, and serves a small dashboard plus a JSON API from the same
process. Stdlib only. See docs/dashboard.md.
"""

import base64
import binascii
import contextlib
import hashlib
import hmac
import importlib
import json
import os
import re
import secrets
import signal
import subprocess
import sys
import threading
import time
from collections import deque
from datetime import datetime, timezone
from http import HTTPStatus
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

APP_DIR = Path(__file__).resolve().parent
STATIC_DIR = APP_DIR / "static"
UI_SDK_VERSION = "0.1.0-beta.23"
UI_SDK_PATH = f"/static/ui-sdk-web-{UI_SDK_VERSION}"

MAX_BODY = 64 * 1024  # bytes accepted in a request body
MAX_TRIGGER_BODY = 256 * 1024  # Immich workflow payloads can carry OCR text
WEBHOOK_MAX_DELAY = 600  # a burst of triggers starts a sync at most this long after its first call
MIN_WEBHOOK_SECRET = 32
SESSION_TTL = 12 * 3600
MAX_SESSIONS = 50
LOGIN_MAX_FAILURES = 5  # per client address ...
LOGIN_WINDOW = 300  # ... within this many seconds
STOP_GRACE = 8  # seconds a sync gets to exit after SIGTERM (docker stop waits 10 s)
LOG_FILE_NAME = "immich-sync.log"
STATUS_FILE_NAME = "status.json"
SYNC_MODULE = "immich_sync"  # its device-login steps power the "Sign in to Amazon" dialog
LOGIN_TTL = 15 * 60  # a started Amazon sign-in can be finished for this long
MAX_LOGIN_ADDRESS = 8192  # the pasted maplanding address
COOKIE_NAME = "ias_session"

EXIT_MEANINGS = {
    0: ("ok", "Success"),
    1: ("error", "Finished with errors (config, Immich, or failed uploads). See the log."),
    2: ("blocked", "Planned deletions were held back (deletion brake or incomplete Immich data)."),
    3: ("auth", "Amazon rejected the sign-in: cookies expired or device login removed."),
}

# Variables whose values must never leave this process (checked in every response).
SECRET_VARS = (
    "IMMICH_API_KEY", "AP_SESSION_ID", "AP_UBID_VALUE", "AP_AT_VALUE",
    "HEALTHCHECK_URL", "DASHBOARD_PASSWORD", "WEBHOOK_SECRET",
)
# Removed from the environment of the sync subprocess (it does not need them).
DASHBOARD_ONLY_VARS = ("DASHBOARD_PASSWORD", "DASHBOARD_PASSWORD_FILE", "WEBHOOK_SECRET", "WEBHOOK_SECRET_FILE")

# Shown on the Settings tab: (variable, default shown when unset). Nothing secret here.
SHOWN_SETTINGS = (
    ("SYNC_MODE", "mirror"), ("DRY_RUN", "false"), ("IMMICH_ALBUMS", ""), ("AP_TLD", "de"),
    ("AP_ALBUM_NAME", ""), ("AP_DELETE_MODE", "trash"), ("PRUNE_MODE", "none"),
    ("PRUNE_MAX_COUNT", ""), ("PRUNE_KEEP_RECENT_DAYS", ""), ("SYNC_TYPES", "IMAGE"),
    ("MAX_FILE_MB", "200"), ("SKIP_RAW", "false"), ("INCLUDE_ARCHIVED", "true"),
    ("EXCLUDED_TAGS", ""), ("DIRECT_ROOTS", ""), ("TRANSFER_WINDOW", ""),
    ("TRANSFER_TIMEZONE", ""), ("MAX_DELETE_COUNT", "50"), ("MAX_DELETE_FRACTION", "0.2"),
    ("AMAZON_MAX_RETRIES", "3"), ("SYNC_INTERVAL_HOURS", "6"),
)

_REDACT_PATTERNS = (
    re.compile(r"(?i)(x-api-key\s*[:=]\s*)\S+"),
    re.compile(r"(?i)(authorization\s*[:=]\s*)\S+(\s+\S+)?"),
    re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]+"),
    re.compile(r"(?i)\b((?:session-id|ubid-[a-z]+|at-[a-z]+|sess-at-[a-z]+)=)[^;\s]+"),
    re.compile(r"(?i)(https?://)[^/\s:@]+:[^/\s@]+@"),
)


class ConfigError(Exception):
    pass


def _env(name, default=None, environ=None):
    """NAME, or the contents of the file named by NAME_FILE (Docker secrets)."""
    environ = os.environ if environ is None else environ
    file_path = environ.get(f"{name}_FILE")
    if file_path:
        try:
            return Path(file_path).read_text(encoding="utf-8").strip() or default
        except OSError:
            return default
    value = environ.get(name)
    return value if value else default


def _env_bool(name, default=False, environ=None):
    value = (_env(name, environ=environ) or "").strip().lower()
    if not value:
        return default
    if value in ("1", "true", "yes", "on"):
        return True
    if value in ("0", "false", "no", "off"):
        return False
    raise ConfigError(f"{name} must be true or false")


def _now():
    return datetime.now(timezone.utc)


def _iso(ts):
    """Epoch seconds -> ISO 8601 UTC, or None."""
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds")


def _parse_iso(value):
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _digest(value):
    return hashlib.sha256(value.encode("utf-8", "surrogatepass")).digest()


def _same_secret(given, expected):
    """Constant-time comparison that does not leak the length of the secret."""
    return hmac.compare_digest(_digest(given or ""), _digest(expected))


class Config:
    """Dashboard settings from the environment."""

    def __init__(self, environ=None):
        self.environ = dict(os.environ if environ is None else environ)
        self._load()

    def _get(self, name, default=None):
        return _env(name, default, self.environ)

    def _load(self):
        interval = (self._get("SYNC_INTERVAL_HOURS", "6") or "6").strip()
        if not interval.isdigit() or int(interval) < 1:
            raise ConfigError("SYNC_INTERVAL_HOURS must be a whole number of hours, at least 1")
        self.interval_hours = int(interval)
        port = (self._get("DASHBOARD_PORT", "8080") or "8080").strip()
        if not port.isdigit() or not 1 <= int(port) <= 65535:
            raise ConfigError("DASHBOARD_PORT must be a port number")
        self.port = int(port)
        self.bind = self._get("DASHBOARD_BIND", "0.0.0.0")
        self.password = self._get("DASHBOARD_PASSWORD") or ""
        self.webhook_secret = self._get("WEBHOOK_SECRET") or ""
        self.webhook_problem = None
        if self.webhook_secret and len(self.webhook_secret) < MIN_WEBHOOK_SECRET:
            self.webhook_problem = f"WEBHOOK_SECRET is shorter than {MIN_WEBHOOK_SECRET} characters; trigger endpoint disabled"
            self.webhook_secret = ""
        debounce = (self._get("WEBHOOK_DEBOUNCE_SECONDS", "90") or "90").strip()
        if not debounce.isdigit() or int(debounce) > WEBHOOK_MAX_DELAY:
            raise ConfigError(f"WEBHOOK_DEBOUNCE_SECONDS must be a whole number from 0 to {WEBHOOK_MAX_DELAY}")
        self.debounce = int(debounce)
        self.metrics = _env_bool("METRICS", environ=self.environ)
        self.state_dir = Path(self._get("STATE_DIR", "/data"))
        self.tld = (self._get("AP_TLD", "de") or "de").strip()
        self.user_agent = self._get("AP_USER_AGENT") or None
        self.secrets = {v for v in (self._get(n) for n in SECRET_VARS) if v and len(v) >= 4}
        self.settings = []
        for name, default in SHOWN_SETTINGS:
            value = (self._get(name) or default or "").strip()
            self.settings.append((name, value or "-"))
        self.settings.insert(2, ("IMMICH_URL", _safe_url(self._get("IMMICH_URL", ""))))
        device = (self.state_dir / "amazon_device.json").exists()
        self.settings.append(("Amazon login", "device login" if device else "browser cookies"))
        self.settings.append(("HEALTHCHECK_URL", "set" if self._get("HEALTHCHECK_URL") else "-"))
        self.window_spec = self._get("TRANSFER_WINDOW") or ""
        self.window_tz = self._get("TRANSFER_TIMEZONE") or self._get("TZ") or "UTC"


def _safe_url(value):
    """Scheme://host[:port] only - drops user info, path and query."""
    parts = urlsplit(value or "")
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return "-"
    host = parts.hostname
    if ":" in host:
        host = f"[{host}]"
    try:
        port = f":{parts.port}" if parts.port else ""
    except ValueError:
        port = ""
    return f"{parts.scheme}://{host}{port}"


def upload_window_state(spec, tz_name, now=None):
    """{'configured', 'open', 'window', 'timezone'} for a TRANSFER_WINDOW like 23:00-06:00."""
    if not spec:
        return {"configured": False, "open": True, "window": None, "timezone": None}
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*", spec)
    try:
        tz = ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError):
        tz = None
    if not m or tz is None:
        return {"configured": True, "open": None, "window": spec[:40], "timezone": tz_name[:60], "invalid": True}
    h1, m1, h2, m2 = (int(g) for g in m.groups())
    start, end = h1 * 60 + m1, h2 * 60 + m2
    local = (now or _now()).astimezone(tz)
    minute = local.hour * 60 + local.minute
    is_open = start <= minute < end if start < end else (minute >= start or minute < end)
    return {"configured": True, "open": is_open,
            "window": f"{h1:02d}:{m1:02d}-{h2:02d}:{m2:02d}", "timezone": tz.key}


class Redactor:
    def __init__(self, values):
        # longest first so a secret that contains another is masked whole
        self.values = sorted(values, key=len, reverse=True)

    def __call__(self, text):
        for value in self.values:
            if value in text:
                text = text.replace(value, "***")
        for pattern in _REDACT_PATTERNS:
            text = pattern.sub(lambda m: m.group(1) + "***", text)
        return text


# Scheduler


class Scheduler:
    """Runs the sync subprocess on a timer and on request, one run at a time."""

    def __init__(self, command, config, env=None, clock=time.time):
        self.command = list(command)
        self.config = config
        self.clock = clock
        self.interval = config.interval_hours * 3600
        self.env = dict(os.environ if env is None else env)
        for name in DASHBOARD_ONLY_VARS:
            self.env.pop(name, None)
        self.redact = Redactor(config.secrets)
        self.cond = threading.Condition()
        self.proc = None
        self.current = None  # dict for the running sync
        self.last = None  # dict for the last finished sync (this process)
        self.pending = None  # requested run: {"dry_run", "reason", "not_before", "first"}
        self.next_run = clock()  # first scheduled run right away, like the shell loop
        self.stopping = False
        self.output = deque(maxlen=200)  # last lines printed by the current/last run
        self.runs_started = 0

    # requests (called from HTTP threads)

    def request_now(self, dry_run, reason):
        """Start a run as soon as possible. Returns 'queued' or 'busy'."""
        with self.cond:
            if self.stopping:
                return "stopping"
            if self.current is not None or (self.pending and self.pending["reason"] != "webhook"):
                return "busy"
            now = self.clock()
            self.pending = {"dry_run": dry_run, "reason": reason, "not_before": now, "first": now}
            self.cond.notify_all()
            return "queued"

    def request_debounced(self, reason="webhook"):
        """Coalesce a burst of requests into one run.

        The run starts after `debounce` seconds without a new request, but no later
        than WEBHOOK_MAX_DELAY after the first request of the burst. Requests that
        arrive while a sync is running queue exactly one more run after it.
        """
        with self.cond:
            if self.stopping:
                return "stopping", None
            now = self.clock()
            debounce = self.config.debounce
            if self.pending is not None:
                first = self.pending["first"]
                self.pending["not_before"] = max(self.pending["not_before"],
                                                 min(now + debounce, first + WEBHOOK_MAX_DELAY))
                if self.pending["dry_run"]:
                    self.pending["dry_run"] = False
                result = "coalesced"
            else:
                self.pending = {"dry_run": False, "reason": reason, "not_before": now + debounce, "first": now}
                result = "queued"
            self.cond.notify_all()
            return result, self.pending["not_before"]

    # main loop (own thread)

    def loop(self):
        while True:
            with self.cond:
                while True:
                    if self.stopping:
                        return
                    now = self.clock()
                    if self.pending is not None and now >= self.pending["not_before"]:
                        job, self.pending = self.pending, None
                        break
                    if now >= self.next_run:
                        job = {"dry_run": False, "reason": "schedule"}
                        break
                    due = self.next_run
                    if self.pending is not None:
                        due = min(due, self.pending["not_before"])
                    self.cond.wait(timeout=min(max(due - now, 0.05), 60))
            self._run(job)

    def _run(self, job):
        env = dict(self.env)
        if job["dry_run"]:
            env["DRY_RUN"] = "true"
        started = self.clock()
        with self.cond:
            if self.stopping:
                return
            self.output.clear()
            try:
                proc = subprocess.Popen(
                    self.command, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace", bufsize=1,
                )
            except OSError as e:
                self.last = {"started": started, "finished": self.clock(), "exit_code": 127,
                             "reason": job["reason"], "dry_run": job["dry_run"], "pid": None}
                self.output.append(f"Error: cannot start sync: {e.strerror}")
                self._schedule_after(job)
                return
            self.proc = proc
            self.runs_started += 1
            self.current = {"started": started, "reason": job["reason"], "dry_run": job["dry_run"], "pid": proc.pid}
        print(f"=== Sync run ({job['reason']}{', dry run' if job['dry_run'] else ''}): "
              f"{_iso(started)} ===", flush=True)
        for line in proc.stdout:
            sys.stdout.write(line)
            sys.stdout.flush()
            self.output.append(self.redact(line.rstrip("\n"))[:2000])
        proc.stdout.close()
        code = proc.wait()
        with self.cond:
            self.proc = None
            self.last = {**self.current, "finished": self.clock(), "exit_code": code}
            self.current = None
            self._schedule_after(job)
            self.cond.notify_all()
        if code != 0:
            print(f"Sync finished with exit code {code}", flush=True)
        print(f"=== Next scheduled run: {_iso(self.next_run)} ===", flush=True)

    def _schedule_after(self, job):
        # a dry run does not move the schedule; any real run restarts the interval
        if not job["dry_run"]:
            self.next_run = self.clock() + self.interval

    def stop(self, grace=STOP_GRACE):
        """Stop scheduling and terminate a running sync (SIGTERM, then SIGKILL)."""
        with self.cond:
            self.stopping = True
            proc = self.proc
            self.cond.notify_all()
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=grace)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()

    def snapshot(self):
        with self.cond:
            return {
                "current": dict(self.current) if self.current else None,
                "last": dict(self.last) if self.last else None,
                "pending": dict(self.pending) if self.pending else None,
                "next_run": self.next_run,
                "stopping": self.stopping,
                "output": list(self.output),
            }


# Reading the sync's files


def read_status_file(state_dir):
    try:
        with open(state_dir / STATUS_FILE_NAME, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def read_log_tail(state_dir, lines=200, max_bytes=256 * 1024):
    path = state_dir / LOG_FILE_NAME
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - max_bytes))
            data = f.read()
    except OSError:
        return []
    text = data.decode("utf-8", "replace").splitlines()
    if size > max_bytes and text:
        text = text[1:]  # first line is probably cut
    return text[-lines:]


_LOG_LINE = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)(?:,\d+)? \[(ERROR|WARNING)\] (.*)$")


def recent_errors(log_lines, output_lines, limit=30):
    """ERROR/WARNING lines from the log (newest first), plus startup errors from the last run."""
    found = []
    for line in log_lines:
        m = _LOG_LINE.match(line)
        if m:
            found.append({"time": m.group(1), "level": m.group(2).lower(), "message": m.group(3)[:1000]})
    for line in output_lines:
        if line.startswith("Error:"):  # config errors happen before the log file exists
            found.append({"time": None, "level": "error", "message": line[:1000]})
    return list(reversed(found))[:limit]


def _fmt_bytes(n):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n} B"


# The app (state shared by all request handlers)


class AmazonLogin:
    """Device login from the browser: start → (user signs in at Amazon) → finish, or remove.

    Uses the sync module's own steps, so the console command and this dialog behave the
    same. The pending sign-in (PKCE verifier and device serial) stays in this process'
    memory and is never sent to the browser; tokens and codes never leave the server.
    """

    def __init__(self, config):
        self.config = config
        self.pending = None
        self.busy = threading.Lock()  # one start/finish/remove at a time
        self._module = None

    def module(self):
        if self._module is None:
            if str(APP_DIR) not in sys.path:
                sys.path.insert(0, str(APP_DIR))
            self._module = importlib.import_module(SYNC_MODULE)
        return self._module

    def device_file(self):
        return self.config.state_dir / self.module().DEVICE_FILE_NAME

    def status(self):
        try:
            info = dict(self.module().device_login_status(self.device_file()))
        except Exception:  # noqa: BLE001 - status must never break the dashboard
            info = {"active": False, "error": "unavailable"}
        pending = self.pending
        info["pending"] = bool(pending and pending["expires"] > time.time())
        info["marketplace"] = info.get("tld") or self.config.tld
        return {k: v for k, v in info.items() if k in (
            "active", "valid", "device_name", "registered_at", "marketplace", "pending", "error")}

    @contextlib.contextmanager
    def _locked(self):
        """Run one step at a time; a second concurrent request gets LoginBusy (409)."""
        if not self.busy.acquire(blocking=False):
            raise LoginBusy()
        try:
            yield
        finally:
            self.busy.release()

    def start(self):
        with self._locked():
            pending = self.module().start_device_login(self.config.tld)
            pending["expires"] = time.time() + LOGIN_TTL
            self.pending = pending
            return {"url": pending["url"], "marketplace": pending["tld"], "expires_in": LOGIN_TTL}

    def finish(self, address):
        mod = self.module()
        with self._locked():
            pending = self.pending
            if not pending or pending["expires"] < time.time():
                self.pending = None
                raise mod.DeviceLoginError("This sign-in expired or was not started. Start it again.")
            user_agent = self.config.user_agent or mod.DEFAULT_USER_AGENT
            try:
                result = mod.finish_device_login(pending, address, self.device_file(), user_agent)
            except mod.DeviceLoginError as e:
                if e.amazon:  # the code is used up: a new sign-in is needed
                    self.pending = None
                raise
            self.pending = None
            return result

    def remove(self):
        with self._locked():
            self.pending = None
            return self.module().remove_device_login(self.device_file())


class LoginBusy(Exception):
    pass


class Dashboard:
    def __init__(self, config, scheduler):
        self.config = config
        self.scheduler = scheduler
        self.redact = Redactor(config.secrets)
        self.key = secrets.token_bytes(32)  # per process: sessions end on restart
        self.sessions = {}  # sid -> expiry
        self.failures = {}  # client address -> deque of failure times
        self.last_storage = {}
        self.lock = threading.Lock()
        self.static = self._index_static()
        self.amazon_login = AmazonLogin(config)

    @property
    def auth_enabled(self):
        return bool(self.config.password)

    @staticmethod
    def _index_static():
        """Exact map of URL path -> file. Requests are looked up here, never joined to a path."""
        files = {}
        if STATIC_DIR.is_dir():
            for path in STATIC_DIR.rglob("*"):
                if path.is_file() and not path.is_symlink():
                    files["/static/" + path.relative_to(STATIC_DIR).as_posix()] = path
        return files

    # sessions and CSRF

    def new_session(self):
        sid = secrets.token_urlsafe(32)
        now = time.time()
        with self.lock:
            for old in [s for s, exp in self.sessions.items() if exp < now]:
                del self.sessions[old]
            while len(self.sessions) >= MAX_SESSIONS:
                del self.sessions[min(self.sessions, key=self.sessions.get)]
            self.sessions[sid] = now + SESSION_TTL
        return sid

    def valid_session(self, sid):
        if not sid:
            return False
        with self.lock:
            exp = self.sessions.get(sid)
            if exp is None:
                return False
            if exp < time.time():
                del self.sessions[sid]
                return False
            return True

    def end_session(self, sid):
        with self.lock:
            self.sessions.pop(sid, None)

    def csrf_token(self, identity):
        return hmac.new(self.key, b"csrf:" + identity.encode(), hashlib.sha256).hexdigest()

    # login throttling

    def too_many_failures(self, client):
        now = time.time()
        with self.lock:
            q = self.failures.get(client)
            while q and q[0] < now - LOGIN_WINDOW:
                q.popleft()
            return bool(q) and len(q) >= LOGIN_MAX_FAILURES

    def note_failure(self, client):
        with self.lock:
            if len(self.failures) > 1000:
                self.failures.clear()
            self.failures.setdefault(client, deque(maxlen=LOGIN_MAX_FAILURES * 2)).append(time.time())

    # status

    def status(self, include_log=False, log_lines=200):
        snap = self.scheduler.snapshot()
        file_status = read_status_file(self.config.state_dir)
        current, last, pending = snap["current"], snap["last"], snap["pending"]
        running = current is not None
        file_pid = file_status.get("pid")

        progress = None
        phase = None
        amazon_busy = None
        if running and file_pid == current["pid"] and file_status.get("state") == "running":
            progress = file_status.get("progress")
            phase = file_status.get("phase")
            busy = file_status.get("amazon_busy")
            if isinstance(busy, dict) and all(isinstance(busy.get(k), int) for k in ("code", "wait")) \
                    and isinstance(busy.get("since"), str):
                amazon_busy = {"code": busy["code"], "wait": busy["wait"], "since": busy["since"][:40]}

        last_run = None
        if last is not None:
            matches = file_pid is not None and file_pid == last.get("pid")
            last_run = self._run_info(last, file_status if matches else {})
        elif file_status.get("started_at") and not (running and file_pid == current["pid"]):
            # from before this container start
            code = file_status.get("exit_code")
            info = {"started": _ts(file_status.get("started_at")), "finished": _ts(file_status.get("finished_at")),
                    "exit_code": code, "reason": "earlier", "dry_run": bool(file_status.get("dry_run"))}
            last_run = self._run_info(info, file_status)
            if file_status.get("state") == "running" and not running:
                last_run["result"] = "interrupted"
                last_run["result_text"] = "Interrupted (the container stopped during the run)."

        log_tail = read_log_tail(self.config.state_dir, lines=1000)
        errors = recent_errors(log_tail, snap["output"])
        storage = _clean_storage(file_status.get("storage") if isinstance(file_status.get("storage"), dict) else {})
        with self.lock:  # a running sync has not reported usage yet: keep the last known numbers
            if storage:
                self.last_storage = storage
            storage = self.last_storage
        data = {
            "server_time": _now().isoformat(timespec="seconds"),
            "running": running,
            "stopping": snap["stopping"],
            "current_run": None if not running else {
                "started_at": _iso(current["started"]), "trigger": current["reason"],
                "dry_run": current["dry_run"], "phase": phase, "progress": _clean_progress(progress),
                "amazon_busy": amazon_busy,  # Amazon answered "busy": the run waits {code, wait (s), since}
            },
            "last_run": last_run,
            "next_run_at": _iso(snap["next_run"]),
            "pending": None if not pending else {
                "trigger": pending["reason"], "dry_run": pending["dry_run"], "run_at": _iso(pending["not_before"]),
            },
            "interval_hours": self.config.interval_hours,
            "upload_window": upload_window_state(self.config.window_spec, self.config.window_tz),
            "storage": storage,
            "settings": [{"name": n, "value": v} for n, v in self.config.settings],
            "auth": "password" if self.auth_enabled else "none",
            "actions_enabled": self.auth_enabled,
            "webhook": {"enabled": bool(self.config.webhook_secret), "problem": self.config.webhook_problem,
                        "debounce_seconds": self.config.debounce},
            "metrics_enabled": self.config.metrics,
            "amazon_login": self.amazon_login.status(),
            "recent_errors": errors,
        }
        if include_log:
            data["log"] = log_tail[-log_lines:]
        return data

    @staticmethod
    def _run_info(run, file_status):
        code = run.get("exit_code")
        if code is None:
            result, text = "unknown", "Unknown"
        elif code < 0 or code in (143, 137):
            result, text = "stopped", "Stopped before it finished."
        elif code == 127:
            result, text = "error", "The sync could not be started."
        else:
            result, text = EXIT_MEANINGS.get(code, ("error", f"Exit code {code}"))
        summary = file_status.get("summary") if isinstance(file_status.get("summary"), dict) else None
        if summary is not None:
            summary = {k: summary.get(k) for k in ("uploaded", "deleted", "skipped", "deferred", "errors",
                                                    "tracked", "delete_blocked") if k in summary}
        started, finished = run.get("started"), run.get("finished")
        return {
            "started_at": _iso(started), "finished_at": _iso(finished),
            "duration_seconds": round(finished - started, 1) if started and finished else None,
            "exit_code": code, "result": result, "result_text": text,
            "trigger": run.get("reason"), "dry_run": bool(run.get("dry_run")), "summary": summary,
        }

    def metrics(self):
        s = self.status()
        out = []

        def metric(name, value, help_text, labels=""):
            if value is None:
                return
            if isinstance(value, bool):
                value = int(value)
            if not any(line.startswith(f"# HELP {name} ") for line in out):
                out.append(f"# HELP {name} {help_text}")
                out.append(f"# TYPE {name} gauge")
            out.append(f"{name}{labels} {value}")

        metric("immich_sync_up", 1, "Dashboard process is running.")
        metric("immich_sync_running", s["running"], "A sync is running.")
        metric("immich_sync_next_run_timestamp_seconds", _ts(s["next_run_at"]), "Next scheduled run.")
        window = s["upload_window"]
        if window["open"] is not None:
            metric("immich_sync_upload_window_open", window["open"], "Uploads may start now.")
        last = s["last_run"]
        if last:
            metric("immich_sync_last_run_timestamp_seconds", _ts(last["finished_at"]), "End of the last run.")
            metric("immich_sync_last_run_duration_seconds", last["duration_seconds"], "Duration of the last run.")
            if last["exit_code"] is not None:
                metric("immich_sync_last_exit_code", last["exit_code"], "Exit code of the last run.")
            metric("immich_sync_last_run_success", last["result"] == "ok", "Last run succeeded.")
            for key, value in (last["summary"] or {}).items():
                if isinstance(value, int) and not isinstance(value, bool):
                    name = "immich_sync_tracked_assets" if key == "tracked" else f"immich_sync_last_run_{key}"
                    metric(name, value, f"Last run: {key}.")
        for category, values in s["storage"].items():
            if category in ("photo", "video", "other"):
                metric("immich_sync_amazon_storage_bytes", values.get("bytes"), "Amazon storage used.",
                       f'{{category="{category}"}}')
                metric("immich_sync_amazon_storage_files", values.get("count"), "Amazon file count.",
                       f'{{category="{category}"}}')
        return "\n".join(out) + "\n"


def _ts(iso_value):
    parsed = _parse_iso(iso_value) if iso_value else None
    return parsed.timestamp() if parsed else None


def _clean_progress(progress):
    if not isinstance(progress, dict):
        return None
    return {k: progress[k] for k in ("done", "total", "uploaded", "skipped", "errors")
            if isinstance(progress.get(k), int)}


def _clean_storage(storage):
    clean = {}
    for category in ("photo", "video", "other"):
        values = storage.get(category)
        if isinstance(values, dict) and isinstance(values.get("bytes"), (int, float)):
            clean[category] = {"count": values.get("count"), "bytes": values["bytes"],
                               "size": _fmt_bytes(values["bytes"])}
    return clean


# HTTP


SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; "
        "img-src 'self' data:; "
        "connect-src 'self'; font-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "same-origin",  # no-referrer would make browsers send "Origin: null" on form posts
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
}

CONTENT_TYPES = {
    ".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8",
    ".txt": "text/plain; charset=utf-8", ".svg": "image/svg+xml", ".png": "image/png",
    ".ico": "image/x-icon", ".json": "application/json", "": "text/plain; charset=utf-8",
}


class Handler(BaseHTTPRequestHandler):
    server_version = "immich-amazon-sync"
    protocol_version = "HTTP/1.1"
    timeout = 20  # seconds per socket operation: slow clients cannot hold a thread forever

    @property
    def app(self) -> Dashboard:
        return self.server.app

    # plumbing

    def version_string(self):
        return self.server_version

    def log_message(self, fmt, *args):  # quiet: only errors are logged, without query strings
        pass

    def log_error(self, fmt, *args):
        pass

    def _log(self, status):
        path = urlsplit(self.path).path[:200]
        print(f"dashboard: {self.command} {path} -> {int(status)} ({self.client_address[0]})", flush=True)

    def _send(self, status, body=b"", content_type="text/plain; charset=utf-8", headers=None, cache=False):
        if isinstance(body, str):
            body = body.encode("utf-8")
        if self.command == "HEAD":
            payload = b""
        else:
            payload = body
        if int(status) >= 400 and int(status) not in (401, 404):
            self._log(status)
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "public, max-age=86400" if cache else "no-store")
        for name, value in SECURITY_HEADERS.items():
            self.send_header(name, value)
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        if payload:
            self.wfile.write(payload)

    def _json(self, status, data, headers=None):
        self._send(status, json.dumps(data), "application/json; charset=utf-8", headers)

    def _error(self, status, message, headers=None):
        self._json(status, {"error": message}, headers)

    def _redirect(self, location, headers=None):
        h = {"Location": location}
        h.update(headers or {})
        self._send(HTTPStatus.SEE_OTHER, b"", headers=h)

    def _read_body(self, limit=MAX_BODY):
        """Body bytes, or None after an error response (too large, bad length)."""
        if "chunked" in self.headers.get("Transfer-Encoding", "").lower():
            self._error(HTTPStatus.LENGTH_REQUIRED, "Content-Length required")
            return None
        raw = self.headers.get("Content-Length", "0") or "0"
        if not raw.isdigit():
            self._error(HTTPStatus.BAD_REQUEST, "bad Content-Length")
            return None
        length = int(raw)
        if length > limit:
            self.close_connection = True
            self._error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "body too large")
            return None
        return self.rfile.read(length) if length else b""

    def _cookie(self, name):
        try:
            jar = SimpleCookie(self.headers.get("Cookie", ""))
        except CookieError:
            return None
        morsel = jar.get(name)
        return morsel.value if morsel else None

    def _client(self):
        return self.client_address[0]

    # auth

    def _identity(self):
        """'session:<sid>' or 'basic' when authenticated, None otherwise ('open' without a password)."""
        if not self.app.auth_enabled:
            return "open"
        sid = self._cookie(COOKIE_NAME)
        if sid and self.app.valid_session(sid):
            return "session:" + sid
        header = self.headers.get("Authorization", "")
        if header[:6].lower() == "basic ":
            try:
                decoded = base64.b64decode(header[6:].strip(), validate=True).decode("utf-8")
            except (binascii.Error, UnicodeDecodeError):
                return None
            _, _, password = decoded.partition(":")
            if self.app.too_many_failures(self._client()):
                return None
            if _same_secret(password, self.app.config.password):
                return "basic"
            self.app.note_failure(self._client())
        return None

    def _require_auth(self, html=False):
        identity = self._identity()
        if identity is not None:
            return identity
        if html:
            self._redirect("/login")
        else:
            self._error(HTTPStatus.UNAUTHORIZED, "authentication required",
                        {"WWW-Authenticate": 'Basic realm="immich-amazon-sync", charset="UTF-8"'})
        return None

    def _same_origin(self):
        """Reject cross-site browser requests (defence in depth on top of the CSRF token)."""
        if self.headers.get("Sec-Fetch-Site", "same-origin") not in ("same-origin", "none"):
            return False
        origin = self.headers.get("Origin")
        if origin and origin != "null":
            host = self.headers.get("Host", "")
            if urlsplit(origin).netloc != host:
                return False
        elif origin == "null":
            return False
        return True

    def _check_csrf(self, identity, token):
        if identity in (None, "open"):
            return False
        expected = self.app.csrf_token(identity)
        return bool(token) and hmac.compare_digest(str(token), expected) and self._same_origin()

    # routing

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        path = urlsplit(self.path).path
        if path == "/healthz":
            return self._send(HTTPStatus.OK, "ok\n")
        if path.startswith("/static/"):
            return self._static(path)
        if path == "/favicon.ico":
            return self._send(HTTPStatus.NO_CONTENT)
        if path == "/login":
            if not self.app.auth_enabled:
                return self._redirect("/")
            return self._page("login.html", {"error": ""})
        if path == "/":
            identity = self._require_auth(html=True)
            if identity is None:
                return
            return self._page("index.html", {
                "csrf": self.app.csrf_token(identity) if identity != "open" else "",
            })
        if path == "/api/status":
            if self._require_auth() is None:
                return
            query = parse_qs(urlsplit(self.path).query)
            include_log = query.get("log", ["0"])[0] == "1"
            try:
                lines = max(1, min(int(query.get("lines", ["200"])[0]), 1000))
            except ValueError:
                lines = 200
            return self._json(HTTPStatus.OK, self._scrub(self.app.status(include_log, lines)))
        if path == "/metrics":
            if not self.app.config.metrics:
                return self._error(HTTPStatus.NOT_FOUND, "not found")
            if self._require_auth() is None:
                return
            body = self.app.redact(self.app.metrics())
            return self._send(HTTPStatus.OK, body, "text/plain; version=0.0.4; charset=utf-8")
        if path in ("/api/trigger", "/api/sync", "/logout") or path.startswith("/api/amazon-login/"):
            return self._error(HTTPStatus.METHOD_NOT_ALLOWED, "use POST", {"Allow": "POST, PUT" if path == "/api/trigger" else "POST"})
        return self._error(HTTPStatus.NOT_FOUND, "not found")

    def do_POST(self):
        path = urlsplit(self.path).path
        if path == "/api/trigger":
            return self._trigger()
        return self._post(path)

    def do_PUT(self):
        # Immich workflow webhooks can be configured to use PUT
        if urlsplit(self.path).path == "/api/trigger":
            return self._trigger()
        self._error(HTTPStatus.METHOD_NOT_ALLOWED, "method not allowed")

    def do_DELETE(self):
        self._error(HTTPStatus.METHOD_NOT_ALLOWED, "method not allowed")

    do_PATCH = do_DELETE

    def _post(self, path):
        if path.startswith("/api/amazon-login/"):
            return self._amazon_login(path.rsplit("/", 1)[1])
        body = self._read_body()
        if body is None:
            return
        form = self._form(body)
        if path == "/login":
            return self._login(form)
        if path == "/logout":
            identity = self._identity()
            if not self._check_csrf(identity, form.get("csrf")):
                return self._error(HTTPStatus.FORBIDDEN, "invalid CSRF token")
            if identity and identity.startswith("session:"):
                self.app.end_session(identity[8:])
            return self._redirect("/login", {"Set-Cookie": f"{COOKIE_NAME}=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict"})
        if path == "/api/sync":
            identity = self._require_auth()
            if identity is None:
                return
            if not self.app.auth_enabled:
                return self._error(HTTPStatus.FORBIDDEN, "read-only: set DASHBOARD_PASSWORD to enable actions")
            if not self._check_csrf(identity, self.headers.get("X-CSRF-Token") or form.get("csrf")):
                self._log(HTTPStatus.FORBIDDEN)
                return self._error(HTTPStatus.FORBIDDEN, "invalid CSRF token")
            dry_run = str(form.get("dry_run", "")).lower() in ("1", "true", "yes", "on")
            result = self.app.scheduler.request_now(dry_run, "dry run button" if dry_run else "sync button")
            self._log(HTTPStatus.ACCEPTED if result == "queued" else HTTPStatus.CONFLICT)
            if result == "queued":
                return self._json(HTTPStatus.ACCEPTED, {"status": "queued", "dry_run": dry_run})
            return self._json(HTTPStatus.CONFLICT, {"status": result, "error": "a sync is already running or queued"})
        return self._error(HTTPStatus.NOT_FOUND, "not found")

    def _form(self, body):
        ctype = self.headers.get("Content-Type", "").split(";")[0].strip().lower()
        try:
            if ctype == "application/json":
                data = json.loads(body.decode("utf-8") or "{}")
                return {str(k): v for k, v in data.items()} if isinstance(data, dict) else {}
            if ctype == "application/x-www-form-urlencoded":
                return {k: v[0] for k, v in parse_qs(body.decode("utf-8"), max_num_fields=20).items()}
        except (ValueError, UnicodeDecodeError):
            pass
        return {}

    # handlers

    def _login(self, form):
        if not self.app.auth_enabled:
            return self._redirect("/")
        if not self._same_origin():
            return self._error(HTTPStatus.FORBIDDEN, "cross-site login refused")
        client = self._client()
        if self.app.too_many_failures(client):
            self._log(HTTPStatus.TOO_MANY_REQUESTS)
            return self._page("login.html", {"error": "Too many failed attempts. Wait a few minutes."},
                              status=HTTPStatus.TOO_MANY_REQUESTS)
        if not _same_secret(str(form.get("password", "")), self.app.config.password):
            self.app.note_failure(client)
            self._log(HTTPStatus.UNAUTHORIZED)
            time.sleep(0.5)
            return self._page("login.html", {"error": "Wrong password."}, status=HTTPStatus.UNAUTHORIZED)
        sid = self.app.new_session()
        cookie = f"{COOKIE_NAME}={sid}; Path=/; Max-Age={SESSION_TTL}; HttpOnly; SameSite=Strict"
        return self._redirect("/", {"Set-Cookie": cookie})

    def _amazon_login(self, action):
        """POST /api/amazon-login/{start,finish,remove}: needs the password and a CSRF token."""
        body = self._read_body(MAX_LOGIN_ADDRESS + 1024)
        if body is None:
            return
        if action not in ("start", "finish", "remove"):
            return self._error(HTTPStatus.NOT_FOUND, "not found")
        identity = self._require_auth()
        if identity is None:
            return
        if not self.app.auth_enabled:
            return self._error(HTTPStatus.FORBIDDEN, "read-only: set DASHBOARD_PASSWORD to sign in to Amazon here")
        form = self._form(body)
        if not self._check_csrf(identity, self.headers.get("X-CSRF-Token") or form.get("csrf")):
            self._log(HTTPStatus.FORBIDDEN)
            return self._error(HTTPStatus.FORBIDDEN, "invalid CSRF token")
        login = self.app.amazon_login
        try:
            mod = login.module()
        except Exception:  # noqa: BLE001
            return self._error(HTTPStatus.INTERNAL_SERVER_ERROR, "the sync module could not be loaded")
        try:
            if action == "start":
                return self._json(HTTPStatus.OK, login.start())
            if action == "finish":
                address = form.get("address")
                if not isinstance(address, str) or not address.strip() or len(address) > MAX_LOGIN_ADDRESS:
                    return self._json(HTTPStatus.BAD_REQUEST, {"error": "Paste the complete address from the Amazon page."})
                result = login.finish(address.strip())
                print(f"dashboard: Amazon device login saved (device \"{result['device_name']}\")", flush=True)
                return self._json(HTTPStatus.OK, self._scrub({"status": "ok", **result}))
            ok, message = login.remove()
            print("dashboard: Amazon device login removed", flush=True)
            return self._json(HTTPStatus.OK, self._scrub({"status": "ok" if ok else "partial", "message": message}))
        except LoginBusy:
            return self._json(HTTPStatus.CONFLICT, {"error": "Another Amazon sign-in step is running. Try again in a moment."})
        except mod.DeviceLoginError as e:
            status = HTTPStatus.BAD_GATEWAY if e.amazon else HTTPStatus.BAD_REQUEST
            return self._json(status, self._scrub({"error": str(e)}))
        except Exception as e:  # noqa: BLE001 - never leak details or tracebacks
            print(f"dashboard: Amazon sign-in failed ({type(e).__name__})", flush=True)
            return self._json(HTTPStatus.BAD_GATEWAY, {"error": f"Amazon sign-in failed ({type(e).__name__}). See the container log."})

    def _trigger(self):
        secret = self.app.config.webhook_secret
        if not secret:
            self.close_connection = True
            return self._error(HTTPStatus.SERVICE_UNAVAILABLE, "trigger endpoint disabled (set WEBHOOK_SECRET)")
        client = self._client()
        if self.app.too_many_failures(client):
            self._log(HTTPStatus.TOO_MANY_REQUESTS)
            self.close_connection = True
            return self._error(HTTPStatus.TOO_MANY_REQUESTS, "too many failed attempts")
        header = self.headers.get("Authorization", "")
        token = header[7:].strip() if header[:7].lower() == "bearer " else ""
        if not _same_secret(token, secret):
            self.app.note_failure(client)
            self._log(HTTPStatus.UNAUTHORIZED)
            self.close_connection = True
            return self._error(HTTPStatus.UNAUTHORIZED, "invalid token", {"WWW-Authenticate": "Bearer"})
        body = self._read_body(MAX_TRIGGER_BODY)
        if body is None:
            return
        result, run_at = self.app.scheduler.request_debounced("webhook")
        if result == "stopping":
            return self._error(HTTPStatus.SERVICE_UNAVAILABLE, "shutting down")
        print(f"dashboard: webhook trigger{_describe_trigger(body)} from {client}: sync {result}, "
              f"starts at {_iso(run_at)} at the earliest", flush=True)
        return self._json(HTTPStatus.ACCEPTED, {"status": "accepted", "run_at": _iso(run_at)})

    def _static(self, path):
        file = self.app.static.get(unquote(path))
        if file is None:
            return self._error(HTTPStatus.NOT_FOUND, "not found")
        try:
            body = file.read_bytes()
        except OSError:
            return self._error(HTTPStatus.NOT_FOUND, "not found")
        ctype = CONTENT_TYPES.get(file.suffix, "application/octet-stream")
        return self._send(HTTPStatus.OK, body, ctype, cache=UI_SDK_PATH in path)

    def _page(self, name, values, status=HTTPStatus.OK):
        template = (STATIC_DIR / name).read_text(encoding="utf-8")
        values = {**values, "ui": UI_SDK_PATH}
        for key, value in values.items():
            template = template.replace("{{" + key + "}}", _html_escape(str(value)))
        self._send(status, self._scrub(template), "text/html; charset=utf-8")

    def _scrub(self, data):
        """Last line of defence: no configured secret value leaves in any response."""
        if isinstance(data, str):
            return self.app.redact(data)
        if isinstance(data, dict):
            return {key: self._scrub(value) for key, value in data.items()}
        if isinstance(data, list):
            return [self._scrub(value) for value in data]
        return data


_SAFE_EVENT = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{0,63}")
_SAFE_ID = re.compile(r"[0-9a-fA-F-]{8,64}")


def _describe_trigger(body):
    """' (AssetCreate, asset <id>)' from an Immich workflow payload, else ''.

    The body is never validated or rejected; only these two fields are read, and only
    when they look like an event name and an ID (never file names or paths).
    """
    try:
        data = json.loads(body.decode("utf-8")) if body else None
    except (ValueError, UnicodeDecodeError):
        return ""
    if not isinstance(data, dict):
        return ""
    parts = []
    event = data.get("trigger")
    if isinstance(event, str) and _SAFE_EVENT.fullmatch(event):
        parts.append(event)
    asset = data["data"].get("asset") if isinstance(data.get("data"), dict) else None
    asset_id = asset.get("id") if isinstance(asset, dict) else None
    if isinstance(asset_id, str) and _SAFE_ID.fullmatch(asset_id):
        parts.append(f"asset {asset_id}")
    return f" ({', '.join(parts)})" if parts else ""


def _html_escape(value):
    return (value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;").replace("'", "&#x27;"))


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 32

    def __init__(self, address, app):
        self.app = app
        super().__init__(address, Handler)


def make_server(config, command, env=None, host=None, port=None):
    scheduler = Scheduler(command, config, env=env)
    app = Dashboard(config, scheduler)
    server = Server((host if host is not None else config.bind, config.port if port is None else port), app)
    return server, app, scheduler


def main():
    try:
        config = Config()
    except ConfigError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    if config.webhook_problem:
        print(f"Warning: {config.webhook_problem}", file=sys.stderr)
    command = [sys.executable, str(APP_DIR / "immich_sync.py")]
    try:
        server, app, scheduler = make_server(config, command)
    except OSError as e:
        print(f"Error: cannot listen on port {config.port}: {e.strerror}", file=sys.stderr)
        return 1

    stop_requested = []

    def on_signal(signum, _frame):
        stop_requested.append(signum)  # only set a flag: the main loop does the work

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)

    threading.Thread(target=server.serve_forever, name="http", daemon=True).start()
    sched_thread = threading.Thread(target=scheduler.loop, name="scheduler", daemon=True)
    sched_thread.start()
    mode = "password required" if app.auth_enabled else "read-only, no password set"
    print(f"Immich -> Amazon Photos sync starting. Interval: every {config.interval_hours}h. "
          f"Dashboard on port {config.port} ({mode}); webhook trigger "
          f"{'enabled' if config.webhook_secret else 'disabled'}.", flush=True)

    while not stop_requested and sched_thread.is_alive():
        time.sleep(0.2)
    print("Stopping...", flush=True)
    scheduler.stop()
    sched_thread.join(timeout=STOP_GRACE + 2)
    server.shutdown()
    server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
