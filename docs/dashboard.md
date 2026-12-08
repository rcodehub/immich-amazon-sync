# Dashboard: process model, API and status file

## Process model

```
entrypoint.sh
 ├─ RUN_ONCE=true    → exec python3 /app/immich_sync.py           (one run, no dashboard)
 ├─ DASHBOARD=false  → shell loop: run, sleep SYNC_INTERVAL_HOURS (unchanged behaviour)
 └─ default          → exec python3 /app/dashboard.py             (PID 1)
                         ├─ HTTP thread pool (ThreadingHTTPServer) on DASHBOARD_PORT
                         └─ scheduler thread → subprocess: python3 /app/immich_sync.py
```

- The scheduler starts the first sync right after the container starts, then every
  `SYNC_INTERVAL_HOURS` after the end of the last real (non-dry) run. A dry run does
  not move the schedule.
- Only one sync runs at a time. **Sync now** / **Dry run now** are refused (409) while a
  sync is running or queued.
- Webhook calls are coalesced: the sync starts `WEBHOOK_DEBOUNCE_SECONDS` (default 90)
  after the last call of a burst, but no later than 10 minutes after its first call.
  Calls that arrive during a sync queue exactly one more run after it.
- The sync's output is passed through to the container log (`docker logs`).
- `SIGTERM`/`SIGINT` (e.g. `docker stop`): no new runs start, a running sync gets
  `SIGTERM` and 8 seconds to exit (then `SIGKILL`), and the server shuts down. State
  writes in the sync are atomic, so stopping mid-run is safe.
- `DASHBOARD_PASSWORD` and `WEBHOOK_SECRET` are removed from the sync's environment.

## Endpoints

| Method | Path | Auth | Purpose |
|--------|------|------|---------|
| GET | `/healthz` | none | `200 ok` while the server is alive (Docker `HEALTHCHECK`) |
| GET | `/` | login | Dashboard page |
| GET/POST | `/login` | none | Login form (only when a password is set) |
| POST | `/logout` | login + CSRF | End the session |
| GET | `/api/status` | login | JSON status (below). `?log=1&lines=N` adds the last N (≤1000) log lines |
| POST | `/api/amazon-login/start` | login + CSRF | Starts an Amazon device login: returns `{"url", "marketplace", "expires_in"}`. The PKCE verifier and device serial stay in the server's memory (15 minutes) and never reach the browser |
| POST | `/api/amazon-login/finish` | login + CSRF | `{"address": "<maplanding URL>"}`: registers the device, checks Amazon Photos, saves `amazon_device.json`. `200 {"device_name", "notes"}`, `400` bad address / not started / expired, `502` Amazon refused (a new start is needed) |
| POST | `/api/amazon-login/remove` | login + CSRF | Removes the device from the Amazon account and deletes `amazon_device.json` |
| POST | `/api/sync` | login + CSRF | Start a sync now; JSON or form body `{"dry_run": true}` for a dry run. `202` queued, `409` busy, `403` read-only or bad CSRF |
| POST, PUT | `/api/trigger` | `Authorization: Bearer <WEBHOOK_SECRET>` | Webhook. Any body up to 256 KiB, ignored except for logging the Immich `trigger` name and asset ID. `202 {"status":"accepted","run_at":…}`, `401` bad token, `503` when `WEBHOOK_SECRET` is unset or shorter than 32 characters |
| GET | `/metrics` | login | Prometheus text format, only with `METRICS=true` (else 404) |
| GET | `/static/…` | none | Page assets and the vendored UI SDK. Served from a fixed list built at startup; nothing else on disk is reachable |

"Login" means: with `DASHBOARD_PASSWORD` set, a session cookie from `/login`
(`HttpOnly`, `SameSite=Strict`, 12 h, ends on restart) or HTTP Basic auth with any user
name and the password. Without a password everything is readable without login and
`/api/sync` answers 403 (read-only dashboard).

