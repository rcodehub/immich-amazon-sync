"""Tests for filters, IMMICH_ALBUMS=*, direct originals, upload window, retries and usage."""

import base64
import hashlib
import io
import json
import re
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import immich_sync  # noqa: E402
from test_sync import IMMICH, Backend, FakeResponse, SyncTestCase, aid  # noqa: E402

TAG_PRIVATE = aid(90_001)
TAG_KIDS = aid(90_002)


class FeatureBackend(Backend):
    """Backend plus /tags, tag-filtered search, account usage and scripted failures."""

    def __init__(self):
        super().__init__()
        self.tags = [
            {"id": TAG_PRIVATE, "name": "Private", "value": "Private"},
            {"id": TAG_KIDS, "name": "Kids", "value": "People/Kids"},
        ]
        self.asset_tags = {}  # asset id -> set(tag ids)
        self.fail_next = []  # list of (predicate(method, url), status, headers)
        self.usage = {
            "lastCalculated": "2026-12-01T00:00:00Z",
            "photo": {"total": {"bytes": 5 * 1024 ** 3, "count": 1200}},
            "video": {"total": {"bytes": 2 * 1024 ** 3, "count": 30}},
            "other": {"total": {"bytes": 0, "count": 0}},
        }

    def route(self, req, data):
        method, url = req.get_method(), req.full_url
        for i, (pred, status, headers) in enumerate(self.fail_next):
            if pred(method, url):
                del self.fail_next[i]
                self.calls.append((method, url, None))
                raise HTTPError(url, status, "scripted", headers or {}, io.BytesIO(b"{}"))
        return super().route(req, data)

    def immich(self, method, url, data):
        path = urlsplit(url).path[len("/api/"):]
        if path == "tags":
            return FakeResponse(self.tags)
        if path == "search/metadata":
            body = json.loads(data)
            tag_filter = body["filter"].get("tagIds")
            if tag_filter:
                album_id = body["filter"]["albumIds"]["any"][0]
                wanted = set(tag_filter["any"])
                items = [a for a in self.albums[album_id]["assets"]
                         if not a["isTrashed"] and self.asset_tags.get(a["id"], set()) & wanted]
                return FakeResponse({"albums": {}, "assets": {
                    "items": items, "count": len(items), "nextCursor": None, "nextPage": None}})
        return super().immich(method, url, data)

    def drive(self, method, url, data):
        if method == "GET" and urlsplit(url).path.endswith("/account/usage"):
            return FakeResponse(self.usage)
        return super().drive(method, url, data)

    def original_downloads(self):
        return [u for m, u, _ in self.calls if u.startswith(IMMICH) and u.endswith("/original")]


class FeatureTestCase(SyncTestCase):
    def setUp(self):
        super().setUp()
        self.backend = FeatureBackend()
        self.sleeps = []


