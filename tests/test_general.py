"""Tests for the general-purpose features: library mode, mirrored albums, destination
folder, favorites, Live Photo pairs, bandwidth cap, video budget, parallel uploads
and the v3 → v4 state migration."""

import hashlib
import io
import json
import re
import sys
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, unquote, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import immich_sync  # noqa: E402
from test_features import FeatureBackend, FeatureTestCase  # noqa: E402
from test_sync import CONTENT, Backend, FakeResponse, SyncTestCase, aid  # noqa: E402

ME = aid(80_001)
PARTNER = aid(80_002)


class GeneralBackend(FeatureBackend):
    """FeatureBackend plus library search, /users/me, statistics, single assets,
    Amazon folders, node PATCH (rename / favorite settings)."""

    def __init__(self):
        super().__init__()
        self.library = []  # owned assets that are in no album
        self.hidden = {}  # asset id -> hidden asset (Live Photo videos)
        self.stats_delta = 0  # make /assets/statistics disagree with the search
        self.ignore_settings = False  # accept favorite PATCHes without storing them
        self.folder_queries = []
        self.file_queries = []

    # Immich

    def all_assets(self):
        unique = {}
        for album in self.albums.values():
            for a in album["assets"]:
                unique.setdefault(a["id"], a)
        for a in self.library:
            unique.setdefault(a["id"], a)
        return list(unique.values())

    @staticmethod
    def owner(asset):
        return asset.get("ownerId", ME)

    def immich(self, method, url, data):
        parts = urlsplit(url)
        path = parts.path[len("/api/"):]
        if path == "users/me":
            return FakeResponse({"id": ME, "name": "me"})
        if path == "assets/statistics":
            query = parse_qs(parts.query)
            assert query["isTrashed"] == ["false"], query
            visibility = query["visibility"][0]
            n = sum(1 for a in self.all_assets() if self.owner(a) == ME and not a["isTrashed"]
                    and a.get("visibility", "timeline") == visibility)
            if visibility == "timeline":
                n += self.stats_delta
            return FakeResponse({"images": n, "videos": 0, "total": n})
        if path.startswith("assets/") and not path.endswith("/original"):
            asset_id = path.split("/")[1]
            asset = self.hidden.get(asset_id) or next(
                (a for a in self.all_assets() if a["id"] == asset_id), None)
            if asset is None:
                raise HTTPError(url, 404, "nf", {}, io.BytesIO(b"{}"))
            return FakeResponse(asset)
        if path == "search/metadata":
            body = json.loads(data)
            flt = body["filter"]
            if "albumIds" not in flt:
                assert flt["trashedAt"] == {"eq": None}
                visible = set(flt["visibility"]["in"])
                items = [{**a, "ownerId": self.owner(a)} for a in self.all_assets()
                         if not a["isTrashed"] and a.get("visibility", "timeline") in visible]
                if "tagIds" in flt:
                    wanted = set(flt["tagIds"]["any"])
                    items = [a for a in items if self.asset_tags.get(a["id"], set()) & wanted]
                size = self.page_size or body["size"]
                offset = int(body.get("cursor", 0))
                page = items[offset:offset + size]
                nxt = str(offset + size) if offset + size < len(items) else None
                return FakeResponse({"albums": {}, "assets": {
                    "items": page, "count": len(page), "nextCursor": nxt, "nextPage": None}})
        return super().immich(method, url, data)

    # Amazon

    def drive(self, method, url, data):
        parts = urlsplit(url)
        path = parts.path[len("/drive/v1/"):]
        body = json.loads(data) if data else None
        if method == "GET" and path == "nodes":
            filters = unquote(parse_qs(parts.query)["filters"][0])
            if filters.startswith("kind:FOLDER AND parents:"):
                self.folder_queries.append(filters)
                m = re.fullmatch(r"kind:FOLDER AND parents:(\S+) AND name:(.*)", filters)
                parent, name = m.group(1), re.sub(r"\\(.)", r"\1", m.group(2))
                found = [n for n in self.nodes.values() if n["kind"] == "FOLDER"
                         and parent in n.get("parents", []) and n.get("name") == name]
                return FakeResponse({"count": len(found), "data": found})
            if filters.startswith("kind:FILE"):
                self.file_queries.append(filters)
        if method == "POST" and path == "nodes" and body["kind"] == "FOLDER":
            node = {"id": f"folder{len(self.nodes)}", "name": body["name"], "kind": "FOLDER",
                    "status": "AVAILABLE", "parents": body["parents"]}
            self.nodes[node["id"]] = node
            return FakeResponse(node)
        if method == "PATCH" and path.startswith("nodes/") and not path.endswith("/children"):
            node = self.nodes.get(path.split("/")[1])
            if node is None:
                raise HTTPError(url, 404, "nf", {}, io.BytesIO(b"{}"))
            if "name" in body:
                node["name"] = body["name"]
            if "settings" in body and not self.ignore_settings:
                node.setdefault("settings", {}).update(body["settings"])
            return FakeResponse(node)
        return super().drive(method, url, data)

    # helpers

    def uploads(self):
        return [json.loads(d.split(b"\r\n\r\n", 1)[1].split(b"\r\n", 1)[0])
                for m, u, d in self.calls if m == "POST" and u.startswith(CONTENT)]

    def node_patches(self):
        return [(u, json.loads(d)) for m, u, d in self.calls
                if m == "PATCH" and "/drive/v1/nodes/" in u and not u.endswith("/children") and d]

    def albums_created(self):
        return [json.loads(d)["name"] for m, u, d in self.calls
                if m == "POST" and u.split("?")[0].endswith("/drive/v1/nodes") and d
                and json.loads(d)["kind"] == "VISUAL_COLLECTION"]


