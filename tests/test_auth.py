"""Sign in, renew and sign out against a scripted sign-in service. No network."""
from __future__ import annotations

import base64
import hashlib
import unittest
from urllib.parse import parse_qs, urlsplit

from fakes import ACTION_PATH, ACTION_URL, AUTH_PATH, LOGOUT_PATH, TOKEN_PATH, FakeTransport

from infinitebacklog_mcp.auth import (
    LOGIN_ACTION_PREFIX,
    REDIRECT_URI,
    code_from_redirect,
    login_form_action,
    pkce_pair,
    renew,
    sign_in,
    sign_out,
)
from infinitebacklog_mcp.registry import OpError
from infinitebacklog_mcp.transport import NetworkError, Response

PASSWORD = "pw-SECRET-9f3a"
TOKEN_REPLY = {"access_token": "new-access", "refresh_token": "new-refresh", "expires_in": 1800}
FORM = f'<form id="kc-form-login" class="x" action="{ACTION_URL}" method="post">'


def page(text: str, status: int = 200) -> Response:
    return Response(status, {}, text.encode())


class SignInService(FakeTransport):
    """The plain form, a redirect that carries the request's own state, then tokens."""

    def __init__(self, *, form=None, after_post=None, token=None):
        super().__init__()
        self.query: dict[str, list[str]] = {}
        self.cookie_clears = 0

        def auth_page(call):
            self.query = call.params
            return page(FORM)

        def redirect(call):
            state = self.query["state"][0]
            return Response(302, {"location": f"{REDIRECT_URI}?state={state}&code=the-code"}, b"")

        self.on("GET", AUTH_PATH, form if form is not None else auth_page)
        self.on("POST", ACTION_PATH, after_post if after_post is not None else redirect)
        self.on("POST", TOKEN_PATH, token if token is not None else TOKEN_REPLY)

    def clear_cookies(self):
        self.cookie_clears += 1


class PkceTests(unittest.TestCase):
    def test_challenge_is_s256_of_verifier(self):
        verifier, challenge = pkce_pair()
        expected = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        self.assertEqual(challenge, expected)
        self.assertGreaterEqual(len(verifier), 43)
        self.assertNotEqual(pkce_pair()[0], verifier)


class LoginFormTests(unittest.TestCase):
    def test_action_must_stay_on_ib_login_actions(self):
        good = (
            f'<form id="kc-form-login" class="x" action="{LOGIN_ACTION_PREFIX}authenticate?session_code=a&amp;tab_id=b"'
            ' method="post">'
        )
        self.assertEqual(login_form_action(good), f"{LOGIN_ACTION_PREFIX}authenticate?session_code=a&tab_id=b")
        evil = '<form id="kc-form-login" action="https://evil.example/collect" method="post">'
        self.assertIsNone(login_form_action(evil))
        self.assertIsNone(login_form_action("<html>captcha</html>"))

    def test_code_only_from_our_redirect_with_our_state(self):
        self.assertEqual(code_from_redirect(f"{REDIRECT_URI}?state=s1&code=abc", "s1"), "abc")
        self.assertIsNone(code_from_redirect(f"{REDIRECT_URI}?state=other&code=abc", "s1"))
        self.assertIsNone(code_from_redirect("https://evil.example/?state=s1&code=abc", "s1"))


