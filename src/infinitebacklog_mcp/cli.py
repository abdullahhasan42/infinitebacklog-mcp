"""ibl, the command line front end: one command per operation, plus the account commands."""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import ctypes
import getpass
import json
import os
import platform
import re
import secrets
import signal
import sys
import tempfile
import types
import typing
from collections.abc import Callable, Iterable
from dataclasses import replace
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Annotated, Any, Literal

from . import ops, registry
from .approval import Settings, load_settings, preview_text, save_settings, settings_saved
from .client import IBClient
from .registry import ApprovalRequest, OpError, Operation, Param
from .render import render
from .store import SERVICE, FileLock, config_dir

if sys.platform == "win32":
    import msvcrt

PROG = "ibl"
EXIT_CODES = {"api": 1, "input": 2, "not_found": 3, "sign_in": 4, "network": 5}
INTERRUPTED = 130
LOGIN_TRIES = 3
_GROUP_TITLES = {"play_records": "Play records", "delete": "Deletes"}
_UNSET = object()
_DETAILS_FOR_PROGRAMS = ("preview", "action", "status", "slug")
_SNAKE_NAME = re.compile(r"\b[a-z]+(?:_[a-z]+)+\b")
_SET_TO = re.compile(r"\b([a-z_]+)=([a-z]+)\b")


def main(
    argv: list[str] | None = None,
    *,
    client: IBClient | None = None,
    operations: Iterable[Operation] | None = None,
) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    for stream in (sys.stdout, sys.stderr):
        # A game name must never crash a console that is not set to UTF-8.
        if reconfigure := getattr(stream, "reconfigure", None):
            reconfigure(encoding="utf-8", errors="replace")
    as_json = "--json" in argv
    try:
        return _dispatch(argv, client, operations)
    except KeyboardInterrupt:
        return INTERRUPTED
    except OpError as error:
        return _fail(error, as_json, operations)
    except Exception as error:
        return _fail(_unexpected(error), as_json)


def _dispatch(argv: list[str], client: IBClient | None, operations: Iterable[Operation] | None) -> int:
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(_overview(_all(operations)))
        return 0
    if argv[0] == "--version":
        print(f"{PROG} {_version()}")
        return 0
    command, rest = argv[0], argv[1:]
    try:
        if command in _ACCOUNT:
            return _ACCOUNT[command][1](rest, client, operations)
        found = {o.name: o for o in _all(operations)}.get(command.replace("-", "_"))
        if found is None:
            raise OpError("unknown_command", f"There is no command called {command}.",
                          hint=f"Run {PROG} --help for the list.", failure="input")
        return _run_operation(found, rest, client, operations)
    except SystemExit as stop:  # argparse, after printing --help
        return int(stop.code or 0)


def _all(operations: Iterable[Operation] | None) -> list[Operation]:
    if operations is not None:
        return list(operations)
    ops.load()
    return registry.operations()


def _version() -> str:
    try:
        return version("infinitebacklog-mcp")
    except PackageNotFoundError:
        return "unknown"


def _unexpected(error: Exception) -> OpError:
    return OpError("internal_error", f"{PROG} failed with an unexpected {type(error).__name__}.")


def _as_typed(text: str, operations: Iterable[Operation] | None = None) -> str:
    """Tool texts in the words that work here: get-copies, --collection-id 5, --publish."""
    commands, options = {}, {}
    for o in registry.operations() if operations is None else operations:
        commands[o.name] = o.name.replace("_", "-")
        options.update({p.name: f"--{p.name.replace('_', '-')}" for p in o.params if p.name not in o.positional})
    names = {**options, **commands}

    def assigned(found: re.Match[str]) -> str:
        name, value = found.groups()
        if name not in options:
            return found[0]
        return options[name] if value == "true" else f"{options[name]} {value}"

    text = _SET_TO.sub(assigned, text.replace("[] empties", '"" empties'))
    return _SNAKE_NAME.sub(lambda found: names.get(found[0], found[0]), text)


def _fail(error: OpError, as_json: bool, operations: Iterable[Operation] | None = None) -> int:
    if as_json:
        print(json.dumps(error.to_dict(), ensure_ascii=False, indent=2))
    else:
        # Codes for programs stay in --json. What helps a person choose is shown: the copies, the bad arguments.
        more = {k: v for k, v in error.details.items() if k not in _DETAILS_FOR_PROGRAMS}
        message, hint = (_as_typed(text, operations) for text in (error.message, error.hint))
        _say(*[text for text in (message, error.details.get("preview"), render(more), hint) if text])
    return EXIT_CODES.get(error.failure, 1)