class GeneralTestCase(FeatureTestCase):
    def setUp(self):
        super().setUp()
        self.backend = GeneralBackend()


# Library mode


class TestLibraryMode(GeneralTestCase):
    def setUp(self):
        super().setUp()
        del self.env["IMMICH_ALBUMS"]
        del self.env["AP_ALBUM_NAME"]
        self.env["IMMICH_LIBRARY"] = "true"

    def add_library(self, ids, **overrides):
        assets = [Backend.make_asset(a, **overrides) for a in ids]
        self.backend.library += assets
        return assets

    def test_backs_up_owned_assets_files_only(self):
        ids = [aid(i) for i in range(1, 5)]
        self.add_library(ids)
        self.add_library([aid(50)], ownerId=PARTNER)
        self.assertEqual(self.run_sync(), immich_sync.EXIT_OK, self.output)
        state = self.state()
        self.assertEqual(set(state["synced"]), set(ids))
        self.assertIsNone(state["album_node_id"])
        self.assertEqual(state["pending_album_add"], [])
        self.assertEqual(self.backend.albums_created(), [])
        self.assertFalse([c for c in self.backend.calls if c[1].endswith("/children")])
        self.assertIn("1 partner asset(s) ignored", self.output)

        self.backend.calls.clear()
        self.assertEqual(self.run_sync(), immich_sync.EXIT_OK)
        self.assertEqual(self.backend.amazon_writes(), [])

    def test_partner_asset_is_synced_through_an_album(self):
        self.add_library([aid(1)])
        self.backend.add_album("Shared", [aid(2)], ownerId=PARTNER)
        self.assertEqual(self.run_sync(IMMICH_ALBUMS="Shared"), immich_sync.EXIT_OK, self.output)
        self.assertEqual(set(self.state()["synced"]), {aid(1), aid(2)})

    def test_target_album_is_optional_but_used_when_set(self):
        self.add_library([aid(1), aid(2)])
        self.assertEqual(self.run_sync(AP_ALBUM_NAME="Backup"), immich_sync.EXIT_OK)
        state = self.state()
        self.assertEqual(self.backend.album_children[state["album_node_id"]], set(state["synced"].values()))

    def test_deletes_when_listing_is_verified_complete(self):
        assets = self.add_library([aid(i) for i in range(1, 7)])
        self.run_sync()
        node = self.state()["synced"][aid(1)]
        self.backend.library.remove(assets[0])
        self.assertEqual(self.run_sync(), immich_sync.EXIT_OK, self.output)
        self.assertNotIn(aid(1), self.state()["synced"])
        self.assertEqual(self.backend.trashed, {node})

    def test_statistics_mismatch_blocks_deletions(self):
        assets = self.add_library([aid(i) for i in range(1, 7)])
        self.run_sync()
        self.backend.library.remove(assets[0])
        self.backend.stats_delta = 1  # Immich knows of one more asset than the search returned
        self.assertEqual(self.run_sync(), immich_sync.EXIT_DELETE_BLOCKED)
        self.assertIn("statistics", self.output)
        self.assertIn(aid(1), self.state()["synced"])
        self.assertEqual(self.backend.trashed, set())

    def test_failed_statistics_blocks_deletions(self):
        assets = self.add_library([aid(i) for i in range(1, 7)])
        self.run_sync()
        self.backend.library.remove(assets[0])
        self.backend.fail_next = [(lambda m, u: "assets/statistics" in u, 500, None)]
        self.assertNotEqual(self.run_sync(MAX_DELETE_FRACTION="1"), immich_sync.EXIT_OK)
        self.assertEqual(self.backend.trashed, set())
        self.assertIn(aid(1), self.state()["synced"])

    def test_empty_library_never_mass_deletes(self):
        self.add_library([aid(i) for i in range(1, 11)])
        self.run_sync()
        self.backend.library = []  # statistics agree (0 == 0), only the brake protects
        self.assertEqual(self.run_sync(), immich_sync.EXIT_DELETE_BLOCKED)
        self.assertEqual(len(self.state()["synced"]), 10)
        self.assertEqual(self.backend.trashed, set())

    def test_library_paging(self):
        ids = [aid(i) for i in range(1, 8)]
        self.add_library(ids)
        self.backend.page_size = 3
        self.assertEqual(self.run_sync(), immich_sync.EXIT_OK, self.output)
        self.assertEqual(set(self.state()["synced"]), set(ids))

    def test_users_me_failure_stops_before_amazon(self):
        self.add_library([aid(1)])
        self.backend.fail_next = [(lambda m, u: u.endswith("/users/me"), 403, None)]
        self.assertEqual(self.run_sync(), immich_sync.EXIT_ERROR)
        self.assertIn("user.read", self.output)
        self.assertEqual(self.backend.amazon_writes(), [])

    def test_excluded_tags_in_library(self):
        from test_features import TAG_PRIVATE
        self.add_library([aid(1), aid(2)])
        self.backend.asset_tags = {aid(1): {TAG_PRIVATE}}
        self.assertEqual(self.run_sync(EXCLUDED_TAGS="Private"), immich_sync.EXIT_OK, self.output)
        self.assertEqual(set(self.state()["synced"]), {aid(2)})

    def test_config(self):
        self.assertEqual(self.run_sync(IMMICH_LIBRARY="false"), immich_sync.EXIT_ERROR)
        self.assertIn("IMMICH_ALBUMS", self.output)
        self.assertEqual(self.run_sync(IMMICH_ALBUMS=" , "), immich_sync.EXIT_ERROR)
        self.assertEqual(self.run_sync(MIRROR_ALBUMS="true"), immich_sync.EXIT_ERROR)
        self.assertIn("MIRROR_ALBUMS needs IMMICH_ALBUMS", self.output)


