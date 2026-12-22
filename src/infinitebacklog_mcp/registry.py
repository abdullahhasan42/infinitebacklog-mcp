"""One description of every operation, read by both the MCP server and the command line.

An operation is an async function whose first argument is the client. Its other arguments
are declared as Annotated[type, Field(description="...")], and its docstring becomes the
tool description and the command help. It returns a dict, or raises OpError.
"""
from __future__ import annotations

import inspect
import re
import typing
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, ValidationError, create_model
from pydantic.fields import FieldInfo

GROUPS = (
    "session",
    "catalog",
    "collection",
    "reviews",
    "play_records",
    "playthroughs",
    "tags",
    "wishlist",
    "lists",
    "playtime",
    "stats",
    "delete",
)

Auth = Literal["required", "optional"]
Failure = Literal["api", "input", "not_found", "sign_in", "network"]
Risk = Literal["delete", "publish", "playtime"]

_NAME_RE = re.compile(r"^[a-z]+(?:_[a-z]+)*$")


class OpError(Exception):
    """A failure the caller can act on.

    code     short and stable, for programs ("game_not_found")
    message  what happened, in plain words
    hint     what to do next
    failure  the kind of failure; the command line turns it into an exit code
    details  extra data for the caller; never a token, a header or a password
    """

    def __init__(
        self,
        code: str,
        message: str,
        *,
        hint: str = "",
        failure: Failure = "api",
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint
        self.failure: Failure = failure
        self.details = dict(details or {})

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"error": self.code, "message": self.message}
        if self.hint:
            out["hint"] = self.hint
        if self.details:
            out["details"] = self.details
        return out


@dataclass(frozen=True)
class ApprovalRequest:
    """What the user is asked before a delete, a publish or a public playtime."""

    risk: Risk
    title: str
    preview: Mapping[str, Any]


# Returns when the user said yes. Raises OpError when they did not, or could not be asked.
Approver = Callable[[ApprovalRequest], Awaitable[None]]


@dataclass(frozen=True)
class Param:
    name: str
    annotation: Any  # the full Annotated[...] type
    type: Any  # the plain type inside it
    description: str
    default: Any = inspect.Parameter.empty

    @property
    def required(self) -> bool:
        return self.default is inspect.Parameter.empty


@dataclass(frozen=True)
class Operation:
    name: str
    group: str
    title: str
    description: str
    func: Callable[..., Awaitable[dict[str, Any]]]
    params: tuple[Param, ...]
    read_only: bool
    destructive: bool
    idempotent: bool
    auth: Auth
    asks: tuple[Risk, ...]
    positional: tuple[str, ...]
    model: type[BaseModel] = field(repr=False)

    def validate(self, arguments: Mapping[str, Any]) -> dict[str, Any]:
        """Check and convert the arguments. Raises OpError("invalid_input") naming each problem."""
        try:
            parsed = self.model.model_validate(dict(arguments))
        except ValidationError as exc:
            problems = [
                {"argument": ".".join(str(p) for p in e["loc"]) or "arguments", "problem": e["msg"]}
                for e in exc.errors(include_url=False, include_input=False, include_context=False)
            ]
            names = ", ".join(dict.fromkeys(p["argument"] for p in problems))
            raise OpError(
                "invalid_input",
                f"{self.name} could not use these arguments: {names}.",
                hint="Correct them and try again.",
                failure="input",
                details={"problems": problems},
            ) from None
        return {p.name: getattr(parsed, p.name) for p in self.params}

    async def run(self, client: Any, arguments: Mapping[str, Any]) -> dict[str, Any]:
        """Validate the arguments, then call the operation."""
        return await self.func(client, **self.validate(arguments))


_operations: dict[str, Operation] = {}


