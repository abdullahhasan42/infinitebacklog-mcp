"""The shared registry: what it accepts, what it refuses, and how arguments are checked."""
from __future__ import annotations

import asyncio
import unittest
from typing import Annotated, Literal
from unittest.mock import patch

from pydantic import Field

from infinitebacklog_mcp import registry
from infinitebacklog_mcp.registry import OpError, op

Slug = Annotated[str, Field(description="Game slug from search_games.")]


class RegistryCase(unittest.TestCase):
    def setUp(self):
        patcher = patch.object(registry, "_operations", {})
        patcher.start()
        self.addCleanup(patcher.stop)

    def add_rating(self):
        @op(name="set_rating", group="reviews", title="Rate a game", idempotent=True, positional=["slug"])
        async def set_rating(
            client,
            slug: Slug,
            score: Annotated[int | None, Field(description="1 to 10.", ge=1, le=10)] = None,
            mode: Annotated[Literal["overall", "story"], Field(description="Which score.")] = "overall",
        ) -> dict:
            """Rate a game from 1 to 10."""
            return {"client": client, "slug": slug, "score": score, "mode": mode}

        return set_rating


class RegisterTests(RegistryCase):
    def test_metadata_and_parameters_are_recorded(self):
        func = self.add_rating()
        found = registry.get("set_rating")
        self.assertIs(found.func, func)
        self.assertEqual(found.description, "Rate a game from 1 to 10.")
        self.assertEqual([p.name for p in found.params], ["slug", "score", "mode"])
        self.assertEqual([p.required for p in found.params], [True, False, False])
        self.assertEqual(found.params[1].type, int | None)
        self.assertEqual(found.params[0].description, "Game slug from search_games.")

    def test_bad_definitions_are_refused(self):
        async def fine(client) -> dict:
            """Fine."""
            return {}

        async def no_doc(client) -> dict:
            return {}

        async def no_client(slug: Slug) -> dict:
            """No client."""
            return {}

        async def undescribed(client, slug: str) -> dict:
            """An argument with no description."""
            return {}

        async def loose(client, **extra) -> dict:
            """Takes anything."""
            return {}

        def not_async(client) -> dict:
            """Not async."""
            return {}

        good = {"name": "a_tool", "group": "stats", "title": "A tool"}
        cases = {
            "name": (fine, {**good, "name": "Bad-Name"}),
            "group": (fine, {**good, "group": "nope"}),
            "docstring": (no_doc, good),
            "client": (no_client, good),
            "description": (undescribed, good),
            "kwargs": (loose, good),
            "async": (not_async, good),
            "positional": (fine, {**good, "positional": ["slug"]}),
            "read-only and destructive": (fine, {**good, "read_only": True, "destructive": True, "asks": ["delete"]}),
            "read-only that asks": (fine, {**good, "read_only": True, "asks": ["publish"]}),
            "destructive without asking": (fine, {**good, "destructive": True}),
        }
        for label, (func, meta) in cases.items():
            with self.subTest(label), self.assertRaises((TypeError, ValueError)):
                op(**meta)(func)
        self.assertEqual(registry.operations(), [])

    def test_a_name_can_be_used_once(self):
        self.add_rating()
        with self.assertRaises(ValueError):
            self.add_rating()


class ArgumentTests(RegistryCase):
    def test_run_converts_text_from_the_command_line(self):
        self.add_rating()
        out = asyncio.run(registry.get("set_rating").run("me", {"slug": "hades--1", "score": "9"}))
        self.assertEqual(out, {"client": "me", "slug": "hades--1", "score": 9, "mode": "overall"})

    def test_problems_name_the_argument_but_not_its_value(self):
        self.add_rating()
        with self.assertRaises(OpError) as caught:
            registry.get("set_rating").validate({"score": 11, "mode": "private words", "typo": "private words"})
        error = caught.exception
        self.assertEqual((error.code, error.failure), ("invalid_input", "input"))
        named = {p["argument"] for p in error.details["problems"]}
        self.assertEqual(named, {"slug", "score", "mode", "typo"})
        self.assertNotIn("private words", str(error.to_dict()))


class ListingTests(RegistryCase):
    def setUp(self):
        super().setUp()
        self.add_rating()

        @op(name="search_games", group="catalog", title="Search games", read_only=True, auth="optional")
        async def search_games(client) -> dict:
            """Search the catalog."""
            return {}

        @op(name="delete_item", group="delete", title="Delete", destructive=True, asks=["delete"])
        async def delete_item(client) -> dict:
            """Delete one item."""
            return {}

    def names(self, **filters):
        return [o.name for o in registry.operations(**filters)]

    def test_order_and_filters(self):
        self.assertEqual(self.names(), ["search_games", "set_rating", "delete_item"])
        self.assertEqual(self.names(read_only=True), ["search_games"])
        self.assertEqual(self.names(groups=["reviews", "delete"]), ["set_rating", "delete_item"])
        self.assertEqual(self.names(groups=[]), [])

    def test_unknown_names_are_errors(self):
        for call in (lambda: registry.operations(groups=["nope"]), lambda: registry.get("nope")):
            with self.assertRaises(OpError) as caught:
                call()
            self.assertEqual(caught.exception.failure, "input")


class OpErrorTests(unittest.TestCase):
    def test_empty_parts_are_left_out(self):
        self.assertEqual(OpError("gone", "It is gone.").to_dict(), {"error": "gone", "message": "It is gone."})
        full = OpError("gone", "It is gone.", hint="Look elsewhere.", details={"id": 4}).to_dict()
        self.assertEqual((full["hint"], full["details"]), ("Look elsewhere.", {"id": 4}))


if __name__ == "__main__":
    unittest.main()
