"""The ibl command: arguments, replies, exit codes, approval, signing in, and plain text everywhere."""
from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import re
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Annotated
from unittest.mock import patch

from mcp import Client
from pydantic import Field

import sample_ops
from fakes import (
    ACCESS,
    ACTION_PATH,
    ACTION_URL,
    AUTH_PATH,
    LOGOUT_PATH,
    ME_PATH,
    TOKEN_PATH,
    FakeTransport,
    MemoryKeyring,
    signed_in_client,
    temp_dir,
    use_temp_config,
)
from infinitebacklog_mcp import backup, cli, mcp_server, ops, registry, signin
from infinitebacklog_mcp.approval import Settings, load_settings, preview_text, save_settings
from infinitebacklog_mcp.auth import REDIRECT_URI
from infinitebacklog_mcp.client import IBClient
from infinitebacklog_mcp.ops import session as session_ops  # noqa: F401  (registers auth_status)
from infinitebacklog_mcp.registry import ApprovalRequest, OpError
from infinitebacklog_mcp.store import FileLock, SessionStore
from infinitebacklog_mcp.transport import NetworkError, Response

PASSWORD = "correct horse battery"
# Em and en dash, arrows, middle dot, curly quotes, ellipsis, emoji.
NOT_PLAIN = re.compile(
    "[\u2013\u2014\u2190-\u21ff\u00b7\u2018\u2019\u201c\u201d\u2026\u2600-\u27bf\U0001f300-\U0001faff]"
)


class Terminal(io.StringIO):
    def __init__(self, text="", tty=True):
        super().__init__(text)
        self.tty = tty

    def isatty(self):
        return self.tty


class Case(unittest.TestCase):
    def setUp(self):
        self.folder = use_temp_config(self)
        sample_ops.WRITES.clear()
        self.net = FakeTransport()
        self.client = signed_in_client(self.net)
        self.operations = sample_ops.build()
        self.texts: list[str] = []

    def ibl(self, *argv, typed="", tty=True, client=None, operations=None):
        out, err = io.StringIO(), io.StringIO()
        with patch.object(sys, "stdin", Terminal(typed, tty)), redirect_stdout(out), redirect_stderr(err):
            code = cli.main(list(argv), client=client or self.client,
                            operations=self.operations if operations is None else operations)
        self.texts += [out.getvalue(), err.getvalue()]
        return code, out.getvalue(), err.getvalue()