class TestFilters(FeatureTestCase):
    def test_skip_raw(self):
        jpg, dng = aid(1), aid(2)
        album = self.backend.add_album("Echo", [jpg])
        self.backend.albums[album]["assets"].append(
            Backend.make_asset(dng, originalFileName="DSC_0001.DNG"))
        self.assertEqual(self.run_sync(SKIP_RAW="true"), immich_sync.EXIT_OK)
        self.assertEqual(set(self.state()["synced"]), {jpg})
        self.assertIn("raw 1", self.output)

    def test_filter_never_deletes_already_synced_asset(self):
        jpg, dng = aid(1), aid(2)
        album = self.backend.add_album("Echo", [jpg])
        self.backend.albums[album]["assets"].append(
            Backend.make_asset(dng, originalFileName="DSC_0001.dng"))
        self.run_sync(SYNC_MODE="mirror")
        self.assertEqual(set(self.state()["synced"]), {jpg, dng})
        self.assertEqual(self.run_sync(SYNC_MODE="mirror", SKIP_RAW="true"), immich_sync.EXIT_OK)
        self.assertEqual(set(self.state()["synced"]), {jpg, dng})
        self.assertEqual(self.backend.trashed, set())

    def test_exclude_archived(self):
        ids = [aid(1), aid(2)]
        album = self.backend.add_album("Echo", ids)
        self.backend.albums[album]["assets"][1]["visibility"] = "archive"
        self.assertEqual(self.run_sync(INCLUDE_ARCHIVED="false"), immich_sync.EXIT_OK)
        self.assertEqual(set(self.state()["synced"]), {ids[0]})

    def test_archived_included_by_default(self):
        ids = [aid(1), aid(2)]
        album = self.backend.add_album("Echo", ids)
        self.backend.albums[album]["assets"][1]["visibility"] = "archive"
        self.run_sync()
        self.assertEqual(set(self.state()["synced"]), set(ids))

    def test_excluded_tags_by_name_value_and_id(self):
        ids = [aid(i) for i in range(1, 5)]
        self.backend.add_album("Echo", ids)
        self.backend.asset_tags = {ids[0]: {TAG_PRIVATE}, ids[1]: {TAG_KIDS}}
        for value in ("private,People/Kids", f"{TAG_PRIVATE},kids"):
            with self.subTest(value=value):
                (self.state_dir / "state.json").unlink(missing_ok=True)
                self.assertEqual(self.run_sync(EXCLUDED_TAGS=value), immich_sync.EXIT_OK)
                self.assertEqual(set(self.state()["synced"]), set(ids[2:]))
                self.assertIn("tag 2", self.output)

    def test_unknown_tag_stops_before_any_upload(self):
        self.backend.add_album("Echo", [aid(1)])
        self.assertEqual(self.run_sync(EXCLUDED_TAGS="Nope"), immich_sync.EXIT_ERROR)
        self.assertIn("'Nope' is not found", self.output)
        self.assertEqual(self.backend.amazon_writes(), [])


class TestAllAlbums(FeatureTestCase):
    def test_star_syncs_every_album(self):
        self.backend.add_album("Echo", [aid(1)])
        self.backend.add_album("Family", [aid(2), aid(3)])
        self.assertEqual(self.run_sync(IMMICH_ALBUMS="*"), immich_sync.EXIT_OK)
        self.assertEqual(set(self.state()["synced"]), {aid(1), aid(2), aid(3)})

    def test_star_cannot_be_mixed(self):
        self.assertEqual(self.run_sync(IMMICH_ALBUMS="*,Echo"), immich_sync.EXIT_ERROR)
        self.assertIn("cannot be combined", self.output)


def sha1_b64(data: bytes) -> str:
    return base64.b64encode(hashlib.sha1(data).digest()).decode()


