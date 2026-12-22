"""Operations of ops/collection.py: the calls they send, their replies and their failures."""
from __future__ import annotations

import unittest

from fakes import FakeTransport, signed_in_client, use_temp_config

from infinitebacklog_mcp import registry
from infinitebacklog_mcp.ops import collection
from infinitebacklog_mcp.registry import OpError

GAME = {"id": 3, "name": "Hades", "slug": "hades--1", "category": 0, "first_release_date": 1600000000,
        "platforms": [6, 130]}
LINE = {"id": 3, "name": "Hades", "slug": "hades--1", "year": 2020, "category": "main_game"}
PLATFORMS = {"platforms": [{"id": 6, "name": "Windows PC"}, {"id": 130, "name": "Nintendo Switch"}]}
COPY = {"id": 11, "game_id": 3, "platform_id": 6, "status": "unplayed", "completion": "notStarted", "notes": "",
        "physical": True, "additions": [], "site_extra": 1}
VIEW = {"id": 11, "platform": "Windows PC", "format": "Physical", "status_name": "Unplayed",
        "completion_name": "Not Started"}
DLC = {"id": 4, "name": "Hades: Extra", "slug": "extra", "category": 1, "first_release_date": 1600000000}
PACK = {"id": 5, "name": "Hades: Hunter Skin", "slug": "skin", "category": 13, "first_release_date": 1600000000}
DLC_LINE = {"id": 4, "name": "Hades: Extra", "slug": "extra", "year": 2020, "category": "dlc"}
PACK_LINE = {"id": 5, "name": "Hades: Hunter Skin", "slug": "skin", "year": 2020, "category": "pack"}
NEW_ROW = {"game_id": 3, "status": "unplayed", "completion": "notStarted", "platform_id": 130, "ownership": "owned",
           "playtime_type": "manual", "subscription": None, "physical": False, "tags": [], "bundled_games": [],
           "edition_id": None, "edition": None, "additions": []}

GAME_CALL = ("GET", "/games/slug/hades--1", {}, None)
COPIES_CALL = ("GET", "/user_collections", {"user_id": ["7"], "game_id": ["3"]}, None)
STARTUP_CALL = ("GET", "/startup", {}, None)
RELATED_CALL = ("GET", "/games/3/categories", {"category[]": [str(n) for n in range(15)]}, None)
BULK = "/user_collections/bulk"


