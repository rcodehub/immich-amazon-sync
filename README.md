# immich-amazon-sync

One-way backup from a self-hosted [Immich](https://immich.app) server to [Amazon Photos](https://www.amazon.com/photos). Pick what to send (whole Immich albums, every album, or your whole library) and where it goes (the Amazon root or a folder of your choice, optionally into one shared album or into one Amazon album per Immich album). amazon.de is the default region; any Amazon marketplace works via `AP_TLD`.

Typical uses:

- **Off-site copy of your library**: `IMMICH_LIBRARY=true`, optionally with `AP_PARENT_FOLDER=Immich` and `MIRROR_ALBUMS=true` so the Amazon side keeps your album structure.
- **Amazon Echo Show / Fire TV slideshow**: these devices only show Amazon Photos albums, so sync a few Immich albums into one Amazon album (`AP_ALBUM_NAME`), often with `SYNC_MODE=accumulate`. This is what the project was originally built for.
- **Sharing selected albums** with family members who use Amazon Photos.

Everything beyond the original album → album sync is opt-in, so an existing setup keeps working unchanged.

## A combined project

**This repository brings together the best features of every known version of immich-amazon-sync in one place.** It started as a fork of [vanessa/immich-amazon-sync](https://github.com/vanessa/immich-amazon-sync), merged the improvements from its active forks, and then added features first seen in a separate Go rewrite, rewritten here from scratch in Python. The aim is one well-tested tool instead of several partial ones.

| Source | What came from it |
|--------|-------------------|
| [vanessa/immich-amazon-sync](https://github.com/vanessa/immich-amazon-sync) (MIT) | The original idea and design: one-way sync from Immich albums to Amazon Photos through the Amazon Drive v1 API, state file, Docker image |
| [airbone42/immich-amazon-sync](https://github.com/airbone42/immich-amazon-sync) | Immich 3.x support, sync into an Amazon Photos album, device login instead of cookies, gzip reply fix, deletion brake and other safety checks, hardened image, German guide |
| [alandtse/immich-amazon-sync](https://github.com/alandtse/immich-amazon-sync) | `accumulate` mode with optional pruning, Amazon's real 25-item album batch limit, gzip/deflate decoding |
| [thedavidweng/immich-amazon-sync](https://github.com/thedavidweng/immich-amazon-sync) (Go, AGPL-3.0) | Ideas only: whole-library backup, album mirroring, favorites, Live Photos, filters, reading originals from disk, upload windows, a dashboard and Immich webhooks. Its documentation and code were read only to learn how the Amazon and Immich APIs behave; **no code was copied or translated**, so this project stays MIT. |
| This repository | The merge itself, every feature reimplemented in Python, the web dashboard, the Immich webhook trigger, the Unraid template and the published image |

A full list of changes compared to the original is in [CHANGES.md](CHANGES.md). In short:

- **Works with current Immich** (3.2 and newer) and any Amazon marketplace (`AP_TLD`; amazon.de is the default, use `com` for amazon.com).
- **Choose what to back up**: selected albums, every album (`IMMICH_ALBUMS=*`) or your whole library (`IMMICH_LIBRARY`), with filters for RAW files, archived photos and tags.
- **Choose where it goes**: the Amazon root or a folder, one combined album and/or one Amazon album per Immich album, favorites as stars, Live Photo videos alongside their stills.
- **Keep or remove**: `mirror` mirrors removals, `accumulate` keeps photos on Amazon, with optional pruning. Every deletion is guarded by completeness checks and a deletion brake.
- **Faster and gentler**: originals read straight from disk, parallel uploads, a speed limit, a daily upload window, a video storage cap and automatic retries.
- **Easier to run**: a web dashboard with Sync now, a webhook that Immich can call after uploads, device login, an Unraid template and a ready-made image (`ghcr.io/rcodehub/immich-amazon-sync`).

> [!WARNING]
> **Amazon Photos has no public API.** This tool uses the internal Amazon Drive v1 endpoints the web app uses, authenticated with your browser cookies. Amazon can change or block this at any time, and using it may conflict with Amazon's terms of use. Use at your own risk, and always start with a dry run.

## How it works

```
Immich albums / library ──(search/metadata, download original)──▶ Amazon Drive v1 upload
                                                                   (root or AP_PARENT_FOLDER)
                                                                   ├─▶ add to AP_ALBUM_NAME
                                                                   └─▶ add to mirrored albums
```

- Every run collects all assets of the configured sources: the Immich albums in `IMMICH_ALBUMS` and, with `IMMICH_LIBRARY=true`, your whole library (non-trashed, visibility `timeline` or `archive`, i.e. exactly what Immich shows).
- New assets are downloaded and streamed to Amazon (the root folder, or `AP_PARENT_FOLDER`). If `AP_ALBUM_NAME` is set they are then added to that album in batches; with `MIRROR_ALBUMS=true` each one is also added to the Amazon album that mirrors its Immich album.
- In `SYNC_MODE=mirror`, assets no longer in **any** source are removed from the Amazon album and, with `AP_DELETE_MODE=trash` (the default), moved to Amazon trash.
- In `SYNC_MODE=accumulate`, assets that leave Immich stay in the Amazon album to increase the Echo Show's rotation pool. `PRUNE_MODE=none` keeps them indefinitely; optional pruning only considers retired assets, never assets still in a source album. The `.env.example` starts in accumulate mode. Deleting an asset in Immich does not delete its Amazon copy in accumulate mode.
- Only nodes this tool uploaded or adopted (those listed in the state file) are ever touched. The state file maps Immich asset IDs to Amazon node IDs and is saved after every upload.

## Sync modes and retention

`SYNC_MODE=mirror` preserves the original behavior and is the code fallback when the variable is omitted. It removes assets from the Amazon album when they leave all configured Immich albums. `SYNC_MODE=accumulate` is the example configuration: it keeps those Amazon copies so a rotating or periodically refilled Immich album builds a larger slideshow pool. In accumulate mode, an Immich deletion is not propagated to Amazon unless an explicit prune policy selects that retired asset; consider the privacy implications before enabling it.

Accumulation pruning is disabled by default (`PRUNE_MODE=none`). Optional policies:

- `max_count`: prune the oldest retired assets when the total tracked set exceeds `PRUNE_MAX_COUNT`.
- `keep_recent`: prune retired assets whose last-seen time in Immich is older than `PRUNE_KEEP_RECENT_DAYS`.
- `both`: apply both rules (a retired asset is eligible if either rule selects it).

Active source-album assets are never pruned. If they alone exceed `PRUNE_MAX_COUNT`, the cap cannot be met; the tool warns and preserves them. Pruning uses the same incomplete-data guard, dry-run behavior and deletion brake as mirror mode; any sync error also blocks pruning for that run. When the brake blocks a prune run, the tool exits with code 2 and retains all candidates for a later run. `PRUNE_MODE` requires `SYNC_MODE=accumulate`; count and age values must be supplied when their policy is selected. `AP_DELETE_MODE=trash` moves pruned nodes to Amazon trash; `album_only` only removes them from the target album.

## Filters, disk reads and scheduling

All of these are off unless you set them, so an existing setup behaves exactly as before.

- **Skip camera RAW files** with `SKIP_RAW=true` (`.dng`, `.cr2`, `.nef`, `.arw`, … ; the Echo Show cannot display them).
- **Leave out archived photos** with `INCLUDE_ARCHIVED=false`.
- **Leave out tagged photos** with `EXCLUDED_TAGS=Private,People/Kids`. Use the tag name, its full path or its ID. The API key then also needs `tag.read`. An unknown or ambiguous tag stops the run before anything is uploaded.
- Filters only decide what gets **uploaded**. A photo that a filter leaves out still counts as being in its album, so it is never deleted from Amazon because of a filter. Remove it from the Immich album if you want it gone.
- **All albums**: `IMMICH_ALBUMS=*` syncs every album the API key can read.
- **Read originals from disk** instead of downloading them from Immich, which helps when both run on the same server (e.g. Unraid). Mount Immich's upload folder read-only and map Immich's path to it: `DIRECT_ROOTS=/data=/immich` (Immich path `=` path in this container; separate several with commas). Every file is checked against Immich's SHA-1 checksum. Anything missing, unreadable or different is downloaded through the API instead; a symlink that points outside the mount is refused. The mounted files are never changed.
- **Upload window**: `TRANSFER_WINDOW=23:00-06:00` only starts uploads inside that daily window (it may cross midnight), in `TRANSFER_TIMEZONE` (falls back to `TZ`, then UTC). Outside the window, new photos are deferred to a later run; album updates and deletions still happen.
- **Retries and a busy Amazon**: when Amazon answers "busy" (HTTP 429/5xx) the whole run waits, longer each time (5 s, 10 s, 20 s … up to 5 minutes, or what `Retry-After` asks), then goes on more slowly for a while; the dashboard says "Amazon is busy". Reads and album/trash updates are retried up to `AMAZON_MAX_RETRIES` times (default 3); uploads and album creation are never repeated automatically. After 20 minutes of only busy answers the run stops, keeping everything done so far, and the next run carries on.
- **Storage usage**: every run ends with a log line showing how much Amazon reports as used for photos and videos.

## Backup features

All of these are off unless you set them.

### Whole library (`IMMICH_LIBRARY=true`)

Backs up every photo (and, with `SYNC_TYPES=IMAGE,VIDEO`, every video) **you own** in Immich, not just albums: everything in your timeline and archive, minus trashed and locked assets. `IMMICH_ALBUMS` and `AP_ALBUM_NAME` become optional. Without `AP_ALBUM_NAME` the files are only uploaded and not put into any album; set it if you also want them collected in one album. Albums listed in `IMMICH_ALBUMS` are synced in addition (that is how a partner's photos get in: library mode leaves out assets a partner shares into your timeline, because their completeness cannot be checked).

The API key additionally needs `user.read` (to know which assets are yours) and `asset.statistics`.

Deletion in library mode: a photo that disappears from the library (for example because you deleted it in Immich) is treated like a photo that left all albums. It is only deleted on Amazon when the library listing was **verified complete**: the number of your assets the search returned must equal what `GET /api/assets/statistics` reports (timeline + archive, not trashed). Any mismatch, failed request or invalid record blocks every deletion in that run, and the deletion brake (`MAX_DELETE_COUNT`, `MAX_DELETE_FRACTION`) applies as always. With `SYNC_MODE=accumulate`, nothing is deleted at all unless a prune policy says so.

### One Amazon album per Immich album (`MIRROR_ALBUMS=true`)

Creates an Amazon Photos album for each album in `IMMICH_ALBUMS` (use `*` for all albums the API key can read) and keeps its membership in step with Immich. `MIRROR_ALBUM_PREFIX` (e.g. `Immich/`) is put in front of every album name. `AP_ALBUM_NAME` becomes optional.

- Only albums this tool **created** are ever changed: an existing Amazon album with the same name is never taken over (a new one is created next to it). Their IDs are kept in the state file.
- Only photos this tool **added** are ever removed from a mirrored album. Photos you add by hand stay.
- A photo that leaves an Immich album is taken out of the mirrored album (it is not trashed while it is still in another source). These removals need a complete listing of that album (`assetCount` matches) and pass the deletion brake per album; otherwise nothing is removed and the exit code is 2.
- Mirrored albums follow `SYNC_MODE=mirror` semantics for their membership even in accumulate mode; accumulate only decides what happens to the files themselves.
- **Renames**: when an Immich album is renamed, the Amazon album is renamed too, unless you renamed it on Amazon yourself, in which case your name is kept.
- An Immich album that is deleted, no longer found or no longer listed in `IMMICH_ALBUMS` stops being mirrored. Its Amazon album is left exactly as it is.
- If you delete a mirrored album on Amazon, it is created again on the next run.

### Destination folder (`AP_PARENT_FOLDER`)

Uploads go into a folder of this name directly under the Amazon Drive root instead of into the root itself. The folder is created if it does not exist. If several folders with that name exist in the root, the run stops before uploading anything; rename or remove the extras. The folder's ID is stored and checked on every run, so a folder that was just created is never created twice.

Upload conflicts (HTTP 409) are checked by name inside that folder; the MD5 lookup that adopts an existing copy instead of uploading a duplicate stays account-wide. Photos uploaded before you set the folder stay where they are, and Amazon only reports a name conflict per folder, so resetting the state file after changing the folder can upload a second copy into the new folder.

### Favorites (`FAVORITES`)

- `off` (default): favorites are not touched.
- `add_only`: a photo that is a favorite in Immich is starred in Amazon Photos. Nothing is ever unstarred.
- `mirror`: like `add_only`, and a star this tool set is removed again when the photo stops being a favorite in Immich. Stars you set yourself on Amazon (or that were there before) are recorded as "observed" and never removed.

Every change is verified by reading the photo back from Amazon; a change that does not show up counts as an error and is tried again next run. If Immich or Amazon does not report a definite value, nothing is changed. Changing a star on Amazon by hand afterwards is not undone.

### Apple Live Photos (`LIVE_PHOTO_MODE`)

- `still_only` (default): only the photo is uploaded, as before.
- `original_pair`: the hidden video part of a Live Photo (Immich's `livePhotoVideoId`) is uploaded too, unchanged, as its own file next to the photo. It is tracked together with the photo: when the photo is deleted or pruned, its video goes with it (a photo whose video cannot be trashed waits for the next run, so a pair is never split). The video is not added to albums, and Amazon does not show the two as one Live Photo. `MAX_FILE_MB` and the video budget apply to it, `SYNC_TYPES` does not. A missing video is logged as "pair incomplete" and retried next run.

Switching to `original_pair` later uploads only the missing videos; switching back never deletes anything.

### Bandwidth cap (`MAX_UPLOAD_KBPS`)

Limits the combined upload speed to Amazon to this many kilobytes per second (1 KB = 1024 bytes), across all parallel uploads. Downloads from Immich are not limited. Unset or `0`: unlimited.

### Video budget (`VIDEO_USAGE_LIMIT_GB`)

Amazon Photos counts videos against your storage (with Prime, photos are free but videos are not). With a budget set, the tool reads Amazon's reported video usage (`GET /drive/v1/account/usage`, billable video bytes, falling back to total video bytes) before the first video upload of a run, adds what it uploads during the run, and **holds new video uploads** once the budget is reached. Photos keep uploading. Held videos count as "Deferred" and are retried every run. If Amazon's usage cannot be read, videos are held for that run rather than risk going over. With `UPLOAD_WORKERS` above 1, up to that many videos that were already running can finish past the budget.

### Parallel uploads (`UPLOAD_WORKERS`)

Number of uploads at the same time, 1 to 8 (default 1). Only the download and upload run in parallel; every state change, album link and state-file save still happens one at a time on the main thread, so the state file stays consistent. If Amazon rejects the login during a parallel run, no new uploads start, the ones already running are recorded, and the run stops with exit code 3. More workers mostly help with many small files on a fast connection; Amazon may answer with HTTP 429 if you push it.

## Unraid

A ready-made template is in [`unraid/immich-amazon-sync.xml`](unraid/immich-amazon-sync.xml). It uses the image `ghcr.io/rcodehub/immich-amazon-sync:main`, built by GitHub Actions on every push to `main`.

1. Copy the XML to `/boot/config/plugins/dockerMan/templates-user/` on the Unraid flash drive, then go to **Docker → Add Container** and pick it from the template list.
2. Fill in the Immich URL, API key, album names, `AP_TLD` (`com` for amazon.com) and the Amazon cookies. Keep `DRY_RUN=true` for the first start and check the log.
3. The template runs the container as `99:100` (Unraid's `nobody:users`) through **Extra Parameters**, so your shares are readable without changing ownership. Create the appdata folder with that owner before the first start, otherwise Docker creates it as root and the state file cannot be written:

   ```bash
   mkdir -p /mnt/user/appdata/immich-amazon-sync
   chown 99:100 /mnt/user/appdata/immich-amazon-sync
   chmod 700 /mnt/user/appdata/immich-amazon-sync
   ```
4. Optional: map your Immich upload share (read-only) to `/immich` and set `DIRECT_ROOTS` to `<path Immich reports>=/immich`, e.g. `/data=/immich` for current Immich versions or `/usr/src/app/upload=/immich` for older ones.
5. For the device login, open the container console (or `docker exec -it immich-amazon-sync python3 /app/immich_sync.py amazon-login`) once.

## Requirements

- Immich **3.2 or newer** (cursor-based search). Older versions are detected, and the run aborts with an error.
- An Amazon account with Amazon Photos (Prime), tested for amazon.de.
- Docker.

## Setup

> 🇩🇪 Step-by-step guide in German (Immich + Echo Show, Docker Compose): [docs/anleitung-de.md](docs/anleitung-de.md)

### 1. Build the image locally

Either use the image this repository publishes (`ghcr.io/rcodehub/immich-amazon-sync:main`) or build it yourself:

```bash
git clone <your fork of this repo> immich-amazon-sync
cd immich-amazon-sync
docker build --pull -t immich-amazon-sync:local .
```

The base image is pinned by digest in the `Dockerfile`. To update it, change both the tag and the digest.

### 2. Create a restricted Immich API key

In Immich, go to **Account Settings → API Keys → New API Key**. Do not grant all permissions; select only:

| Permission       | Used for                                                  |
|------------------|-----------------------------------------------------------|
| `album.read`     | `GET /api/albums`, `GET /api/albums/{id}` (`assetCount`)  |
| `asset.read`     | `POST /api/search/metadata`                               |
| `asset.download` | `GET /api/assets/{id}/original`                           |
| `tag.read`       | Only with `EXCLUDED_TAGS`: `GET /api/tags`                |
| `user.read`      | Only with `IMMICH_LIBRARY`: `GET /api/users/me`           |
| `asset.statistics` | Only with `IMMICH_LIBRARY`: `GET /api/assets/statistics` |

`asset.read` also covers `GET /api/assets/{id}`, used for Live Photo videos with `LIVE_PHOTO_MODE=original_pair`.

`GET /api/server/version` (the version check) is public.

### 3. Get the Amazon Photos cookies (amazon.de)

1. Log in to <https://www.amazon.de/photos> in your browser.
2. Open DevTools (F12) → **Application** (Chrome/Edge) / **Storage** (Firefox) → **Cookies** → `https://www.amazon.de`. This list includes `HttpOnly` cookies.
3. Copy these three values:

   | Cookie       | Variable        |
   |--------------|-----------------|
   | `session-id` | `AP_SESSION_ID` |
   | `ubid-acbde` | `AP_UBID_VALUE` |
   | `at-acbde`   | `AP_AT_VALUE`   |

4. Optionally copy your browser's User-Agent (DevTools → Network → any request → `User-Agent`) into `AP_USER_AGENT`.

> **Note:** If `at-acbde` is missing from the cookie list, open **Network** → reload → any request to `www.amazon.de` → **Request Headers** → `cookie`, and copy the value after `at-acbde=` up to the next `;`.
>
> Do not log out of Amazon in that browser afterwards: logging out invalidates the cookies. Closing the browser is fine.

The cookies expire, sometimes after weeks, sometimes after a day or two: the browser rotates `at-acbde` together with `x-acbde` and `session-token`, and the copy the sync holds becomes invalid. When that happens, every run stops at the first Amazon request with `cookies expired or invalid` (exit code 3). Copy fresh values and restart, or use the device login below.

### 3b. Device login instead of cookies (optional)

Instead of copying cookies, the sync can register itself once as a device of your Amazon account, the way Amazon's mobile apps sign in (OAuth with PKCE). That yields a refresh token that stays valid until the device is removed from the account. At the start of every run the sync trades it for a fresh set of website cookies, so nothing has to be copied again.

**From the dashboard (easiest):** set `DASHBOARD_PASSWORD`, open the dashboard and click **Sign in to Amazon** in the *Amazon sign-in* card. Click **Open Amazon sign-in**, sign in (including the second factor), copy the address of the "page not found" page Amazon ends on (`https://www.amazon.<tld>/ap/maplanding?...`), paste it into the dialog and click **Finish sign-in**. The dashboard registers the device, checks access to Amazon Photos and saves it; the card then shows the device and offers **Sign in again** and **Remove device login**. Only `AP_TLD` needs to be set for this; the cookie variables can stay empty. Without `DASHBOARD_PASSWORD` the dashboard is read-only and the button is turned off.

**From the console**, with the container running (Unraid: Docker tab → container icon → **Console**):

```bash
docker exec -it immich-sync python3 /app/immich_sync.py amazon-login
```

1. Open the printed address in a browser (a private window is fine) and sign in, including the second factor.
2. Amazon ends on an error page ("page not found") at `https://www.amazon.de/ap/maplanding?...`. That is expected: copy the complete address from the address bar.
3. Paste it at the hidden prompt. The tool registers the device, checks access to Amazon Photos and writes `data/amazon_device.json` (mode `0600`). If Amazon Photos does not accept the new session, it removes the device again and saves nothing.
4. `docker restart immich-sync` starts a run right away.

While `data/amazon_device.json` exists, the cookie variables are not needed and are ignored. Your password never reaches the tool, only the one-time authorization code from the address.

- The registration follows the "external login" of the [audible](https://github.com/mkb79/Audible) library and registers as the Audible iOS app. The device appears in your account under **Manage Content and Devices → Devices** as "<first name>'s Audible for iPhone".
- The refresh token gives full access to the Amazon account, like the cookies do. Keep `data/` private.
- To stop: `docker exec immich-sync python3 /app/immich_sync.py amazon-logout` removes the device from the account and deletes the file, or remove the device in the account (the next run then exits with code 3).
- Available for `AP_TLD` `de`, `com`, `co.uk`, `fr`, `it`, `es` and `ca`.

Other regions: set `AP_TLD` (for example `com`, `co.uk`, `fr`). Cookie names follow the pattern `ubid-acb<country>` / `at-acb<country>`, and `ubid-main` / `at-main` for amazon.com. The upload host is known for North America (`com`, `ca`) and EU marketplaces. For anything else, set `AP_CONTENT_URL`.

`IMMICH_URL` can point at the Immich container through a shared Docker network (`http://immich-server:2283`, see the German guide), or at a hostname or IP (`http://immich.local:2283`). A hostname that exists only in the host's `/etc/hosts` cannot be resolved by Docker. Use the IP in that case.

#### Using an existing Amazon Photos album

`AP_ALBUM_NAME` can name an album that already exists. It is matched by exact name, case-sensitive. The dry run logs `Amazon Photos album '<name>': <id>`. The ID must match the end of the album URL `https://www.amazon.<tld>/photos/album/<id>`. If the log shows `Would create` instead, the album was not found.

Photos that are already in the album are never touched. Only photos this tool added are removed again.

### 4. Configure

```bash
cp .env.example .env
chmod 600 .env
# edit .env
```

Prefer Docker secrets (`*_FILE` variables) for the cookies and API key, so they don't show up in `docker inspect`. See the Compose example below.

### 5. Prepare the data directory

The container runs as UID/GID `10001`. The data directory must be writable by that user:

```bash
mkdir -p data
sudo chown 10001:10001 data
chmod 700 data
```

### 6. Dry run first

```bash
docker run --rm --env-file .env -e DRY_RUN=true -e RUN_ONCE=true \
  -v ./data:/data immich-amazon-sync:local
```

The dry run checks the Immich version, the album lookup, the cookies (read-only Amazon requests) and the album lookup on Amazon. It then logs every planned upload and deletion. It writes nothing to Amazon and nothing to the state file, and it does not download any photos.

### 7. Run

```bash
docker run -d \
  --name immich-sync \
  --restart unless-stopped \
  --env-file .env \
  -e DRY_RUN=false \
  -v ./data:/data \
  immich-amazon-sync:local
```

View logs:

```bash
docker logs -f immich-sync
```

With `--restart unless-stopped` (or `restart: unless-stopped` in Compose), the container comes back after a host reboot, as long as the Docker service starts at boot and the container wasn't stopped by hand. The first sync runs right after start. If Immich comes up later, that run fails without deleting anything, and the next attempt follows after `SYNC_INTERVAL_HOURS`.

Force a sync now: press **Sync now** in the [dashboard](#dashboard), or `docker restart immich-sync`.

To reach the dashboard, publish its port: add `-p 8080:8080` (and `-e DASHBOARD_PASSWORD=...` to enable the buttons).

<details>
<summary>Docker Compose with secrets</summary>

```yaml
services:
  immich-sync:
    build: .
    image: immich-amazon-sync:local
    container_name: immich-sync
    restart: unless-stopped
    env_file: .env          # without the secret values
    environment:
      DRY_RUN: "false"
      IMMICH_API_KEY_FILE: /run/secrets/immich_api_key
      AP_SESSION_ID_FILE: /run/secrets/ap_session_id
      AP_UBID_VALUE_FILE: /run/secrets/ap_ubid_value
      AP_AT_VALUE_FILE: /run/secrets/ap_at_value
    secrets: [immich_api_key, ap_session_id, ap_ubid_value, ap_at_value]
    volumes:
      - ./data:/data
    read_only: true
    tmpfs: [/tmp]
    cap_drop: [ALL]
    security_opt: ["no-new-privileges:true"]

secrets:
  immich_api_key: { file: ./secrets/immich_api_key }
  ap_session_id: { file: ./secrets/ap_session_id }
  ap_ubid_value: { file: ./secrets/ap_ubid_value }
  ap_at_value: { file: ./secrets/ap_at_value }
```

Without Swarm, Compose bind-mounts the secret files, so they must be readable by UID 10001 (`sudo chown 10001 secrets/*; sudo chmod 400 secrets/*`). If both are set, a `*_FILE` variable takes precedence over the plain variable.

`/tmp` is used for the downloaded original while it is being uploaded. For videos, make sure the tmpfs is larger than `MAX_FILE_MB`.

</details>

## Dashboard

The container serves a small web dashboard on port 8080 (`DASHBOARD_PORT`). On Unraid, use **WebUI** in the container menu.

- **Overview**: result of the last run (with what its exit code means), uploaded / deleted / skipped / deferred / error counts, photos tracked on Amazon, next scheduled run, whether the upload window is open, Amazon storage usage.
- **Live progress** while a sync runs (photo N of M).
- **Recent errors** (errors and warnings from the log), the **log** tail and the **settings** in effect. Secrets are never shown: the log is masked again before it is served, and only non-secret settings are listed.
- **Sync now** and **Dry run now** buttons. A dry run logs what would happen and changes nothing.
- Light and dark theme (follows the system, or pick one), works on phones.

The dashboard process is also the scheduler: it runs the sync every `SYNC_INTERVAL_HOURS` and on demand, never two at once, and stops a running sync cleanly on `docker stop`. `DASHBOARD=false` turns it off and keeps the plain timer loop; `RUN_ONCE=true` still runs once and exits.

**Security.** Set `DASHBOARD_PASSWORD` (or `DASHBOARD_PASSWORD_FILE`). Then every page except `/healthz` and `/api/trigger` needs a login (form login with a session cookie, or HTTP Basic auth with any user name for scripts and Prometheus), and the buttons work. **Without a password the dashboard is read-only**: anyone who can reach the port can see the status and log, but cannot start a sync. The dashboard speaks plain HTTP and is meant for your LAN; do not forward the port to the internet (put a reverse proxy with HTTPS in front if you need remote access).

Other endpoints: `GET /healthz` (used by the image's `HEALTHCHECK`), `GET /api/status` (JSON), `GET /metrics` (Prometheus format, only with `METRICS=true`). The API, the status file the sync writes for the dashboard (`/data/status.json`) and the security details are described in [docs/dashboard.md](docs/dashboard.md).

The page uses the [@ui-sdk/web](https://www.npmjs.com/package/@ui-sdk/web) web components (Apache-2.0), shipped inside the image so the dashboard works without internet access.

### Trigger a sync from Immich

Immich v3 and later can call the dashboard when photos are added, so new photos reach Amazon without waiting for the next scheduled run:

1. Set `WEBHOOK_SECRET` to a random value of at least 32 characters (`openssl rand -hex 32`) and restart the container.
2. In Immich, open **Utilities → Workflows** and create a workflow with the trigger **AssetCreate** (or **AssetMetadataExtraction**, which fires a little later, once the photo's metadata has been read).
3. Add the **Trigger Webhook** step: URL `http://<unraid-ip>:8080/api/trigger`, method `POST`, header name `Authorization`, header value `Bearer <your WEBHOOK_SECRET>`.

Things to know:

- Workflows belong to one Immich user. Every user whose uploads should trigger a sync needs their own workflow.
- Immich calls the URL from its own container: use the server's LAN IP, not `localhost`.
- Immich stores the header value (your secret) in plain text in its database.
- Immich does not retry a failed call. The scheduled sync still runs every `SYNC_INTERVAL_HOURS`, and it is still needed: Immich sends no webhook when a photo is added to or removed from an album, favorited, trashed or deleted.
- A burst of uploads causes one sync: it starts after `WEBHOOK_DEBOUNCE_SECONDS` (90) without a new call, at most 10 minutes after the first. Calls during a running sync queue one more run after it.
- The endpoint answers `202` at once, `401` for a wrong token and `503` while `WEBHOOK_SECRET` is not set. Any other tool can call it the same way, e.g. `curl -X POST -H "Authorization: Bearer $SECRET" http://<ip>:8080/api/trigger`.

## Configuration

| Variable | Description | Default |
|----------|-------------|---------|
| `IMMICH_URL` | Immich server URL (without `/api`) | - |
| `IMMICH_API_KEY` | Immich API key (`album.read`, `asset.read`, `asset.download`) | - |
| `IMMICH_ALBUMS` | Comma-separated Immich album names (exact match, must be unique), or `*` for every album. Optional with `IMMICH_LIBRARY` | - |
| `IMMICH_LIBRARY` | Back up every asset you own in Immich, not just albums | `false` |
| `AP_ALBUM_NAME` | Target album in Amazon Photos (created if missing). Optional with `IMMICH_LIBRARY` or `MIRROR_ALBUMS` (then files only) | - |
| `MIRROR_ALBUMS` | One Amazon album per Immich album in `IMMICH_ALBUMS`, created and kept in step by this tool | `false` |
| `MIRROR_ALBUM_PREFIX` | Text put in front of every mirrored album name | - |
| `AP_PARENT_FOLDER` | Upload into this folder under the Amazon root (created if missing) | root |
| `FAVORITES` | `off`, `add_only` or `mirror` | `off` |
| `LIVE_PHOTO_MODE` | `still_only` or `original_pair` (also upload the Live Photo video) | `still_only` |
| `MAX_UPLOAD_KBPS` | Upload speed limit in KB/s for all uploads together, `0` = unlimited | `0` |
| `VIDEO_USAGE_LIMIT_GB` | Hold new video uploads once Amazon's video usage reaches this | - |
| `UPLOAD_WORKERS` | Parallel uploads, 1–8 | `1` |
| `AP_TLD` | Amazon marketplace TLD (`de`, `com`, `co.uk`, …) | `de` |
| `AP_SESSION_ID` | `session-id` cookie (not needed with the device login) | - |
| `AP_UBID_VALUE` | `ubid-acbde` cookie (or the regional equivalent) | - |
| `AP_AT_VALUE` | `at-acbde` cookie (or the regional equivalent) | - |
| `AP_UBID_KEY` / `AP_AT_KEY` | Override the cookie names derived from `AP_TLD` | derived |
| `AP_CONTENT_URL` | Override the upload host, e.g. `https://content-eu.drive.amazonaws.com/cdproxy` | derived |
| `AP_USER_AGENT` | User-Agent sent to Amazon | recent Chrome |
| `AP_DELETE_MODE` | `trash` (remove from album and move to trash) or `album_only` | `trash` |
| `SYNC_MODE` | `mirror` (remove retired assets) or `accumulate` (retain retired assets) | `mirror` |
| `PRUNE_MODE` | `none`, `max_count`, `keep_recent` or `both`; requires accumulate | `none` |
| `PRUNE_MAX_COUNT` | Total tracked assets allowed when using `max_count` / `both` | - |
| `PRUNE_KEEP_RECENT_DAYS` | Retention window for `keep_recent` / `both` | - |
| `DRY_RUN` | Log the plan only; write nothing to Amazon or the state file | `false` |
| `MAX_DELETE_FRACTION` | Deletion brake: maximum share of tracked assets deleted per run (checked once more than 10 would be deleted, or when every tracked asset would be) | `0.2` |
| `MAX_DELETE_COUNT` | Deletion brake: maximum number of assets deleted per run | `50` |
| `SYNC_TYPES` | `IMAGE` or `IMAGE,VIDEO` | `IMAGE` |
| `MAX_FILE_MB` | Larger files are skipped (logged, retried next run) | `200` |
| `SKIP_RAW` | Do not upload camera RAW files | `false` |
| `INCLUDE_ARCHIVED` | Upload archived photos that are in the album | `true` |
| `EXCLUDED_TAGS` | Comma-separated Immich tags (name, `Parent/Child` path or ID) not to upload | - |
| `DIRECT_ROOTS` | `immich_path=local_path[,…]`: read originals from a read-only mount | - |
| `TRANSFER_WINDOW` | Daily upload window, e.g. `23:00-06:00` | always |
| `TRANSFER_TIMEZONE` | IANA time zone for the window | `TZ`, else `UTC` |
| `AMAZON_MAX_RETRIES` | Retries per Amazon read or album/trash update when Amazon is busy (0–10); the whole run also waits and slows down | `3` |
| `HEALTHCHECK_URL` | `GET` after every fully successful run (never logged) | - |
| `SYNC_INTERVAL_HOURS` | Hours between runs | `6` |
| `RUN_ONCE` | Run a single sync and exit (container entrypoint) | `false` |
| `DASHBOARD` | Web dashboard and scheduler; `false` = plain timer loop without web UI | `true` |
| `DASHBOARD_PORT` | Port of the dashboard inside the container | `8080` |
| `DASHBOARD_PASSWORD` | Dashboard login; without it the dashboard is read-only (`*_FILE` supported) | - |
| `WEBHOOK_SECRET` | Enables `POST`/`PUT /api/trigger` with `Authorization: Bearer <secret>`; at least 32 characters (`*_FILE` supported) | - |
| `WEBHOOK_DEBOUNCE_SECONDS` | Quiet period before a webhook-triggered sync starts (0–600) | `90` |
| `METRICS` | Serve Prometheus metrics at `/metrics` | `false` |
| `STATE_DIR` | Directory for the state and log files | `/data` |

Every variable can also be read from a file via `<NAME>_FILE`.

### Exit codes

| Code | Meaning |
|------|---------|
| 0 | Success (the healthcheck is pinged) |
| 1 | Errors: config problem, Immich unreachable or too old, album not found, individual uploads failed, `assetCount` mismatch |
| 2 | Planned deletions were **not** executed (deletion brake or incomplete Immich data) |
| 3 | Amazon answered 401/403 or redirected to the sign-in page, so the cookies have expired (or, with the device login, the device was removed from the account). The run was aborted. |

## Deletion safety

In mirror mode, removals happen when **all** of the following are true. Accumulate-mode pruning uses the same guards:

- Every album in `IMMICH_ALBUMS` was found, exactly once.
- Every Immich query succeeded.
- For every album, the number of assets found by the search equals `assetCount` from `GET /api/albums/{id}`.
- With `IMMICH_LIBRARY=true`: the number of your assets found by the library search equals the total of `GET /api/assets/statistics` for `timeline` and `archive` (not trashed).
- The run deletes at most `MAX_DELETE_COUNT` assets and at most `MAX_DELETE_FRACTION` of the assets tracked before the run (photos uploaded in the same run don't count). The fraction is only checked once more than 10 assets would be deleted, so removing a few photos from a small album always goes through, except when it would remove **every** tracked asset.

Otherwise nothing is deleted, an error is logged and the exit code is 2. An empty or broken Immich response therefore never causes a mass deletion.

To deliberately delete more than the limits allow, raise `MAX_DELETE_FRACTION` / `MAX_DELETE_COUNT` for one run. Ideally do a dry run first.

Changing `SYNC_TYPES` does not delete anything: only assets that left all Immich albums are removed.

Removing photos from a mirrored album (`MIRROR_ALBUMS`) uses the same rules per album: that album's listing must be complete and the removal must stay within `MAX_DELETE_COUNT` / `MAX_DELETE_FRACTION` of the photos this tool put in it. Live Photo videos are deleted only together with their photo, and adopted copies (see below) are never trashed.

**Albums that change completely and often** (for example refilled daily by a script) trip the brake on every run, and old photos stay in the Amazon album. Raise the limits permanently, e.g. `MAX_DELETE_FRACTION=1` and `MAX_DELETE_COUNT=500`. Incomplete Immich data still blocks deletions. However, if the automation briefly empties the album and a sync runs at exactly that moment, the Amazon album is emptied as well. Everything is uploaded again on the next run.

## State

`data/state.json` (mode `0600`, written atomically):

```json
{
  "version": 4,
  "album_node_id": "amazon-album-node-id",
  "synced": { "immich-asset-uuid": "amazon-node-id" },
  "pending_album_add": [],
  "adopted_nodes": [],
  "first_added": { "immich-asset-uuid": "2026-01-01T00:00:00+00:00" },
  "last_seen": { "immich-asset-uuid": "2026-01-01T00:00:00+00:00" },
  "parent_folder": { "name": "Immich", "id": "amazon-folder-node-id" },
  "mirror_albums": {
    "immich-album-uuid": { "node_id": "amazon-album-node-id", "name": "Family", "members": ["amazon-node-id"] }
  },
  "favorites": { "amazon-node-id": "applied" },
  "live_pairs": { "immich-still-uuid": { "video_id": "immich-video-uuid", "node_id": "amazon-node-id" } }
}
```

- `parent_folder`, `mirror_albums`, `favorites` and `live_pairs` belong to the optional features above. They record what this tool created or set, which is how it knows what it may change again. A version 3 state file is upgraded automatically on the first run, without uploading anything again.

- `first_added` and `last_seen` store UTC timestamps used by age-based pruning. `last_seen` is refreshed while an asset remains in a configured Immich album; age retention is measured from when the asset left the source album.
- `pending_album_add` holds uploaded nodes that are not yet linked to the album. They are linked on the next run, so an interrupted run loses nothing.
- `adopted_nodes` holds nodes that already existed on Amazon (same MD5, found via a 409 conflict), for example a copy from the phone's own Amazon Photos backup. They are linked to the album and are **never trashed**. In mirror mode or when an explicit prune policy removes one, it is only removed from the album.
- The upstream format (`{"synced": {...}}`) is migrated automatically without re-uploading. On the first run, all previously synced photos are added to the album.
- If the album is deleted or renamed in Amazon Photos, it is looked up by name or recreated, and all tracked photos are linked again.
- If the state file is corrupt, the run aborts instead of silently starting from scratch.
- To start over, delete `data/state.json`. Existing uploads are matched again via the 409 conflict and MD5 comparison, not duplicated.
- Logs go to stdout and `data/immich-sync.log` (rotated at 5 MB, 3 backups, mode `0600`).
- `data/status.json` (mode `0600`) holds the progress and summary of the current or last run for the dashboard. It is informational only; deleting it is harmless. Its shape is in [docs/dashboard.md](docs/dashboard.md#statusjson).

## Limitations

- **Cookie auth is fragile.** Cookies expire and must be refreshed by hand. The device login (section 3b) avoids that, but it relies on Amazon's undocumented app registration and can break like the rest of the API.
- **Undocumented API.** Endpoints and request shapes come from the browser app and the [`amazon-photos`](https://github.com/trevorhobenshield/amazon_photos) library, not from official documentation.
- **Files land in a folder** (the root, or `AP_PARENT_FOLDER`). They are then added to albums. An album is not a folder, so there is no way to upload into it directly.
- **Library mode covers only your own assets.** Photos a partner shares into your timeline are left out unless they are in an album you list in `IMMICH_ALBUMS`.
- **A lost reply when creating an album** cannot be told apart from a failed request, so in rare cases a mirrored album is created twice. The extra one is never touched again; delete it by hand.
- **No capture-date, description or people sync.** Only the original file, album membership and the favorite star are transferred.
- **Deduplication is by Immich asset ID.** On a 409 conflict, the existing Amazon node is adopted only if its MD5 matches. Otherwise the file is uploaded again under `<name>_<assetid8>.<ext>`.
- **Deleted photos go to the trash**, not permanent deletion. Empty the Amazon trash yourself if needed.

## Implementation notes and verification

- **Immich search shape.** Immich 3.2 deprecated the flat fields of `MetadataSearchDto` (`albumIds`, `visibility`, `page`, …) in favour of `filter` / `orderBy` / `cursor`. A request that uses only flat fields takes the legacy path, which returns `nextPage` but **never `nextCursor`**. Combining flat fields with `cursor` is rejected with HTTP 400. This tool therefore sends:

  ```json
  {"filter": {"albumIds": {"any": ["<id>"]},
              "visibility": {"in": ["archive", "timeline"]},
              "trashedAt": {"eq": null}},
   "size": 1000, "cursor": "<nextCursor>"}
  ```

  Verified against `open-api/immich-openapi-specs.json` and the server source at tag `v3.3.1` (`search.service.ts`, `utils/database.ts`, `album.repository.ts`).
- **Visibility.** In the structured path, only `locked` is excluded by default. `hidden` (for example the video part of live photos) and trashed assets would be included. `assetCount` counts `archive` + `timeline`, without trashed assets. The filter above mirrors exactly that, so archived photos in the album are synced.
- **Amazon (from `amazon-photos`, `_api.py`).**
  - EU upload host: `https://content-eu.drive.amazonaws.com/cdproxy/nodes`. North America: `content-na`.
  - Album: `POST /drive/v1/nodes` `{"kind": "VISUAL_COLLECTION", "name": …}`.
  - Add/remove: `PATCH /drive/v1/nodes/{albumId}/children` `{"op": "add" | "remove", "value": [nodeIds]}`.
  - Trash: `PATCH /drive/v1/trash` `{"op": "add", "value": [nodeIds], …}`, batched 25 at a time (Amazon's limit).
  - The library uploads to a folder via `parentNodeId`, with no way to upload into an album. Albums are collections, not parents.
- **Amazon, newer features** (request shapes confirmed against the Go [`amazon-photos`](https://github.com/thedavidweng/amazon-photos) SDK, read for reference only):
  - Folder: `POST /drive/v1/nodes` `{"kind": "FOLDER", "name": …, "parents": [rootId]}`; lookup `GET /drive/v1/nodes?filters=kind:FOLDER AND parents:<rootId> AND name:<escaped>`.
  - Rename an album: `PATCH /drive/v1/nodes/{id}` `{"name": …}`.
  - Favorite: `PATCH /drive/v1/nodes/{id}` `{"settings": {"favorite": true|false}}`, read back from `settings.favorite` on `GET /drive/v1/nodes/{id}`. A node without a `settings` object has never been starred.
  - Usage: `GET /drive/v1/account/usage` → `video.billable.bytes` / `video.total.bytes`.
- **Immich, newer features** (from `open-api/immich-openapi-specs.json` and the server source): the library search is the same `POST /api/search/metadata` without `albumIds` (it returns your assets and those of partners who share into your timeline, hence the `ownerId` check); `GET /api/users/me` → `id`; `GET /api/assets/statistics?visibility=…&isTrashed=false` → `total`, counting only your own assets; `livePhotoVideoId` and `isFavorite` from the asset records; `GET /api/assets/{id}` for the Live Photo video.

## License

MIT, see [LICENSE](LICENSE) (unchanged from upstream [vanessa/immich-amazon-sync](https://github.com/vanessa/immich-amazon-sync)). thedavidweng/immich-amazon-sync is AGPL-3.0; none of its code is included here.