class OperationTests(Case):
    def test_help(self):
        code, out, err = self.ibl()
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out, self.ibl("--help")[1])
        for name, title in (("login", "Sign in"), ("get-item", "Show an item"), ("set-item", "Change an item")):
            self.assertRegex(out, rf"(?m)^  {name} +{title}")
        self.assertLess(out.index("Account"), out.index("Catalog"))
        code, out, _ = self.ibl("set-item", "--help")
        self.assertEqual(code, 0)
        for text in ("Change one item.", "--add", "Repeat for more than one.", "{overall,story}", "--no-publish",
                     "1 to 10.", "--json"):
            self.assertIn(text, out)
        self.assertNotIn("--yes", out)
        self.assertIn("--yes", self.ibl("delete-item", "--help")[1])
        self.assertRegex(self.ibl("--version")[1], r"^ibl \S+\n$")

    def test_only_what_was_typed_is_passed_on(self):
        seen = []

        async def run(operation, client, arguments):
            seen.append(dict(arguments))
            return {}

        with patch.object(registry.Operation, "run", run):
            self.ibl("set-item", "hades")
            self.ibl("set_item", "hades", "--no-publish", "--add", "RPG", "--add", "Finished", "--score", "99")
            self.ibl("set-item", "hades", "--publish", "--mode", "story")
            self.ibl("get-item", "hades", "--full")
        self.assertEqual(seen, [
            {"slug": "hades"},
            {"slug": "hades", "publish": False, "add": ["RPG", "Finished"], "score": "99"},
            {"slug": "hades", "publish": True, "mode": "story"},
            {"slug": "hades", "full": True},
        ])

    def test_a_flag_for_a_value_without_one_is_explained(self):
        for argv in (("get-item", "--slug", "hades"), ("get-item", "--slug=hades"), ("set-item", "hades", "--slug", "x")):
            with self.subTest(argv):
                code, _, err = self.ibl(*argv)
                self.assertEqual(code, 2)
                self.assertIn("Type the value of slug without a flag.", err)
        self.assertNotIn("without a flag", self.ibl("get-item", "hades", "--slugs")[2])

    @unittest.skipUnless(sys.platform == "win32", "only Windows calls NUL a terminal")
    def test_nul_is_not_a_terminal(self):
        with open(os.devnull, encoding="utf-8") as nothing, patch.object(sys, "stdin", nothing):
            self.assertTrue(nothing.isatty())
            self.assertFalse(cli._has_terminal())

    def test_exit_codes(self):
        cases = [
            (("get-item", "hades"), 0),
            (("get-item", "refused"), 1),
            (("get-item", "bad"), 2),
            (("set-item", "hades", "--score", "11"), 2),
            (("set-item", "hades", "--mode", "nope"), 2),
            (("set-item", "hades", "--sco", "3"), 2),
            (("set-item",), 2),
            (("no-such-command",), 2),
            (("get-item", "missing"), 3),
            (("get-item", "signed-out"), 4),
            (("get-item", "offline"), 5),
        ]
        for argv, expected in cases:
            with self.subTest(argv=argv):
                code, out, err = self.ibl(*argv)
                self.assertEqual(code, expected, err)
                if expected:
                    self.assertEqual(out, "")
                    self.assertNotIn("Traceback", err)
                    code, out, _ = self.ibl(*argv, "--json")
                    self.assertEqual(code, expected)
                    self.assertIn("error", json.loads(out))
        self.assertEqual(self.ibl("get-item", "missing")[2], "There is no such game.\nSearch first.\n")

    def test_an_unexpected_error_is_one_line(self):
        code, out, err = self.ibl("get-item", "crash")
        self.assertEqual((code, out, err), (1, "", "ibl failed with an unexpected RuntimeError.\n"))

    def test_ctrl_c(self):
        async def run(operation, client, arguments):
            raise KeyboardInterrupt

        with patch.object(registry.Operation, "run", run):
            self.assertEqual(self.ibl("get-item", "x"), (130, "", ""))

    def test_json_stands_alone_and_text_is_readable(self):
        with self.assertLogs("sample", logging.WARNING):
            code, out, err = self.ibl("get-item", "noisy", "--json")
        self.assertEqual((code, json.loads(out)["name"]), (0, "noisy"))
        self.assertIn("a log line from an operation", err)
        self.assertEqual(self.ibl("get-item", "hades")[1], "Name: hades\nFull: no\nPlatforms: PC, Switch\n")

    def test_a_japanese_name_on_a_narrow_console(self):
        raw = io.BytesIO()
        narrow = io.TextIOWrapper(raw, encoding="cp1252", newline="\n")
        with patch.object(sys, "stdout", narrow):
            code = cli.main(["get-item", "japanese"], client=self.client, operations=self.operations)
            narrow.flush()
        self.assertEqual(code, 0)
        self.assertIn("Name: ゼルダの伝説", raw.getvalue().decode("utf-8"))

    def test_an_error_shows_what_helps_to_correct_it(self):
        error = OpError("collection_id_required", "Two copies.", hint="Pass collection_id.", failure="input",
                        details={"copies": [{"id": 11, "platform": "PC"}], "slug": "hades", "status": 400})
        with redirect_stderr(io.StringIO()) as err:
            self.assertEqual(cli._fail(error, False), 2)
        self.assertEqual(err.getvalue(), "Two copies.\nCopies:\n  Id  Platform\n  11  PC\nPass --collection-id.\n")

    def test_tool_texts_use_the_words_that_work_here(self):
        cases = {
            "Pass collection_id from get_copies.": "Pass --collection-id from get-copies.",
            "A draft unless publish=true.": "A draft unless --publish.",
            "Use get_game with include=related.": "Use get-game with --include related.",
            "[] empties it.": '"" empties it.',
            "The keyboard_layout stays, and so does colour=red.": "The keyboard_layout stays, and so does colour=red.",
        }
        ops.load()
        for text, expected in cases.items():
            self.assertEqual(cli._as_typed(text), expected)
        text = self.ibl("delete-item", "--help", operations=registry.operations())[1]
        self.assertIn("One of: copy, content,", re.sub(r"\s+", " ", text))

    def test_no_tool_text_shows_a_name_that_cannot_be_typed(self):
        ops.load()
        found = registry.operations()
        names = {o.name for o in found} | {p.name for o in found for p in o.params}
        for o in found:
            # Values in braces are typed as they stand.
            text = re.sub(r"\{[^}]*\}", "", self.ibl(o.name, "--help", operations=found)[1])
            shown = {n for n in re.findall(r"[a-z]+(?:_[a-z]+)+", text) if n in names}
            self.assertEqual((shown, re.findall(r"\w+=true|\[\] ", text)), (set(), []), o.name)

    def test_one_empty_value_is_an_empty_list(self):
        self.ibl("set-item", "hades", "--add", "")
        self.assertEqual(sample_ops.WRITES[-1]["add"], [])

    def test_approval(self):
        ask = "Delete an item\nGame: hades\nCopies: 2\nGo ahead? [y/N] "
        for typed, expected in (("y\n", 0), ("YES\n", 0), ("\n", 2), ("n\n", 2), ("", 2)):
            with self.subTest(typed=typed):
                sample_ops.WRITES.clear()
                code, out, err = self.ibl("delete-item", "hades", typed=typed)
                self.assertEqual(code, expected)
                self.assertTrue(err.startswith(ask), err)
                self.assertEqual(bool(sample_ops.WRITES), expected == 0)
        sample_ops.WRITES.clear()
        code, out, _ = self.ibl("delete-item", "hades", "--json", tty=False)
        error = json.loads(out)
        self.assertEqual((code, error["error"], sample_ops.WRITES), (2, "approval_needed", []))
        self.assertIn("Game: hades", error["details"]["preview"])
        self.assertIn("--yes", error["hint"])
        self.assertIn("Game: hades", self.ibl("delete-item", "hades", tty=False)[2])
        self.assertEqual(self.ibl("delete-item", "hades", "--yes", tty=False)[0], 0)
        save_settings(Settings(delete="auto"))
        self.assertEqual(self.ibl("delete-item", "hades", tty=False)[0], 0)
        self.assertEqual(len(sample_ops.WRITES), 2)