class Case(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        use_temp_config(self)
        self.wire()

    def wire(self, fail=None, routes=None):
        self.net = FakeTransport()
        self.client = signed_in_client(self.net)
        table = {
            "/games/slug/hades--1": [GAME],
            "/startup": PLATFORMS,
            "/user_collections": [COPY],
            "/games/3/categories": [DLC, PACK],
            "/user_collections/11/playthroughs": [{"name": "First", "type": "firstPlaythrough", "sessions": [{}]}],
            "/ratings": {"id": 5, "score": 9, "user_id": 7},
            "/reviews": [{"id": 8, "title": "Great", "published": False, "content": "<p>x</p>"}],
            "/purchase_places": {"data": [{"id": 2, "name": "Game Store"}]},
            "/games/slug/hades-deluxe": [{"id": 9, "name": "Deluxe", "slug": "hades-deluxe", "rating_ib": 1}],
            **(routes or {}),
        }
        for path, reply in table.items():
            if path == fail:
                self.net.on("GET", path, {"down": True}, status=500)
            else:
                self.net.on("GET", path, reply)
        self.net.on("POST", BULK, lambda call: [{"id": 99, **row} for row in call.body])

    def calls(self):
        return [(c.method, c.path, c.params, c.body) for c in self.net.calls]

    def writes(self):
        return [c for c in self.net.calls if c.method != "GET"]

    def sent_row(self):
        (call,) = self.net.seen("POST", BULK)
        (row,) = call.body
        return row

    async def run_op(self, name, **arguments):
        return await registry.get(name).run(self.client, arguments)

    async def fails(self, name, code, **arguments):
        with self.assertRaises(OpError) as caught:
            await self.run_op(name, **arguments)
        self.assertEqual(caught.exception.code, code)
        return caught.exception

    async def lookups_fail_closed(self, name, paths, **arguments):
        for path in paths:
            with self.subTest(path=path):
                self.wire(fail=path)
                await self.fails(name, "api_error", **arguments)
                self.assertEqual(self.writes(), [])


class ListTests(Case):
    async def test_the_calls_and_the_reply(self):
        out = await self.run_op("list_collection")
        self.assertEqual(self.calls(), [
            ("GET", "/user_collections",
             {"user_id": ["7"], "offset": ["0"], "limit": ["25"], "sort_field": ["updated_at"],
              "sort_order": ["desc"]}, None),
            STARTUP_CALL,
        ])
        self.assertEqual(out, {"count": 1, "games": [{"copy": VIEW}]})

    async def test_filters_full_detail_and_paging(self):
        self.net = FakeTransport()
        self.client = signed_in_client(self.net)
        self.net.on("GET", "/user_collections", [{**COPY, "game": GAME}], total=4)
        self.net.on("GET", "/startup", PLATFORMS)
        out = await self.run_op("list_collection", status="Played", search=" had ", limit=1, offset=2,
                                sort="name", order="asc", detail="full")
        self.assertEqual(self.net.calls[0].params, {
            "user_id": ["7"], "status": ["played"], "search": ["had"], "offset": ["2"], "limit": ["1"],
            "sort_field": ["name"], "sort_order": ["asc"]})
        self.assertEqual((out["total"], out["next_offset"], out["games"][0]["name"]), (4, 3, "Hades"))
        self.assertEqual(out["games"][0]["copy"]["game_id"], 3)

    async def test_fix7_a_large_reply_is_not_cut(self):
        notes = "n" * 1000
        self.wire(routes={"/user_collections": [{**COPY, "id": i, "notes": notes} for i in range(100)]})
        out = await self.run_op("list_collection", limit=100)
        self.assertEqual((out["count"], out["games"][99]["copy"]["notes"]), (100, notes))
        self.assertNotIn("truncated", out)

    async def test_bad_arguments_send_nothing(self):
        await self.fails("list_collection", "unknown_status", status="finished")
        for arguments in ({"limit": 101}, {"offset": -1}, {"order": "up"}, {"detail": "all"}):
            await self.fails("list_collection", "invalid_input", **arguments)
        self.assertEqual(self.calls(), [])

    async def test_failed_lookups_raise(self):
        await self.lookups_fail_closed("list_collection", ["/user_collections", "/startup"])


class GetCopiesTests(Case):
    async def test_the_calls_and_the_reply(self):
        out = await self.run_op("get_copies", slug="hades--1")
        self.assertEqual(self.calls(), [
            GAME_CALL, COPIES_CALL, STARTUP_CALL,
            ("GET", "/user_collections/11/playthroughs", {}, None),
            ("GET", "/ratings", {"user_id": ["7"], "game_id": ["3"]}, None),
            ("GET", "/reviews", {"user_id": ["7"], "game_id": ["3"], "limit": ["1"], "offset": ["0"]}, None),
        ])
        self.assertEqual(out, {
            "game": LINE,
            "copies": [{**VIEW, "playthroughs": [{"name": "First", "type": "firstPlaythrough", "sessions": 1}]}],
            "rating": {"id": 5, "score": 9, "label": "Amazing"},
            "review": {"id": 8, "title": "Great", "published": False},
        })

    async def test_content_lists_what_is_not_attached_yet(self):
        self.wire(routes={"/user_collections": [{**COPY, "additions": [{"game_id": 4}]}]})
        out = await self.run_op("get_copies", slug="hades--1", include=["content"])
        self.assertEqual(self.calls()[3], RELATED_CALL)
        self.assertEqual(out["copies"][0]["available"], {"dlc": [], "addons": [PACK_LINE]})

    async def test_no_rating_and_no_review(self):
        self.wire(routes={"/ratings": None, "/reviews": []})
        out = await self.run_op("get_copies", slug="hades--1")
        self.assertEqual((out["rating"], out["review"]), (None, None))

    async def test_failed_sections_show_their_error_in_place(self):
        for path in ("/user_collections/11/playthroughs", "/ratings", "/reviews"):
            with self.subTest(path=path):
                self.wire(fail=path)
                out = await self.run_op("get_copies", slug="hades--1")
                section = {"/ratings": out["rating"], "/reviews": out["review"]}.get(
                    path, out["copies"][0]["playthroughs"])
                self.assertEqual(section["error"], "api_error")

    async def test_failed_lookups_raise(self):
        await self.lookups_fail_closed("get_copies", ["/games/slug/hades--1", "/user_collections", "/startup"],
                                       slug="hades--1")

    async def test_fix1_a_failed_related_lookup_is_not_an_empty_list(self):
        self.wire(fail="/games/3/categories")
        await self.fails("get_copies", "api_error", slug="hades--1", include=["content"])

    async def test_an_unknown_collection_id_raises(self):
        error = await self.fails("get_copies", "collection_id_not_found", slug="hades--1", collection_id=12)
        self.assertEqual(error.details["slug"], "hades--1")

    async def test_bad_arguments_send_nothing(self):
        await self.fails("get_copies", "invalid_slug", slug="a b")
        await self.fails("get_copies", "invalid_input", slug="hades--1", include=["extra"])
        self.assertEqual(self.calls(), [])


class AddCopyTests(Case):
    async def test_the_calls_and_the_reply(self):
        out = await self.run_op("add_copy", slug="hades--1", platform="switch", digital=True)
        self.assertEqual(self.calls(), [GAME_CALL, STARTUP_CALL, COPIES_CALL, ("POST", BULK, {}, [NEW_ROW])])
        self.assertEqual(out, {"game": LINE, "copy": {
            "id": 99, "platform": "Nintendo Switch", "format": "Digital", "status_name": "Unplayed",
            "completion_name": "Not Started", "ownership_name": "Owned"}})

    async def test_fix4_a_second_copy_on_the_same_platform_is_refused(self):
        error = await self.fails("add_copy", "already_in_collection", slug="hades--1", platform="Windows PC")
        self.assertEqual((error.failure, error.details["copies"]), ("input", [VIEW]))
        self.assertEqual(self.writes(), [])

    async def test_fix4_a_second_copy_is_saved_when_allowed(self):
        await self.run_op("add_copy", slug="hades--1", platform="Windows PC", allow_duplicate=True)
        self.assertEqual(self.sent_row()["platform_id"], 6)

    async def test_fix5_an_unknown_status_does_not_become_unplayed(self):
        for status in ("finished", ""):
            await self.fails("add_copy", "unknown_status", slug="hades--1", status=status)
        self.assertEqual(self.calls(), [])

    async def test_platform_errors(self):
        error = await self.fails("add_copy", "platform_required", slug="hades--1")
        self.assertEqual(error.details["available"], ["Windows PC", "Nintendo Switch"])
        await self.fails("add_copy", "unknown_platform", slug="hades--1", platform="Amiga")
        self.assertEqual(self.writes(), [])

    async def test_failed_lookups_write_nothing(self):
        await self.lookups_fail_closed("add_copy", ["/games/slug/hades--1", "/startup", "/user_collections"],
                                       slug="hades--1", platform="switch")


class ProgressTests(Case):
    async def test_the_calls_the_whole_row_and_the_reply(self):
        out = await self.run_op(
            "set_game_progress", slug="hades--1", status="playing", completion="Beaten", progress=40,
            notes="Good", hours=1.5, minutes=5, times_completed=0, completion_date="2026-03")
        row = {**COPY, "status": "playing", "completion": "campaignCompleted", "manual_progress": 40,
               "notes": "Good", "playtime": 95, "playtime_type": "manual", "times_completed": 0,
               "completion_date": "2026-03-01", "completion_date_type": "month"}
        self.assertEqual(self.calls(), [STARTUP_CALL, GAME_CALL, COPIES_CALL, ("POST", BULK, {}, [row])])
        self.assertEqual(out["changed"], sorted(k for k in row if k not in COPY or row[k] != COPY[k]))
        self.assertEqual((out["game"], out["copy"]["status_name"]), (LINE, "Playing"))

    async def test_clear_and_empty_notes(self):
        await self.run_op("set_game_progress", slug="hades--1", notes="",
                          clear=["progress", "playtime", "times_completed", "completion_date"])
        self.assertEqual(self.sent_row(), {
            **COPY, "manual_progress": None, "playtime": 0, "times_completed": None, "completion_date": None,
            "completion_date_type": None})

    async def test_playtime_type_is_kept_when_given(self):
        await self.run_op("set_game_progress", slug="hades--1", hours=1, playtime_type="playthrough")
        self.assertEqual(self.sent_row()["playtime_type"], "playthrough")

    async def test_bad_arguments_send_nothing(self):
        for code, arguments in (
            ("nothing_to_change", {}),
            ("nothing_to_change", {"clear": []}),
            ("unknown_status", {"status": "done"}),
            ("unknown_completion", {"completion": "all"}),
            ("invalid_date", {"completion_date": "3/4/2026"}),
            ("conflicting_fields", {"notes": "x", "clear": ["notes"]}),
            ("conflicting_fields", {"minutes": 1, "clear": ["playtime"]}),
            ("invalid_input", {"progress": 101}),
            ("invalid_input", {"hours": -1}),
            ("invalid_input", {"minutes": "inf"}),
            ("invalid_input", {"times_completed": -1}),
            ("invalid_input", {"playtime_type": "session"}),
            ("invalid_input", {"clear": ["status"]}),
        ):
            with self.subTest(arguments=arguments):
                await self.fails("set_game_progress", code, slug="hades--1", **arguments)
        self.assertEqual(self.calls(), [])

    async def test_failed_lookups_write_nothing(self):
        await self.lookups_fail_closed("set_game_progress", ["/games/slug/hades--1", "/user_collections"],
                                       slug="hades--1", progress=1)


class DetailsTests(Case):
    async def test_the_calls_and_the_whole_row(self):
        out = await self.run_op(
            "set_game_details", slug="hades--1", platform="switch", ownership="sold", digital=True,
            region="EU", edition_slug="hades-deluxe", lent_to="Sam", borrowed_from="Kim")
        row = {**COPY, "platform_id": 130, "ownership": "formerlyOwned", "physical": False, "region": "pal",
               "edition_id": 9, "edition": {"id": 9, "name": "Deluxe", "slug": "hades-deluxe"},
               "lent_to": "Sam", "lent_out": True, "borrowed_from": "Kim"}
        self.assertEqual(self.calls(), [
            STARTUP_CALL, GAME_CALL, COPIES_CALL,
            ("GET", "/games/slug/hades-deluxe", {}, None),
            ("POST", BULK, {}, [row]),
        ])
        self.assertEqual(out["copy"]["platform"], "Nintendo Switch")

    async def test_clear_empties_the_fields(self):
        await self.run_op("set_game_details", slug="hades--1",
                          clear=["edition", "region", "lent_to", "borrowed_from"])
        self.assertEqual(self.sent_row(), {
            **COPY, "edition_id": None, "edition": None, "region": None, "lent_to": "", "lent_out": None,
            "borrowed_from": ""})

    async def test_bad_arguments_send_nothing(self):
        for code, arguments in (
            ("nothing_to_change", {}),
            ("unknown_platform", {"platform": " "}),
            ("unknown_ownership", {"ownership": "mine"}),
            ("unknown_region", {"region": "mars"}),
            ("invalid_slug", {"edition_slug": ""}),
            ("conflicting_fields", {"region": "eu", "clear": ["region"]}),
            ("conflicting_fields", {"lent_to": "", "clear": ["lent_to"]}),
        ):
            with self.subTest(arguments=arguments):
                await self.fails("set_game_details", code, slug="hades--1", **arguments)
        self.assertEqual(self.calls(), [])

    async def test_an_unknown_edition_writes_nothing(self):
        self.wire(routes={"/games/slug/hades-deluxe": []})
        await self.fails("set_game_details", "edition_not_found", slug="hades--1", edition_slug="hades-deluxe")
        self.assertEqual(self.writes(), [])

    async def test_failed_lookups_write_nothing(self):
        paths = ["/games/slug/hades--1", "/user_collections", "/startup", "/games/slug/hades-deluxe"]
        await self.lookups_fail_closed("set_game_details", paths, slug="hades--1", platform="switch",
                                       edition_slug="hades-deluxe")


class AcquisitionTests(Case):
    async def test_the_calls_and_the_whole_row(self):
        await self.run_op(
            "set_game_acquisition", slug="hades--1", acquisition="bought", source="game store",
            date="2026-02-03", amount=9.99, additional_costs=1, notes="Sale", digital_service="Epic Games",
            state="New", condition="cib", condition_game="mint", condition_box="na", condition_manual="poor")
        row = {**COPY, "acquisition": "purchase", "purchase_place_id": 2, "purchase_place_name": "Game Store",
               "purchase_date": "2026-02-03", "purchase_price": 999, "additional_cost": 100,
               "acquisition_notes": "Sale", "digital_store": "epicGameStore", "state": "new", "condition": "cib",
               "condition_game": "mint", "condition_box": "na", "condition_manual": "poor"}
        self.assertEqual(self.calls(), [
            STARTUP_CALL, GAME_CALL, COPIES_CALL,
            ("GET", "/purchase_places", {"search": ["game store"], "limit": ["20"], "offset": ["0"]}, None),
            ("POST", BULK, {}, [row]),
        ])

    async def test_an_unknown_shop_is_kept_as_your_text(self):
        await self.run_op("set_game_acquisition", slug="hades--1", source=" Corner shop ")
        row = self.sent_row()
        self.assertEqual((row["purchase_place_id"], row["purchase_place_name"]), (None, "Corner shop"))

    async def test_fix1_a_failed_shop_lookup_is_not_custom_text(self):
        self.wire(fail="/purchase_places")
        await self.fails("set_game_acquisition", "api_error", slug="hades--1", source="Game Store")
        self.assertEqual(self.writes(), [])
        self.wire(routes={"/purchase_places": {"items": []}})
        await self.fails("set_game_acquisition", "unexpected_reply", slug="hades--1", source="Game Store")
        self.assertEqual(self.writes(), [])

    async def test_currency_without_decimals(self):
        self.assertEqual(collection.to_minor_units("500", "JPY"), 500)
        self.assertEqual(collection.to_minor_units("9,99", "EUR"), 999)

    async def test_clear_and_empty_texts(self):
        await self.run_op("set_game_acquisition", slug="hades--1", source="", notes="",
                          clear=["acquisition", "date", "amount", "additional_costs", "digital_service", "state",
                                 "condition", "condition_game", "condition_box", "condition_manual"])
        row = self.sent_row()
        self.assertEqual(
            {k: v for k, v in row.items() if k not in COPY or k == "notes"},
            {"notes": "", "purchase_place_id": None, "purchase_place_name": None, "acquisition_notes": "",
             "acquisition": None, "purchase_date": None, "purchase_price": None, "additional_cost": None,
             "digital_store": None, "state": None, "condition": None, "condition_game": None,
             "condition_box": None, "condition_manual": None})
        self.assertEqual(row["site_extra"], 1)

    async def test_bad_arguments_send_nothing(self):
        for code, arguments in (
            ("nothing_to_change", {}),
            ("unknown_acquisition", {"acquisition": "stolen"}),
            ("unknown_digital_service", {"digital_service": "zzz"}),
            ("invalid_date", {"date": "soon"}),
            ("unknown_state", {"state": "worn"}),
            ("unknown_condition", {"condition": "bad"}),
            ("unknown_condition_game", {"condition_game": "bad"}),
            ("unknown_condition_box", {"condition_box": "bad"}),
            ("unknown_condition_manual", {"condition_manual": "bad"}),
            ("conflicting_fields", {"amount": 1, "clear": ["amount"]}),
            ("invalid_input", {"amount": -1}),
            ("invalid_input", {"additional_costs": "inf"}),
        ):
            with self.subTest(arguments=arguments):
                await self.fails("set_game_acquisition", code, slug="hades--1", **arguments)
        self.assertEqual(self.calls(), [])

    async def test_failed_lookups_write_nothing(self):
        await self.lookups_fail_closed("set_game_acquisition", ["/games/slug/hades--1", "/user_collections"],
                                       slug="hades--1", amount=1)


class ContentTests(Case):
    async def test_the_calls_the_whole_row_and_the_reply(self):
        self.wire(routes={"/user_collections": [{**COPY, "additions": [{"game_id": 5, "completion": None}]}]})
        out = await self.run_op("add_copy_content", slug="hades--1", names=["extra", "Hunter Skin", "Nope"],
                                completion="completed")
        row = {**COPY, "additions": [{"game_id": 5, "completion": None}, {"game_id": 4, "completion": "completed"}]}
        self.assertEqual(self.calls(), [
            STARTUP_CALL, GAME_CALL, COPIES_CALL, RELATED_CALL, ("POST", BULK, {}, [row]),
        ])
        self.assertEqual(out["changed"], ["additions"])
        self.assertEqual(out["results"], [
            {"name": "extra", "status": "added", "game": DLC_LINE},
            {"name": "Hunter Skin", "status": "already_owned", "game": PACK_LINE},
            {"name": "Nope", "status": "not_found"},
        ])

    async def test_add_ons_have_no_completion(self):
        await self.run_op("add_copy_content", slug="hades--1", names=["5", "4"])
        self.assertEqual(self.sent_row()["additions"],
                         [{"game_id": 5, "completion": None}, {"game_id": 4, "completion": "notStarted"}])

    async def test_nothing_new_sends_nothing_and_ambiguous_names_are_reported(self):
        other = {**DLC, "id": 6, "name": "Hades: Extra Two"}
        self.wire(routes={"/games/3/categories": [DLC, other]})
        out = await self.run_op("add_copy_content", slug="hades--1", names=["ext"])
        self.assertEqual((out["changed"], out["results"][0]["status"], self.writes()), ([], "ambiguous", []))

    async def test_bad_arguments_send_nothing(self):
        await self.fails("add_copy_content", "no_names", slug="hades--1", names=[" "])
        await self.fails("add_copy_content", "unknown_completion", slug="hades--1", names=["a"], completion="x")
        await self.fails("add_copy_content", "invalid_input", slug="hades--1", names="a")
        self.assertEqual(self.calls(), [])

    async def test_failed_lookups_write_nothing(self):
        paths = ["/games/slug/hades--1", "/user_collections", "/games/3/categories"]
        await self.lookups_fail_closed("add_copy_content", paths, slug="hades--1", names=["extra"])


if __name__ == "__main__":
    unittest.main()