def _say(*lines: str) -> None:
    print(*lines, sep="\n", file=sys.stderr)


def _ask(prompt: str) -> str:
    # input() would write the prompt to stdout, which --json keeps for the reply.
    sys.stderr.write(prompt)
    sys.stderr.flush()
    return sys.stdin.readline().strip()


def _has_terminal() -> bool:
    if sys.stdin is None or not sys.stdin.isatty():
        return False
    if sys.platform != "win32":
        return True
    # Windows also calls NUL a terminal, and nobody can answer a question there.
    try:
        handle = msvcrt.get_osfhandle(sys.stdin.fileno())
    except (OSError, ValueError):
        return True
    mode = ctypes.c_ulong()
    return bool(ctypes.windll.kernel32.GetConsoleMode(ctypes.c_void_p(handle), ctypes.byref(mode)))


def _overview(operations: list[Operation]) -> str:
    sections: dict[str, list[tuple[str, str]]] = {"Account": [(name, entry[0]) for name, entry in _ACCOUNT.items()]}
    for o in operations:
        title = "Account" if o.group == "session" else _GROUP_TITLES.get(o.group, o.group.capitalize())
        sections.setdefault(title, []).append((o.name.replace("_", "-"), o.title))
    width = max(len(name) for rows in sections.values() for name, _ in rows)
    lines = [f"usage: {PROG} <command> [arguments]", "       ibl --version"]
    for title, rows in sections.items():
        lines += ["", title, *[f"  {name.ljust(width)}  {text}" for name, text in rows]]
    lines += ["", f"Run {PROG} <command> --help to see its arguments."]
    return "\n".join(lines)


# --- operations -------------------------------------------------------------


class _Parser(argparse.ArgumentParser):
    without_flag: tuple[str, ...] = ()
    typed: tuple[str, ...] = ()

    def error(self, message: str) -> typing.NoReturn:
        hint = f"Run {self.prog} --help to see the arguments."
        flags = {argument.partition("=")[0] for argument in self.typed}
        if wrong := [name for name in self.without_flag if f"--{name}" in flags]:
            hint = f"Type the value of {' and '.join(wrong)} without a flag. {hint}"
        raise OpError("invalid_input", f"{self.prog}: {message}", hint=hint, failure="input")


def _parser(command: str, description: str) -> _Parser:
    return _Parser(
        prog=f"{PROG} {command}",
        description=description,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False,
    )


def _plain(annotation: Any) -> tuple[Any, bool]:
    """The type without Annotated and None, and whether None was allowed."""
    while typing.get_origin(annotation) is Annotated:
        annotation = typing.get_args(annotation)[0]
    if typing.get_origin(annotation) in (typing.Union, types.UnionType):
        options = typing.get_args(annotation)
        rest = [a for a in options if a is not type(None)]
        if len(rest) == 1:
            return _plain(rest[0])[0], len(rest) < len(options)
    return annotation, False


def _options(param: Param) -> dict[str, Any]:
    kind, optional = _plain(param.type)
    if kind is bool:
        if not optional and param.default is False:
            return {"action": "store_true"}
        return {"action": argparse.BooleanOptionalAction}
    options: dict[str, Any] = {}
    if typing.get_origin(kind) is list:
        options["action"] = "append"
        kind = _plain((typing.get_args(kind) or (str,))[0])[0]
    if typing.get_origin(kind) is Literal:
        values = typing.get_args(kind)
        options["choices"] = list(values)
        if not isinstance(values[0], str):
            options["type"] = type(values[0])
    return options


def _operation_parser(operation: Operation, operations: Iterable[Operation] | None = None) -> _Parser:
    parser = _parser(operation.name.replace("_", "-"), _as_typed(operation.description, operations))
    by_name = {p.name: p for p in operation.params}
    ordered = [by_name[n] for n in operation.positional]
    ordered += [p for p in operation.params if p.name not in operation.positional]
    for param in ordered:
        options = _options(param)
        text = _as_typed(param.description, operations).replace("%", "%%")
        flag = param.name.replace("_", "-")
        if param.name in operation.positional and options.get("action") in (None, "append"):
            if options.pop("action", None):
                options["nargs"] = "+" if param.required else "*"
                if not param.required:
                    options.pop("choices", None)
            elif not param.required:
                options["nargs"] = "?"
            if "choices" in options:
                text += f" One of: {', '.join(map(str, options['choices']))}."
            parser.add_argument(param.name, default=_UNSET, metavar=flag, help=text, **options)
            parser.without_flag += (flag,)
            continue
        if options.get("action") == "append":
            text += " Repeat for more than one."
        parser.add_argument(f"--{flag}", dest=param.name, default=argparse.SUPPRESS, required=param.required,
                            help=text, **options)
    parser.add_argument("--json", dest="_json", action="store_true", help="Print the reply as JSON.")
    if operation.asks:
        parser.add_argument("--yes", dest="_yes", action="store_true", help="Go ahead without being asked.")
    return parser


