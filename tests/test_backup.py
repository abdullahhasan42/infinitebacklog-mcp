"""Backup files, and what a restore refuses."""
from __future__ import annotations

import json
import re
import unittest
from datetime import datetime
from unittest.mock import patch

from test_ops_delete import (
    ARGS,
    CATEGORY,
    COPIES,
    COPY,
    COZY,
    LOOKUPS,
    PLAYTHROUGH,
    PTS,
    RECORDS,
    SAVE,
    STATS,
    TAGS,
    Case,
)

from infinitebacklog_mcp import backup
from infinitebacklog_mcp.registry import OpError


class Frozen(datetime):
    @classmethod
    def now(cls, tz=None):
        return datetime(2026, 1, 2, 3, 4, 5)


class FileTests(Case):
    def save(self, **data):
        return backup.save("tag", "Your tag Cozy", 7, data or {"tag": COZY})

    def test_the_file_holds_the_records_and_no_token(self):
        saved = self.save()
        self.assertRegex(saved.id, r"^\d{8}-\d{6}-tag-[0-9a-f]{4}$")
        path = self.files()[0]
        day = f"{saved.id[:4]}-{saved.id[4:6]}-{saved.id[6:8]}"
        self.assertEqual((path.parent.name, path.stem), (day, saved.id))
        record = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(record, {"id": saved.id, "kind": "tag", "title": "Your tag Cozy", "saved_at": saved.saved_at,
                                  "user_id": 7, "data": {"tag": COZY}, "restored": None})
        self.assertNotIn("token", path.read_text(encoding="utf-8"))
        self.assertEqual(backup.load(saved.id), saved)

    def test_two_backups_in_the_same_second_get_different_ids(self):
        with patch.object(backup, "datetime", Frozen), patch.object(
            backup.secrets, "token_hex", side_effect=["aaaa", "aaaa", "bbbb"]
        ):
            first, second = self.save(), self.save()
        self.assertEqual((first.id, second.id), ("20260102-030405-tag-aaaa", "20260102-030405-tag-bbbb"))
        self.assertEqual(len(self.files()), 2)

    def test_listing_is_newest_first_and_shows_a_broken_file(self):
        with patch.object(backup, "datetime", Frozen):
            older = self.save()
        newer = self.save()
        broken = self.folder / "backups" / "2000-01-01" / "20000101-000000-tag-0000.json"
        broken.parent.mkdir()
        broken.write_text("{", encoding="utf-8")
        found = backup.listing()
        self.assertEqual([b.id for b in found], [newer.id, older.id, "20000101-000000-tag-0000"])
        self.assertEqual([bool(b.error) for b in found], [False, False, True])
        self.assertEqual([b.id for b in backup.listing(1)], [newer.id])
        with self.assertRaises(OpError) as caught:
            backup.load("20000101-000000-tag-0000")
        self.assertEqual(caught.exception.code, "backup_unreadable")

    def test_an_id_can_never_be_a_path(self):
        self.save()
        bad = ["../x", "C:\\x", "", "20260102-030405-tag-aaaa/../x", "20260102-030405-../-aaaa",
               "20260102-030405-tag-aaaa\n", "20260102-030405-tag-aaaa"]
        for backup_id in bad:
            with self.subTest(backup_id=backup_id), self.assertRaises(OpError) as caught:
                backup.load(backup_id)
            self.assertEqual((caught.exception.code, caught.exception.failure), ("backup_not_found", "not_found"))


    def test_an_id_cannot_reach_a_file_outside_the_folder(self):
        (self.folder / "backups").mkdir()
        (self.folder / "xx.json").write_text("{}", encoding="utf-8")
        for backup_id in ("../xx", "..\\xx", str(self.folder / "xx")):
            with self.subTest(backup_id), self.assertRaises(OpError) as caught:
                backup.load(backup_id)
            self.assertEqual(caught.exception.code, "backup_not_found")


