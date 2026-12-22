"""The client: the rules of api(), the lookups, the session, and that nothing secret gets out."""
from __future__ import annotations

import ast
import asyncio
import json
import logging
import threading
import time
import traceback
import unittest
from pathlib import Path
from unittest.mock import patch

from fakes import (
    ACCESS,
    ACTION_PATH,
    ACTION_URL,
    AUTH_PATH,
    LOGOUT_PATH,
    ME_PATH,
    REFRESH,
    TOKEN_PATH,
    FakeTransport,
    MemoryKeyring,
    signed_in_client,
    temp_dir,
    use_temp_config,
)
from keyring.errors import KeyringError
from test_store import run_two

from infinitebacklog_mcp import client as client_mod
from infinitebacklog_mcp.auth import REDIRECT_URI, Tokens, renew, sign_in
from infinitebacklog_mcp.client import (
    ApiResult,
    GameCopy,
    IBClient,
    User,
    build_path,
    clean_slug,
    pick_row,
    user_id_from_search,
)
from infinitebacklog_mcp.registry import ApprovalRequest, OpError
from infinitebacklog_mcp.security import SecurityError
from infinitebacklog_mcp.store import FileLock, Session, SessionStore
from infinitebacklog_mcp.transport import NetworkError, Response

ME = {"id": 7, "username": "tester", "settings": {"preferences": {"review_language": "de"}}, "currency": "EUR"}
NEW_TOKENS = {"access_token": "access-2", "refresh_token": "refresh-2", "expires_in": 1800}
SLUG_PATH = "/games/slug/hades--1"
GAME = {"id": 3, "name": "Hades", "slug": "hades--1"}
COPY = {"id": 11, "game_id": 3, "platform_id": 6, "status": "playing"}
SHIPPED_DELAY_S = client_mod.RETRY_DELAY_S  # read before any test shortens it