# Mirrored albums


class TestMirrorAlbums(GeneralTestCase):
    def setUp(self):
        super().setUp()
        del self.env["AP_ALBUM_NAME"]
        self.env.update(IMMICH_ALBUMS="*", MIRROR_ALBUMS="true")
        self.a_ids = [aid(i) for i in range(1, 6)]
        self.b_ids = [aid(i) for i in range(3, 9)]
        self.album_a = self.backend.add_album("Family", self.a_ids)
        self.album_b = self.backend.add_album("Trip", self.b_ids)

    def mirror(self, immich_album):
        entry = self.state()["mirror_albums"][immich_album]
        return entry, self.backend.album_children[entry["node_id"]]

    def nodes_of(self, ids):
        synced = self.state()["synced"]
        return {synced[a] for a in ids}

    def test_one_album_per_immich_album_then_idempotent(self):
        self.assertEqual(self.run_sync(), immich_sync.EXIT_OK, self.output)
        self.assertEqual(sorted(self.backend.albums_created()), ["Family", "Trip"])
        for album, ids in ((self.album_a, self.a_ids), (self.album_b, self.b_ids)):
            entry, children = self.mirror(album)
            self.assertEqual(children, self.nodes_of(ids))
            self.assertEqual(set(entry["members"]), children)
        self.backend.calls.clear()
        self.assertEqual(self.run_sync(), immich_sync.EXIT_OK)
        self.assertEqual(self.backend.amazon_writes(), [])

    def test_prefix(self):
        self.assertEqual(self.run_sync(MIRROR_ALBUM_PREFIX="Immich - "), immich_sync.EXIT_OK)
        self.assertEqual(sorted(self.backend.albums_created()), ["Immich - Family", "Immich - Trip"])

    def test_membership_follows_immich_without_trashing(self):
        self.run_sync()
        moved = self.a_ids[-1]  # also in Trip, so it stays backed up
        node = self.state()["synced"][moved]
        self.backend.albums[self.album_a]["assets"].pop()
        self.assertEqual(self.run_sync(), immich_sync.EXIT_OK, self.output)
        entry, children = self.mirror(self.album_a)
        self.assertNotIn(node, children)
        self.assertNotIn(node, entry["members"])
        self.assertIn(node, self.mirror(self.album_b)[1])
        self.assertEqual(self.backend.trashed, set())

    def test_never_touches_an_album_it_did_not_create(self):
        self.backend.nodes["mine"] = {"id": "mine", "name": "Family", "kind": "VISUAL_COLLECTION",
                                      "status": "AVAILABLE"}
        self.backend.album_children["mine"] = {"user-photo"}
        self.assertEqual(self.run_sync(), immich_sync.EXIT_OK)
        self.assertNotEqual(self.state()["mirror_albums"][self.album_a]["node_id"], "mine")
        self.assertEqual(self.backend.album_children["mine"], {"user-photo"})
        self.assertFalse([u for m, u in self.backend.amazon_writes() if "/mine" in u])

    def test_only_removes_members_it_added(self):
        self.run_sync()
        entry, children = self.mirror(self.album_a)
        children.add("user-added")  # the user added a photo to the mirrored album by hand
        self.assertEqual(self.run_sync(), immich_sync.EXIT_OK)
        self.assertIn("user-added", self.mirror(self.album_a)[1])

    def test_rename_follows_immich(self):
        self.run_sync()
        node_id = self.state()["mirror_albums"][self.album_a]["node_id"]
        self.backend.albums[self.album_a]["name"] = "Family 2026"
        self.backend.calls.clear()
        self.assertEqual(self.run_sync(), immich_sync.EXIT_OK, self.output)
        self.assertEqual(self.backend.nodes[node_id]["name"], "Family 2026")
        self.assertEqual(self.state()["mirror_albums"][self.album_a]["name"], "Family 2026")
        self.assertEqual(self.backend.albums_created(), [])
        self.assertEqual([b for _, b in self.backend.node_patches()], [{
            "name": "Family 2026", "resourceVersion": "V2", "ContentType": "JSON"}])

    def test_name_changed_on_amazon_is_kept(self):
        self.run_sync()
        node_id = self.state()["mirror_albums"][self.album_a]["node_id"]
        self.backend.nodes[node_id]["name"] = "Our family"
        self.backend.albums[self.album_a]["name"] = "Family 2026"
        self.assertEqual(self.run_sync(), immich_sync.EXIT_OK)
        self.assertEqual(self.backend.nodes[node_id]["name"], "Our family")
        self.assertEqual(self.backend.node_patches(), [])

    def test_incomplete_album_blocks_member_removal(self):
        self.run_sync(SYNC_MODE="accumulate")
        _, before = self.mirror(self.album_a)
        before = set(before)
        self.backend.albums[self.album_a]["assets"].pop(0)
        self.backend.albums[self.album_a]["count"] = 5
        self.assertEqual(self.run_sync(SYNC_MODE="accumulate"), immich_sync.EXIT_DELETE_BLOCKED)
        self.assertEqual(self.mirror(self.album_a)[1], before)

    def test_member_removal_has_a_brake(self):
        self.run_sync(SYNC_MODE="accumulate")
        del self.backend.albums[self.album_a]["assets"][:]  # all 5: the fraction always applies
        self.assertEqual(self.run_sync(SYNC_MODE="accumulate"), immich_sync.EXIT_DELETE_BLOCKED)
        self.assertIn("deletion brake", self.output)
        self.assertEqual(len(self.mirror(self.album_a)[1]), 5)

    def test_album_leaving_the_sources_is_left_alone(self):
        self.run_sync(IMMICH_ALBUMS="Family,Trip")
        _, trip_before = self.mirror(self.album_b)
        trip_before = set(trip_before)
        self.backend.calls.clear()
        self.assertEqual(self.run_sync(IMMICH_ALBUMS="Family", SYNC_MODE="accumulate"), immich_sync.EXIT_OK)
        self.assertEqual(self.mirror(self.album_b)[1], trip_before)
        self.assertIn("not in this run's sources", self.output)

    def test_deleted_mirror_album_is_recreated(self):
        self.run_sync()
        old = self.state()["mirror_albums"][self.album_a]["node_id"]
        self.backend.nodes[old]["status"] = "TRASH"
        self.assertEqual(self.run_sync(), immich_sync.EXIT_OK)
        entry, children = self.mirror(self.album_a)
        self.assertNotEqual(entry["node_id"], old)
        self.assertEqual(children, self.nodes_of(self.a_ids))

    def test_target_album_never_adopts_a_mirror_by_name(self):
        self.run_sync()
        mirror_id = self.state()["mirror_albums"][self.album_a]["node_id"]
        self.assertEqual(self.run_sync(AP_ALBUM_NAME="Family"), immich_sync.EXIT_OK)
        self.assertNotEqual(self.state()["album_node_id"], mirror_id)

    def test_deleted_asset_leaves_mirror_album_and_is_trashed(self):
        self.backend.albums[self.album_b]["assets"] = self.backend.albums[self.album_b]["assets"][2:]
        self.run_sync()  # a_ids[:2] only in Family
        gone = self.a_ids[0]
        node = self.state()["synced"][gone]
        self.backend.albums[self.album_a]["assets"].pop(0)
        self.assertEqual(self.run_sync(MAX_DELETE_FRACTION="0.5"), immich_sync.EXIT_OK, self.output)
        self.assertNotIn(node, self.mirror(self.album_a)[1])
        self.assertEqual(self.backend.trashed, {node})

    def test_dry_run_writes_nothing(self):
        self.assertEqual(self.run_sync(DRY_RUN="true"), immich_sync.EXIT_OK)
        self.assertEqual(self.backend.amazon_writes(), [])
        self.assertIn("Would create mirrored album 'Family'", self.output)


