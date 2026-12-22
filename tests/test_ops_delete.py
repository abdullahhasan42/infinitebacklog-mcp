"""delete_item: what it reads, what it backs up, what it removes, and how each kind comes back."""
from __future__ import annotations

import json
import unittest
from unittest.mock import patch

from fakes import FakeTransport, signed_in_client, use_temp_config

from infinitebacklog_mcp import backup, registry
from infinitebacklog_mcp.approval import Settings, save_settings
from infinitebacklog_mcp.ops import delete  # noqa: F401  (registers delete_item)
from infinitebacklog_mcp.ops.common import game_line
from infinitebacklog_mcp.registry import OpError
from infinitebacklog_mcp.store import FileLock
from infinitebacklog_mcp.transport import Response

GAME = {"id": 3, "name": "Hades", "slug": "hades--1"}
SHORT = {**game_line(GAME), "id": 3}
COZY = {"id": 1, "name": "Cozy", "color": "#111111", "description": "d"}
GONE = {"id": 2, "name": "Gone", "color": "#222222", "description": ""}
ENTRY = {"game_id": 30, "completion": "notStarted", "game": {"id": 30, "name": "Extra"}}
COPY = {
    "id": 11, "user_id": 7, "game_id": 3, "platform_id": 6, "status": "playing", "completion": "notStarted",
    "physical": False, "tags": [COZY, GONE], "additions": [ENTRY], "gameplay_stats_id": 50,
    "created_at": "a", "updated_at": "b", "site_extra": 1,
}
SESSION = {
    "id": 70, "user_id": 7, "user_collection_playthrough_id": 60, "date": "2026-01-02", "duration": 90,
    "status": "playing", "content": "fun", "post_feed": True, "created_at": "a", "site_extra": 1,
}
PLAYTHROUGH = {
    "id": 60, "user_id": 7, "name": "Main", "type": "firstPlaythrough", "collection_games": [11],
    "sessions": [SESSION], "site_extra": 1,
}
CHILD = {"id": 81, "name": "Sub", "type": "keyValue", "data": [], "parent_id": 80, "site_extra": 1}
ROWS = [{"order": 1, "name": "a", "value": "1"}, {"order": 2, "name": "b", "value": "2"}]
CATEGORY = {
    "id": 80, "name": "Builds", "type": "keyValue", "data": ROWS, "parent_id": None, "children": [CHILD],
    "site_extra": 1,
}
STATS = {"id": 50, "collection_games": [11], "categories": [CATEGORY]}
RATING = {"id": 90, "user_id": 7, "score": 9, "gameplay": 8, "story": None, "visual": None, "sound": None,
          "accessibility": None}
REVIEW = {"id": 91, "user_id": 7, "published": True, "title": "Great game", "content": "<p>Good &amp; long</p>",
          "score": 9, "platform_id": 6, "language": "en", "completion": "beaten", "acquisition": "purchase"}
WISH = {"id": 92, "game": GAME, "notes": "soon", "preorder": True, "favourite": False}
LIST = {"id": 5, "title": "Top", "description": "<p>d</p>", "published": True, "ranked": True, "type": "personal",
        "games": [{"id": 3, "name": "Hades", "slug": "hades--1"}], "user": {"id": 7}, "total_games": 1}

SLUG = "/games/slug/hades--1"
COPIES = "/user_collections"
SAVE = "/user_collections/bulk"
PTS = "/user_collections/11/playthroughs"
RECORDS = "/user_collection_gameplay_stats/50"
CATEGORIES = f"{RECORDS}/categories"
REVIEW_PATH = "/users/tester/reviews/hades--1"
TAGS = "/user_collection_tags"
WISHES = "/user_wishlists"

