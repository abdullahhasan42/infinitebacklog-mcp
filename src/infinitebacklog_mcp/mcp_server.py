"""The MCP server: every operation in the registry as a tool, over stdio."""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import sys
from collections.abc import Iterable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError, version
from typing import Any

import mcp_types as types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
from mcp_types.version import MODERN_PROTOCOL_VERSIONS

from . import ops, registry
from .approval import Codes, fingerprint, load_settings, preview_text
from .client import IBClient
from .registry import ApprovalRequest, OpError, Operation
from .signin import SignInWindow
from .store import SessionStore

logger = logging.getLogger(__name__)

INSTRUCTIONS = (
    "Infinite Backlog collection, reviews, play records, playthroughs, tags, wishlist, lists and stats for one "
    "signed-in user. Find a game with search_games and pass its slug to the other tools. A game can have several "
    "copies, one per platform: when a tool asks for collection_id, get_copies lists them. Arguments you leave out "
    "keep their stored value. Deletes and anything public need the user's approval: show the preview, and never pass "
    "a confirm code the user has not agreed to. If a tool says the user is not signed in, ask them to sign in in the "
    "window that opened, or to run ibl login. Never ask for a password in chat."
)
CONFIRM_DESCRIPTION = "Code from the preview. Pass it only after the user agreed."
_FORM = {
    "type": "object",
    "properties": {"approve": {"type": "boolean", "title": "Go ahead?"}},
    "required": ["approve"],
}
_TRUE = frozenset({"1", "true", "yes", "on"})


def tool_schema(operation: Operation) -> dict[str, Any]:
    schema = _shorten(operation.model.model_json_schema())
    if operation.asks:
        schema.setdefault("properties", {})["confirm"] = {"type": "string", "description": CONFIRM_DESCRIPTION}
    return schema


def _shorten(node: Any) -> Any:
    """Drop what costs tokens and says nothing. Property names are kept, even one called "title"."""
    if not isinstance(node, dict):
        return node
    out: dict[str, Any] = {}
    for key, value in node.items():
        # Unknown arguments are refused by Operation.validate, so additionalProperties need not say it too.
        if key == "title" or (key, value) in (("default", None), ("additionalProperties", False)):
            continue
        if key in ("properties", "$defs"):
            out[key] = {name: _shorten(child) for name, child in value.items()}
        elif key in ("anyOf", "oneOf", "allOf", "prefixItems"):
            out[key] = [_shorten(child) for child in value]
        elif key in ("items", "additionalProperties"):
            out[key] = _shorten(value)
        else:
            out[key] = value
    options = out.get("anyOf")
    if options and len(options) == 2 and {"type": "null"} in options:
        del out["anyOf"]
        out = {**next(o for o in options if o != {"type": "null"}), **out}
    return out


def tool_definition(operation: Operation) -> types.Tool:
    return types.Tool(
        name=operation.name,
        description=operation.description,
        input_schema=tool_schema(operation),
        # Hints that match the protocol's own defaults are left out; every definition costs the agent tokens.
        annotations=types.ToolAnnotations(
            title=operation.title,
            read_only_hint=operation.read_only or None,
            destructive_hint=None if operation.read_only or operation.destructive else False,
            idempotent_hint=operation.idempotent or None,
        ),
    )


# --- approval ---------------------------------------------------------------


@dataclass(frozen=True)
class _Call:
    ctx: Any
    params: types.CallToolRequestParams
    arguments: Mapping[str, Any]
    confirm: Any


_current: ContextVar[_Call] = ContextVar("ib_call")


class _NeedsInput(Exception):
    """Carries an InputRequiredResult out of the operation that asked."""

    def __init__(self, result: types.InputRequiredResult) -> None:
        super().__init__()
        self.result = result


def _can_show_forms(session: Any) -> bool:
    capabilities = session.client_capabilities
    elicitation = capabilities.elicitation if capabilities else None
    # An empty declaration means forms; one that names only links does not.
    return elicitation is not None and (elicitation.form is not None or elicitation.url is None)


def _said_yes(answer: Any) -> bool:
    return (
        isinstance(answer, types.ElicitResult)
        and answer.action == "accept"
        and (answer.content or {}).get("approve") is True
    )


def _not_approved() -> OpError:
    return OpError(
        "not_approved",
        "This was not approved, so nothing was changed.",
        hint="Do not try again unless the user asks you to. If they saw no question, this app cannot show one, "
             "and they can run the ibl command in a terminal instead.",
        failure="input",
    )