# Destination folder


class TestParentFolder(GeneralTestCase):
    def test_creates_folder_and_uploads_into_it(self):
        self.backend.add_album("Echo", [aid(1), aid(2)])
        self.assertEqual(self.run_sync(AP_PARENT_FOLDER="Immich Backup"), immich_sync.EXIT_OK, self.output)
        folder = self.state()["parent_folder"]
        self.assertEqual(folder["name"], "Immich Backup")
        self.assertEqual(self.backend.nodes[folder["id"]]["parents"], ["root"])
        self.assertEqual([u["parents"] for u in self.backend.uploads()], [[folder["id"]]] * 2)
        self.assertEqual(self.backend.folder_queries, ["kind:FOLDER AND parents:root AND name:Immich\\ Backup"])

        # the stored id is re-read, not searched again (search may lag behind the create)
        self.backend.add_album("More", [aid(3)])
        self.backend.folder_queries.clear()
        self.assertEqual(self.run_sync(AP_PARENT_FOLDER="Immich Backup", IMMICH_ALBUMS="Echo,More"),
                         immich_sync.EXIT_OK)
        self.assertEqual(self.backend.folder_queries, [])
        folders = [n for n in self.backend.nodes.values() if n["kind"] == "FOLDER" and not n.get("isRoot")]
        self.assertEqual(len(folders), 1)

    def test_existing_folder_is_used(self):
        self.backend.nodes["f1"] = {"id": "f1", "name": "Photos", "kind": "FOLDER",
                                    "status": "AVAILABLE", "parents": ["root"]}
        self.backend.add_album("Echo", [aid(1)])
        self.assertEqual(self.run_sync(AP_PARENT_FOLDER="Photos"), immich_sync.EXIT_OK)
        self.assertEqual(self.backend.uploads()[0]["parents"], ["f1"])

    def test_several_same_name_folders_refuse(self):
        for fid in ("f1", "f2"):
            self.backend.nodes[fid] = {"id": fid, "name": "Photos", "kind": "FOLDER",
                                       "status": "AVAILABLE", "parents": ["root"]}
        self.backend.add_album("Echo", [aid(1)])
        self.assertEqual(self.run_sync(AP_PARENT_FOLDER="Photos"), immich_sync.EXIT_ERROR)
        self.assertIn("2 folders named 'Photos'", self.output)
        self.assertEqual(self.backend.uploads(), [])

    def test_trashed_folder_is_replaced(self):
        self.backend.add_album("Echo", [aid(1)])
        self.run_sync(AP_PARENT_FOLDER="Photos")
        old = self.state()["parent_folder"]["id"]
        self.backend.nodes[old]["status"] = "TRASH"
        self.backend.add_album("More", [aid(2)])
        self.assertEqual(self.run_sync(AP_PARENT_FOLDER="Photos", IMMICH_ALBUMS="Echo,More"), immich_sync.EXIT_OK)
        new = self.state()["parent_folder"]["id"]
        self.assertNotEqual(new, old)
        self.assertEqual(self.backend.uploads()[-1]["parents"], [new])

    def test_conflict_lookup_uses_the_folder_and_md5_adoption_still_works(self):
        self.backend.nodes["f1"] = {"id": "f1", "name": "Photos", "kind": "FOLDER",
                                    "status": "AVAILABLE", "parents": ["root"]}
        self.backend.add_album("Echo", [aid(1)])
        name = Backend.make_asset(aid(1))["originalFileName"]
        md5 = hashlib.md5(f"content-of-{aid(1)}".encode()).hexdigest()
        self.backend.nodes["exist"] = {"id": "exist", "kind": "FILE", "status": "AVAILABLE",
                                       "contentProperties": {"md5": md5}}
        self.backend.upload_conflict[name] = "exist"
        self.assertEqual(self.run_sync(AP_PARENT_FOLDER="Photos"), immich_sync.EXIT_OK)
        self.assertEqual(self.state()["synced"][aid(1)], "exist")
        self.assertIn(f"kind:FILE AND parents:f1 AND name:{name}", self.backend.file_queries)

    def test_dry_run_does_not_create_the_folder(self):
        self.backend.add_album("Echo", [aid(1)])
        self.assertEqual(self.run_sync(AP_PARENT_FOLDER="Photos", DRY_RUN="true"), immich_sync.EXIT_OK)
        self.assertEqual(self.backend.amazon_writes(), [])
        self.assertIn("Would create folder 'Photos'", self.output)

    def test_bad_names(self):
        for value in ("a/b", "..", "x\\y"):
            with self.subTest(value=value):
                self.assertEqual(self.run_sync(AP_PARENT_FOLDER=value), immich_sync.EXIT_ERROR)


