"""Every operation, one module per area. load() registers them all."""
from __future__ import annotations

from importlib import import_module

MODULES = (
    "session",
    "catalog",
    "collection",
    "reviews",
    "play_records",
    "playthroughs",
    "tags",
    "wishlist",
    "lists",
    "playtimes",
    "stats",
    "delete",
)


def load() -> None:
    for name in MODULES:
        import_module(f"{__name__}.{name}")
