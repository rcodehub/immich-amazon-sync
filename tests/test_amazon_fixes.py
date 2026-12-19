"""Fixes carried over from Folder-Amazon-Sync's real-world use: a busy Amazon slows the run
down, another Amazon app's album is not a sign-in error, albums in the trash are never used,
and album names never contain "/"."""

import json
import re
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import immich_sync  # noqa: E402
from test_features import FeatureTestCase  # noqa: E402
from test_sync import aid  # noqa: E402


def albums_created(backend):
    """Names of the albums made on the fake Amazon (in order)."""
    return [json.loads(d)["name"] for m, u, d in backend.calls
            if m == "POST" and u.split("?")[0].endswith("/drive/v1/nodes") and d
            and json.loads(d).get("kind") == "VISUAL_COLLECTION"]


class TestBusyAmazon(FeatureTestCase):
    def test_waits_grow_and_the_run_succeeds(self):
        self.backend.add_album("Echo", [aid(i) for i in range(1, 4)])
        busy = lambda m, u: m == "GET" and "isRoot" in u  # noqa: E731
        self.backend.fail_next = [(busy, 503, None)] * 3
        self.assertEqual(self.run_sync(), immich_sync.EXIT_OK, self.output)
        waits = [int(w) for w in re.findall(r"waiting (\d+)s, then retry", self.output)]
        self.assertEqual(len(waits), 3)
        self.assertTrue(waits[0] < waits[1] < waits[2], waits)  # about 5, 10, 20 s
        self.assertEqual(len(self.state()["synced"]), 3)

    def test_busy_for_too_long_stops_cleanly_and_keeps_what_was_done(self):
        album = self.backend.add_album("Echo", [aid(1), aid(2)])
        self.assertEqual(self.run_sync(), immich_sync.EXIT_OK, self.output)
        self.backend.albums[album]["assets"] += [self.backend.make_asset(aid(i)) for i in (3, 4)]
        self.backend.amazon_status = 503  # every Amazon answer is "busy"
        # the waits (5, 10, 20 s) pass 30 s before the retries run out
        with patch.object(immich_sync, "BUSY_GIVE_UP_SECONDS", 30):
            code = self.run_sync()
        self.assertEqual(code, immich_sync.EXIT_ERROR, self.output)
        self.assertIn("so this run stopped", self.output)
        self.assertNotIn("Sync failed", self.output)
        self.assertEqual(len(self.state()["synced"]), 2)  # the earlier uploads are still known
        status = json.loads((self.state_dir / "status.json").read_text())
        self.assertEqual(status["exit_code"], immich_sync.EXIT_ERROR)


class TestAlbums(FeatureTestCase):
    def album_of(self, asset):
        node = self.state()["synced"][asset]
        return [a for a, kids in self.backend.album_children.items() if node in kids]

    def check_new_album_used(self, old):
        self.assertEqual(self.run_sync(), immich_sync.EXIT_OK, self.output)
        [album] = self.album_of(aid(1))
        self.assertNotEqual(album, old)
        self.assertEqual(self.backend.nodes[album]["status"], "AVAILABLE")
        self.assertEqual(self.backend.nodes[album]["name"], "Echo Show")

    def add_old_album(self):
        old = "oldalbum"
        self.backend.nodes[old] = {"id": old, "name": "Echo Show", "kind": "VISUAL_COLLECTION",
                                   "status": "TRASH", "createdDate": "2020-01-01T00:00:00Z"}
        self.backend.album_children[old] = set()
        self.backend.add_album("Echo", [aid(1)])
        return old

    def test_trashed_album_still_listed_as_available_is_not_used(self):
        old = self.add_old_album()
        self.backend.stale_album_search = "AVAILABLE"
        self.check_new_album_used(old)

    def test_trashed_album_listed_without_status_is_not_used(self):
        old = self.add_old_album()
        self.backend.stale_album_search = "-"
        self.check_new_album_used(old)

    def test_another_apps_album_is_skipped_not_a_sign_in_error(self):
        alexa = "alexaalbum"
        self.backend.nodes[alexa] = {"id": alexa, "name": "Echo Show", "kind": "VISUAL_COLLECTION",
                                     "status": "AVAILABLE", "createdDate": "2020-01-01T00:00:00Z"}
        self.backend.album_children[alexa] = set()
        self.backend.no_access.add(alexa)
        self.backend.add_album("Echo", [aid(1)])
        self.assertEqual(self.run_sync(), immich_sync.EXIT_OK, self.output)
        self.assertIn("belongs to another Amazon app - not used", self.output)
        self.assertNotIn(alexa, self.album_of(aid(1)))
        self.assertEqual(len(self.album_of(aid(1))), 1)

    def test_no_slash_in_album_names(self):
        self.backend.add_album("Echo", [aid(1)])
        self.assertEqual(self.run_sync(AP_ALBUM_NAME="Echo / Kitchen"), immich_sync.EXIT_OK, self.output)
        self.assertEqual(albums_created(self.backend), ["Echo - Kitchen"])


class TestMirroredAlbumNames(FeatureTestCase):
    def test_immich_album_with_a_slash(self):
        del self.env["AP_ALBUM_NAME"]
        self.env.update(IMMICH_ALBUMS="*", MIRROR_ALBUMS="true")
        self.backend.add_album("Ski 2024/25", [aid(1)])
        self.backend.add_album("Back\\slash", [aid(2)])
        self.assertEqual(self.run_sync(), immich_sync.EXIT_OK, self.output)
        self.assertEqual(sorted(albums_created(self.backend)), ["Back-slash", "Ski 2024-25"])