# Favorites


class TestFavorites(GeneralTestCase):
    def setUp(self):
        super().setUp()
        self.album = self.backend.add_album("Echo", [aid(1), aid(2), aid(3)], isFavorite=False)
        self.assets = {a["id"]: a for a in self.backend.albums[self.album]["assets"]}
        self.assets[aid(1)]["isFavorite"] = True

    def node(self, asset_id):
        return self.backend.nodes[self.state()["synced"][asset_id]]

    def test_off_by_default(self):
        self.assertEqual(self.run_sync(), immich_sync.EXIT_OK)
        self.assertEqual(self.backend.node_patches(), [])

    def test_add_only_stars_and_verifies(self):
        self.assertEqual(self.run_sync(FAVORITES="add_only"), immich_sync.EXIT_OK, self.output)
        node = self.node(aid(1))
        self.assertIs(node["settings"]["favorite"], True)
        self.assertNotIn("settings", self.node(aid(2)))
        self.assertEqual(self.state()["favorites"], {node["id"]: "applied"})
        patch_bodies = [b for _, b in self.backend.node_patches()]
        self.assertEqual(patch_bodies, [{"settings": {"favorite": True}, "resourceVersion": "V2",
                                         "ContentType": "JSON"}])
        # verified by a GET after the PATCH
        idx = max(i for i, c in enumerate(self.backend.calls) if c[0] == "PATCH" and node["id"] in c[1])
        self.assertTrue(any(c[0] == "GET" and c[1].split("?")[0].endswith(f"/nodes/{node['id']}")
                            for c in self.backend.calls[idx + 1:]))
        self.backend.calls.clear()
        self.assertEqual(self.run_sync(FAVORITES="add_only"), immich_sync.EXIT_OK)
        self.assertEqual(self.backend.amazon_writes(), [])

    def test_add_only_never_unstars(self):
        self.run_sync(FAVORITES="add_only")
        self.assets[aid(1)]["isFavorite"] = False
        self.assertEqual(self.run_sync(FAVORITES="add_only"), immich_sync.EXIT_OK)
        self.assertIs(self.node(aid(1))["settings"]["favorite"], True)

    def test_mirror_unstars_only_its_own_stars(self):
        self.run_sync()
        self.node(aid(2))["settings"] = {"favorite": True}  # starred by the user on Amazon
        self.assets[aid(2)]["isFavorite"] = True
        self.assertEqual(self.run_sync(FAVORITES="mirror"), immich_sync.EXIT_OK)
        favs = self.state()["favorites"]
        self.assertEqual(favs[self.node(aid(1))["id"]], "applied")
        self.assertEqual(favs[self.node(aid(2))["id"]], "observed")

        self.assets[aid(1)]["isFavorite"] = False
        self.assets[aid(2)]["isFavorite"] = False
        self.assertEqual(self.run_sync(FAVORITES="mirror"), immich_sync.EXIT_OK)
        self.assertIs(self.node(aid(1))["settings"]["favorite"], False)
        self.assertIs(self.node(aid(2))["settings"]["favorite"], True)  # the user's star survives
        self.assertEqual(self.state()["favorites"], {})

    def test_unknown_amazon_state_is_not_unstarred(self):
        self.run_sync(FAVORITES="mirror")
        self.node(aid(1))["settings"] = {"hidden": False}  # no favorite key: unknown
        self.assets[aid(1)]["isFavorite"] = False
        self.assertEqual(self.run_sync(FAVORITES="mirror"), immich_sync.EXIT_OK)
        self.assertEqual(len(self.backend.node_patches()), 1)  # only the first star
        self.assertIn("unknown", self.output)

    def test_missing_immich_field_is_not_acted_on(self):
        self.run_sync(FAVORITES="mirror")
        del self.assets[aid(1)]["isFavorite"]
        self.assertEqual(self.run_sync(FAVORITES="mirror"), immich_sync.EXIT_OK)
        self.assertIs(self.node(aid(1))["settings"]["favorite"], True)

    def test_unverified_write_is_an_error(self):
        self.backend.ignore_settings = True
        self.assertEqual(self.run_sync(FAVORITES="add_only"), immich_sync.EXIT_ERROR)
        self.assertEqual(self.state()["favorites"], {})
        self.assertIn("could not be verified", self.output)

    def test_bad_value(self):
        self.assertEqual(self.run_sync(FAVORITES="yes"), immich_sync.EXIT_ERROR)