class SignInTests(unittest.TestCase):
    def assert_fails(self, transport, code, failure="sign_in"):
        with self.assertRaises(OpError) as caught:
            sign_in(transport, "someone", PASSWORD)
        self.assertEqual((caught.exception.code, caught.exception.failure), (code, failure))

    def test_success_asks_for_offline_access_and_posts_the_form_once(self):
        service = SignInService()
        tokens = sign_in(service, "someone", PASSWORD, now=lambda: 1000.0)
        self.assertEqual((tokens.access_token, tokens.refresh_token, tokens.expires_at),
                         ("new-access", "new-refresh", 2800.0))
        self.assertEqual(service.query["scope"], ["openid offline_access"])
        self.assertEqual(service.query["code_challenge_method"], ["S256"])
        self.assertEqual([c.path for c in service.calls], [AUTH_PATH, ACTION_PATH, TOKEN_PATH])
        self.assertEqual(service.calls[1].body, {"username": "someone", "password": PASSWORD, "credentialId": ""})
        exchange = service.calls[2].body
        self.assertEqual((exchange["grant_type"], exchange["code"]), ("authorization_code", "the-code"))
        digest = hashlib.sha256(exchange["code_verifier"].encode()).digest()
        self.assertEqual(service.query["code_challenge"], [base64.urlsafe_b64encode(digest).rstrip(b"=").decode()])
        self.assertEqual(service.cookie_clears, 2)  # before the form, and once the tokens are in hand

    def test_a_wrong_password_or_disabled_account_posts_the_form_exactly_once(self):
        for text in ("Invalid username or password.", "Account is disabled, contact your administrator."):
            with self.subTest(text=text):
                service = SignInService(after_post=page(FORM + text))
                self.assert_fails(service, "login_failed")
                self.assertEqual(len(service.seen("POST", ACTION_PATH)), 1)
                self.assertEqual(service.seen("POST", TOKEN_PATH), [])

    def test_a_captcha_page_instead_of_the_form_needs_a_step_and_sends_no_password(self):
        for first in (page("<html>captcha</html>"), Response(302, {"location": REDIRECT_URI}, b""), page(FORM, 400)):
            with self.subTest(status=first.status):
                service = SignInService(form=first)
                self.assert_fails(service, "sign_in_step_required")
                self.assertEqual([c.method for c in service.calls], ["GET"])

    def test_another_step_after_the_password_needs_a_step(self):
        for answer in (page("<form id='kc-otp-login-form'>"), Response(302, {"location": ACTION_URL}, b"")):
            with self.subTest(status=answer.status):
                service = SignInService(after_post=answer)
                self.assert_fails(service, "sign_in_step_required")
                self.assertEqual(len(service.seen("POST", ACTION_PATH)), 1)

    def test_a_network_error_during_the_form_post_is_not_retried(self):
        for failure in (NetworkError("lost"), page("oops", 502)):
            with self.subTest(failure=type(failure).__name__):
                service = SignInService(after_post=failure)
                self.assert_fails(service, "network_error", "network")
                self.assertEqual(len(service.seen("POST", ACTION_PATH)), 1)
                self.assertEqual(len(service.calls), 2)

    def test_a_refused_code_exchange_is_login_failed(self):
        service = SignInService(token=page('{"error": "invalid_grant"}', 400))
        self.assert_fails(service, "login_failed")
        self.assertEqual(len(service.seen("POST", TOKEN_PATH)), 1)


class RenewTests(unittest.TestCase):
    def service(self, reply, status=200):
        transport = FakeTransport()
        transport.on("POST", TOKEN_PATH, reply, status=status)
        return transport

    def test_renewal_returns_the_new_refresh_token(self):
        transport = self.service(TOKEN_REPLY)
        tokens = renew(transport, "old-refresh", now=lambda: 0.0)
        self.assertEqual((tokens.access_token, tokens.refresh_token, tokens.expires_at),
                         ("new-access", "new-refresh", 1800.0))
        self.assertEqual(transport.calls[0].body,
                         {"grant_type": "refresh_token", "client_id": "web-application",
                          "refresh_token": "old-refresh"})

    def test_the_old_refresh_token_is_kept_when_none_comes_back(self):
        transport = self.service({"access_token": "a", "expires_in": 10})
        self.assertEqual(renew(transport, "old-refresh").refresh_token, "old-refresh")

    def test_only_400_and_401_end_the_session(self):
        for status, code, failure in (
            (400, "session_expired", "sign_in"),
            (401, "session_expired", "sign_in"),
            (403, "network_error", "network"),
            (429, "network_error", "network"),
            (500, "network_error", "network"),
            (200, "network_error", "network"),
        ):
            with self.subTest(status=status), self.assertRaises(OpError) as caught:
                renew(self.service({}, status), "old-refresh")
            self.assertEqual((caught.exception.code, caught.exception.failure), (code, failure))

    def test_a_lost_connection_is_a_network_error(self):
        with self.assertRaises(OpError) as caught:
            renew(self.service(NetworkError("lost")), "old-refresh")
        self.assertEqual((caught.exception.code, caught.exception.failure), ("network_error", "network"))


class SignOutTests(unittest.TestCase):
    def test_true_only_when_the_site_answered_200_or_204(self):
        for status, expected in ((204, True), (200, True), (400, False), (302, False), (500, False)):
            with self.subTest(status=status):
                transport = FakeTransport()
                transport.on("POST", LOGOUT_PATH, None, status=status)
                self.assertIs(sign_out(transport, "r"), expected)
                self.assertEqual(transport.calls[0].body, {"client_id": "web-application", "refresh_token": "r"})

    def test_a_lost_connection_is_false_and_not_an_error(self):
        transport = FakeTransport()
        transport.on("POST", LOGOUT_PATH, NetworkError("lost"))
        self.assertFalse(sign_out(transport, "r"))

    def test_the_call_goes_to_the_realm_on_the_site(self):
        sent = []

        class Spy(FakeTransport):
            def send(self, method, url, *, headers, body=None):
                sent.append(url)
                return Response(204, {}, b"")

        sign_out(Spy(), "r")
        parts = urlsplit(sent[0])
        self.assertEqual((parts.scheme, parts.netloc, parts.path), ("https", "infinitebacklog.net", LOGOUT_PATH))
        self.assertEqual(parse_qs(parts.query), {})


if __name__ == "__main__":
    unittest.main()