class TestDirectOriginals(FeatureTestCase):
    def setUp(self):
        super().setUp()
        self.lib = tempfile.TemporaryDirectory()
        self.addCleanup(self.lib.cleanup)
        self.root = Path(self.lib.name) / "library"
        (self.root / "user").mkdir(parents=True)
        self.env["DIRECT_ROOTS"] = f"/data/library={self.root}"

    def add_local(self, asset_id, data=b"local-bytes", checksum_of=None, rel=None):
        rel = rel or f"user/{asset_id}.jpg"
        (self.root / rel).write_bytes(data)
        return Backend.make_asset(asset_id, originalPath=f"/data/library/{rel}",
                                  checksum=sha1_b64(checksum_of if checksum_of is not None else data))

    def uploaded_bodies(self):
        return [d for m, u, d in self.backend.calls if m == "POST" and "content" in u]

    def test_reads_from_disk_when_checksum_matches(self):
        album = self.backend.add_album("Echo", [])
        self.backend.albums[album]["assets"].append(self.add_local(aid(1)))
        self.assertEqual(self.run_sync(), immich_sync.EXIT_OK)
        self.assertEqual(self.backend.original_downloads(), [])
        self.assertTrue(any(b"local-bytes" in b for b in self.uploaded_bodies()))
        self.assertIn("from disk: 1, via Immich: 0", self.output)

    def test_checksum_mismatch_falls_back_to_api(self):
        album = self.backend.add_album("Echo", [])
        self.backend.albums[album]["assets"].append(self.add_local(aid(1), checksum_of=b"other"))
        self.assertEqual(self.run_sync(), immich_sync.EXIT_OK)
        self.assertEqual(len(self.backend.original_downloads()), 1)
        self.assertIn("does not match", self.output)

    def test_missing_file_and_unmapped_path_fall_back(self):
        album = self.backend.add_album("Echo", [])
        missing = Backend.make_asset(aid(1), originalPath="/data/library/user/gone.jpg",
                                     checksum=sha1_b64(b"x"))
        unmapped = Backend.make_asset(aid(2), originalPath="/elsewhere/a.jpg", checksum=sha1_b64(b"x"))
        self.backend.albums[album]["assets"] += [missing, unmapped]
        self.assertEqual(self.run_sync(), immich_sync.EXIT_OK)
        self.assertEqual(len(self.backend.original_downloads()), 2)
        self.assertEqual(len(self.state()["synced"]), 2)

    def test_symlink_escaping_root_is_refused(self):
        outside = Path(self.lib.name) / "secret.jpg"
        outside.write_bytes(b"secret")
        os.symlink(outside, self.root / "user" / "link.jpg")
        album = self.backend.add_album("Echo", [])
        self.backend.albums[album]["assets"].append(Backend.make_asset(
            aid(1), originalPath="/data/library/user/link.jpg", checksum=sha1_b64(b"secret")))
        self.run_sync()
        self.assertEqual(self.state()["synced"], {})
        self.assertEqual(self.backend.original_downloads(), [])
        self.assertIn("escapes", self.output)
        self.assertFalse(any(b"secret" in b for b in self.uploaded_bodies()))

    def test_source_file_is_not_modified(self):
        asset = self.add_local(aid(1))
        path = self.root / "user" / f"{aid(1)}.jpg"
        before = path.stat()
        album = self.backend.add_album("Echo", [])
        self.backend.albums[album]["assets"].append(asset)
        self.run_sync()
        after = path.stat()
        self.assertEqual((before.st_mtime_ns, before.st_size), (after.st_mtime_ns, after.st_size))

    def test_bad_config(self):
        for value in ("relative=/x", "/a=/b,/a=/c", "/a/../b=/x", "/a"):
            with self.subTest(value=value):
                self.assertEqual(self.run_sync(DIRECT_ROOTS=value), immich_sync.EXIT_ERROR)


class TestTransferWindow(FeatureTestCase):
    @staticmethod
    def window(offset_start_h, offset_end_h):
        now = datetime.now(timezone.utc)
        a, b = now + timedelta(hours=offset_start_h), now + timedelta(hours=offset_end_h)
        return f"{a:%H}:00-{b:%H}:00"

    def test_closed_window_defers_uploads_but_is_not_an_error(self):
        self.backend.add_album("Echo", [aid(1), aid(2)])
        code = self.run_sync(TRANSFER_WINDOW=self.window(2, 4), TRANSFER_TIMEZONE="UTC")
        self.assertEqual(code, immich_sync.EXIT_OK)
        self.assertEqual(self.state()["synced"], {})
        self.assertIn("Deferred: 2", self.output)

    def test_open_window_uploads(self):
        self.backend.add_album("Echo", [aid(1)])
        code = self.run_sync(TRANSFER_WINDOW=self.window(-1, 2), TRANSFER_TIMEZONE="UTC")
        self.assertEqual(code, immich_sync.EXIT_OK)
        self.assertEqual(len(self.state()["synced"]), 1)

    def test_window_math_crosses_midnight_and_follows_dst(self):
        immich_sync.TRANSFER_WINDOW, immich_sync.TRANSFER_TZ = immich_sync._parse_transfer_window(
            "23:00-06:00", "America/New_York")
        try:
            ny = immich_sync.TRANSFER_TZ
            cases = {
                datetime(2026, 7, 1, 23, 30, tzinfo=ny): True,
                datetime(2026, 7, 2, 5, 59, tzinfo=ny): True,
                datetime(2026, 7, 2, 6, 0, tzinfo=ny): False,
                datetime(2026, 7, 2, 12, 0, tzinfo=ny): False,
                datetime(2026, 1, 15, 3, 0, tzinfo=ny): True,  # winter (EST)
                datetime(2026, 1, 15, 7, 0, tzinfo=ny): False,
            }
            for when, expected in cases.items():
                with self.subTest(when=when):
                    self.assertEqual(immich_sync.transfer_window_open(when.astimezone(timezone.utc)), expected)
        finally:
            immich_sync.TRANSFER_WINDOW = immich_sync.TRANSFER_TZ = None

    def test_bad_config(self):
        for env in ({"TRANSFER_WINDOW": "9-5"}, {"TRANSFER_WINDOW": "05:00-05:00"},
                    {"TRANSFER_WINDOW": "24:00-01:00"},
                    {"TRANSFER_WINDOW": "01:00-02:00", "TRANSFER_TIMEZONE": "Mars/Base"}):
            with self.subTest(env=env):
                self.assertEqual(self.run_sync(**env), immich_sync.EXIT_ERROR)