ARGS = {
    "copy": {"slug": "hades--1", "collection_id": 11},
    "content": {"slug": "hades--1", "name": "Extra"},
    "rating": {"slug": "hades--1"},
    "review": {"slug": "hades--1"},
    "play_record_row": {"slug": "hades--1", "name": "Builds", "row": 1},
    "play_record_category": {"slug": "hades--1", "name": "Builds"},
    "playthrough": {"slug": "hades--1", "item_id": 60},
    "session": {"slug": "hades--1", "item_id": 70},
    "tag": {"name": "cozy"},
    "wishlist": {"slug": "hades--1"},
    "list": {"item_id": 5},
}
COPY_LOOKUPS = [("GET", SLUG), ("GET", COPIES)]
LOOKUPS = {
    "copy": [*COPY_LOOKUPS, ("GET", "/startup"), ("GET", PTS), ("GET", RECORDS)],
    "content": [*COPY_LOOKUPS, ("GET", "/startup")],
    "rating": [("GET", SLUG), ("GET", "/ratings"), ("GET", REVIEW_PATH)],
    "review": [("GET", SLUG), ("GET", REVIEW_PATH)],
    "play_record_row": [*COPY_LOOKUPS, ("GET", RECORDS)],
    "play_record_category": [*COPY_LOOKUPS, ("GET", RECORDS)],
    "playthrough": [*COPY_LOOKUPS, ("GET", PTS)],
    "session": [*COPY_LOOKUPS, ("GET", PTS)],
    "tag": [("GET", TAGS)],
    "wishlist": [("GET", SLUG), ("GET", WISHES)],
    "list": [("GET", "/lists/5")],
}
REMOVALS = {
    "copy": ("DELETE", "/user_collections/11"),
    "content": ("POST", SAVE),
    "rating": ("DELETE", "/ratings/90"),
    "review": ("DELETE", "/reviews/91"),
    "play_record_row": ("PUT", f"{CATEGORIES}/80"),
    "play_record_category": ("DELETE", f"{CATEGORIES}/80"),
    "playthrough": ("DELETE", "/user_collection_playthroughs/60"),
    "session": ("DELETE", "/user_collection_playthroughs/60/sessions/70"),
    "tag": ("DELETE", f"{TAGS}/1"),
    "wishlist": ("DELETE", "/user_wishlists/game/3"),
    "list": ("DELETE", "/lists/5"),
}