# Live Photos


class TestLivePhotos(GeneralTestCase):
    def setUp(self):
        super().setUp()
        self.video = aid(60_001)
        self.album = self.backend.add_album("Echo", [aid(i) for i in range(1, 7)])
        self.still = self.backend.albums[self.album]["assets"][0]
        self.still["livePhotoVideoId"] = self.video
        self.backend.hidden[self.video] = Backend.make_asset(
            self.video, type="VIDEO", visibility="hidden", originalFileName="IMG_0001.MOV",
            originalMimeType="video/quicktime")

    def test_still_only_by_default(self):
        self.assertEqual(self.run_sync(), immich_sync.EXIT_OK)
        self.assertNotIn("IMG_0001.MOV", [u["name"] for u in self.backend.uploads()])
        self.assertEqual(self.state()["live_pairs"], {})

    def test_original_pair_uploads_both_as_own_nodes(self):
        self.assertEqual(self.run_sync(LIVE_PHOTO_MODE="original_pair"), immich_sync.EXIT_OK, self.output)
        state = self.state()
        pair = state["live_pairs"][self.still["id"]]
        self.assertEqual(pair["video_id"], self.video)
        self.assertEqual(self.backend.nodes[pair["node_id"]]["name"], "IMG_0001.MOV")
        self.assertNotEqual(pair["node_id"], state["synced"][self.still["id"]])
        self.assertNotIn(self.video, state["synced"])
        self.assertNotIn(pair["node_id"], self.backend.album_children[state["album_node_id"]])
        self.backend.calls.clear()
        self.assertEqual(self.run_sync(LIVE_PHOTO_MODE="original_pair"), immich_sync.EXIT_OK)
        self.assertEqual(self.backend.amazon_writes(), [])

    def test_enabling_later_uploads_only_the_video(self):
        self.run_sync()
        still_node = self.state()["synced"][self.still["id"]]
        self.backend.calls.clear()
        self.assertEqual(self.run_sync(LIVE_PHOTO_MODE="original_pair"), immich_sync.EXIT_OK)
        self.assertEqual([u["name"] for u in self.backend.uploads()], ["IMG_0001.MOV"])
        self.assertEqual(self.state()["synced"][self.still["id"]], still_node)

    def test_video_is_trashed_with_its_still(self):
        self.run_sync(LIVE_PHOTO_MODE="original_pair")
        state = self.state()
        still_node = state["synced"][self.still["id"]]
        video_node = state["live_pairs"][self.still["id"]]["node_id"]
        self.backend.albums[self.album]["assets"].pop(0)
        self.assertEqual(self.run_sync(), immich_sync.EXIT_OK, self.output)  # even in still_only
        self.assertEqual(self.backend.trashed, {still_node, video_node})
        self.assertEqual(self.state()["live_pairs"], {})

    def test_still_waits_when_its_video_cannot_be_trashed(self):
        self.run_sync(LIVE_PHOTO_MODE="original_pair")
        video_node = self.state()["live_pairs"][self.still["id"]]["node_id"]
        self.backend.trash_rejects.add(video_node)
        self.backend.albums[self.album]["assets"].pop(0)
        self.assertEqual(self.run_sync(), immich_sync.EXIT_ERROR)
        self.assertIn(self.still["id"], self.state()["synced"])
        self.assertIn(self.still["id"], self.state()["live_pairs"])
        self.assertEqual(self.backend.trashed, set())

    def test_adopted_video_is_never_trashed(self):
        md5 = hashlib.md5(f"content-of-{self.video}".encode()).hexdigest()
        self.backend.nodes["phone"] = {"id": "phone", "kind": "FILE", "status": "AVAILABLE",
                                       "contentProperties": {"md5": md5}}
        self.backend.upload_conflict["IMG_0001.MOV"] = "phone"
        self.run_sync(LIVE_PHOTO_MODE="original_pair")
        self.assertEqual(self.state()["live_pairs"][self.still["id"]]["node_id"], "phone")
        self.backend.albums[self.album]["assets"].pop(0)
        self.assertEqual(self.run_sync(), immich_sync.EXIT_OK)
        self.assertNotIn("phone", self.backend.trashed)
        self.assertNotIn("phone", self.state()["adopted_nodes"])

    def test_missing_video_is_reported_not_fatal(self):
        del self.backend.hidden[self.video]
        self.assertEqual(self.run_sync(LIVE_PHOTO_MODE="original_pair"), immich_sync.EXIT_OK)
        self.assertIn(self.still["id"], self.state()["synced"])
        self.assertIn("pair incomplete", self.output)

    def test_bad_value(self):
        self.assertEqual(self.run_sync(LIVE_PHOTO_MODE="both"), immich_sync.EXIT_ERROR)