State-changing requests (`/api/sync`, `/logout`) need the CSRF token from the page
(`X-CSRF-Token` header or `csrf` form field, an HMAC of the session) and are refused when
`Origin` or `Sec-Fetch-Site` says the request came from another site. Five failed
logins or webhook tokens from one address within 5 minutes block that address for the
rest of the 5 minutes. Request bodies are capped (64 KiB, 256 KiB for the webhook).
Responses carry a strict Content-Security-Policy (`script-src 'self'`, no inline
script), `X-Frame-Options: DENY`, `nosniff` and `Cache-Control: no-store`.

Secrets are never shown: the Settings tab lists only non-secret variables (the Immich URL
is reduced to scheme, host and port), the log tail is masked again with every configured
secret value and common token patterns, and every HTML/JSON response is scrubbed of those
values before it is sent.

## `status.json`

Written by `immich_sync.py` to `STATE_DIR/status.json` (atomic replace, mode 0600), also
in dry-run mode. Progress updates are throttled to one write every 2 seconds.

```jsonc
{
  "version": 1,
  "updated_at": "2026-12-07T20:15:02.123456+00:00",
  "state": "running",            // "running" | "finished"
  "phase": "uploading",          // "starting" | "uploading" | "finishing" | "done"
  "pid": 42,
  "started_at": "2026-12-07T20:14:30.000000+00:00",
  "finished_at": null,           // set when state is "finished"
  "exit_code": null,             // 0 ok, 1 errors, 2 deletions held back, 3 Amazon auth
  "dry_run": false,
  "sync_mode": "accumulate",
  "progress": {"done": 12, "total": 340, "uploaded": 11, "skipped": 0, "errors": 1},
  "summary": {                   // present once the run reached its end
    "uploaded": 39, "deleted": 2, "skipped": 1, "deferred": 3, "errors": 1,
    "tracked": 18342, "delete_blocked": false, "immich_complete": true
  },
  "storage": {                   // as reported by Amazon (account/usage)
    "photo": {"count": 18342, "bytes": 61234567890},
    "video": {"count": 120, "bytes": 3456789012}
  }
}
```

Fields can be missing: a run that stops early (album not found, Amazon sign-in expired)
has no `summary`, and a run killed by `SIGKILL` stays `"running"`; the dashboard then
shows it as interrupted. A configuration error ends the sync before it writes the file;
the dashboard shows the `Error:` line from the sync's output instead.

## `/api/status`

```jsonc
{
  "server_time": "…", "running": false, "stopping": false,
  "current_run": null,       // {"started_at", "trigger", "dry_run", "phase", "progress"}
  "last_run": {"started_at", "finished_at", "duration_seconds", "exit_code", "result",
               "result_text", "trigger", "dry_run", "summary"},
  "next_run_at": "…", "interval_hours": 6,
  "pending": null,           // {"trigger", "dry_run", "run_at"}
  "upload_window": {"configured": true, "open": false, "window": "23:00-06:00", "timezone": "Europe/Berlin"},
  "storage": {"photo": {"count": 18342, "bytes": 61234567890, "size": "57.0 GB"}},
  "settings": [{"name": "SYNC_MODE", "value": "accumulate"}, …],
  "auth": "password",        // or "none"
  "actions_enabled": true,
  "webhook": {"enabled": true, "problem": null, "debounce_seconds": 90},
  "metrics_enabled": false,
  "recent_errors": [{"time": "2026-12-07 20:14:55", "level": "error", "message": "…"}]
}
```

`result` is one of `ok`, `error`, `blocked`, `auth`, `stopped`, `interrupted`, `unknown`.
`trigger` is `schedule`, `webhook`, `sync button`, `dry run button` or `earlier` (a run
from before the container started).

## UI components

The page uses [@ui-sdk/web](https://www.npmjs.com/package/@ui-sdk/web) web components,
version `0.1.0-beta.23`, vendored unmodified in `src/static/ui-sdk-web-0.1.0-beta.23/`
(the package's `browser/` folder plus its Apache-2.0 `LICENSE`), so the dashboard works
without internet access. To update: `npm pack @ui-sdk/web@<version>`, copy `browser/`
and `LICENSE` into a new folder, and change `UI_SDK_VERSION` in `src/dashboard.py`.