class Case(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.folder = use_temp_config(self)
        self.fresh()

    def fresh(self, kind=None, **stored):
        """A site that holds one of everything. stored replaces what a lookup answers.
        A rating can only go when no review uses it."""
        if kind == "rating":
            stored[REVIEW_PATH] = None
        self.net = FakeTransport()
        self.client = signed_in_client(self.net)
        self.asked = []
        self.client.approver = self.agree
        replies = {
            SLUG: [GAME], COPIES: [COPY], "/startup": {"platforms": [{"id": 6, "name": "Windows PC"}]},
            PTS: [PLAYTHROUGH, {"name": "unsaved", "sessions": []}], RECORDS: STATS, "/ratings": RATING,
            REVIEW_PATH: REVIEW, TAGS: [COZY], WISHES: [WISH], "/lists/5": LIST,
        }
        for path, reply in replies.items():
            self.net.on("GET", path, stored.get(path, reply))
        for method, path in REMOVALS.values():
            self.net.on(method, path, lambda call: call.body)

    def answer(self, method, path, reply=None, **options):
        self.net._routes.pop((method, path), None)
        self.net.on(method, path, reply, **options)

    async def agree(self, request):
        self.asked.append(request)

    async def refuse(self, request):
        raise OpError("not_approved", "no", failure="input")

    async def delete(self, kind, **arguments):
        arguments = arguments or ARGS[kind]
        return await registry.get("delete_item").run(self.client, {"kind": kind, **arguments})

    async def refused(self, kind, **arguments):
        with self.assertRaises(OpError) as caught:
            await self.delete(kind, **arguments)
        return caught.exception

    def sent(self):
        return [(c.method, c.path) for c in self.net.calls]

    def writes(self):
        return [(c.method, c.path, c.body) for c in self.net.calls if c.method != "GET"]

    def assert_locked(self):
        """Another process could not write now."""
        with self.assertRaises(OpError), FileLock(self.folder / "write.lock", 0):
            pass

    def files(self):
        return sorted(self.folder.glob("backups/*/*.json"))

    def stored(self, reply):
        found = json.loads(self.files()[0].read_text(encoding="utf-8"))
        self.assertEqual((found["id"], found["user_id"], found["restored"]), (reply["backup"], 7, None))
        self.assertEqual(reply["restore"], f"ibl restore {found['id']}")
        return found["kind"], found["data"]


class EveryKindTests(Case):
    async def test_the_item_is_read_twice_then_removed(self):
        for kind in ARGS:
            with self.subTest(kind):
                self.fresh(kind)
                reply = await self.delete(kind)
                again = [c for c in LOOKUPS[kind] if c != ("GET", "/startup")]
                self.assertEqual(self.sent(), [*LOOKUPS[kind], *again, REMOVALS[kind]])
                self.assertEqual([r.risk for r in self.asked], ["delete"])
                self.assertEqual(self.asked[0].preview["backup"], "yes, so it can be restored")
                self.assertEqual(backup.load(reply["backup"]).kind, kind)

    async def test_the_same_call_gives_the_same_question(self):
        for kind in ARGS:
            with self.subTest(kind):
                self.fresh(kind)
                self.client.approver = self.refuse
                for _ in range(2):
                    with patch.object(self.client, "approve", wraps=self.client.approve) as approve:
                        await self.refused(kind)
                        self.asked.append(approve.call_args.args)
                self.assertEqual(self.asked[0], self.asked[1])

    async def test_a_refusal_writes_nothing(self):
        for kind in ARGS:
            with self.subTest(kind):
                self.fresh(kind)
                self.client.approver = self.refuse
                self.assertEqual((await self.refused(kind)).code, "not_approved")
                self.assertEqual((self.writes(), self.files()), ([], []))

    async def test_a_failed_lookup_raises_and_nothing_is_written(self):
        for kind, lookups in LOOKUPS.items():
            for _, path in lookups:
                with self.subTest(kind=kind, path=path):
                    self.fresh(kind)
                    self.answer("GET", path, {"error": "down"}, status=500)
                    self.assertEqual((await self.refused(kind)).code, "api_error")
                    self.assertEqual((self.writes(), self.asked, self.files()), ([], [], []))

    async def test_every_removal_holds_the_write_lock(self):
        for kind, (method, path) in REMOVALS.items():
            with self.subTest(kind):
                self.fresh(kind)
                self.answer(method, path, lambda call: self.assert_locked() or call.body)
                await self.delete(kind)
                self.assertEqual(len(self.writes()), 1)

    async def test_a_rating_with_a_review_is_left_alone(self):
        error = await self.refused("rating")
        self.assertEqual((error.code, error.hint), ("review_attached", "Delete the review first, then the rating."))
        self.assertEqual((self.writes(), self.asked, self.files()), ([], [], []))

    async def test_backups_off(self):
        save_settings(Settings(backups=False))
        reply = await self.delete("tag")
        self.assertEqual((reply["backup"], self.files()), (None, []))
        self.assertNotIn("restore", reply)
        self.assertIn("cannot be undone", reply["note"])
        self.assertIn("cannot be undone", self.asked[0].preview["backup"])

    async def test_a_backup_that_cannot_be_made_stops_the_delete(self):
        for label, broken in (
            ("folder", lambda: (self.folder / "backups").write_text("a file", encoding="utf-8")),
            ("differs", lambda: patch.object(backup, "_read", return_value=b"{}").start()),
        ):
            with self.subTest(label):
                self.folder = use_temp_config(self)
                self.fresh()
                self.addCleanup(patch.stopall)
                broken()
                self.assertEqual((await self.refused("copy")).code, "backup_failed")
                self.assertEqual(self.writes(), [])

    async def test_a_failed_delete_names_the_backup(self):
        self.answer("DELETE", f"{TAGS}/1", {"error": "down"}, status=500)
        error = await self.refused("tag")
        self.assertEqual(error.details["backup"], backup.listing()[0].id)

    async def test_a_404_on_delete_means_it_is_gone(self):
        self.answer("DELETE", f"{TAGS}/1", None, status=404)
        self.assertEqual((await self.delete("tag"))["deleted"], {"tag": "Cozy"})

    async def test_a_change_while_being_asked_stops_the_delete(self):
        changes = {
            "copy": (PTS, [{**PLAYTHROUGH, "sessions": [SESSION, {**SESSION, "id": 71}]}]),
            "play_record_row": (RECORDS, {**STATS, "categories": [{**CATEGORY, "data": ROWS[1:]}]}),
            "list": ("/lists/5", {**LIST, "games": []}),
            "content": (COPIES, [{**COPY, "notes": "new"}]),
        }
        for kind, (path, reply) in changes.items():
            with self.subTest(kind):
                self.fresh(kind)

                async def change(request, path=path, reply=reply):
                    self.answer("GET", path, reply)

                self.client.approver = change
                self.assertEqual((await self.refused(kind)).code, "changed_since_preview")
                self.assertEqual((self.writes(), self.files()), ([], []))


class PickingTests(Case):
    OTHER = {"game_id": 31, "completion": None, "game": {"id": 31, "name": "Extra Songs"}}

    async def test_only_the_named_content_goes(self):
        row = {**COPY, "additions": [ENTRY, self.OTHER]}
        self.fresh(**{COPIES: [row]})
        await self.delete("content")
        self.assertEqual(self.writes(), [("POST", SAVE, [{**row, "additions": [self.OTHER]}])])

    async def test_a_name_that_fits_two_things(self):
        twin = {**self.OTHER, "game": {"id": 31, "name": "Hades: Extra"}}
        same = {**ENTRY, "game": {"id": 30, "name": "Hades: Extra"}}
        self.fresh(**{COPIES: [{**COPY, "additions": [same, twin]}]})
        error = await self.refused("content")
        self.assertEqual((error.code, [m["id"] for m in error.details["matches"]]), ("ambiguous_content", [30, 31]))
        self.assertEqual((self.writes(), self.asked), ([], []))

    async def test_a_row_past_the_end(self):
        error = await self.refused("play_record_row", slug="hades--1", name="Builds", row=3)
        self.assertEqual((error.code, error.details["rows"], self.writes()), ("row_not_found", 2, []))

    async def test_shared_records_are_mentioned(self):
        for kind in ("play_record_row", "play_record_category"):
            with self.subTest(kind):
                self.fresh(**{RECORDS: {**STATS, "collection_games": [11, 12, 13]}})
                await self.delete(kind)
                self.assertEqual(self.asked[0].preview["also_on_other_copies"], 2)

    async def test_a_list_without_its_games_cannot_be_backed_up(self):
        self.fresh(**{"/lists/5": {k: v for k, v in LIST.items() if k != "games"}})
        self.assertEqual((await self.refused("list")).code, "unexpected_reply")
        self.assertEqual((self.writes(), self.asked), ([], []))


class ArgumentTests(Case):
    VALUES = {"slug": "hades--1", "collection_id": 11, "name": "x", "item_id": 5, "row": 1}
    NEEDS = {
        "copy": ("slug", "collection_id"), "content": ("slug", "name"), "rating": ("slug",), "review": ("slug",),
        "play_record_row": ("slug", "name", "row"), "play_record_category": ("slug", "name"),
        "playthrough": ("slug",), "session": ("slug", "item_id"), "tag": ("name",), "wishlist": ("slug",),
        "list": ("item_id",),
    }
    TAKES = {
        "content": ("collection_id",), "play_record_row": ("collection_id",),
        "play_record_category": ("collection_id",), "playthrough": ("name", "item_id", "collection_id"),
        "session": ("collection_id",),
    }

    async def test_every_missing_and_unused_argument(self):
        for kind, needs in self.NEEDS.items():
            for name in needs:
                with self.subTest(kind=kind, missing=name):
                    arguments = {k: v for k, v in ARGS[kind].items() if k != name}
                    error = await self.refused(kind, **arguments) if arguments else await self.refused_bare(kind)
                    self.assertEqual((error.code, error.failure), ("argument_missing", "input"))
            for name in set(self.VALUES) - set(needs) - set(self.TAKES.get(kind, ())):
                with self.subTest(kind=kind, unused=name):
                    error = await self.refused(kind, **ARGS[kind], **{name: self.VALUES[name]})
                    self.assertEqual((error.code, error.details["arguments"]), ("argument_not_used", [name]))
        self.assertEqual(self.net.calls, [])

    async def refused_bare(self, kind):
        with self.assertRaises(OpError) as caught:
            await registry.get("delete_item").run(self.client, {"kind": kind})
        return caught.exception

    async def test_a_row_delete_without_a_row_never_takes_the_category(self):
        error = await self.refused("play_record_row", slug="hades--1", name="Builds")
        self.assertEqual((error.code, self.net.calls), ("argument_missing", []))

    async def test_a_blank_name_does_not_pick_the_only_playthrough(self):
        error = await self.refused("playthrough", slug="hades--1", name=" ")
        self.assertEqual((error.code, self.net.calls), ("argument_missing", []))
        error = await self.refused("playthrough", slug="hades--1", name="Main", item_id=60)
        self.assertEqual((error.code, self.net.calls), ("conflicting_fields", []))


class RestoreTests(Case):
    async def round_trip(self, kind, *, routes, **stored):
        """Delete, then restore against a site without the item. Returns the backup data and both replies."""
        self.fresh(kind, **stored)
        deleted = await self.delete(kind)
        found_kind, data = self.stored(deleted)
        self.assertEqual(found_kind, kind)
        removal = self.writes()
        self.net.calls.clear()
        for method, path, reply in routes:
            self.answer(method, path, reply)
        restored = await backup.restore(self.client, deleted["backup"])
        self.assertEqual(backup.load(deleted["backup"]).restored["complete"], True)
        return data, removal, restored

    async def test_copy(self):
        def bulk(call):
            row = call.body[0]
            return [row if "id" in row else {**row, "id": 99, "user_id": 7, "created_at": "n", "updated_at": "n"}]

        data, removal, restored = await self.round_trip("copy", routes=[
            ("GET", COPIES, []),
            ("GET", TAGS, [COZY]),
            ("POST", SAVE, bulk),
            ("POST", "/user_collections/99/playthroughs", {"id": 160}),
            ("POST", "/user_collection_playthroughs/160/sessions", {"id": 170}),
            ("POST", "/user_collections/99/gameplay_stats", {"id": 150}),
            ("POST", "/user_collection_gameplay_stats/150/categories",
             lambda call: {**call.body, "id": 180 if call.body["name"] == "Builds" else 181}),
            ("PUT", "/user_collection_gameplay_stats/150/categories/180", {}),
        ])
        self.assertEqual(removal, [("DELETE", "/user_collections/11", None)])
        self.assertEqual(data, {"game": SHORT, "copy": COPY, "playthroughs": [PLAYTHROUGH], "play_records": STATS})
        category = {"name": "Builds", "type": "keyValue", "data": [], "parent_id": None, "site_extra": 1}
        self.assertEqual(self.writes(), [
            ("POST", SAVE, [{
                "game_id": 3, "status": "playing", "completion": "notStarted", "platform_id": 6,
                "ownership": "owned", "playtime_type": "manual", "subscription": None, "physical": False,
                "tags": [], "bundled_games": [], "edition_id": None, "edition": None, "additions": [],
            }]),
            ("POST", SAVE, [{
                "id": 99, "user_id": 7, "game_id": 3, "platform_id": 6, "status": "playing",
                "completion": "notStarted", "physical": False, "tags": [COZY], "additions": [ENTRY],
                "created_at": "n", "updated_at": "n", "site_extra": 1,
            }]),
            ("POST", "/user_collections/99/playthroughs", {
                "name": "Main", "type": "firstPlaythrough", "collection_games": [99], "sessions": [],
                "site_extra": 1,
            }),
            ("POST", "/user_collection_playthroughs/160/sessions", {
                "user_collection_playthrough_id": 160, "date": "2026-01-02", "duration": 90, "status": "playing",
                "content": "fun", "post_feed": False, "site_extra": 1,
            }),
            ("POST", "/user_collections/99/gameplay_stats", None),
            ("POST", "/user_collection_gameplay_stats/150/categories", category),
            ("PUT", "/user_collection_gameplay_stats/150/categories/180", {**category, "data": ROWS, "id": 180}),
            ("POST", "/user_collection_gameplay_stats/150/categories",
             {"name": "Sub", "type": "keyValue", "data": [], "parent_id": 180, "site_extra": 1}),
        ])
        self.assertEqual(restored["not_restored"], ["tag Gone: it no longer exists"])
        self.assertEqual(restored["created"][0], {"what": "copy", "id": 99})

    async def test_a_copy_with_shared_play_records_is_linked_again(self):
        stats = {**STATS, "collection_games": [11, 12]}
        other = {**COPY, "id": 12, "platform_id": 9}
        bare = {**COPY, "tags": [], "additions": []}
        self.fresh(**{COPIES: [bare, other], RECORDS: stats, PTS: []})
        reply = await self.delete("copy")
        self.assertEqual(self.asked[0].preview["play_record_categories"], 0)
        self.assertIn("shared", self.asked[0].preview["play_records"])
        self.net.calls.clear()
        self.answer("GET", COPIES, [other])
        self.answer("POST", SAVE, lambda call: [{**call.body[0], "id": 99}])
        self.answer("GET", RECORDS, {**STATS, "collection_games": [12]})
        self.answer("PATCH", RECORDS, {})
        await backup.restore(self.client, reply["backup"])
        self.assertEqual(self.writes()[-1], ("PATCH", RECORDS, {**STATS, "collection_games": [12, 99]}))

    async def test_a_copy_restore_that_stops_half_way_says_what_was_made(self):
        second = {**PLAYTHROUGH, "id": 61, "name": "Again", "sessions": []}
        self.fresh(**{PTS: [PLAYTHROUGH, second]})
        reply = await self.delete("copy")
        self.answer("GET", COPIES, [])
        self.answer("POST", SAVE, lambda call: [{**call.body[0], "id": 99}])
        self.net.on("POST", "/user_collections/99/playthroughs", {"id": 160})
        self.net.on("POST", "/user_collections/99/playthroughs", {"error": "down"}, status=500)
        self.net.on("POST", "/user_collection_playthroughs/160/sessions", {"id": 170})
        with self.assertRaises(OpError) as caught:
            await backup.restore(self.client, reply["backup"])
        error = caught.exception
        self.assertEqual(error.code, "restore_incomplete")
        self.assertEqual(error.details["created"], [
            {"what": "copy", "id": 99}, {"what": "playthrough Main", "id": 160},
            {"what": "session of 2026-01-02", "id": 170},
        ])
        self.assertEqual(error.details["missing"], [
            "playthrough Again", "play records", "play records category Builds", "play records category Sub",
        ])
        mark = backup.load(reply["backup"]).restored
        self.assertEqual((mark["complete"], mark["created"]), (False, error.details["created"]))
        with self.assertRaises(OpError) as caught:
            await backup.restore(self.client, reply["backup"])
        self.assertEqual(caught.exception.code, "already_restored")
        self.assertIn("partly", caught.exception.message)

    async def test_content(self):
        data, removal, _ = await self.round_trip("content", routes=[("GET", COPIES, [{**COPY, "additions": []}])])
        self.assertEqual(removal, [("POST", SAVE, [{**COPY, "additions": []}])])
        self.assertEqual(data, {"game": SHORT, "collection_id": 11, "entry": ENTRY})
        self.assertEqual(self.writes(), [("POST", SAVE, [{**COPY, "additions": [ENTRY]}])])

    async def test_rating(self):
        data, _, _ = await self.round_trip(
            "rating", routes=[("GET", "/ratings", None), ("POST", "/ratings", {"id": 190})]
        )
        self.assertEqual(data, {"game": SHORT, "rating": RATING})
        self.assertEqual(self.writes(), [("POST", "/ratings", {
            "game_id": 3, "score": 9, "gameplay": 8, "story": None, "visual": None, "sound": None,
            "accessibility": None,
        })])

    async def test_review_comes_back_as_a_draft(self):
        data, _, restored = await self.round_trip(
            "review", routes=[("GET", REVIEW_PATH, None), ("POST", "/reviews/", {"id": 191})]
        )
        self.assertEqual(data, {"game": SHORT, "review": REVIEW})
        self.assertEqual(self.asked[0].preview["public"], True)
        self.assertEqual(self.writes(), [("POST", "/reviews/", {
            "visual": None, "story": None, "gameplay": None, "sound": None, "accessibility": None,
            "edition_id": None, "platform_id": 6, "title": "Great game", "content": "<p>Good &amp; long</p>",
            "language": "en", "acquisition": "purchase", "completion": "beaten", "playtime": None, "score": 9,
            "spoilers": None, "mature_content": None, "game_id": 3, "pros": [], "cons": [], "images": [],
            "published": False, "post_feed": False,
        })])
        self.assertIn("draft", restored["note"])

    async def test_play_record_row_goes_back_to_its_place(self):
        left = {**STATS, "categories": [{**CATEGORY, "data": [{"order": 1, "name": "b", "value": "2"}]}]}
        data, removal, _ = await self.round_trip("play_record_row", routes=[("GET", RECORDS, left)])
        stored = {k: v for k, v in CATEGORY.items() if k != "children"}
        self.assertEqual(removal[0][2], {**stored, "data": [{"order": 1, "name": "b", "value": "2"}]})
        self.assertEqual(data, {"game": SHORT, "collection_id": 11, "play_records_id": 50, "category": CATEGORY,
                                "row_number": 1, "row": ROWS[0]})
        self.assertEqual(self.writes(), [("PUT", f"{CATEGORIES}/80", {**stored, "data": ROWS})])

    async def test_play_record_category(self):
        data, _, _ = await self.round_trip("play_record_category", routes=[
            ("GET", RECORDS, {**STATS, "categories": []}),
            ("POST", CATEGORIES, lambda call: {**call.body, "id": 180 if call.body["name"] == "Builds" else 181}),
            ("PUT", f"{CATEGORIES}/180", {}),
        ])
        self.assertEqual(data["category"], CATEGORY)
        self.assertEqual((self.asked[0].preview["rows"], self.asked[0].preview["sub_categories"]), (2, 1))
        self.assertEqual([(m, p, b["name"], b["parent_id"], len(b["data"])) for m, p, b in self.writes()], [
            ("POST", CATEGORIES, "Builds", None, 0),
            ("PUT", f"{CATEGORIES}/180", "Builds", None, 2),
            ("POST", CATEGORIES, "Sub", 180, 0),
        ])

    async def test_playthrough(self):
        data, _, _ = await self.round_trip("playthrough", routes=[
            ("GET", PTS, []),
            ("POST", PTS, {"id": 160}),
            ("POST", "/user_collection_playthroughs/160/sessions", {"id": 170}),
        ])
        self.assertEqual(data, {"game": SHORT, "collection_id": 11, "playthrough": PLAYTHROUGH})
        self.assertEqual([(m, p) for m, p, _ in self.writes()],
                         [("POST", PTS), ("POST", "/user_collection_playthroughs/160/sessions")])
        self.assertEqual(self.writes()[0][2]["sessions"], [])

    async def test_session(self):
        data, _, _ = await self.round_trip("session", routes=[
            ("GET", PTS, [{**PLAYTHROUGH, "sessions": []}]),
            ("POST", "/user_collection_playthroughs/60/sessions", {"id": 170}),
        ])
        self.assertEqual(data, {"game": SHORT, "collection_id": 11, "playthrough": {"id": 60, "name": "Main"},
                                "session": SESSION})
        self.assertEqual(self.writes(), [("POST", "/user_collection_playthroughs/60/sessions", {
            "user_collection_playthrough_id": 60, "date": "2026-01-02", "duration": 90, "status": "playing",
            "content": "fun", "post_feed": False, "site_extra": 1,
        })])

    async def test_tag(self):
        data, _, restored = await self.round_trip("tag", routes=[("GET", TAGS, []), ("POST", TAGS, {"id": 101})])
        self.assertEqual(data, {"tag": COZY})
        self.assertEqual(self.writes(), [("POST", TAGS, {"name": "Cozy", "description": "d", "color": "#111111"})])
        self.assertIn("not put back", restored["note"])

    async def test_wishlist(self):
        def empty_then_new():
            self.net.on("GET", WISHES, [])
            self.net.on("GET", WISHES, [{"id": 192, "notes": "", "preorder": False}])

        self.fresh()
        reply = await self.delete("wishlist")
        self.assertEqual(self.stored(reply)[1], {"game": SHORT, "entry": WISH})
        self.net.calls.clear()
        self.net._routes.pop(("GET", WISHES))
        empty_then_new()
        self.net.on("POST", WISHES, {})
        self.net.on("PUT", f"{WISHES}/192", {})
        await backup.restore(self.client, reply["backup"])
        self.assertEqual(self.writes(), [
            ("POST", WISHES, {"game_id": 3}),
            ("PUT", f"{WISHES}/192", {"id": 192, "notes": "soon", "preorder": True}),
        ])

    async def test_list_comes_back_as_a_draft(self):
        data, _, restored = await self.round_trip("list", routes=[
            ("GET", "/lists/5", Response(404, {}, b"")), ("POST", "/lists", {"id": 105}),
        ])
        self.assertEqual(data, {"list": LIST})
        self.assertEqual(self.writes(), [("POST", "/lists", {
            "banner": None, "description": "<p>d</p>", "display": "grid",
            "games": [{"id": 3, "name": "Hades", "slug": "hades--1", "rank": 1}], "list_template_id": None,
            "mature_content": False, "post_feed": False, "published": False, "ranked": True, "sorting": "list",
            "sorting_order": "asc", "spoilers": False, "tags": [], "title": "Top", "type": "personal",
        })])
        self.assertIn("draft", restored["note"])


if __name__ == "__main__":
    unittest.main()