class Case(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.folder = use_temp_config(self)
        self.net = FakeTransport()
        self.client = signed_in_client(self.net)
        delay = patch.object(client_mod, "RETRY_DELAY_S", 0)
        delay.start()
        self.addCleanup(delay.stop)

    def signed_out_client(self, **options) -> IBClient:
        return IBClient(self.net, SessionStore(MemoryKeyring()), **options)

    def expire(self, seconds_left: float = 30) -> None:
        self.client.store.save(Session(Tokens(ACCESS, REFRESH, time.time() + seconds_left), 7, "tester"))

    def bearer(self, call) -> str:
        return call.headers.get("Authorization", "")

    async def fails(self, awaitable, code, failure=None) -> OpError:
        with self.assertRaises(OpError) as caught:
            await awaitable
        self.assertEqual(caught.exception.code, code)
        if failure:
            self.assertEqual(caught.exception.failure, failure)
        return caught.exception


class ApiRuleTests(Case):
    async def test_rule_1_a_call_off_the_allowlist_is_refused_before_anything_is_sent(self):
        self.expire()
        for method, path in (("PUT", "/users/1001"), ("GET", "https://evil.example/api"), ("POST", "/feed")):
            with self.subTest(path=path), self.assertRaises(SecurityError):
                await self.client.api(method, path)
        self.assertEqual(self.net.calls, [])

    async def test_rule_2_network_and_keyring_work_runs_off_the_event_loop(self):
        threads = []
        real_load = self.client.store.load

        def load():
            threads.append(threading.current_thread())
            return real_load()

        def reply(call):
            threads.append(threading.current_thread())
            return []

        self.net.on("GET", "/games", reply)
        with patch.object(self.client.store, "load", load):
            await self.client.api("GET", "/games")
        self.assertEqual(len(threads), 2)
        self.assertNotIn(threading.main_thread(), threads)

    async def test_rule_3_every_call_reads_the_store_so_a_sign_out_elsewhere_counts_at_once(self):
        self.net.on("GET", "/games", [])
        await self.client.api("GET", "/games")
        self.client.store.clear()
        await self.fails(self.client.api("GET", "/games"), "not_logged_in", "sign_in")
        self.assertEqual(len(self.net.calls), 1)

    async def test_rule_4_required_optional_and_none_and_when_the_prompt_is_used(self):
        self.net.on("GET", "/games", [])
        await self.client.api("GET", "/games", auth="none")
        await self.client.api("GET", "/games", auth="optional")
        await self.client.api("GET", "/games")
        self.assertEqual([self.bearer(c) for c in self.net.calls], ["", f"Bearer {ACCESS}", f"Bearer {ACCESS}"])

        asked = []

        async def prompt():
            asked.append(1)

        client = self.signed_out_client(sign_in_prompt=prompt)
        await client.api("GET", "/games", auth="optional")
        await client.api("GET", "/games", auth="none")
        self.assertEqual(asked, [])  # a public read never prompts
        self.assertEqual(self.bearer(self.net.calls[-2]), "")
        error = await self.fails(client.api("GET", "/games"), "not_logged_in", "sign_in")
        self.assertEqual(error.hint, "Run ibl login in a terminal.")
        self.assertEqual(asked, [1])
        await self.fails(self.signed_out_client().api("GET", "/games"), "not_logged_in")

    async def test_rule_4_a_prompt_that_signs_in_lets_the_call_go_on(self):
        self.net.on("GET", "/games", [])

        async def prompt():
            client.store.save(Session(Tokens("from-prompt", "r", time.time() + 1800), 7, "tester"))

        client = self.signed_out_client(sign_in_prompt=prompt)
        await client.api("GET", "/games")
        self.assertEqual(self.bearer(self.net.calls[0]), "Bearer from-prompt")

    async def test_rule_4_an_expired_session_is_cleared_and_counts_as_no_session(self):
        self.net.on("POST", TOKEN_PATH, {}, status=400)
        self.net.on("GET", "/games", [])
        self.expire()
        await self.client.api("GET", "/games", auth="optional")
        self.assertEqual(self.bearer(self.net.calls[-1]), "")
        self.assertIsNone(self.client.store.load())
        self.expire()
        await self.fails(self.client.api("GET", "/games"), "not_logged_in")

    async def test_rule_4_a_public_read_works_without_a_keyring(self):
        self.net.on("GET", "/games", [])
        with patch.object(self.client.store, "backend") as broken:
            broken.get_password.side_effect = KeyringError("locked")
            await self.client.api("GET", "/games", auth="optional")
            await self.fails(self.client.api("GET", "/games"), "keyring_unavailable", "sign_in")
        self.assertEqual([self.bearer(c) for c in self.net.calls], [""])

    async def test_rule_5_a_token_with_a_minute_or_less_is_renewed_and_saved_first(self):
        self.net.on("POST", TOKEN_PATH, NEW_TOKENS)
        self.net.on("GET", "/games", [])
        self.expire(120)
        await self.client.api("GET", "/games")
        self.assertEqual(self.net.seen("POST", TOKEN_PATH), [])
        self.expire(59)
        await self.client.api("GET", "/games")
        self.assertEqual(self.net.seen("POST", TOKEN_PATH)[0].body["refresh_token"], REFRESH)
        self.assertEqual(self.bearer(self.net.calls[-1]), "Bearer access-2")
        stored = self.client.store.load()
        self.assertEqual((stored.tokens.refresh_token, stored.user_id, stored.username), ("refresh-2", 7, "tester"))
        self.assertTrue((self.folder / "session.lock").exists())

    async def test_rule_5_a_renewal_made_by_someone_else_is_used(self):
        self.net.on("GET", "/games", [])
        self.expire()
        real_load = self.client.store.load
        reads = []

        def load():
            if reads:
                self.client.store.save(Session(Tokens("theirs", "r2", time.time() + 1800), 7, "tester"))
            reads.append(1)
            return real_load()

        with patch.object(self.client.store, "load", load):
            await self.client.api("GET", "/games")
        self.assertEqual([c.path for c in self.net.calls], ["/games"])
        self.assertEqual(self.bearer(self.net.calls[0]), "Bearer theirs")

    async def test_rule_5_a_network_error_during_renewal_keeps_the_session(self):
        self.net.on("POST", TOKEN_PATH, NetworkError("lost"))
        self.expire()
        await self.fails(self.client.api("GET", "/games"), "network_error", "network")
        self.assertEqual(self.client.store.load().tokens.refresh_token, REFRESH)
        self.assertEqual(len(self.net.calls), 1)

    async def test_rule_6_a_401_renews_once_and_repeats_once(self):
        self.net.on("POST", TOKEN_PATH, NEW_TOKENS)
        self.net.on("POST", "/user_collections/bulk", {}, status=401)
        self.net.on("POST", "/user_collections/bulk", [COPY])
        self.assertEqual(await self.client.save_copies([COPY]), [COPY])
        self.assertEqual([self.bearer(c) for c in self.net.seen("POST", "/user_collections/bulk")],
                         [f"Bearer {ACCESS}", "Bearer access-2"])
        self.assertEqual(len(self.net.seen("POST", TOKEN_PATH)), 1)

    async def test_rule_6_a_second_401_is_not_logged_in(self):
        self.net.on("POST", TOKEN_PATH, NEW_TOKENS)
        self.net.on("GET", "/games", None, status=401)
        error = await self.fails(self.client.api("GET", "/games", action="look"), "not_logged_in", "sign_in")
        self.assertEqual(error.details, {"action": "look", "status": 401})
        self.assertEqual((len(self.net.seen("GET", "/games")), len(self.net.seen("POST", TOKEN_PATH))), (2, 1))

    async def test_rule_7_get_put_and_delete_are_tried_twice_and_a_second_apart(self):
        for method, path in (("GET", "/games"), ("PUT", "/lists/1"), ("DELETE", "/lists/1")):
            with self.subTest(method=method):
                self.net.on(method, path, NetworkError("lost"))
                self.net.on(method, path, {"ok": True})
                waits = []

                async def sleep(seconds):
                    waits.append(seconds)

                with patch.object(client_mod, "RETRY_DELAY_S", 1.0), patch.object(client_mod.asyncio, "sleep", sleep):
                    await self.client.api(method, path)
                self.assertEqual((len(self.net.seen(method, path)), waits), (2, [1.0]))
        self.net.on("GET", "/startup", NetworkError("lost"))
        await self.fails(self.client.api("GET", "/startup"), "network_error", "network")
        self.assertEqual(len(self.net.seen("GET", "/startup")), 2)

    def test_rule_7_the_wait_before_the_second_try_is_one_second(self):
        self.assertEqual(SHIPPED_DELAY_S, 1.0)

    async def test_rule_7_post_and_patch_are_never_repeated_and_say_the_change_may_be_saved(self):
        for method, path in (("POST", "/lists"), ("PATCH", "/user_collection_playthroughs/1")):
            with self.subTest(method=method):
                self.net.on(method, path, NetworkError("lost"))
                error = await self.fails(self.client.api(method, path, body={}), "network_error", "network")
                self.assertIn("may still have been saved", error.message)
                self.assertIn("Check", error.hint)
                self.assertEqual(len(self.net.seen(method, path)), 1)

    async def test_rule_8_other_statuses_raise_with_the_ported_codes_and_details(self):
        forbidden = {"errors": [{"code": "FORBIDDEN", "property": "role", "message": "no", "extra": "drop"}]}
        cases = (
            (403, forbidden, "feature_locked", "api"),
            (403, {"message": "no"}, "api_error", "api"),
            (404, None, "api_error", "not_found"),
            (422, forbidden, "api_error", "api"),
            (500, "x" * 500, "api_error", "api"),
            (302, "", "api_error", "api"),
        )
        for status, data, code, failure in cases:
            with self.subTest(status=status, code=code):
                net = FakeTransport()
                net.on("GET", "/games", data, status=status)
                client = signed_in_client(net)
                error = await self.fails(client.api("GET", "/games", action="look"), code, failure)
                self.assertEqual((error.details["action"], error.details["status"]), ("look", status))
                self.assertTrue(error.hint)
        self.net.on("GET", "/games", forbidden, status=403)
        error = await self.fails(self.client.api("GET", "/games"), "feature_locked")
        self.assertEqual(error.details["errors"], [{"code": "FORBIDDEN", "property": "role", "message": "no"}])
        self.net.on("GET", "/lists", Response(500, {}, b"y" * 500))
        error = await self.fails(self.client.api("GET", "/lists"), "api_error")
        self.assertEqual(error.details["errors"], "y" * 300)

    async def test_rule_9_missing_ok_turns_only_a_404_into_an_empty_result(self):
        self.net.on("GET", "/games/1", {"errors": []}, status=404)
        self.assertEqual(await self.client.api("GET", "/games/1", missing_ok=True), ApiResult(None, 404, None))
        self.net.on("GET", "/games/2", {}, status=500)
        await self.fails(self.client.api("GET", "/games/2", missing_ok=True), "api_error")

    async def test_a_success_carries_data_status_and_total(self):
        self.net.on("GET", "/user_collections", [COPY], total=41)
        result = await self.client.api("GET", "/user_collections", params={"user_id": 7, "skip": None, "ids": [1, 2]})
        self.assertEqual(result, ApiResult([COPY], 200, 41))
        self.assertEqual(self.net.calls[0].params, {"user_id": ["7"], "ids[]": ["1", "2"]})


class LookupTests(Case):
    """A failed lookup must never read as "not there", or a second copy of a game gets made."""

    def lookups(self):
        return (
            ("GET", SLUG_PATH, lambda: self.client.game("hades--1")),
            ("GET", "/user_collections", lambda: self.client.copies(3)),
            ("GET", "/games/3/categories", lambda: self.client.related_games(3)),
            ("GET", "/startup", lambda: self.client.platforms()),
        )

    async def test_a_500_and_a_network_error_raise_on_each_lookup(self):
        for method, path, call in self.lookups():
            for reply, status, code in ((None, 500, "api_error"), (NetworkError("lost"), 200, "network_error")):
                with self.subTest(path=path, code=code):
                    self.net = FakeTransport()
                    self.client = signed_in_client(self.net)
                    self.net.on(method, path, reply, status=status)
                    await self.fails(call(), code)

    async def test_a_404_or_an_empty_list_or_null_reads_as_absent(self):
        for reply, status in (([], 200), (None, 200), ({}, 404)):
            with self.subTest(reply=reply, status=status):
                net = FakeTransport()
                client = signed_in_client(net)
                for path in (SLUG_PATH, "/user_collections", "/games/3/categories"):
                    net.on("GET", path, reply, status=status)
                error = await self.fails(client.game("hades--1"), "game_not_found", "not_found")
                self.assertEqual(error.details, {"slug": "hades--1"})
                self.assertEqual(await client.copies(3), [])
                self.assertEqual(await client.related_games(3), [])

    async def test_anything_else_with_status_200_is_an_unexpected_reply(self):
        for reply in ({"rows": []}, "<html>maintenance</html>", 5, ["junk"]):
            with self.subTest(reply=reply):
                net = FakeTransport()
                client = signed_in_client(net)
                for path in (SLUG_PATH, "/user_collections", "/games/3/categories", "/startup"):
                    net.on("GET", path, reply)
                for call in (client.game("hades--1"), client.copies(3), client.related_games(3), client.platforms()):
                    await self.fails(call, "unexpected_reply", "api")

    async def test_game_reads_one_record_from_a_list_or_an_object(self):
        self.net.on("GET", SLUG_PATH, [GAME])
        self.net.on("GET", SLUG_PATH, GAME)
        self.assertEqual(await self.client.game("/games/hades--1"), GAME)
        self.assertEqual(await self.client.game("hades--1", full=True), GAME)
        self.assertEqual([c.params for c in self.net.calls], [{}, {"expand": ["full"]}])

    async def test_a_game_is_a_public_read(self):
        asked = []

        async def prompt():
            asked.append(1)

        self.net.on("GET", SLUG_PATH, [GAME])
        self.net.on("GET", "/games/3/categories", [])
        self.net.on("GET", "/startup", {"platforms": []})
        client = self.signed_out_client(sign_in_prompt=prompt)
        await client.game("hades--1")
        await client.related_games(3)
        await client.platforms()
        self.assertEqual((asked, [self.bearer(c) for c in self.net.calls]), ([], ["", "", ""]))
        self.assertEqual(self.net.calls[1].params["category[]"], [str(n) for n in range(15)])

    async def test_platforms_are_cached_only_after_success(self):
        self.net.on("GET", "/startup", {}, status=500)
        self.net.on("GET", "/startup", {"platforms": [{"id": 6, "name": "Windows PC"}]})
        await self.fails(self.client.platforms(), "api_error")
        first = await self.client.platforms()
        first.clear()
        self.assertEqual(await self.client.platforms(), [{"id": 6, "name": "Windows PC"}])
        self.assertEqual(len(self.net.calls), 2)

    async def test_game_copy_returns_user_game_and_the_chosen_copy(self):
        second = {**COPY, "id": 12}
        self.net.on("GET", SLUG_PATH, [GAME])
        self.net.on("GET", "/user_collections", [COPY, second])
        for wanted in (12, "12"):
            found = await self.client.game_copy("hades--1", wanted)
            self.assertEqual(found, GameCopy(User(7, "tester", "en", None), "hades--1", GAME, 3, [COPY, second],
                                             second))
        self.assertEqual(self.net.seen("GET", "/user_collections")[0].params, {"user_id": ["7"], "game_id": ["3"]})

    async def test_game_copy_says_which_copy_problem_it_met(self):
        self.net.on("GET", SLUG_PATH, [GAME])
        for rows, wanted, code, failure in (
            ([], None, "not_in_collection", "not_found"),
            ([COPY, {**COPY, "id": 12}], None, "collection_id_required", "input"),
            ([COPY], 99, "collection_id_not_found", "not_found"),
            ([COPY], 0, "collection_id_not_found", "not_found"),
        ):
            with self.subTest(code=code, wanted=wanted):
                net = FakeTransport()
                net.on("GET", SLUG_PATH, [GAME])
                net.on("GET", "/user_collections", rows)
                net.on("GET", "/startup", {"platforms": [{"id": COPY["platform_id"], "name": "Windows PC"}]})
                error = await self.fails(signed_in_client(net).game_copy("hades--1", wanted), code, failure)
                self.assertEqual(error.details["slug"], "hades--1")
                if code != "not_in_collection":
                    self.assertEqual([c["id"] for c in error.details["copies"]], [r["id"] for r in rows])
                    first = error.details["copies"][0]
                    self.assertEqual((first["platform"], first["status_name"]), ("Windows PC", "Playing"))

    async def test_a_choice_of_copies_survives_a_failed_platform_lookup(self):
        self.net.on("GET", SLUG_PATH, [GAME])
        self.net.on("GET", "/user_collections", [COPY, {**COPY, "id": 12}])
        self.net.on("GET", "/startup", {"error": "down"}, status=500)
        error = await self.fails(self.client.game_copy("hades--1"), "collection_id_required", "input")
        self.assertEqual([c["id"] for c in error.details["copies"]], [COPY["id"], 12])

    async def test_a_missing_game_raises_before_the_collection_is_read(self):
        self.net.on("GET", SLUG_PATH, [])
        await self.fails(self.client.game_copy("hades--1"), "game_not_found")
        self.assertEqual([c.path for c in self.net.calls], [SLUG_PATH])


class HelperTests(unittest.TestCase):
    def test_build_path_matches_axios_arrays(self):
        self.assertEqual(build_path("/games/1/categories", {"category": [0, 1]}),
                         "/games/1/categories?category%5B%5D=0&category%5B%5D=1")
        self.assertEqual(build_path("/x", {"a": None, "b": "", "c": True}), "/x?c=true")

    def test_clean_slug_accepts_the_usual_forms_and_refuses_others(self):
        for given in ("hades--1", "/games/hades--1", "https://infinitebacklog.net/games/hades--1?tab=1",
                      "/users/someone/collection/hades--1"):
            self.assertEqual(clean_slug(given), "hades--1")
        for bad in ("", "../x", "https://evil.example/games/hades"):
            with self.subTest(bad=bad), self.assertRaises(SecurityError):
                clean_slug(bad)

    def test_pick_row_and_user_id_from_search(self):
        self.assertEqual(pick_row([COPY]), COPY)
        self.assertEqual(pick_row([COPY], ""), COPY)
        with self.assertRaises(SecurityError):
            pick_row([COPY], "abc")
        rows = [{"id": 1, "username": "someone_else"}, {"id": 2002, "username": "Example_User"}]
        self.assertEqual(user_id_from_search("example_user", rows), 2002)
        self.assertEqual(user_id_from_search("example_user", rows[:1]), 0)
        self.assertEqual(user_id_from_search("example_user", None), 0)


class SessionTests(Case):
    def service(self, me=ME):
        state = {}

        def form(call):
            state["value"] = call.params["state"][0]
            return Response(200, {}, f'<form id="kc-form-login" action="{ACTION_URL}">'.encode())

        def redirect(call):
            return Response(302, {"location": f"{REDIRECT_URI}?state={state['value']}&code=c"}, b"")

        self.net.on("GET", AUTH_PATH, form)
        self.net.on("POST", ACTION_PATH, redirect)
        self.net.on("POST", TOKEN_PATH, NEW_TOKENS)
        self.net.on("GET", ME_PATH, me)
        self.net.on("POST", LOGOUT_PATH, None, status=204)

    async def test_sign_in_reads_the_user_and_saves_the_session(self):
        self.service()
        client = self.signed_out_client()
        self.assertFalse(client.signed_in())
        self.assertEqual(await client.sign_in("tester", "pw"), User(7, "tester", "de", "EUR"))
        self.assertTrue(client.signed_in())
        stored = client.store.load()
        self.assertEqual((stored.tokens.access_token, stored.username, stored.review_language, stored.currency),
                         ("access-2", "tester", "de", "EUR"))
        self.assertEqual(self.bearer(self.net.seen("GET", ME_PATH)[0]), "Bearer access-2")

    async def test_a_sign_in_that_cannot_finish_saves_nothing_and_revokes_the_new_token(self):
        for me in (NetworkError("lost"), {"username": "no id"}):
            with self.subTest(me=type(me).__name__):
                self.net = FakeTransport()
                self.service(me)
                client = self.signed_out_client()
                with self.assertRaises(OpError):
                    await client.sign_in("tester", "pw")
                self.assertFalse(client.signed_in())
                self.assertEqual(self.net.seen("POST", LOGOUT_PATH)[0].body["refresh_token"], "refresh-2")

    async def test_sign_out_ends_the_session_on_the_site_first(self):
        held = []

        def logout(call):
            held.append(self.client.store.load() is not None)
            return Response(204, {}, b"")

        self.net.on("POST", LOGOUT_PATH, logout)
        self.assertTrue(await self.client.sign_out())
        self.assertEqual((held, self.client.signed_in()), ([True], False))
        self.assertEqual(self.net.calls[0].body["refresh_token"], REFRESH)

    async def test_sign_out_clears_even_when_the_site_call_fails(self):
        for reply, status in ((NetworkError("lost"), 200), (None, 500)):
            with self.subTest(status=status):
                net = FakeTransport()
                net.on("POST", LOGOUT_PATH, reply, status=status)
                client = signed_in_client(net)
                self.assertFalse(await client.sign_out())
                self.assertFalse(client.signed_in())
        self.assertFalse(await self.signed_out_client().sign_out())

    async def test_user_calls_the_site_only_when_the_stored_session_has_no_id(self):
        self.assertEqual(await self.client.user(), User(7, "tester", "en", None))
        self.assertEqual(self.net.calls, [])
        self.net.on("GET", ME_PATH, ME)
        self.client.store.save(Session(Tokens(ACCESS, REFRESH, time.time() + 1800)))
        for _ in range(2):
            self.assertEqual(await self.client.user(), User(7, "tester", "de", "EUR"))
        self.assertEqual(len(self.net.calls), 1)
        self.assertEqual(self.client.store.load().user_id, 7)

    async def test_user_without_a_session_prompts_once_then_gives_up(self):
        asked = []

        async def prompt():
            asked.append(1)

        await self.fails(self.signed_out_client(sign_in_prompt=prompt).user(), "not_logged_in", "sign_in")
        self.assertEqual((asked, self.net.calls), ([1], []))

    async def test_two_processes_renewing_at_once_send_one_renewal(self):
        folder = temp_dir()
        from process_worker import FileKeyring

        SessionStore(FileKeyring(folder)).save(Session(Tokens(ACCESS, REFRESH, time.time() + 10), 7, "tester"))
        printed = await asyncio.to_thread(run_two, "renew", folder)
        renewers = (folder / "renewals").read_text(encoding="utf-8").split()
        self.assertEqual(len(renewers), 1)
        renewed = f"renewed-by-{renewers[0]}"
        for out in printed:
            self.assertEqual(json.loads(out.splitlines()[-1]), {"bearer": f"Bearer {renewed}", "stored": renewed})
        self.assertEqual(SessionStore(FileKeyring(folder)).load().tokens.access_token, renewed)


class WriteLockAndApprovalTests(Case):
    async def test_the_write_lock_keeps_other_clients_out(self):
        other = signed_in_client(FakeTransport())
        with patch.object(client_mod, "WRITE_LOCK_TIMEOUT_S", 0.2):
            async with self.client.write_lock():
                with self.assertRaises(OpError) as caught:
                    async with other.write_lock():
                        self.fail("two holders")
                self.assertEqual((caught.exception.code, caught.exception.failure), ("busy", "api"))
                with self.assertRaises(OpError), FileLock(self.folder / "write.lock", 0):
                    pass
            async with other.write_lock():
                pass

    async def test_a_waiter_gets_the_write_lock_when_it_is_freed_and_a_cancelled_one_leaves_it_free(self):
        order = []

        async def wait_turn(name):
            async with self.client.write_lock():
                order.append(name)

        async with self.client.write_lock():
            cancelled = asyncio.create_task(wait_turn("cancelled"))
            waiter = asyncio.create_task(wait_turn("waiter"))
            await asyncio.sleep(0.1)
            cancelled.cancel()
            order.append("first")
        await asyncio.wait_for(waiter, 5)
        self.assertEqual(order, ["first", "waiter"])
        with FileLock(self.folder / "write.lock", 0):
            pass

    def test_the_write_lock_says_how_to_use_it(self):
        self.assertIn("Ask for approval before taking it, and read the record again inside it.",
                      " ".join(IBClient.write_lock.__doc__.split()))

    async def test_approval_is_refused_when_nobody_can_be_asked(self):
        error = await self.fails(self.client.approve("delete", "Delete?", {}), "approval_unavailable", "input")
        self.assertTrue(error.hint)

    async def test_the_approver_gets_the_request_and_its_refusal_stands(self):
        asked = []

        async def approver(request):
            asked.append(request)
            if request.risk == "publish":
                raise OpError("declined", "You said no.", failure="input")

        client = signed_in_client(self.net, approver=approver)
        await client.approve("delete", "Delete?", {"id": 1})
        await self.fails(client.approve("publish", "Publish?", {}), "declined")
        self.assertEqual(asked[0], ApprovalRequest("delete", "Delete?", {"id": 1}))


class SecretTests(Case):
    PASSWORD = "pw-SECRET-9f3a"
    ACCESS = "acc-SECRET-77b1"
    REFRESH = "ref-SECRET-c204"
    SECRETS = (PASSWORD, ACCESS, REFRESH)

    async def test_no_failure_shows_a_password_or_a_token_anywhere(self):
        records = []
        handler = logging.Handler(logging.DEBUG)
        handler.emit = lambda record: records.append(logging.Formatter().format(record))
        root = logging.getLogger()
        level = root.level
        root.addHandler(handler)
        root.setLevel(logging.DEBUG)
        self.addCleanup(root.setLevel, level)
        self.addCleanup(root.removeHandler, handler)

        leak = " ".join(self.SECRETS)
        form = Response(200, {}, f'<form id="kc-form-login" action="{ACTION_URL}">'.encode())
        lost = NetworkError(leak)

        def failing_sign_in(*, first=form, post=None, token=None):
            net = FakeTransport()
            net.on("GET", AUTH_PATH, first)
            net.on("POST", ACTION_PATH, post)
            net.on("POST", TOKEN_PATH, token)
            return lambda: sign_in(net, "tester", self.PASSWORD)

        def failing_renew(reply, status=200):
            net = FakeTransport()
            net.on("POST", TOKEN_PATH, reply, status=status)
            return lambda: renew(net, self.REFRESH)

        def client_with(method, path, reply, status=200, expires_in=1800, token=None):
            net = FakeTransport()
            net.on(method, path, reply, status=status)
            if token is None:
                net.on("POST", TOKEN_PATH, {"error": leak}, status=500)
            else:
                net.on("POST", TOKEN_PATH, token)
            client = IBClient(net, SessionStore(MemoryKeyring()))
            client.store.save(Session(Tokens(self.ACCESS, self.REFRESH, time.time() + expires_in), 7, "tester"))
            return client

        def echo(status):
            """An error page that quotes the token it was sent."""
            return lambda call: Response(status, {}, json.dumps({"message": call.headers["Authorization"]}).encode())

        wrong = Response(200, {}, f"Invalid username or password. {leak}".encode())
        renewed = {"access_token": f"{self.ACCESS}-2", "refresh_token": f"{self.REFRESH}-2", "expires_in": 1800}
        redirect_bad = Response(302, {"location": f"{REDIRECT_URI}?state=x&code={leak}"}, b"")
        failures = {
            "wrong password": failing_sign_in(post=wrong),
            "captcha": failing_sign_in(first=Response(200, {}, leak.encode())),
            "second step": failing_sign_in(post=redirect_bad),
            "lost during post": failing_sign_in(post=lost),
            "5xx during post": failing_sign_in(post=Response(502, {}, leak.encode())),
            "renew 400": failing_renew({"error": leak}, 400),
            "renew 500": failing_renew({"error": leak}, 500),
            "renew lost": failing_renew(lost),
            "api 401 twice": client_with("GET", "/games", echo(401), token=renewed).api("GET", "/games"),
            "api echo": client_with("GET", "/games", echo(500)).api("GET", "/games"),
            "api echo in errors": client_with(
                "GET", "/games", {"errors": [{"message": self.ACCESS}]}, 400
            ).api("GET", "/games"),
            "api lost": client_with("GET", "/games", lost).api("GET", "/games"),
            "api post lost": client_with("POST", "/lists", lost).api("POST", "/lists", body={}),
            "renewal from api": client_with("GET", "/games", [], expires_in=1).api("GET", "/games"),
        }
        def signing_in(*, after_post=None, me=None, ring=None):
            state = {}

            def first(call):
                state["value"] = call.params["state"][0]
                return form

            def redirect(call):
                return Response(302, {"location": f"{REDIRECT_URI}?state={state['value']}&code=c"}, b"")

            net = FakeTransport()
            net.on("GET", AUTH_PATH, first)
            net.on("POST", ACTION_PATH, after_post or redirect)
            net.on("POST", TOKEN_PATH, renewed)
            net.on("GET", ME_PATH, me or ME)
            net.on("POST", LOGOUT_PATH, lost)
            return IBClient(net, SessionStore(ring or MemoryKeyring())).sign_in("tester", self.PASSWORD)

        full = MemoryKeyring()
        failures["client wrong password"] = signing_in(after_post=wrong)
        failures["client user lookup"] = signing_in(me=echo(500))
        failures["client keyring full"] = signing_in(ring=full)

        broken = client_with("GET", "/games", [])
        with patch.object(broken.store.backend, "get_password", side_effect=KeyringError(leak)), patch.object(
            full, "set_password", side_effect=KeyringError(leak)
        ):
            failures["keyring"] = broken.api("GET", "/games")
            seen = {name: await self.shown(failure) for name, failure in failures.items()}

        for name, text in seen.items():
            with self.subTest(failure=name):
                for secret in self.SECRETS:
                    self.assertNotIn(secret, text)
        for secret in self.SECRETS:
            self.assertNotIn(secret, "\n".join(records))

    async def shown(self, failure) -> str:
        """Everything a person or a log could see of one failure."""
        try:
            result = failure() if callable(failure) else await failure
        except OpError as error:
            return "\n".join(
                [str(error), repr(error), json.dumps(error.to_dict()), "".join(traceback.format_exception(error))]
            )
        self.fail(f"did not fail: {result!r}")

    def test_no_object_that_holds_a_token_shows_it(self):
        tokens = Tokens(self.ACCESS, self.REFRESH, 1.0)
        for thing in (tokens, Session(tokens, 7, "tester")):
            for secret in self.SECRETS:
                self.assertNotIn(secret, repr(thing))
                self.assertNotIn(secret, str(thing))


class QuotedTokenTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        use_temp_config(self)

    async def test_a_long_token_cut_off_by_the_300_character_limit_still_does_not_show(self):
        token = "eyJ" + "SECRET7x" * 200
        for reply in ("x" * 280 + token, {"detail": "x" * 270 + token}, {"errors": [{"message": token[:60]}]}):
            with self.subTest(reply=type(reply).__name__):
                net = FakeTransport()
                net.on("GET", "/games", reply, status=500)
                client = IBClient(net, SessionStore(MemoryKeyring()))
                client.store.save(Session(Tokens(token, "r", time.time() + 1800), 7, "tester"))
                with self.assertRaises(OpError) as caught:
                    await client.api("GET", "/games")
                self.assertNotIn("SECRET7x", json.dumps(caught.exception.to_dict()))

    async def test_an_error_page_without_a_token_is_still_shown(self):
        net = FakeTransport()
        net.on("GET", "/games", {"detail": "too many"}, status=429)
        with self.assertRaises(OpError) as caught:
            await signed_in_client(net).api("GET", "/games")
        self.assertEqual(caught.exception.details["errors"], '{"detail": "too many"}')

    async def test_a_refused_slug_or_address_is_an_input_error_with_a_code(self):
        client = signed_in_client(FakeTransport())
        for call, code in (
            (client.game("not a slug"), "invalid_slug"),
            (client.api("DELETE", "/users/7"), "api_not_allowed"),
        ):
            with self.subTest(code=code), self.assertRaises(OpError) as caught:
                await call
            self.assertEqual((caught.exception.to_dict()["error"], caught.exception.failure), (code, "input"))


class IndependenceTests(unittest.TestCase):
    def test_the_new_modules_import_none_of_the_modules_that_will_be_removed(self):
        gone = {"playwright", "browser", "browsers", "login", "http_auth", "api", "pages"}
        package = Path(client_mod.__file__).parent
        for name in ("transport", "auth", "store", "client"):
            for node in ast.walk(ast.parse((package / f"{name}.py").read_text(encoding="utf-8"))):
                if isinstance(node, ast.Import):
                    used = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom):
                    used = [node.module] if node.module else [alias.name for alias in node.names]
                else:
                    continue
                with self.subTest(module=name, imports=used):
                    self.assertFalse(gone & {part for dotted in used for part in dotted.split(".")})


if __name__ == "__main__":
    unittest.main()
