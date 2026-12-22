"""Operations of ops/reviews.py: the calls they send, their replies, failures and approvals."""
from __future__ import annotations

import unittest

from fakes import FakeTransport, signed_in_client, use_temp_config

from infinitebacklog_mcp import registry
from infinitebacklog_mcp.ops import reviews  # noqa: F401  (registers the operations)
from infinitebacklog_mcp.registry import OpError

GAME = {"id": 3, "name": "Hades", "slug": "hades--1", "category": 0, "first_release_date": 1600000000,
        "platforms": [6, 130]}
LINE = {"id": 3, "name": "Hades", "slug": "hades--1", "year": 2020, "category": "main_game"}
COPY = {"id": 11, "game_id": 3, "platform_id": 130, "edition_id": 9, "acquisition": "gift",
        "completion": "completed", "playtime": 60}
REVIEW_PATH = "/users/tester/reviews/hades--1"
LONG = "<p>" + "a" * 900 + "</p>"
IMAGES = [{"id": 1, "url": "one.png"}]
STORED = {
    "id": 8, "game_id": 3, "edition_id": 2, "platform_id": 6, "title": "Old title", "content": LONG,
    "pros": ["p"], "cons": ["c"], "language": "de", "acquisition": "purchase", "completion": "unfinished",
    "playtime": 30, "score": 7, "mature_content": True, "spoilers": True, "published": True, "visual": 8,
    "story": None, "gameplay": 9, "sound": None, "accessibility": None, "images": IMAGES,
}
KEPT = {k: v for k, v in STORED.items() if k != "id"} | {"post_feed": False}
NEW = {
    "visual": None, "story": None, "gameplay": None, "sound": None, "accessibility": None, "game_id": 3,
    "edition_id": 9, "platform_id": 130, "title": None, "content": "<p>Short.</p>", "pros": [], "cons": [],
    "language": "en", "acquisition": "gift", "completion": "completed", "playtime": 60, "score": None,
    "spoilers": False, "mature_content": False, "post_feed": False, "published": False, "images": [],
}
URL = "https://infinitebacklog.net/users/tester/reviews/hades--1"

GAME_CALL = ("GET", "/games/slug/hades--1", {}, None)
COPIES_CALL = ("GET", "/user_collections", {"user_id": ["7"], "game_id": ["3"]}, None)
REVIEW_CALL = ("GET", REVIEW_PATH, {}, None)
RATING_CALL = ("GET", "/ratings", {"user_id": ["7"], "game_id": ["3"]}, None)