class BackupTests(Case):
    TAG = {"id": 1, "name": "Cozy", "color": "#111111", "description": "d"}

    def save(self):
        return backup.save("tag", "Your tag Cozy", 7, {"tag": self.TAG}).id

    def test_the_list(self):
        self.assertEqual(self.ibl("backups"), (0, "There are no backups yet.\n", ""))
        self.assertEqual(json.loads(self.ibl("backups", "--json")[1]), {"backups": []})
        found = self.save()
        broken = self.folder / "backups" / "2000-01-01" / "20000101-000000-tag-0000.json"
        broken.parent.mkdir()
        broken.write_text("{", encoding="utf-8")
        code, out, _ = self.ibl("backups")
        lines = out.splitlines()
        self.assertEqual((code, len(lines)), (0, 4), out)
        self.assertRegex(lines[2], rf"^  {found}  Your tag Cozy .* no$")
        self.assertRegex(lines[3], r"^  20000101-000000-tag-0000  This backup file cannot be read\.$")
        self.assertEqual(len(json.loads(self.ibl("backups", "--limit", "1", "--json")[1])["backups"]), 1)
        self.assertEqual(self.ibl("backups", "--limit", "0")[0], 2)
        self.assertEqual(self.net.calls, [])

    def test_restore(self):
        found = self.save()
        self.net.on("GET", "/user_collection_tags", [])
        self.net.on("POST", "/user_collection_tags", {"id": 101})
        code, out, err = self.ibl("restore", found)
        self.assertEqual((code, err), (0, ""))
        self.assertIn("Your tag Cozy", out)
        self.assertRegex(self.ibl("backups")[1], r"(?m) yes$")
        code, out, err = self.ibl("restore", found)
        self.assertEqual((code, out), (2, ""))
        self.assertIn("restored before", err)
        code, out, _ = self.ibl("restore", found, "--anyway", "--json")
        self.assertEqual((code, json.loads(out)["backup"]), (0, found))
        self.assertEqual(sum(c.method == "POST" for c in self.net.calls), 2)

    def test_a_restore_that_stopped_half_way(self):
        found = self.save()
        backup._mark(backup.load(found), {"complete": False, "created": []})
        self.assertRegex(self.ibl("backups")[1], r"(?m) partly$")

    def test_an_id_that_does_not_exist(self):
        for wrong in ("20260102-030405-tag-aaaa", "settings"):
            self.assertEqual(self.ibl("restore", wrong)[0], 3)
        self.assertEqual(self.ibl("restore")[0], 2)
        self.assertEqual(self.net.calls, [])