def _approver(yes: bool) -> Callable[[ApprovalRequest], Any]:
    async def approve(request: ApprovalRequest) -> None:
        if yes or getattr(load_settings(), request.risk) == "auto":
            return
        if not _has_terminal():
            raise OpError(
                "approval_needed",
                "This needs your approval first, so nothing was changed.",
                hint="Show this to the user first. If they agree, run the command again with --yes.",
                failure="input",
                details={"preview": preview_text(request)},
            )
        _say(preview_text(request))
        # asyncio.run turns Ctrl+C into a cancel, which a blocked read would never see.
        previous = signal.signal(signal.SIGINT, signal.default_int_handler)
        try:
            answer = _ask("Go ahead? [y/N] ")
        finally:
            signal.signal(signal.SIGINT, previous)
        if answer.lower() not in ("y", "yes"):
            raise OpError("not_approved", "You did not approve this, so nothing was changed.", failure="input")

    return approve


def _run_operation(
    operation: Operation, argv: list[str], client: IBClient | None,
    operations: Iterable[Operation] | None,
) -> int:
    parser = _operation_parser(operation, operations)
    parser.typed = tuple(argv)
    parsed = vars(parser.parse_args(argv))
    arguments = {p.name: parsed[p.name] for p in operation.params if parsed.get(p.name, _UNSET) is not _UNSET}
    # An empty list cannot be typed, so one empty value stands for it.
    arguments = {k: [] if v == [""] else v for k, v in arguments.items()}
    client = client if client is not None else IBClient()
    client.approver = _approver(parsed.get("_yes", False))
    with contextlib.redirect_stdout(sys.stderr):
        data = asyncio.run(operation.run(client, arguments))
    print(json.dumps(data, ensure_ascii=False, indent=2) if parsed["_json"] else render(data))
    return 0


# --- account commands -------------------------------------------------------


def _login(argv: list[str], client: IBClient | None, operations: Any) -> int:
    parser = _parser("login", "Sign in to Infinite Backlog. Your password is asked for here and is never stored.")
    how = parser.add_mutually_exclusive_group()
    how.add_argument("--from-env", action="store_true",
                     help="Take IB_USERNAME and IB_PASSWORD from the environment or from .env in this folder.")
    how.add_argument("--window", action="store_true", help="Used by the server when it opens a sign-in window.")
    args = parser.parse_args(argv)
    client = client if client is not None else IBClient()
    if args.window:
        return _login_window(client)
    _sign_in(client, _env_credentials() if args.from_env else _ask_credentials())
    return 0


def _sign_in(client: IBClient, credentials: tuple[str, str]) -> None:
    user = asyncio.run(client.sign_in(*credentials))
    print(f"Signed in as {user.username}.")
    _first_setup()


def _ask_credentials() -> tuple[str, str]:
    if not _has_terminal():
        raise OpError("no_terminal", "A terminal is needed to ask for your password.",
                      hint=f"Run {PROG} login in a terminal, or use {PROG} login --from-env.", failure="input")
    username = _ask("Username or email: ")
    password = getpass.getpass("Password: ") if username else ""
    if not username or not password:
        raise OpError("missing_credentials", "No username or password was entered.",
                      hint="Type both, then press Enter.", failure="input")
    return username, password


def _env_credentials() -> tuple[str, str]:
    stored = _read_env(Path.cwd() / ".env")
    username = os.environ.get("IB_USERNAME", "").strip() or stored.get("IB_USERNAME", "")
    password = os.environ.get("IB_PASSWORD", "") or stored.get("IB_PASSWORD", "")
    if not username or not password:
        raise OpError("missing_credentials", "IB_USERNAME and IB_PASSWORD are not both set.",
                      hint="Set them, or add them to .env in this folder.", failure="input")
    return username, password


def _read_env(path: Path) -> dict[str, str]:
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return {}
    values = {}
    for line in text.splitlines():
        key, found, value = line.strip().partition("=")
        key = key.strip().removeprefix("export ").strip()
        if not found or key.startswith("#"):
            continue
        value = value.strip()
        quoted = re.fullmatch(r"""(["'])(.*)\1\s*(?:#.*)?""", value)
        values[key] = quoted.group(2) if quoted else re.split(r"\s#", value, maxsplit=1)[0].strip()
    return values


