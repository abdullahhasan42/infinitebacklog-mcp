"""The HTTPS door: what it refuses, that it follows no redirect, and what it says when it fails.

No network: a handler placed first in the real opener answers in place of the HTTPS one.
"""
from __future__ import annotations

import email.message
import io
import traceback
import unittest
import urllib.error
import urllib.request
import urllib.response

from infinitebacklog_mcp.security import SecurityError
from infinitebacklog_mcp.transport import HttpsTransport, NetworkError, Response

SECRET = "tok-SECRET-4f81"
URL = "https://infinitebacklog.net/api/games"


class FakeHttps(urllib.request.BaseHandler):
    handler_order = 1

    def __init__(self, status=200, headers=(), body=b"", error=None):
        self.status, self.headers, self.body, self.error = status, headers, body, error
        self.requests = []

    def https_open(self, request):
        self.requests.append(request)
        if self.error is not None:
            raise self.error
        message = email.message.Message()
        for name, value in self.headers:
            message[name] = value
        reply = urllib.response.addinfourl(io.BytesIO(self.body), message, request.full_url, self.status)
        reply.msg = "fake"
        return reply

    http_open = https_open


def wired(**reply):
    transport, handler = HttpsTransport(), FakeHttps(**reply)
    transport._opener.add_handler(handler)
    return transport, handler


class RefusalTests(unittest.TestCase):
    def test_other_origins_http_userinfo_and_lookalikes_are_refused_before_sending(self):
        transport, handler = wired()
        for url in (
            "http://infinitebacklog.net/api/games",
            "https://evil.example/api/games",
            "https://user:pw@infinitebacklog.net/api/games",
            "https://infinitebacklog.net@evil.example/api/games",
            "https://infinitebacklog.net.evil.example/api/games",
            "https://infinitebacklog-net.example/",
            "https://www.infinitebacklog.net/",
            "https://infinitebacklog.net:8443/",
            "https://infinitebacklog.net",
            "file:///etc/passwd",
        ):
            with self.subTest(url=url), self.assertRaises(SecurityError) as caught:
                transport.send("GET", url, headers={})
            self.assertEqual(caught.exception.code, "off_origin")
        self.assertEqual(handler.requests, [])

    def test_a_redirect_is_handed_back_and_not_followed(self):
        for status in (301, 302, 303, 307, 308):
            with self.subTest(status=status):
                transport, handler = wired(status=status, headers=[("Location", "https://evil.example/next")])
                reply = transport.send("GET", URL, headers={})
                self.assertEqual((reply.status, reply.headers["location"]), (status, "https://evil.example/next"))
                self.assertEqual(len(handler.requests), 1)


class AnswerTests(unittest.TestCase):
    def test_an_error_status_is_a_normal_response_with_lower_case_header_names(self):
        transport, handler = wired(status=503, headers=[("X-Total-Count", "4")], body=b"down")
        reply = transport.send("GET", URL, headers={"Accept": "application/json"})
        self.assertEqual((reply.status, reply.headers["x-total-count"], reply.body), (503, "4", b"down"))
        sent = handler.requests[0]
        self.assertEqual(sent.get_header("User-agent"), "infinitebacklog-mcp/3.0")
        self.assertEqual(sent.timeout, 30)

    def test_cookies_stay_in_the_jar_and_neither_body_nor_cookie_shows_in_repr(self):
        transport, _ = wired(headers=[("Set-Cookie", f"KEYCLOAK_IDENTITY={SECRET}; Path=/")], body=SECRET.encode())
        reply = transport.send("GET", URL, headers={})
        self.assertNotIn("set-cookie", reply.headers)
        self.assertNotIn(SECRET, repr(reply))
        self.assertEqual([c.value for c in transport._jar], [SECRET])
        transport.clear_cookies()
        self.assertEqual(list(transport._jar), [])

    def test_each_transport_has_its_own_cookie_jar(self):
        self.assertIsNot(HttpsTransport()._jar, HttpsTransport()._jar)

    def test_a_response_hides_its_body(self):
        self.assertNotIn(SECRET, repr(Response(200, {}, SECRET.encode())))


class FailureTests(unittest.TestCase):
    def test_connection_failures_become_network_errors_without_query_or_body(self):
        for error in (
            urllib.error.URLError(f"no route to {URL}?code={SECRET}"),
            TimeoutError(f"slow {SECRET}"),
            ConnectionResetError(SECRET),
            ValueError(f"Invalid header value b'Bearer {SECRET}'"),
        ):
            with self.subTest(error=type(error).__name__):
                transport, _ = wired(error=error)
                with self.assertRaises(NetworkError) as caught:
                    transport.send("POST", f"{URL}?code={SECRET}", headers={}, body=SECRET.encode())
                shown = "".join(traceback.format_exception(caught.exception)) + repr(caught.exception)
                self.assertNotIn(SECRET, shown)
                self.assertIsNone(caught.exception.__context__)


if __name__ == "__main__":
    unittest.main()