class Case(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        use_temp_config(self)
        self.asked = []
        self.wire()

    def wire(self, fail=None, review=None, rating=None, refuse=False, approver=True):
        async def ask(request):
            self.asked.append(request)
            # The write lock must be free while the user decides.
            async with self.client.write_lock():
                pass
            if refuse:
                raise OpError("approval_refused", "No.", failure="input")

        self.net = FakeTransport()
        self.client = signed_in_client(self.net, approver=ask if approver else None)
        table = {"/games/slug/hades--1": [GAME], "/user_collections": [COPY], REVIEW_PATH: review,
                 "/ratings": rating}
        for path, reply in table.items():
            if path == fail:
                self.net.on("GET", path, {"down": True}, status=500)
            else:
                self.net.on("GET", path, reply)
        self.net.on("POST", "/reviews/", lambda call: {"id": 20, **call.body})
        self.net.on("PUT", "/reviews/8", lambda call: {"id": 8, **call.body})
        self.net.on("POST", "/ratings", lambda call: {"id": 30, **call.body})
        self.net.on("PUT", "/ratings/5", lambda call: {"id": 5, **call.body})

    def calls(self):
        return [(c.method, c.path, c.params, c.body) for c in self.net.calls]

    def writes(self):
        return [c for c in self.net.calls if c.method != "GET"]

    async def run_op(self, name, **arguments):
        return await registry.get(name).run(self.client, {"slug": "hades--1", **arguments})

    async def fails(self, name, code, **arguments):
        with self.assertRaises(OpError) as caught:
            await self.run_op(name, **arguments)
        self.assertEqual(caught.exception.code, code)
        return caught.exception


class RatingTests(Case):
    async def test_a_first_rating(self):
        out = await self.run_op("set_rating", score=9, audio=8, playability=7)
        body = {"game_id": 3, "score": 9, "gameplay": None, "story": None, "visual": None, "sound": 8,
                "accessibility": 7}
        self.assertEqual(self.calls(), [GAME_CALL, RATING_CALL, ("POST", "/ratings", {}, body)])
        self.assertEqual(out, {"game": LINE, "rating": {
            "id": 30, "score": 9, "sound": 8, "accessibility": 7, "label": "Amazing"}})

    async def test_an_edit_keeps_what_is_left_out(self):
        self.wire(rating={"id": 5, "score": 6, "story": 4, "user_id": 7})
        await self.run_op("set_rating", gameplay=10)
        body = {"game_id": 3, "score": 6, "gameplay": 10, "story": 4, "visual": None, "sound": None,
                "accessibility": None}
        self.assertEqual(self.calls()[-1], ("PUT", "/ratings/5", {}, body))

    async def test_a_404_or_empty_reply_means_no_rating_yet(self):
        for label, reply, status in (("404", None, 404), ("null", None, 200), ("empty list", [], 200),
                                     ("empty object", {}, 200)):
            with self.subTest(label):
                self.net = FakeTransport()
                self.client = signed_in_client(self.net)
                self.net.on("GET", "/games/slug/hades--1", [GAME])
                self.net.on("GET", "/ratings", reply, status=status)
                self.net.on("POST", "/ratings", lambda call: call.body)
                await self.run_op("set_rating", score=5)
                self.assertEqual(len(self.writes()), 1)

    async def test_fix1_a_failed_rating_lookup_does_not_create_a_second_rating(self):
        self.wire(fail="/ratings")
        await self.fails("set_rating", "api_error", score=9)
        self.assertEqual(self.writes(), [])
        self.wire(rating="<html>")
        await self.fails("set_rating", "unexpected_reply", score=9)
        self.assertEqual(self.writes(), [])

    async def test_bad_arguments_send_nothing(self):
        await self.fails("set_rating", "nothing_to_change")
        for arguments in ({"score": 0}, {"score": 11}, {"story": 7.5}):
            await self.fails("set_rating", "invalid_input", **arguments)
        self.assertEqual(self.calls(), [])

    async def test_a_new_rating_needs_the_overall_score(self):
        await self.fails("set_rating", "score_required", story=5)
        self.assertEqual(self.writes(), [])

    async def test_a_failed_game_lookup_writes_nothing(self):
        self.wire(fail="/games/slug/hades--1")
        await self.fails("set_rating", "api_error", score=9)
        self.assertEqual(self.writes(), [])


class NewReviewTests(Case):
    async def test_a_draft_is_saved_without_asking(self):
        out = await self.run_op("save_review", body="Short.")
        self.assertEqual(self.calls(), [GAME_CALL, COPIES_CALL, REVIEW_CALL, ("POST", "/reviews/", {}, NEW)])
        self.assertEqual(self.asked, [])
        self.assertEqual(out, {"game": LINE, "review_id": 20, "published": False, "status": "created",
                               "chars": 6, "url": URL})

    async def test_no_copy_is_fine(self):
        self.net = FakeTransport()
        self.client = signed_in_client(self.net)
        self.net.on("GET", "/games/slug/hades--1", [GAME])
        self.net.on("GET", "/user_collections", [])
        self.net.on("GET", REVIEW_PATH, None, status=404)
        self.net.on("POST", "/reviews/", lambda call: call.body)
        await self.run_op("save_review", body="Short.")
        self.assertEqual(self.writes()[0].body, {
            **NEW, "edition_id": None, "platform_id": 6, "acquisition": "purchase", "completion": "unfinished",
            "playtime": 0})

    async def test_publishing_asks_with_a_preview_and_then_reads_again(self):
        out = await self.run_op("save_review", body="b" * 900, title="Fine title", score=8, publish=True)
        (request,) = self.asked
        self.assertEqual((request.risk, request.title), ("publish", "Publish your review of Hades"))
        self.assertEqual(request.preview, {
            "game": "Hades", "change": "new review", "title": "Fine title", "score": 8, "characters": 900,
            "text_start": "b" * 200})
        self.assertEqual([c[:2] for c in self.calls()], [
            GAME_CALL[:2], COPIES_CALL[:2], REVIEW_CALL[:2], COPIES_CALL[:2], REVIEW_CALL[:2],
            ("POST", "/reviews/")])
        self.assertEqual((out["published"], out["status"]), (True, "created"))

    async def test_a_refusal_writes_nothing(self):
        self.wire(refuse=True)
        await self.fails("save_review", "approval_refused", body="b" * 900, score=8, publish=True)
        self.assertEqual((len(self.asked), self.writes()), (1, []))

    async def test_without_a_way_to_ask_nothing_is_published(self):
        self.wire(approver=False)
        await self.fails("save_review", "approval_unavailable", body="b" * 900, score=8, publish=True)
        self.assertEqual(self.writes(), [])

    async def test_public_checks(self):
        await self.fails("save_review", "too_short_to_publish", body="b" * 799, score=8, publish=True)
        await self.fails("save_review", "score_required_to_publish", body="b" * 900, publish=True)
        self.assertEqual((self.asked, self.writes()), ([], []))

    async def test_a_new_review_needs_text(self):
        for arguments in ({"score": 5}, {"body": "  "}):
            await self.fails("save_review", "body_required", **arguments)
        self.assertEqual(self.writes(), [])


class EditReviewTests(Case):
    def setUp(self):
        super().setUp()
        self.wire(review=STORED)

    async def test_fix2_editing_a_public_review_keeps_it_public_with_its_flags_and_images(self):
        out = await self.run_op("save_review", title="New title")
        self.assertEqual(self.writes()[0].body, {**KEPT, "title": "New title"})
        self.assertEqual(self.asked[0].preview["change"], "edit of a public review")
        self.assertEqual((out["status"], out["published"], out["review_id"]), ("updated", True, 8))

    async def test_fix2_a_draft_keeps_its_flags_and_images_and_nobody_is_asked(self):
        self.wire(review={**STORED, "published": False})
        await self.run_op("save_review", score=10)
        self.assertEqual(self.writes()[0].body, {**KEPT, "score": 10, "published": False})
        self.assertEqual(self.asked, [])

    async def test_only_publish_false_turns_it_into_a_draft(self):
        await self.run_op("save_review", publish=False, spoilers=False, pros=[], cons=[" new ", ""])
        self.assertEqual(self.writes()[0].body,
                         {**KEPT, "published": False, "spoilers": False, "pros": [], "cons": ["new"]})
        self.assertEqual(self.asked, [])

    async def test_a_draft_going_public(self):
        self.wire(review={**STORED, "published": False})
        await self.run_op("save_review", publish=True)
        self.assertEqual(self.asked[0].preview["change"], "draft going public")
        self.assertTrue(self.writes()[0].body["published"])

    async def test_a_given_copy_sets_platform_and_edition(self):
        await self.run_op("save_review", collection_id=11)
        body = self.writes()[0].body
        self.assertEqual((body["platform_id"], body["edition_id"]), (130, 9))

    async def test_an_unknown_copy_writes_nothing(self):
        await self.fails("save_review", "collection_id_not_found", title="New title", collection_id=12)
        self.assertEqual(self.writes(), [])

    async def test_a_stored_public_review_that_is_too_short(self):
        self.wire(review={**STORED, "content": "<p>tiny</p>"})
        await self.fails("save_review", "too_short_to_publish", title="New title")
        self.assertEqual((self.asked, self.writes()), ([], []))

    async def test_a_record_without_its_text_or_flag_is_not_overwritten(self):
        for missing in ("content", "published"):
            with self.subTest(missing=missing):
                self.wire(review={k: v for k, v in STORED.items() if k != missing})
                await self.fails("save_review", "unexpected_reply", title="New title")
                self.assertEqual(self.writes(), [])

    async def test_a_change_made_while_you_were_asked_stops_the_save(self):
        self.net = FakeTransport()

        async def ask(request):
            self.asked.append(request)

        self.client = signed_in_client(self.net, approver=ask)
        self.net.on("GET", "/games/slug/hades--1", [GAME])
        self.net.on("GET", "/user_collections", [COPY])
        self.net.on("GET", REVIEW_PATH, STORED)
        self.net.on("GET", REVIEW_PATH, {**STORED, "content": LONG + "<p>more</p>"})
        await self.fails("save_review", "review_changed", title="New title")
        self.assertEqual(self.writes(), [])

    async def test_fix1_a_failed_review_lookup_does_not_create_a_second_review(self):
        self.wire(fail=REVIEW_PATH)
        await self.fails("save_review", "api_error", body="Short.")
        self.assertEqual(self.writes(), [])

    async def test_failed_lookups_write_nothing(self):
        for path in ("/games/slug/hades--1", "/user_collections", REVIEW_PATH):
            with self.subTest(path=path):
                self.wire(fail=path, review=STORED)
                await self.fails("save_review", "api_error", title="New title")
                self.assertEqual((self.asked, self.writes()), ([], []))

    async def test_bad_arguments_send_nothing(self):
        for code, arguments in (
            ("nothing_to_change", {}),
            ("invalid_title", {"title": "abc"}),
            ("unknown_completion", {"completion": "all"}),
            ("unknown_acquisition", {"acquisition": "stolen"}),
            ("invalid_input", {"score": 11}),
            ("invalid_input", {"pros": "a"}),
        ):
            with self.subTest(arguments=arguments):
                await self.fails("save_review", code, **arguments)
        self.assertEqual(self.calls(), [])


if __name__ == "__main__":
    unittest.main()