def _login_window(client: IBClient) -> int:
    lock = FileLock(config_dir() / "login.lock", 0.2)
    try:
        lock.__enter__()
    except OpError:
        print("Another sign-in window is open.")
        return 1
    try:
        try:
            if client.signed_in():
                print("You are already signed in.")
                return 0
            _window_intro()
            code = _window_tries(client)
        except OpError as error:
            code = _fail(error, False)
        except Exception as error:
            code = _fail(_unexpected(error), False)
        # Without this the window would vanish before the message could be read.
        _ask("Press Enter to close this window.")
        return code
    finally:
        lock.__exit__(None, None, None)


def _window_intro() -> None:
    """The window opens by itself, so it says who opened it and where the password goes."""
    if sys.platform == "win32" and sys.stderr.isatty():
        ctypes.windll.kernel32.SetConsoleTitleW("Sign in to Infinite Backlog")
    _say(
        "Sign in to Infinite Backlog",
        "",
        "An assistant on this computer needs your Infinite Backlog account, so its server opened this window.",
        "Your password goes to infinitebacklog.net only. It is not saved, and the assistant does not see it.",
        "Close the window if you did not expect it.",
        "",
    )


def _window_tries(client: IBClient) -> int:
    for attempt in range(1, LOGIN_TRIES + 1):
        try:
            _sign_in(client, _ask_credentials())
            return 0
        except OpError as error:
            if error.code not in ("login_failed", "missing_credentials") or attempt == LOGIN_TRIES:
                raise
            _fail(error, False)
            if _ask("Try again? [Y/n] ").lower() in ("n", "no"):
                return EXIT_CODES[error.failure]
    return EXIT_CODES["sign_in"]


def _first_setup() -> None:
    if settings_saved() or not _has_terminal():
        return
    _say("", "Four questions, once. Press Enter to keep the answer in capitals.")

    def wanted(question: str) -> bool:
        return _ask(f"{question} [Y/n] ").lower() not in ("n", "no")

    save_settings(
        Settings(
            delete="ask" if wanted("Ask before deleting something?") else "auto",
            publish="ask" if wanted("Ask before publishing reviews and lists?") else "auto",
            playtime="ask" if wanted("Ask before adding public playtimes?") else "auto",
            backups=wanted("Make a backup before deleting?"),
        )
    )
    _say(f"You can change these later with {PROG} settings.")


def _logout(argv: list[str], client: IBClient | None, operations: Any) -> int:
    _parser("logout", "End the sign-in on the site and remove it from this computer.").parse_args(argv)
    client = client if client is not None else IBClient()
    was_signed_in = client.signed_in()
    confirmed = asyncio.run(client.sign_out())
    if not was_signed_in:
        print("You were not signed in.")
    elif confirmed:
        print("Signed out.")
    else:
        print("Signed out on this computer. Infinite Backlog could not be reached, "
              "so the sign-in may still be open on the site.")
    return 0


def _settings(argv: list[str], client: IBClient | None, operations: Any) -> int:
    parser = _parser("settings", "Show or change which changes ask first, and whether deletes are backed up.")
    parser.add_argument("--deletes", choices=["ask", "auto"], help="Ask before deleting, or go ahead.")
    parser.add_argument("--publishing", choices=["ask", "auto"], help="Ask before publishing reviews and lists.")
    parser.add_argument("--playtime", choices=["ask", "auto"], help="Ask before adding public playtimes.")
    parser.add_argument("--backups", choices=["on", "off"], help="Make a backup before deleting.")
    args = parser.parse_args(argv)
    given = {"delete": args.deletes, "publish": args.publishing, "playtime": args.playtime,
             "backups": None if args.backups is None else args.backups == "on"}
    changes = {k: v for k, v in given.items() if v is not None}
    current = load_settings()
    if changes:
        current = replace(current, **changes)
        save_settings(current)
    print(render({"deletes": current.delete, "publishing": current.publish, "playtime": current.playtime,
                  "backups": "on" if current.backups else "off"}))
    return 0


def _doctor(argv: list[str], client: IBClient | None, operations: Iterable[Operation] | None) -> int:
    _parser("doctor", "Check that everything ibl and the server need is working.").parse_args(argv)
    client = client if client is not None else IBClient()
    checks = {
        "Python": _check_python,
        "Config folder": _check_folder,
        "Keyring": lambda: _check_keyring(client),
        "Site": lambda: _check_site(client),
        "Sign-in": lambda: _check_sign_in(client),
        "Tools": lambda: _check_tools(operations),
    }
    healthy = True
    for name, check in checks.items():
        try:
            ok, text = check()
        except OpError as error:
            ok, text = False, f"{error.message} {error.hint}".rstrip()
        except Exception as error:
            ok, text = False, f"the check failed with {type(error).__name__}. Fix that, then run {PROG} doctor again."
        healthy = healthy and ok
        print(f"{'ok     ' if ok else 'problem'}  {name}: {text}")
    return 0 if healthy else 1


