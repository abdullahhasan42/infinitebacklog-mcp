"""Sign in, renew and sign out through Infinite Backlog's own Keycloak service.

Sign-in is the standard authorization-code + PKCE flow through the plain login form. It solves
no captchas and skips no checks: anything other than that form stops the sign-in. Nothing here
is stored or logged, and no error carries the password or a token.
"""
from __future__ import annotations

import base64
import hashlib
import html
import json
import re
import secrets
import time
import urllib.parse
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field

from .config import IB_ORIGIN
from .registry import OpError
from .transport import NetworkError, Response, Transport

REALM = f"{IB_ORIGIN}/auth/realms/ib/protocol/openid-connect"
AUTH_URL = f"{REALM}/auth"
TOKEN_URL = f"{REALM}/token"
LOGOUT_URL = f"{REALM}/logout"
LOGIN_ACTION_PREFIX = f"{IB_ORIGIN}/auth/realms/ib/login-actions/"
CLIENT_ID = "web-application"
REDIRECT_URI = f"{IB_ORIGIN}/"
SCOPE = "openid offline_access"
_FORM_RE = re.compile(r'<form[^>]*\bid="kc-form-login"[^>]*\baction="([^"]+)"', re.I | re.S)
_ERROR_RE = re.compile(r"invalid username or password|account is disabled|account is temporarily disabled", re.I)
_FORM_HEADERS = {"Content-Type": "application/x-www-form-urlencoded"}


@dataclass(frozen=True)
class Tokens:
    access_token: str = field(repr=False)
    refresh_token: str = field(repr=False)
    expires_at: float


def pkce_pair() -> tuple[str, str]:
    """(verifier, S256 challenge)."""
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode()
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def login_form_action(page_html: str) -> str | None:
    """The Keycloak login form's action URL, only if it stays on IB's login-actions path."""
    match = _FORM_RE.search(page_html or "")
    if not match:
        return None
    action = html.unescape(match.group(1))
    return action if action.startswith(LOGIN_ACTION_PREFIX) else None


def code_from_redirect(location: str, state: str) -> str | None:
    """The authorization code from IB's redirect, or None if it isn't ours."""
    if not (location or "").startswith(REDIRECT_URI):
        return None
    parsed = urllib.parse.urlparse(location)
    params = urllib.parse.parse_qs(parsed.query or parsed.fragment)
    if (params.get("state") or [""])[0] != state:
        return None
    return (params.get("code") or [None])[0]


def sign_in(transport: Transport, username: str, password: str, *, now: Callable[[], float] = time.time) -> Tokens:
    """Post the password once and trade the code for tokens. Nothing is ever tried a second time."""
    # An earlier sign-in's cookie would answer for the old account without checking this password.
    clear_cookies = getattr(transport, "clear_cookies", None)
    if clear_cookies is not None:
        clear_cookies()
    verifier, challenge = pkce_pair()
    state = secrets.token_urlsafe(16)
    query = urllib.parse.urlencode(
        {
            "client_id": CLIENT_ID,
            "redirect_uri": REDIRECT_URI,
            "response_type": "code",
            "response_mode": "query",
            "scope": SCOPE,
            "state": state,
            "nonce": secrets.token_urlsafe(16),
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
    )
    page = _request(transport, "GET", f"{AUTH_URL}?{query}", {"Accept": "text/html"})
    action = login_form_action(page.body.decode("utf-8", "replace")) if page.status == 200 else None
    if not action:
        raise _step_required()

    answer = _post(transport, action, {"username": username, "password": password, "credentialId": ""})
    code = None
    if answer.status in (302, 303):
        code = code_from_redirect(answer.headers.get("location") or "", state)
    if not code:
        if _ERROR_RE.search(answer.body.decode("utf-8", "replace")):
            raise OpError(
                "login_failed",
                "Infinite Backlog did not accept that username and password, or the account is disabled.",
                hint="Check both on the website, then sign in again.",
                failure="sign_in",
            )
        raise _step_required()

    exchanged = _post(
        transport,
        TOKEN_URL,
        {
            "grant_type": "authorization_code",
            "client_id": CLIENT_ID,
            "code": code,
            "redirect_uri": REDIRECT_URI,
            "code_verifier": verifier,
        },
    )
    tokens = _tokens_from(exchanged, now)
    if tokens is None:
        raise OpError(
            "login_failed",
            "Infinite Backlog refused to finish the sign-in.",
            hint="Wait a moment, then sign in again.",
            failure="sign_in",
        )
    # The site's session cookie is a token too, and renewing does not need it.
    if clear_cookies is not None:
        clear_cookies()
    return tokens


def renew(transport: Transport, refresh_token: str, *, now: Callable[[], float] = time.time) -> Tokens:
    answer = _post(
        transport, TOKEN_URL, {"grant_type": "refresh_token", "client_id": CLIENT_ID, "refresh_token": refresh_token}
    )
    if answer.status in (400, 401):
        raise OpError("session_expired", "The saved sign-in has ended.", hint="Sign in again.", failure="sign_in")
    tokens = _tokens_from(answer, now, previous_refresh=refresh_token)
    if tokens is None:
        # Any other odd answer must not cost the user the stored sign-in, so it reads as a passing fault.
        raise _unreachable()
    return tokens


def sign_out(transport: Transport, refresh_token: str) -> bool:
    """True when the site confirmed that the token is dead."""
    try:
        answer = _post(transport, LOGOUT_URL, {"client_id": CLIENT_ID, "refresh_token": refresh_token})
    except OpError:
        return False
    return answer.status in (200, 204)


def _request(
    transport: Transport, method: str, url: str, headers: Mapping[str, str], body: bytes | None = None
) -> Response:
    try:
        response = transport.send(method, url, headers=headers, body=body)
    except NetworkError:
        raise _unreachable() from None
    if response.status >= 500:
        raise _unreachable()
    return response


def _post(transport: Transport, url: str, fields: Mapping[str, str]) -> Response:
    return _request(transport, "POST", url, _FORM_HEADERS, urllib.parse.urlencode(fields).encode())


def _tokens_from(response: Response, now: Callable[[], float], *, previous_refresh: str = "") -> Tokens | None:
    try:
        data = json.loads(response.body or b"{}")
    except ValueError:
        return None
    if response.status != 200 or not isinstance(data, dict) or not data.get("access_token"):
        return None
    refresh = str(data.get("refresh_token") or previous_refresh)
    if not refresh:
        return None
    try:
        lifetime = float(data.get("expires_in") or 300)
    except (TypeError, ValueError):
        lifetime = 300.0
    return Tokens(str(data["access_token"]), refresh, now() + lifetime)


def _unreachable() -> OpError:
    return OpError(
        "network_error",
        "Infinite Backlog's sign-in service could not be reached or did not answer properly.",
        hint="Check the internet connection, then try again.",
        failure="network",
    )


def _step_required() -> OpError:
    return OpError(
        "sign_in_step_required",
        "Infinite Backlog asked for something other than a username and password, such as a captcha or a code.",
        hint="Sign in once on the website to clear it, then try again.",
        failure="sign_in",
    )