# Bandwidth cap and video budget


class TestBandwidthCap(GeneralTestCase):
    def test_rate_limiter_math(self):
        clock = [100.0]
        sleeps = []

        def sleep(seconds):
            sleeps.append(seconds)
            clock[0] += seconds

        limiter = immich_sync._RateLimiter(1000)
        with patch("immich_sync.time.monotonic", lambda: clock[0]), patch("immich_sync.time.sleep", sleep):
            limiter.consume(500)
            limiter.consume(1500)
            clock[0] += 10  # idle time is not banked as a burst
            limiter.consume(1000)
        self.assertEqual(sleeps, [0.5, 1.5, 1.0])

    def test_upload_stream_is_throttled(self):
        self.addCleanup(setattr, immich_sync, "_UPLOAD_LIMITER", None)
        self.backend.add_album("Echo", [aid(1)])
        self.assertEqual(self.run_sync(MAX_UPLOAD_KBPS="1"), immich_sync.EXIT_OK)
        body = next(d for m, u, d in self.backend.calls if m == "POST" and u.startswith(CONTENT))
        self.assertAlmostEqual(sum(self.sleeps), len(body) / 1024, places=1)

    def test_unlimited_by_default(self):
        self.backend.add_album("Echo", [aid(1)])
        self.run_sync()
        self.assertEqual(self.sleeps, [])


class TestVideoBudget(GeneralTestCase):
    def setUp(self):
        super().setUp()
        album = self.backend.add_album("Echo", [aid(1)])
        self.backend.albums[album]["assets"].append(
            Backend.make_asset(aid(2), type="VIDEO", originalFileName="clip.mp4"))
        self.env["SYNC_TYPES"] = "IMAGE,VIDEO"  # fake usage: 2 GB of video

    def test_videos_held_at_budget_photos_continue(self):
        self.assertEqual(self.run_sync(VIDEO_USAGE_LIMIT_GB="2"), immich_sync.EXIT_OK)
        self.assertEqual(set(self.state()["synced"]), {aid(1)})
        self.assertIn("Deferred: 1", self.output)
        self.assertIn("Video budget reached", self.output)

    def test_videos_uploaded_below_budget(self):
        self.assertEqual(self.run_sync(VIDEO_USAGE_LIMIT_GB="3"), immich_sync.EXIT_OK)
        self.assertEqual(set(self.state()["synced"]), {aid(1), aid(2)})

    def test_billable_bytes_are_preferred(self):
        self.backend.usage["video"]["billable"] = {"bytes": 0, "count": 0}
        self.assertEqual(self.run_sync(VIDEO_USAGE_LIMIT_GB="1"), immich_sync.EXIT_OK)
        self.assertIn(aid(2), self.state()["synced"])

    def test_unknown_usage_holds_videos(self):
        self.backend.fail_next = [(lambda m, u: "account/usage" in u, 500, None)]
        self.assertEqual(self.run_sync(VIDEO_USAGE_LIMIT_GB="100", AMAZON_MAX_RETRIES="0"), immich_sync.EXIT_OK)
        self.assertEqual(set(self.state()["synced"]), {aid(1)})
        self.assertIn("holding new video uploads", self.output)

    def test_usage_is_not_read_without_a_budget(self):
        self.backend.usage = None  # would break if read for the budget
        self.backend.fail_next = [(lambda m, u: "account/usage" in u, 404, None)]
        self.assertEqual(self.run_sync(), immich_sync.EXIT_OK)
        usage_reads = [u for _, u, _ in self.backend.calls if "account/usage" in u]
        self.assertEqual(len(usage_reads), 1)  # only the end-of-run log line

    def test_live_photo_video_is_held_but_still_uploaded(self):
        still = self.backend.albums[next(iter(self.backend.albums))]["assets"][0]
        still["livePhotoVideoId"] = aid(60_002)
        self.backend.hidden[aid(60_002)] = Backend.make_asset(aid(60_002), type="VIDEO", visibility="hidden")
        self.assertEqual(self.run_sync(VIDEO_USAGE_LIMIT_GB="1", LIVE_PHOTO_MODE="original_pair"),
                         immich_sync.EXIT_OK)
        self.assertIn(aid(1), self.state()["synced"])
        self.assertEqual(self.state()["live_pairs"], {})

    def test_bad_value(self):
        self.assertEqual(self.run_sync(VIDEO_USAGE_LIMIT_GB="0"), immich_sync.EXIT_ERROR)


# Parallel uploads


