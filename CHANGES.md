# Changes compared to the original project

This file lists everything that changed between the original
[vanessa/immich-amazon-sync](https://github.com/vanessa/immich-amazon-sync) (commit `6d95d8c`)
and this combined repository. The project brings the best features of every known version together:
two community forks merged directly, plus features from a separate Go rewrite, reimplemented
from scratch in Python. Every new option is off unless you set it, so a basic album → album
setup works without changes.

## Where each part came from

| Source | How it was used |
|--------|-----------------|
| [vanessa/immich-amazon-sync](https://github.com/vanessa/immich-amazon-sync) | Starting point (MIT) |
| [airbone42/immich-amazon-sync](https://github.com/airbone42/immich-amazon-sync) | Merged (git history kept) |
| [alandtse/immich-amazon-sync](https://github.com/alandtse/immich-amazon-sync) | Merged (git history kept); the only conflict, in the reply decoding, kept alandtse's more general version |
| [thedavidweng/immich-amazon-sync](https://github.com/thedavidweng/immich-amazon-sync) | Ideas only. It is a Go rewrite under AGPL-3.0, so its code was never copied or translated. Its docs and code were read only to learn API behaviour, and every feature was written fresh in Python. The Amazon facts also come from its MIT-licensed SDK [thedavidweng/amazon-photos](https://github.com/thedavidweng/amazon-photos), the [`amazon-photos`](https://github.com/trevorhobenshield/amazon_photos) Python library and Immich's own OpenAPI spec and source. |

## From airbone42

- **Immich 3.x support**: album contents come from `POST /api/search/metadata` with cursor paging (Immich ≥ 3.2), because Immich 3.x no longer returns assets from `GET /api/albums/{id}`.
- **Amazon Photos album as the target** (created if missing), instead of only the library root.
- **Any Amazon marketplace** via `AP_TLD`, with the upload host and cookie names worked out from it (default `de`).
- **Device login** (`amazon-login` / `amazon-logout`): sign in once and fresh Amazon cookies are fetched before every run, instead of copying browser cookies by hand.
- **Fix for compressed Amazon replies** (gzip on album updates).
- **Safety**: deletion brake (`MAX_DELETE_COUNT`, `MAX_DELETE_FRACTION`), no deletions when Immich data was incomplete, `DRY_RUN`, file name cleaning, secrets from `*_FILE`, secrets never in logs, 409 conflicts resolved by MD5 so existing Amazon copies are adopted instead of duplicated.
- **Robustness**: streaming downloads and uploads, atomic versioned state file, clear exit codes (including 3 for expired logins).
- **Container**: Alpine base pinned by digest with `apk upgrade`, non-root user, `RUN_ONCE`, clean `docker stop`, CI workflow.
- **German setup guide** (`docs/anleitung-de.md`).

## From alandtse

- **`SYNC_MODE=accumulate`**: photos stay on Amazon after they leave Immich (good for slideshows); `mirror` keeps the original remove-when-gone behaviour.
- **Optional pruning** in accumulate mode: `PRUNE_MODE=max_count|keep_recent|both` with `PRUNE_MAX_COUNT` and `PRUNE_KEEP_RECENT_DAYS`. Photos still in Immich are never pruned.
- **Amazon's real batch limit**: album and trash updates go in batches of 25, not 50.
- **gzip and deflate decoding** for every Amazon reply, including error replies.

## New in this repository

### What to back up
- **Whole library** (`IMMICH_LIBRARY=true`): every asset you own in Immich, not only albums. Deletions happen only when Immich's own statistics confirm the listing was complete. Needs the `user.read` and `asset.statistics` API permissions.
- **Every album** (`IMMICH_ALBUMS=*`).
- **Filters**: `SKIP_RAW`, `INCLUDE_ARCHIVED=false`, `EXCLUDED_TAGS` (tag name, `Parent/Child` path or ID). Filters only decide what is uploaded and never delete anything already on Amazon.

### Where it goes on Amazon
- **Destination folder** (`AP_PARENT_FOLDER`) instead of the Amazon root.
- **One Amazon album per Immich album** (`MIRROR_ALBUMS`, `MIRROR_ALBUM_PREFIX`). Only albums and memberships this tool created are ever changed; Immich renames are applied unless you renamed the album on Amazon.
- **Optional combined album**: `AP_ALBUM_NAME` is no longer required in library or mirror mode.
- **Favorites** as Amazon stars (`FAVORITES=add_only|mirror`), checked by reading the photo back; `mirror` only removes stars this tool added.
- **Apple Live Photos** (`LIVE_PHOTO_MODE=original_pair`): the video part is uploaded next to the still and removed together with it.

### Speed and limits
- **Read originals from disk** (`DIRECT_ROOTS`) through a read-only mount of Immich's upload folder. Every file is checked against Immich's SHA-1 checksum; anything missing or different is downloaded through the API instead.
- **Parallel uploads** (`UPLOAD_WORKERS`, 1–8).
- **Speed limit** (`MAX_UPLOAD_KBPS`).
- **Daily upload window** (`TRANSFER_WINDOW`, `TRANSFER_TIMEZONE`), crossing midnight and following daylight saving time.
- **Video storage cap** (`VIDEO_USAGE_LIMIT_GB`): new videos are held once Amazon reports that much video storage used.
- **Automatic retries** with backoff for Amazon reads and album/trash updates on HTTP 429/5xx (`AMAZON_MAX_RETRIES`). Uploads are never repeated automatically.
- **Storage usage** (photos and videos) at the end of every run.

### Running it
- **Web dashboard** on port 8080: status, live progress, log, recent errors, Amazon storage, schedule, and Sync now / Dry run buttons (enabled with `DASHBOARD_PASSWORD`, protected against cross-site requests). Built with UI SDK web components, bundled into the image. `DASHBOARD=false` keeps the old loop without a web page. Optional `/metrics` for Prometheus (`METRICS=true`).
- **Immich webhook trigger** (`POST`/`PUT /api/trigger` with `WEBHOOK_SECRET`): an Immich 3.0+ Workflow can start a sync right after uploads. Bursts are combined into one run (`WEBHOOK_DEBOUNCE_SECONDS`). The scheduled sync still runs, because Immich does not send webhooks for album changes, favorites, trash or deletes.
- **Status file** (`status.json` in the data folder) with the last run's results, used by the dashboard.
- **Published image** `ghcr.io/rcodehub/immich-amazon-sync` for amd64 and arm64, built and tested by GitHub Actions.
- **Unraid template** (`unraid/immich-amazon-sync.xml`) with every option, the dashboard link and the `99:100` user.
- **Time zone data** in the image for the upload window.

### Fixes from real-world use

These came up while running the folder-only spin-off [Folder-Amazon-Sync](https://github.com/rcodehub/folder-amazon-sync) against a real Amazon account; its Amazon code is the same, so they are carried over here.

- **A busy Amazon slows the run down** instead of failing it: on HTTP 429/5xx every request waits (5 s, 10 s, 20 s … up to 5 minutes, or what `Retry-After` asks), requests are spaced out for a while afterwards, the dashboard says "Amazon is busy", and after 20 minutes of only busy answers the run stops cleanly. Before, each request retried after 1, 2 and 4 seconds and the run went on at full speed, so many photos failed.
- **Albums in the Amazon trash are never used.** Amazon's search can still list a trashed album as available for a while (for example after deleting albums on the website), so photos could be added to an album nobody sees. Every candidate album is now read on its own first.
- **Another Amazon app's album is not a sign-in error.** An album made by Alexa, a Fire TV or Kindle answers HTTP 403 `APP_ID_DOES_NOT_HAVE_ACCESS`; that ended the run as "device login expired". Such an album is now skipped and a new one is made.
- **No "/" in album names.** Amazon refuses "/" and "\\" in names (HTTP 400 "invalid node name"), so an Immich album like "Ski 2024/25" could not be mirrored. They become "-" (`AP_ALBUM_NAME` too).
- **A few deletions in small libraries** get through the deletion brake (the fraction limit only applies from 11 deletions on), and **Sign in to Amazon** works from the dashboard.

### Internals
- State file version 4, migrated automatically from older versions without re-uploading anything.
- Test suite grown from 1 smoke test file to 262 tests, covering every feature and its safety rules.

## Not included

- **Multiple Amazon or Immich accounts** in one container (run one container per account instead).
- **Automatic creation of the Immich workflow**: the Immich workflow API is still marked preview; setting it up by hand takes about a minute (see the README).
- **Google/Samsung Motion Photo conversion**: Google-specific, and Amazon does not support those files.
- **Editing settings in the dashboard**: settings stay in the container's variables.

## Not yet verified

All of this is tested with simulated Immich and Amazon servers, and the image is built in CI.
The Amazon side shares its code with Folder-Amazon-Sync, which runs against a real Amazon account;
the Immich side has not yet been run against a real Immich server. Start with `DRY_RUN=true`.