class SameReplyTests(unittest.IsolatedAsyncioTestCase):
    async def test_the_command_and_the_tool_reply_the_same(self):
        use_temp_config(self)
        save_settings(Settings(delete="auto"))
        cases = [
            ("get_item", ["japanese", "--full"], {"slug": "japanese", "full": True}),
            ("get_item", ["missing"], {"slug": "missing"}),
            ("delete_item", ["hades"], {"slug": "hades"}),
            ("set_item", ["hades", "--add", "RPG", "--score", "7"], {"slug": "hades", "add": ["RPG"], "score": 7}),
        ]
        operations = sample_ops.build()
        server = mcp_server.build_server(signed_in_client(FakeTransport()), operations)
        replies = []
        async with Client(server) as client:
            for name, _, arguments in cases:
                replies.append(json.loads((await client.call_tool(name, arguments)).content[0].text))
        for (name, argv, _), expected in zip(cases, replies):
            out = io.StringIO()
            # cli.main starts its own event loop, so it runs in a thread.
            with redirect_stdout(out):
                await asyncio.to_thread(cli.main, [name, *argv, "--json"], client=signed_in_client(FakeTransport()),
                                        operations=operations)
            self.assertEqual(json.loads(out.getvalue()), expected, name)


class AccountTests(Case):
    def setUp(self):
        super().setUp()
        self.client = IBClient(self.net, SessionStore(MemoryKeyring()))
        for patcher in (
            patch.dict(os.environ, {"IB_USERNAME": "", "IB_PASSWORD": ""}),
            patch.object(cli.getpass, "getpass", lambda prompt: PASSWORD),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def site(self, *, accepts=True):
        state = {}

        def form(call):
            state["value"] = call.params["state"][0]
            return Response(200, {}, f'<form id="kc-form-login" action="{ACTION_URL}">'.encode())

        def post(call):
            if not accepts:
                return Response(200, {}, b"Invalid username or password.")
            return Response(302, {"location": f"{REDIRECT_URI}?state={state['value']}&code=c"}, b"")

        self.net.on("GET", AUTH_PATH, form)
        self.net.on("POST", ACTION_PATH, post)
        self.net.on("POST", TOKEN_PATH, {"access_token": ACCESS, "refresh_token": "r", "expires_in": 300})
        self.net.on("GET", ME_PATH, {"id": 7, "username": "tester"})
        self.net.on("POST", LOGOUT_PATH, None, status=204)

    def passwords_sent(self):
        return [c.body["password"] for c in self.net.seen("POST", ACTION_PATH)]

    def test_login_asks_the_questions_once_and_never_shows_the_password(self):
        self.site()
        with self.assertLogs(level=logging.DEBUG) as logs:
            code, out, err = self.ibl("login", typed="tester\nn\n\nno\nn\n")
        self.assertEqual((code, out), (0, "Signed in as tester.\n"))
        self.assertEqual(load_settings(), Settings("auto", "ask", "auto", False))
        self.assertIn("ibl settings", err)
        code, out, err = self.ibl("login", typed="tester\n")
        self.assertEqual(code, 0)
        self.assertNotIn("Ask before", err)
        self.assertEqual(self.passwords_sent(), [PASSWORD, PASSWORD])
        self.assertNotIn(PASSWORD, "".join([*self.texts, *logs.output]))

    def test_a_wrong_password_is_sent_once(self):
        self.site(accepts=False)
        with self.assertLogs(level=logging.DEBUG) as logs:
            code, out, err = self.ibl("login", typed="tester\n")
        self.assertEqual((code, out), (4, ""))
        self.assertIn("did not accept", err)
        self.assertEqual(len(self.passwords_sent()), 1)
        self.assertNotIn(PASSWORD, "".join([err, *logs.output]))

    def test_login_without_a_terminal(self):
        code, _, err = self.ibl("login", tty=False)
        self.assertEqual((code, self.net.calls), (2, []))
        self.assertIn("--from-env", err)

    def test_from_env(self):
        self.site()
        here = temp_dir()
        (here / ".env").write_text(
            "# comment\nexport IB_USERNAME=someone # note\nIB_PASSWORD='p # w'\n", encoding="utf-8"
        )
        with patch.object(cli.Path, "cwd", return_value=here):
            self.assertEqual(self.ibl("login", "--from-env", tty=False)[0], 0)
            with patch.dict(os.environ, {"IB_USERNAME": "other"}):
                self.assertEqual(self.ibl("login", "--from-env", tty=False)[0], 0)
        sent = [(c.body["username"], c.body["password"]) for c in self.net.seen("POST", ACTION_PATH)]
        self.assertEqual(sent, [("someone", "p # w"), ("other", "p # w")])
        with patch.object(cli.Path, "cwd", return_value=temp_dir()):
            code, _, err = self.ibl("login", "--from-env")
        self.assertEqual(code, 2)
        self.assertIn("not both set", err)
        self.assertNotIn("p # w", "".join(self.texts))

    def test_the_window(self):
        self.site()
        with FileLock(self.folder / "login.lock", 0):
            code, out, _ = self.ibl("login", "--window")
        self.assertEqual((code, out, self.net.calls), (1, "Another sign-in window is open.\n", []))
        code, out, err = self.ibl("login", "--window", typed="tester\n\n\n\n\n\n")
        self.assertEqual(code, 0)
        self.assertTrue(err.startswith("Sign in to Infinite Backlog\n"))
        self.assertLess(err.index("the assistant does not see it"), err.index("Username or email:"))
        self.assertTrue(err.endswith("Press Enter to close this window."))
        code, out, _ = self.ibl("login", "--window")
        self.assertEqual((code, out), (0, "You are already signed in.\n"))

    def test_the_window_offers_three_tries(self):
        self.site(accepts=False)
        code, _, err = self.ibl("login", "--window", typed="a\n\nb\ny\nc\n\n")
        self.assertEqual((code, len(self.passwords_sent())), (4, 3))
        self.assertEqual(err.count("Try again?"), 2)
        self.assertTrue(err.endswith("Press Enter to close this window."))

    def test_logout(self):
        self.site()
        self.assertEqual(self.ibl("logout")[1], "You were not signed in.\n")
        self.ibl("login", typed="tester\n")
        self.assertEqual(self.ibl("logout")[1], "Signed out.\n")
        self.ibl("login", typed="tester\n")
        self.net = self.client.transport = FakeTransport()
        self.net.on("POST", LOGOUT_PATH, NetworkError("down"))
        code, out, _ = self.ibl("logout")
        self.assertEqual((code, self.client.signed_in()), (0, False))
        self.assertIn("could not be reached", out)

    def test_settings(self):
        code, out, _ = self.ibl("settings")
        self.assertEqual((code, out), (0, "Deletes: ask\nPublishing: ask\nPlaytime: ask\nBackups: on\n"))
        self.assertFalse((self.folder / "settings.json").exists())
        code, out, _ = self.ibl("settings", "--deletes", "auto", "--backups", "off")
        self.assertEqual(out, "Deletes: auto\nPublishing: ask\nPlaytime: ask\nBackups: off\n")
        self.assertEqual(load_settings(), Settings(delete="auto", backups=False))
        self.assertEqual(self.ibl("settings", "--playtime", "maybe")[0], 2)

    def test_doctor(self):
        self.client = signed_in_client(self.net)
        self.net.on("GET", "/startup", {"platforms": []})
        code, out, _ = self.ibl("doctor")
        self.assertEqual(code, 0, out)
        self.assertEqual([line.split()[0] for line in out.splitlines()], ["ok"] * 6)
        self.assertIn("3 tools", out)
        backend = self.client.store.backend
        self.assertEqual([key for key in backend.entries if "doctor" in key[0]], [])
        self.client = IBClient(FakeTransport(), SessionStore(MemoryKeyring()))
        self.client.transport.on("GET", "/startup", NetworkError("down"))
        forgets = patch.object(MemoryKeyring, "get_password", lambda *a: None)
        with forgets, patch("infinitebacklog_mcp.client.RETRY_DELAY_S", 0):
            code, out, _ = self.ibl("doctor")
        self.assertEqual(code, 1)
        self.assertEqual([line.split()[0] for line in out.splitlines()],
                         ["ok", "ok", "problem", "problem", "problem", "ok"])


class PlainTextTests(Case):
    """No dashes, arrows, curly quotes or emoji in anything a person or a model reads."""

    def test_everything_is_plain(self):
        status = registry.get("auth_status")
        operations = [status, *self.operations]
        texts = [mcp_server.INSTRUCTIONS, mcp_server.CONFIRM_DESCRIPTION]
        texts += [json.dumps(mcp_server.tool_definition(o).model_dump(), ensure_ascii=False) for o in operations]
        texts.append(preview_text(ApprovalRequest("delete", "Delete", {"a_b": [True, None]})))
        for argv in (["--help"], *[[n, "--help"] for n in ("login", "logout", "settings", "backups", "restore", "doctor")],
                     *[[o.name, "--help"] for o in operations], ["nope"], ["delete-item", "x"]):
            self.ibl(*argv, operations=operations)
        for module in (cli, mcp_server, signin, sys.modules["infinitebacklog_mcp.approval"],
                       sys.modules["infinitebacklog_mcp.render"], session_ops):
            texts.append(Path(module.__file__).read_text(encoding="utf-8"))
        for text in [*texts, *self.texts]:
            self.assertIsNone(NOT_PLAIN.search(text), text[:200])


if __name__ == "__main__":
    unittest.main()
