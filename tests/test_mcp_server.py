"""The MCP front end: schemas, replies, every approval branch, and a real stdio process."""
from __future__ import annotations

import io
import json
import logging
import os
import subprocess
import sys
import threading
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

import mcp_types as types
from mcp import Client

import sample_ops
from fakes import FakeTransport, MemoryKeyring, signed_in_client, use_temp_config
from infinitebacklog_mcp import mcp_server, registry
from infinitebacklog_mcp.approval import Codes, Settings, save_settings
from infinitebacklog_mcp.ops import session as session_ops  # noqa: F401  (registers auth_status)
from infinitebacklog_mcp.store import SessionStore

TESTS = Path(__file__).resolve().parent
LEGACY = "2025-11-25"


def body(result) -> dict:
    return json.loads(result.content[0].text)


def answer(action: str = "accept", approve: object = True):
    content = {"approve": approve} if action == "accept" else None
    return types.ElicitResult(action=action, content=content)


class Prompt:
    """An elicitation callback that records what it was shown."""

    def __init__(self, reply=None):
        self.reply = reply if reply is not None else answer()
        self.shown: list[str] = []

    async def __call__(self, context, params):
        self.shown.append(params.message)
        return self.reply


class Case(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        use_temp_config(self)
        sample_ops.WRITES.clear()
        sample_ops.STATE["copies"] = 2
        self.clock = [1000.0]
        self.codes = Codes(now=lambda: self.clock[0])
        self.operations = sample_ops.build()

    def server(self, operations=None):
        return mcp_server.build_server(signed_in_client(FakeTransport()), operations or self.operations,
                                       codes=self.codes)


class SchemaTests(Case):
    def test_the_schema_is_short_and_exact(self):
        by_name = {o.name: mcp_server.tool_schema(o) for o in self.operations}
        self.assertEqual(
            by_name["set_item"],
            {
                "type": "object",
                "required": ["slug"],
                "properties": {
                    "slug": {"type": "string", "description": "Game slug."},
                    "add": {"type": "array", "items": {"type": "string"}, "description": "Tags to add."},
                    "mode": {"type": "string", "enum": ["overall", "story"], "default": "overall",
                             "description": "Which score."},
                    "publish": {"type": "boolean", "description": "Show it to everyone."},
                    "score": {"type": "integer", "minimum": 1, "maximum": 10, "description": "1 to 10."},
                },
            },
        )
        for name, schema in by_name.items():
            text = json.dumps(schema)
            self.assertNotIn('"title"', text, name)
            self.assertNotIn('"null"', text, name)
            self.assertEqual("confirm" in schema["properties"], name == "delete_item", name)
        described = "Code from the preview. Pass it only after the user agreed."
        self.assertEqual(by_name["delete_item"]["properties"]["confirm"], {"type": "string", "description": described})

    async def test_list_call_and_annotations(self):
        async with Client(self.server()) as client:
            self.assertEqual(client.instructions, mcp_server.INSTRUCTIONS)
            tools = {t.name: t for t in (await client.list_tools()).tools}
            self.assertEqual(set(tools), {"get_item", "delete_item", "set_item"})
            # Only what differs from the protocol's defaults, where a tool may write and may destroy.
            hints = {name: t.annotations.model_dump(by_alias=True, exclude_none=True) for name, t in tools.items()}
            self.assertEqual(hints["delete_item"], {"title": "Delete an item"})
            self.assertEqual(hints["get_item"], {"title": "Show an item", "readOnlyHint": True, "idempotentHint": True})
            self.assertIs(hints["set_item"]["destructiveHint"], False)
            result = await client.call_tool("get_item", {"slug": "japanese"})
            self.assertFalse(result.is_error)
            self.assertEqual(result.content[0].text,
                             '{"name":"ゼルダの伝説","full":false,"platforms":["PC","Switch"]}')

    async def test_every_failure_is_an_error_result(self):
        cases = [
            ("get_item", {"slug": "x", "nope": 1}, "invalid_input"),
            ("set_item", {"slug": "x", "score": 11}, "invalid_input"),
            ("set_item", {"slug": "x", "confirm": "ABCDEF"}, "invalid_input"),
            ("get_item", {"slug": "missing"}, "game_not_found"),
            ("get_item", {"slug": "crash"}, "internal_error"),
            ("no_such_tool", {}, "unknown_tool"),
        ]
        async with Client(self.server()) as client:
            with self.assertLogs(mcp_server.logger, logging.ERROR):
                for name, arguments, code in cases:
                    with self.subTest(name=name, code=code):
                        result = await client.call_tool(name, arguments)
                        self.assertTrue(result.is_error)
                        self.assertEqual(body(result)["error"], code)
                        self.assertNotIn("private detail", result.content[0].text)
                        if code == "internal_error":
                            self.assertIn("RuntimeError", body(result)["message"])
        self.assertEqual(sample_ops.WRITES, [])


class NoPromptTests(Case):
    """A client that cannot show prompts gets a code."""

    async def delete(self, client, slug="hades", confirm=None, tool="delete_item"):
        arguments = {"slug": slug} if confirm is None else {"slug": slug, "confirm": confirm}
        return await client.call_tool(tool, arguments)

    async def code(self, client, slug="hades"):
        result = await self.delete(client, slug)
        self.assertTrue(result.is_error)
        self.assertEqual(body(result)["error"], "approval_needed")
        self.assertEqual(body(result)["details"]["preview"], "Delete an item\nGame: " + slug + "\nCopies: 2")
        return body(result)["details"]["confirm"]

    async def assert_refused(self, client, **call):
        result = await self.delete(client, **call)
        self.assertEqual((result.is_error, body(result)["error"]), (True, "code_not_valid"))
        self.assertIn("nothing was changed", body(result)["message"])
        self.assertIn("confirm", body(result)["details"])
        self.assertEqual(sample_ops.WRITES, [])

    async def test_auto_needs_no_code(self):
        save_settings(Settings(delete="auto"))
        async with Client(self.server()) as client:
            self.assertFalse((await self.delete(client)).is_error)
        self.assertEqual(sample_ops.WRITES, [{"deleted": "hades"}])

    async def test_a_code_works_once(self):
        async with Client(self.server()) as client:
            code = await self.code(client)
            self.assertEqual(sample_ops.WRITES, [])
            self.assertEqual(body(await self.delete(client, confirm=code)), {"deleted": "hades"})
            sample_ops.WRITES.clear()
            await self.assert_refused(client, confirm=code)

    async def test_a_code_fits_one_change_only(self):
        async def purge_item(client, slug: sample_ops.Slug) -> dict:
            """Purge one item."""
            await client.approve("delete", "Delete an item", {"game": slug, "copies": 2})
            sample_ops.WRITES.append({"purged": slug})
            return {}

        other = sample_ops._operation(purge_item, group="delete", title="Purge", destructive=True, asks=("delete",))
        async with Client(self.server([*self.operations, other])) as client:
            code = await self.code(client)
            await self.assert_refused(client, confirm=code, slug="celeste")
            code = await self.code(client)
            await self.assert_refused(client, confirm=code, tool="purge_item")
            code = await self.code(client)
            sample_ops.STATE["copies"] = 3
            await self.assert_refused(client, confirm=code)
            sample_ops.STATE["copies"] = 2
            code = await self.code(client)
            self.clock[0] += 601
            await self.assert_refused(client, confirm=code)


class PromptTests(Case):
    """A client with a back channel is asked during the call."""

    async def run_delete(self, prompt, **extra):
        async with Client(self.server(), mode="legacy", elicitation_callback=prompt) as client:
            return await client.call_tool("delete_item", {"slug": "hades", **extra})

    async def test_yes_goes_on(self):
        prompt = Prompt()
        result = await self.run_delete(prompt)
        self.assertFalse(result.is_error, result.content)
        self.assertEqual(prompt.shown, ["Delete an item\nGame: hades\nCopies: 2"])
        self.assertEqual(sample_ops.WRITES, [{"deleted": "hades"}])

    async def test_anything_else_changes_nothing(self):
        replies = {
            "declined": answer("decline"),
            "cancelled": answer("cancel"),
            "approve false": answer(approve=False),
            "approve as text": answer(approve="true"),
            "broken": types.ErrorData(code=-32603, message="the prompt broke"),
        }
        for label, reply in replies.items():
            with self.subTest(label):
                if label == "broken":
                    with self.assertLogs(mcp_server.logger, logging.WARNING):
                        result = await self.run_delete(Prompt(reply))
                else:
                    result = await self.run_delete(Prompt(reply))
                self.assertEqual((result.is_error, body(result)["error"]), (True, "not_approved"))
                self.assertIn("nothing was changed", body(result)["message"])
                self.assertIn("run the ibl command in a terminal", body(result)["hint"])
        self.assertEqual(sample_ops.WRITES, [])

    async def test_a_made_up_code_does_not_buy_a_real_one(self):
        prompt = Prompt()
        result = await self.run_delete(prompt, confirm="ABCDEF")
        self.assertEqual(body(result)["error"], "code_not_valid")
        self.assertNotIn("confirm", body(result)["details"])
        self.assertEqual((prompt.shown, sample_ops.WRITES), ([], []))


class NoBackChannelTests(Case):
    """Protocol 2026-07-28: the form goes back as a result and the client calls again."""

    async def test_the_client_answers_and_calls_again(self):
        prompt = Prompt()
        async with Client(self.server(), elicitation_callback=prompt) as client:
            self.assertNotEqual(client.protocol_version, LEGACY)
            result = await client.call_tool("delete_item", {"slug": "hades"})
        self.assertFalse(result.is_error, result.content)
        self.assertEqual((len(prompt.shown), sample_ops.WRITES), (1, [{"deleted": "hades"}]))

    async def test_refusals(self):
        for label, reply in {"declined": answer("decline"), "approve false": answer(approve=False),
                             "cancelled": answer("cancel")}.items():
            with self.subTest(label):
                async with Client(self.server(), elicitation_callback=Prompt(reply)) as client:
                    result = await client.call_tool("delete_item", {"slug": "hades"})
                self.assertEqual(body(result)["error"], "not_approved")
        self.assertEqual(sample_ops.WRITES, [])

    async def test_the_state_works_once_and_for_one_change(self):
        async with Client(self.server(), elicitation_callback=Prompt()) as client:

            async def call(slug="hades", state=None, responses=None, **extra):
                return await client.session.call_tool(
                    "delete_item", {"slug": slug, **extra}, request_state=state, input_responses=responses,
                    allow_input_required=True,
                )

            async def state():
                first = await call()
                self.assertIsInstance(first, types.InputRequiredResult)
                self.assertEqual(list(first.input_requests), ["approval"])
                schema = first.input_requests["approval"].params.requested_schema
                self.assertEqual((schema["required"], schema["properties"]["approve"]["type"]),
                                 (["approve"], "boolean"))
                return first.request_state

            yes = {"approval": answer()}
            used = await state()
            self.assertFalse((await call(state=used, responses=yes)).is_error)
            sample_ops.WRITES.clear()
            self.assertEqual(body(await call(state=used, responses=yes))["error"], "not_approved")
            self.assertEqual(body(await call("celeste", await state(), yes))["error"], "not_approved")
            expired = await state()
            self.clock[0] += 601
            self.assertEqual(body(await call(state=expired, responses=yes))["error"], "not_approved")
            self.assertEqual(body(await call(responses=yes))["error"], "not_approved")
            self.assertEqual(body(await call(state=await state()))["error"], "not_approved")
            # A state is not a confirm code.
            self.assertEqual(body(await call(confirm=await state()))["error"], "code_not_valid")
        self.assertEqual(sample_ops.WRITES, [])


class EnvironmentTests(Case):
    def environment(self, **env):
        status = registry.get("auth_status")
        known = {o.name: o for o in [status, *self.operations]}
        for patcher in (
            patch.object(registry, "_operations", known),
            patch.object(mcp_server.ops, "load"),
            patch.object(mcp_server, "SessionStore", lambda: SessionStore(MemoryKeyring())),
            patch.dict(os.environ, {"IB_READ_ONLY": "", "IB_TOOLSETS": "", **env}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    async def names(self):
        async with Client(mcp_server._from_environment()) as client:
            return {t.name for t in (await client.list_tools()).tools}

    async def test_read_only_and_toolsets(self):
        everything = {"auth_status", "get_item", "delete_item", "set_item"}
        cases = [
            ({}, everything),
            ({"IB_READ_ONLY": "Yes"}, {"auth_status", "get_item"}),
            ({"IB_READ_ONLY": "0"}, everything),
            ({"IB_TOOLSETS": "collection, delete"}, {"auth_status", "set_item", "delete_item"}),
        ]
        for env, expected in cases:
            with self.subTest(env=env):
                self.environment(**env)
                self.assertEqual(await self.names(), expected)

    def test_an_unknown_group_ends_with_a_clear_line(self):
        self.environment(IB_TOOLSETS="nonsense")
        errors = io.StringIO()
        with redirect_stderr(errors), patch.object(logging, "basicConfig"), self.assertRaises(SystemExit) as stop:
            mcp_server.main()
        self.assertEqual(stop.exception.code, 2)
        self.assertIn("Unknown tool group: nonsense.", errors.getvalue())
        self.assertEqual(len(errors.getvalue().strip().splitlines()), 1)


class ProcessTests(unittest.TestCase):
    def test_stdout_carries_only_protocol_messages(self):
        folder = use_temp_config(self)
        env = {**os.environ, "PYTHONPATH": str(TESTS.parent / "src"), "IB_CONFIG_DIR": str(folder)}
        process = subprocess.Popen(
            [sys.executable, str(TESTS / "sample_ops.py")], env=env, cwd=str(folder),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        watchdog = threading.Timer(25, process.kill)
        watchdog.start()
        self.addCleanup(watchdog.cancel)
        lines: list[bytes] = []

        def send(**message):
            process.stdin.write((json.dumps({"jsonrpc": "2.0", **message}) + "\n").encode())
            process.stdin.flush()

        def reply_to(number):
            while True:
                line = process.stdout.readline()
                self.assertTrue(line, "the server closed its output")
                lines.append(line)
                message = json.loads(line)
                if message.get("id") == number:
                    return message

        send(id=1, method="initialize", params={"protocolVersion": LEGACY, "capabilities": {},
                                                "clientInfo": {"name": "test", "version": "1"}})
        reply_to(1)
        send(method="notifications/initialized")
        send(id=2, method="tools/call", params={"name": "get_item", "arguments": {"slug": "noisy"}})
        self.assertFalse(reply_to(2)["result"].get("isError"))
        rest, errors = process.communicate(timeout=25)
        for line in [*lines, *rest.splitlines()]:
            self.assertEqual(json.loads(line)["jsonrpc"], "2.0")
        self.assertNotIn(b"a log line from an operation", b"".join(lines) + rest)
        self.assertIn(b"a log line from an operation", errors)
        self.assertIn(b"a warning from an operation", errors)


if __name__ == "__main__":
    unittest.main()
