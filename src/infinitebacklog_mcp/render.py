"""Readable plain text for any reply."""
from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping
from typing import Any

MAX_COLUMNS = 6
_SNAKE_RE = re.compile(r"[a-z0-9]+(?:_[a-z0-9]+)*")
# Names and reviews come from the site: an escape sequence in one must not drive the terminal.
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def label(key: str) -> str:
    """snake_case becomes "Snake case". Other keys are the user's own words and stay as they are."""
    if not _SNAKE_RE.fullmatch(key):
        return _clean(key)
    words = key.replace("_", " ")
    return words[:1].upper() + words[1:]


def value_text(value: Any) -> str:
    """One value as text. Lists of plain values are joined with commas."""
    if value is None:
        return "none"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, Mapping):
        return ", ".join(f"{label(str(k))}: {value_text(v)}" for k, v in value.items() if v is not None)
    if isinstance(value, (list, tuple)):
        return ", ".join(value_text(v) for v in value if v is not None) or "none"
    return _clean(str(value))


def render(data: Mapping[str, Any]) -> str:
    return "\n".join(_mapping(data))


def _clean(text: str) -> str:
    return _CONTROL_RE.sub("", text.replace("\r\n", "\n"))


def _indent(lines: list[str]) -> list[str]:
    return [f"  {line}" if line else "" for line in lines]


def _mapping(data: Mapping[str, Any]) -> list[str]:
    lines: list[str] = []
    for key, value in data.items():
        if value is None:
            continue
        name = label(str(key))
        if isinstance(value, Mapping):
            inner = _mapping(value)
            lines += [f"{name}:", *_indent(inner)] if inner else [f"{name}: none"]
        elif isinstance(value, (list, tuple)) and any(isinstance(v, (Mapping, list, tuple)) for v in value):
            lines += [f"{name}:", *_indent(_entries(value))]
        else:
            text = value_text(value)
            if "\n" in text:
                lines += [f"{name}:", *_indent(text.split("\n"))]
            else:
                lines.append(f"{name}: {text}")
    return lines


def _entries(rows: list[Any] | tuple[Any, ...]) -> list[str]:
    rows = [row for row in rows if row is not None]
    columns = _columns(rows)
    if columns:
        return _table(columns, rows)
    lines: list[str] = []
    for row in rows:
        if isinstance(row, Mapping):
            if lines:
                lines.append("")
            lines += _mapping(row)
        else:
            lines += value_text(row).split("\n")
    return lines


def _columns(rows: list[Any]) -> list[str]:
    """The column keys when the rows are flat objects that fit side by side, else none."""
    keys: dict[str, None] = {}
    for row in rows:
        if not isinstance(row, Mapping):
            return []
        for key, value in row.items():
            if value is None:
                continue
            if isinstance(value, Mapping) or (isinstance(value, str) and "\n" in value):
                return []
            if isinstance(value, (list, tuple)) and any(isinstance(v, (Mapping, list, tuple)) for v in value):
                return []
            keys[key] = None
    return list(keys) if len(keys) <= MAX_COLUMNS else []


def _width(text: str) -> int:
    # Japanese and Chinese characters take two cells in a terminal.
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in text)


def _table(columns: list[str], rows: list[Any]) -> list[str]:
    cells = [[label(str(c)) for c in columns]]
    cells += [["" if row.get(c) is None else value_text(row[c]) for c in columns] for row in rows]
    widths = [max(_width(line[i]) for line in cells) for i in range(len(columns))]
    padded = [[text + " " * (width - _width(text)) for text, width in zip(line, widths)] for line in cells]
    return ["  ".join(line).rstrip() for line in padded]