class RefusalTests(Case):
    async def refused_restore(self, backup_id, **options):
        with self.assertRaises(OpError) as caught:
            await backup.restore(self.client, backup_id, **options)
        return caught.exception

    async def backed_up(self, kind):
        self.fresh(kind)
        reply = await self.delete(kind)
        self.net.calls.clear()
        return reply["backup"]

    async def test_nothing_is_saved_over_an_item_that_is_there(self):
        """Also covers a delete that failed after its backup was made."""
        for kind in ARGS:
            with self.subTest(kind):
                backup_id = await self.backed_up(kind)
                error = await self.refused_restore(backup_id)
                self.assertEqual((error.code, self.writes()), ("already_exists", []))
                self.assertIsNone(backup.load(backup_id).restored)

    async def test_a_failed_lookup_raises_and_nothing_is_written(self):
        for kind in ARGS:
            backup_id = await self.backed_up(kind)
            await self.refused_restore(backup_id)
            paths = [c.path for c in self.net.calls]
            for path in paths:
                with self.subTest(kind=kind, path=path):
                    backup_id = await self.backed_up(kind)
                    self.answer("GET", path, {"error": "down"}, status=500)
                    error = await self.refused_restore(backup_id)
                    self.assertEqual((error.code, self.writes()), ("api_error", []))
            self.assertTrue(set(paths) <= {path for _, path in LOOKUPS[kind]}, (kind, paths))

    async def test_another_account(self):
        saved = backup.save("tag", "Your tag Cozy", 8, {"tag": COZY})
        self.assertEqual((await self.refused_restore(saved.id)).code, "other_account")
        self.assertEqual(self.net.calls, [])

    async def test_restored_once_unless_anyway(self):
        saved = backup.save("tag", "Your tag Cozy", 7, {"tag": COZY})
        self.answer("GET", TAGS, [])
        self.answer("POST", TAGS, {"id": 101})
        await backup.restore(self.client, saved.id)
        error = await self.refused_restore(saved.id)
        self.assertEqual((error.code, len(self.writes())), ("already_restored", 1))
        await backup.restore(self.client, saved.id, anyway=True)
        self.assertEqual(len(self.writes()), 2)

    async def test_a_restore_holds_the_write_lock(self):
        saved = backup.save("tag", "Your tag Cozy", 7, {"tag": COZY})
        self.answer("GET", TAGS, [])
        self.answer("POST", TAGS, lambda call: self.assert_locked() or {"id": 101})
        await backup.restore(self.client, saved.id)
        self.assertEqual(len(self.writes()), 1)

    async def test_a_sub_category_goes_back_under_its_parent(self):
        child = {**CATEGORY["children"][0], "data": [{"order": 1, "name": "c", "value": "3"}]}
        saved = backup.save("play_record_category", "Sub", 7, {
            "game": {"id": 3, "name": "Hades"}, "collection_id": 11, "parent_name": "Builds", "category": child,
        })
        self.answer("GET", RECORDS, {**STATS, "categories": [{**CATEGORY, "id": 200, "children": []}]})
        self.answer("POST", f"{RECORDS}/categories", {"id": 201})
        self.answer("PUT", f"{RECORDS}/categories/201", {})
        await backup.restore(self.client, saved.id)
        self.assertEqual([body["parent_id"] for _, _, body in self.writes()], [200, 200])

    async def test_anyway_adds_a_second_copy(self):
        backup_id = await self.backed_up("copy")
        self.answer("GET", PTS, [PLAYTHROUGH])
        self.answer("POST", SAVE, lambda call: [{**call.body[0], "id": call.body[0].get("id", 99)}])
        for path, reply in (
            ("/user_collections/99/playthroughs", {"id": 160}),
            ("/user_collection_playthroughs/160/sessions", {"id": 170}),
        ):
            self.answer("POST", path, reply)
        self.answer("PATCH", RECORDS, {})
        # The playthrough is not shared, so it is made for the new copy.
        out = await backup.restore(self.client, backup_id, anyway=True)
        self.assertEqual(out["created"][0], {"what": "copy", "id": 99})
        self.assertEqual(self.writes()[-1], ("PATCH", RECORDS, {**STATS, "collection_games": [11, 99]}))

    async def test_a_shared_playthrough_is_not_made_twice(self):
        shared = {**PLAYTHROUGH, "collection_games": [11, 12]}
        other = {**COPY, "id": 12, "platform_id": 9, "gameplay_stats_id": None}
        self.fresh(**{PTS: [shared], COPIES: [COPY, other]})
        self.answer("GET", "/user_collections/12/playthroughs", [shared])
        reply = await self.delete("copy")
        self.net.calls.clear()
        self.answer("GET", COPIES, [other])
        self.answer("POST", SAVE, lambda call: [{**call.body[0], "id": 99}])
        self.answer("POST", "/user_collections/99/gameplay_stats", {"id": 150})
        self.answer("POST", "/user_collection_gameplay_stats/150/categories", {"id": 180})
        self.answer("PUT", "/user_collection_gameplay_stats/150/categories/180", {})
        out = await backup.restore(self.client, reply["backup"])
        self.assertNotIn("/user_collections/99/playthroughs", [c.path for c in self.net.calls])
        self.assertIn("another copy shares it", " ".join(out["not_restored"]))

    async def test_a_parent_that_is_gone_is_named(self):
        cases = {
            "content": (COPIES, []),
            "play_record_row": (RECORDS, {**STATS, "categories": []}),
            "play_record_category": (COPIES, []),
            "playthrough": (COPIES, []),
            "session": (PTS, []),
        }
        for kind, (path, reply) in cases.items():
            with self.subTest(kind):
                backup_id = await self.backed_up(kind)
                self.answer("GET", path, reply)
                error = await self.refused_restore(backup_id)
                self.assertEqual((error.code, self.writes()), ("parent_missing", []))

    async def test_a_parent_category_that_is_gone(self):
        child = CATEGORY["children"][0]
        saved = backup.save("play_record_category", "Sub", 7, {
            "game": {"id": 3, "name": "Hades"}, "collection_id": 11, "parent_name": "Builds", "category": child,
        })
        self.answer("GET", RECORDS, {**STATS, "categories": []})
        error = await self.refused_restore(saved.id)
        self.assertEqual((error.code, error.details["category"]), ("parent_missing", "Builds"))

    async def test_a_first_write_that_fails_is_not_half_a_restore(self):
        saved = backup.save("tag", "Your tag Cozy", 7, {"tag": COZY})
        self.answer("GET", TAGS, [])
        self.answer("POST", TAGS, {"error": "down"}, status=500)
        self.assertEqual((await self.refused_restore(saved.id)).code, "api_error")
        self.assertIsNone(backup.load(saved.id).restored)

    async def test_messages_are_plain(self):
        not_plain = re.compile("[\u2013\u2014\u2190-\u21ff\u00b7\u2018\u2019\u201c\u201d\u2026]")
        for module in ("backup", "ops/delete"):
            path = backup.__file__.replace("backup.py", f"{module}.py")
            with open(path, encoding="utf-8") as source:
                self.assertIsNone(not_plain.search(source.read()), module)


if __name__ == "__main__":
    unittest.main()