def op(
    *,
    name: str,
    group: str,
    title: str,
    read_only: bool = False,
    destructive: bool = False,
    idempotent: bool = False,
    auth: Auth = "required",
    asks: Iterable[Risk] = (),
    positional: Iterable[str] = (),
) -> Callable[[Callable[..., Awaitable[dict[str, Any]]]], Callable[..., Awaitable[dict[str, Any]]]]:
    """Register an operation. The function itself is returned unchanged.

    asks        the approvals it may ask for; the front ends add their confirm option from this
    positional  arguments the command line takes without a flag, in order
    """

    def register(func: Callable[..., Awaitable[dict[str, Any]]]):
        operation = _build(
            func,
            name=name,
            group=group,
            title=title,
            read_only=read_only,
            destructive=destructive,
            idempotent=idempotent,
            auth=auth,
            asks=tuple(asks),
            positional=tuple(positional),
        )
        if name in _operations:
            raise ValueError(f"{name} is registered twice")
        _operations[name] = operation
        return func

    return register


def _build(func: Callable[..., Awaitable[dict[str, Any]]], **meta: Any) -> Operation:
    name = meta["name"]
    if not _NAME_RE.fullmatch(name):
        raise ValueError(f"{name!r} is not a snake_case name")
    if not inspect.iscoroutinefunction(func):
        raise TypeError(f"{name} must be an async function")
    if meta["group"] not in GROUPS:
        raise ValueError(f"{name}: unknown group {meta['group']!r}")
    if meta["read_only"] and (meta["destructive"] or meta["asks"]):
        raise ValueError(f"{name}: a read-only operation cannot be destructive or ask for approval")
    if meta["destructive"] and "delete" not in meta["asks"]:
        raise ValueError(f"{name}: a destructive operation must ask before it deletes")
    description = inspect.cleandoc(func.__doc__ or "")
    if not description:
        raise ValueError(f"{name} needs a docstring")
    params = _params(func, name)
    unknown = set(meta["positional"]) - {p.name for p in params}
    if unknown:
        raise ValueError(f"{name}: positional names are not arguments: {sorted(unknown)}")
    fields: dict[str, Any] = {p.name: (p.annotation, ... if p.required else p.default) for p in params}
    model = create_model(f"{name}_arguments", __config__=ConfigDict(extra="forbid"), **fields)
    return Operation(description=description, func=func, params=params, model=model, **meta)


def _params(func: Callable[..., Any], name: str) -> tuple[Param, ...]:
    signature = list(inspect.signature(func).parameters.values())
    if not signature or signature[0].name != "client":
        raise TypeError(f"{name}: the first argument must be client")
    hints = typing.get_type_hints(func, include_extras=True)
    params = []
    for p in signature[1:]:
        if p.kind not in (p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY):
            raise TypeError(f"{name}: {p.name} cannot be *args or **kwargs")
        annotation = hints.get(p.name)
        info = next((m for m in getattr(annotation, "__metadata__", ()) if isinstance(m, FieldInfo)), None)
        if info is None or not info.description:
            raise TypeError(f"{name}: {p.name} needs Annotated[type, Field(description=...)]")
        params.append(Param(p.name, annotation, typing.get_args(annotation)[0], info.description, p.default))
    return tuple(params)


def get(name: str) -> Operation:
    try:
        return _operations[name]
    except KeyError:
        raise OpError("unknown_operation", f"There is no operation called {name}.", failure="input") from None


def operations(*, groups: Iterable[str] | None = None, read_only: bool = False) -> list[Operation]:
    """Registered operations in group order. groups narrows the list; read_only drops the writes."""
    wanted = None if groups is None else set(groups)
    if wanted is not None and (unknown := wanted - set(GROUPS)):
        raise OpError(
            "unknown_group",
            f"Unknown tool group: {', '.join(sorted(unknown))}.",
            hint=f"Use any of: {', '.join(GROUPS)}.",
            failure="input",
        )
    chosen = [
        o for o in _operations.values() if (wanted is None or o.group in wanted) and (o.read_only or not read_only)
    ]
    return sorted(chosen, key=lambda o: GROUPS.index(o.group))