async def _approve(codes: Codes, request: ApprovalRequest) -> None:
    if getattr(load_settings(), request.risk) == "auto":
        return
    call = _current.get(None)
    if call is None:
        raise OpError("approval_unavailable", "Approval could not be asked for, so nothing was changed.",
                      failure="input")
    session = call.ctx.session
    mark = fingerprint(call.params.name, call.arguments, request)
    modern = session.protocol_version in MODERN_PROTOCOL_VERSIONS
    can_ask = _can_show_forms(session) and (session.can_send_request or modern)

    if call.confirm not in (None, ""):
        if isinstance(call.confirm, str) and codes.redeem(call.confirm, mark):
            return
        details = {"preview": preview_text(request)}
        hint = "Call again without confirm, and the user will be asked."
        if not can_ask:
            # A client that can prompt never gets a code: a made-up one would then buy a real one
            # and the user would never see the prompt.
            details["confirm"] = codes.issue(mark)
            hint = "Show this to the user, and only if they agree call again with the same arguments and confirm."
        raise OpError("code_not_valid", "That code is not valid for this change, so nothing was changed.",
                      hint=hint, failure="input", details=details)

    if not can_ask:
        raise OpError(
            "approval_needed",
            "This needs the user's approval first, so nothing was changed.",
            hint="Show this to the user, and only if they agree call again with the same arguments and confirm.",
            failure="input",
            details={"preview": preview_text(request), "confirm": codes.issue(mark)},
        )

    if session.can_send_request:
        try:
            answer = await session.elicit_form(preview_text(request), _FORM, related_request_id=call.ctx.request_id)
        except Exception:
            logger.warning("the approval prompt failed", exc_info=True)
            raise _not_approved() from None
        if not _said_yes(answer):
            raise _not_approved()
        return

    # No way to ask during the call: hand the form back, and the client calls again with the answer.
    state_mark = f"state:{mark}"  # kept apart from confirm codes, so one cannot be used as the other
    state = call.params.request_state
    if state is None and not call.params.input_responses:
        form = types.ElicitRequestFormParams(message=preview_text(request), requested_schema=_FORM)
        raise _NeedsInput(
            types.InputRequiredResult(
                input_requests={"approval": types.ElicitRequest(params=form)},
                request_state=codes.issue(state_mark),
            )
        )
    answer = (call.params.input_responses or {}).get("approval")
    if state is None or not codes.redeem(state, state_mark) or not _said_yes(answer):
        raise _not_approved()


# --- the server -------------------------------------------------------------


def _text_result(data: Any, *, is_error: bool = False) -> types.CallToolResult:
    text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    # A lone surrogate from the site would break the UTF-8 stream.
    text = text.encode("utf-8", "replace").decode("utf-8")
    return types.CallToolResult(content=[types.TextContent(text=text)], is_error=is_error)


def _package_version() -> str:
    try:
        return version("infinitebacklog-mcp")
    except PackageNotFoundError:
        return ""


def build_server(client: IBClient, operations: Iterable[Operation], *, codes: Codes | None = None) -> Server:
    issued = codes if codes is not None else Codes()
    by_name = {o.name: o for o in operations}
    tools = [tool_definition(o) for o in by_name.values()]

    async def approver(request: ApprovalRequest) -> None:
        await _approve(issued, request)

    client.approver = approver

    async def list_tools(ctx: Any, params: Any) -> types.ListToolsResult:
        return types.ListToolsResult(tools=tools)

    async def call_tool(ctx: Any, params: types.CallToolRequestParams) -> Any:
        operation = by_name.get(params.name)
        if operation is None:
            error = OpError("unknown_tool", f"There is no tool called {params.name}.",
                            hint="Use one of the tools in the list.", failure="input")
            return _text_result(error.to_dict(), is_error=True)
        arguments = dict(params.arguments or {})
        confirm = arguments.pop("confirm", None) if operation.asks else None
        token = _current.set(_Call(ctx, params, dict(arguments), confirm))
        try:
            return _text_result(await operation.run(client, arguments))
        except _NeedsInput as needed:
            return needed.result
        except OpError as error:
            return _text_result(error.to_dict(), is_error=True)
        except Exception as error:
            logger.exception("%s failed", operation.name)
            failed = OpError("internal_error", f"The tool failed with an unexpected {type(error).__name__}.",
                             hint="Check whether anything was changed before you try again.")
            return _text_result(failed.to_dict(), is_error=True)
        finally:
            _current.reset(token)

    return Server(
        "infinitebacklog",
        version=_package_version(),
        instructions=INSTRUCTIONS,
        on_list_tools=list_tools,
        on_call_tool=call_tool,
    )


def _from_environment() -> Server:
    ops.load()
    wanted = [g.strip() for g in os.environ.get("IB_TOOLSETS", "").split(",") if g.strip()]
    operations = registry.operations(
        groups=[*wanted, "session"] if wanted else None,
        read_only=os.environ.get("IB_READ_ONLY", "").strip().lower() in _TRUE,
    )
    store = SessionStore()
    client = IBClient(store=store, sign_in_prompt=SignInWindow(store))
    return build_server(client, operations)


async def serve(server: Server | None = None) -> None:
    server = server if server is not None else _from_environment()
    async with stdio_server() as (read_stream, write_stream):
        # print() buffers. Left pointing at stdout it would reach the protocol stream when the server exits.
        with contextlib.redirect_stdout(sys.stderr):
            await server.run(read_stream, write_stream, server.create_initialization_options())


def main() -> None:
    logging.basicConfig(stream=sys.stderr, level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    try:
        server = _from_environment()
    except OpError as error:
        print(f"infinitebacklog-mcp: {error.message} {error.hint}".rstrip(), file=sys.stderr)
        raise SystemExit(2) from None
    try:
        asyncio.run(serve(server))
    except KeyboardInterrupt:
        raise SystemExit(130) from None


if __name__ == "__main__":
    main()