def _check_python() -> tuple[bool, str]:
    text = f"{platform.python_version()}, infinitebacklog-mcp {_version()}"
    if sys.version_info < (3, 11):
        return False, f"{text}. Install Python 3.11 or newer."
    return True, text


def _check_folder() -> tuple[bool, str]:
    try:
        folder = config_dir()
        with tempfile.TemporaryFile(dir=folder):
            pass
    except OSError:
        return False, "it cannot be written to. Check its permissions, or set IB_CONFIG_DIR to another folder."
    return True, f"{folder} can be written to."


def _check_keyring(client: IBClient) -> tuple[bool, str]:
    backend = client.store.backend  # the same keyring the sign-in uses
    service, user, value = f"{SERVICE}/doctor", "check", secrets.token_hex(8)
    try:
        backend.set_password(service, user, value)
        try:
            found = backend.get_password(service, user)
        finally:
            backend.delete_password(service, user)
    except Exception:
        found = None
    if found != value:
        return False, "it cannot store and read back an entry. Unlock it, or set one up on this computer."
    return True, "an entry can be stored, read back and removed."


def _check_site(client: IBClient) -> tuple[bool, str]:
    asyncio.run(client.platforms())
    return True, "Infinite Backlog can be reached."


def _check_sign_in(client: IBClient) -> tuple[bool, str]:
    session = client.store.load()
    if session is None:
        return False, f"you are not signed in. Run {PROG} login."
    return True, f"signed in as {session.username or 'your account'}."


def _check_tools(operations: Iterable[Operation] | None) -> tuple[bool, str]:
    from .mcp_server import tool_definition  # the MCP SDK is slow to load and only this check needs it

    found = _all(operations)
    size = sum(len(tool_definition(o).model_dump_json(by_alias=True, exclude_none=True)) for o in found)
    return bool(found), f"{len(found)} tools, {size / 1024:.1f} KB of definitions."


def _backups(argv: list[str], client: IBClient | None, operations: Any) -> int:
    parser = _parser("backups", "List the backups made before deletes, newest first.")
    parser.add_argument("--limit", type=int, default=50, help="How many to show. The default is 50.")
    parser.add_argument("--json", action="store_true", help="Print the reply as JSON.")
    args = parser.parse_args(argv)
    if args.limit < 1:
        raise OpError("invalid_input", "--limit must be 1 or more.", failure="input")
    from . import backup  # it loads the operation modules, which the other account commands do not need

    rows = []
    for found in backup.listing(args.limit):
        if found.error:
            rows.append({"id": found.id, "title": found.error})
            continue
        restored = "no"
        if found.restored is not None:
            restored = "yes" if found.restored.get("complete") else "partly"
        rows.append({"id": found.id, "title": found.title, "saved_at": found.saved_at, "restored": restored})
    if args.json:
        print(json.dumps({"backups": rows}, ensure_ascii=False, indent=2))
    else:
        print(render({"backups": rows}) if rows else "There are no backups yet.")
    return 0


def _restore(argv: list[str], client: IBClient | None, operations: Any) -> int:
    parser = _parser("restore", "Bring back something you deleted, from its backup.")
    parser.add_argument("id", help=f"The backup id, from {PROG} backups.")
    parser.add_argument("--anyway", action="store_true",
                        help="Restore it again, or add a second copy of a game on the same platform.")
    parser.add_argument("--json", action="store_true", help="Print the reply as JSON.")
    args = parser.parse_args(argv)
    from . import backup

    client = client if client is not None else IBClient()
    with contextlib.redirect_stdout(sys.stderr):
        data = asyncio.run(backup.restore(client, args.id, anyway=args.anyway))
    print(json.dumps(data, ensure_ascii=False, indent=2) if args.json else render(data))
    return 0


_ACCOUNT: dict[str, tuple[str, Callable[..., int]]] = {
    "login": ("Sign in to Infinite Backlog", _login),
    "logout": ("Sign out and remove the saved sign-in", _logout),
    "settings": ("Choose which changes ask first", _settings),
    "backups": ("List what can be restored", _backups),
    "restore": ("Bring back something you deleted", _restore),
    "doctor": ("Check that everything works", _doctor),
}


if __name__ == "__main__":
    raise SystemExit(main())