class TestRetries(FeatureTestCase):
    def test_get_is_retried_with_retry_after(self):
        self.backend.add_album("Echo", [aid(1)])
        self.backend.fail_next = [(lambda m, u: m == "GET" and "isRoot" in u, 503, {"Retry-After": "7"})]
        self.assertEqual(self.run_sync(), immich_sync.EXIT_OK)
        self.assertGreaterEqual(sum(self.sleeps), 7.0)  # Amazon's Retry-After, then requests spaced out
        self.assertIn("Amazon is busy (HTTP 503); waiting 7s, then retry 1/3", self.output)

    def test_album_patch_is_retried_with_backoff(self):
        self.backend.add_album("Echo", [aid(1)])
        self.backend.fail_next = [
            (lambda m, u: m == "PATCH" and u.endswith("/children"), 429, None),
            (lambda m, u: m == "PATCH" and u.endswith("/children"), 500, None),
        ]
        self.assertEqual(self.run_sync(), immich_sync.EXIT_OK)
        waits = [int(w) for w in re.findall(r"waiting (\d+)s, then retry", self.output)]
        self.assertEqual(len(waits), 2)
        self.assertLess(waits[0], waits[1])  # longer each time (about 5 s, then 10 s)
        self.assertEqual(self.state()["pending_album_add"], [])

    def test_upload_is_never_retried(self):
        self.backend.add_album("Echo", [aid(1)])
        self.backend.fail_next = [(lambda m, u: m == "POST" and "content" in u, 503, None)]
        self.assertEqual(self.run_sync(), immich_sync.EXIT_ERROR)
        uploads = [c for c in self.backend.calls if c[0] == "POST" and "content" in c[1]]
        self.assertEqual(len(uploads), 1)

    def test_retries_give_up_and_can_be_disabled(self):
        self.backend.add_album("Echo", [aid(1)])
        self.backend.fail_next = [(lambda m, u: m == "GET" and "isRoot" in u, 503, None)]
        self.assertEqual(self.run_sync(AMAZON_MAX_RETRIES="0"), immich_sync.EXIT_ERROR)
        self.assertNotIn("then retry", self.output)


class TestUsage(FeatureTestCase):
    def test_usage_is_logged(self):
        self.backend.add_album("Echo", [aid(1)])
        self.run_sync()
        self.assertIn("Amazon storage: photos 1200 (5.0 GB), videos 30 (2.0 GB)", self.output)

    def test_usage_failure_does_not_fail_run(self):
        self.backend.add_album("Echo", [aid(1)])
        self.backend.fail_next = [(lambda m, u: "account/usage" in u, 404, None)]
        self.assertEqual(self.run_sync(), immich_sync.EXIT_OK)
        self.assertIn("usage unavailable", self.output)


class TestDirectPermissions(TestDirectOriginals):
    def test_unreadable_directory_falls_back(self):
        if os.geteuid() == 0:
            self.skipTest("root can read everything")
        asset = self.add_local(aid(1))
        (self.root / "user").chmod(0)
        self.addCleanup((self.root / "user").chmod, 0o755)
        album = self.backend.add_album("Echo", [])
        self.backend.albums[album]["assets"].append(asset)
        self.assertEqual(self.run_sync(), immich_sync.EXIT_OK)
        self.assertEqual(len(self.backend.original_downloads()), 1)

    def test_directory_at_path_is_refused(self):
        (self.root / "user" / "dir.jpg").mkdir()
        album = self.backend.add_album("Echo", [])
        self.backend.albums[album]["assets"].append(Backend.make_asset(
            aid(1), originalPath="/data/library/user/dir.jpg", checksum=sha1_b64(b"x")))
        self.run_sync()
        self.assertEqual(self.state()["synced"], {})
        self.assertIn("not a regular file", self.output)