class TestParallelUploads(GeneralTestCase):
    def test_parallel_uploads_keep_state_consistent(self):
        ids = [aid(i) for i in range(1, 41)]
        self.backend.add_album("Echo", ids)
        self.assertEqual(self.run_sync(UPLOAD_WORKERS="4"), immich_sync.EXIT_OK, self.output)
        state = self.state()
        self.assertEqual(set(state["synced"]), set(ids))
        self.assertEqual(len(set(state["synced"].values())), 40)
        self.assertEqual(self.backend.album_children[state["album_node_id"]], set(state["synced"].values()))
        self.assertEqual(state["pending_album_add"], [])
        uploads = [c for c in self.backend.calls if c[0] == "POST" and c[1].startswith(CONTENT)]
        self.assertEqual(len(uploads), 40)

    def test_auth_error_stops_and_keeps_finished_uploads(self):
        ids = [aid(i) for i in range(1, 21)]
        self.backend.add_album("Echo", ids)
        count = [0]
        original = self.backend.upload

        def upload(body):
            count[0] += 1
            if count[0] == 5:
                raise HTTPError("u", 401, "expired", {}, io.BytesIO(b"{}"))
            return original(body)

        self.backend.upload = upload
        self.assertEqual(self.run_sync(UPLOAD_WORKERS="3"), immich_sync.EXIT_AUTH)
        state = self.state()
        self.assertGreaterEqual(len(state["synced"]), 4)
        self.assertLess(len(state["synced"]), 20)
        for node in state["synced"].values():
            self.assertIn(node, self.backend.nodes)

    def test_failures_and_skips_are_counted(self):
        self.backend.add_album("Echo", [aid(1), aid(2)])
        self.backend.fail_next = [(lambda m, u: m == "POST" and u.startswith(CONTENT), 500, None)]
        self.assertEqual(self.run_sync(UPLOAD_WORKERS="2"), immich_sync.EXIT_ERROR)
        self.assertEqual(len(self.state()["synced"]), 1)
        self.assertIn("Errors: 1", self.output)

    def test_bad_values(self):
        for value in ("0", "9", "x"):
            with self.subTest(value=value):
                self.assertEqual(self.run_sync(UPLOAD_WORKERS=value), immich_sync.EXIT_ERROR)


# State migration


class TestStateV4(GeneralTestCase):
    def test_v3_state_is_migrated_in_place_without_reupload(self):
        self.backend.nodes["n1"] = {"id": "n1", "kind": "FILE", "status": "AVAILABLE"}
        self.backend.nodes["alb"] = {"id": "alb", "name": "Echo Show", "kind": "VISUAL_COLLECTION",
                                     "status": "AVAILABLE"}
        self.backend.album_children["alb"] = {"n1"}
        self.backend.add_album("Echo", [aid(1)])
        self.write_state({"version": 3, "album_node_id": "alb", "synced": {aid(1): "n1"},
                          "pending_album_add": [], "adopted_nodes": [],
                          "first_added": {aid(1): "2026-01-01T00:00:00+00:00"},
                          "last_seen": {aid(1): "2026-01-01T00:00:00+00:00"}})
        self.assertEqual(self.run_sync(), immich_sync.EXIT_OK, self.output)
        state = self.state()
        self.assertEqual(state["version"], 4)
        self.assertEqual(state["synced"], {aid(1): "n1"})
        self.assertEqual(state["first_added"][aid(1)], "2026-01-01T00:00:00+00:00")
        for key, empty in (("parent_folder", None), ("mirror_albums", {}), ("favorites", {}), ("live_pairs", {})):
            self.assertEqual(state[key], empty)
        self.assertEqual(self.backend.uploads(), [])
        self.assertEqual(self.backend.amazon_writes(), [])
        self.assertIn("Migrating state v3", self.output)

    def test_v4_fields_survive_a_round_trip(self):
        self.backend.add_album("Echo", [aid(1)])
        data = immich_sync._empty_state()
        data.update(parent_folder={"name": "P", "id": "f"},
                    mirror_albums={aid(9): {"node_id": "m", "name": "X", "members": ["a"]}},
                    favorites={"a": "applied", "b": "bogus"},
                    live_pairs={aid(1): {"video_id": aid(2), "node_id": "v"}})
        self.write_state(data)
        with patch("immich_sync.STATE_FILE", self.state_dir / "state.json"):
            state = immich_sync.load_state()
        self.assertEqual(state["parent_folder"], {"name": "P", "id": "f"})
        self.assertEqual(state["mirror_albums"][aid(9)]["members"], ["a"])
        self.assertEqual(state["favorites"], {"a": "applied"})
        self.assertEqual(state["live_pairs"][aid(1)]["node_id"], "v")

    def test_newer_state_is_refused(self):
        self.backend.add_album("Echo", [aid(1)])
        self.write_state({"version": 5, "synced": {}})
        self.assertEqual(self.run_sync(), immich_sync.EXIT_ERROR)
        self.assertIn("newer", self.output)


if __name__ == "__main__":
    unittest.main()


class TestStatusFileAfterMerge(SyncTestCase):
    """status.json (dashboard) must reflect the totals of the parallel upload loop."""

    def test_summary_and_progress_with_workers(self):
        ids = [aid(i) for i in range(1, 7)]
        self.backend.add_album("Echo", ids)
        for workers in ("1", "3"):
            with self.subTest(workers=workers):
                (self.state_dir / "state.json").unlink(missing_ok=True)
                self.assertEqual(self.run_sync(UPLOAD_WORKERS=workers), immich_sync.EXIT_OK)
                status = json.loads((self.state_dir / "status.json").read_text())
                self.assertEqual(status["state"], "finished")
                self.assertEqual(status["exit_code"], 0)
                self.assertEqual(status["summary"]["uploaded"], 6)
                self.assertEqual(status["summary"]["tracked"], 6)
                self.assertEqual(status["summary"]["deferred"], 0)
