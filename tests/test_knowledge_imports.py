import json
import socket
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import Mock, patch
from uuid import uuid4

import httpx

from app.core.exceptions import AppException
from app.services import website_import as web
from app.services.ocr import extract_ocr_sections


class WebsiteSafetyTests(TestCase):
    def test_blocks_nonpublic_and_ambiguous_urls(self):
        for url in [
            "http://example.com",
            "https://user:pass@example.com",
            "https://example.com:8443",
            "https://example.com:bad",
            "https://example.local/page",
            "https://example.com\\@127.0.0.1",
            "https://example.com/\npath",
        ]:
            with self.subTest(url=url), self.assertRaises(AppException):
                web.checked_url(url)
        for ip in [
            "127.0.0.1",
            "10.0.0.1",
            "169.254.169.254",
            "192.168.1.1",
            "0.0.0.0",
            "224.0.0.1",
            "100.64.0.1",
            "::1",
        ]:
            with self.subTest(ip=ip):
                self.assertFalse(web.public_ipv4(ip))
        self.assertTrue(web.public_ipv4("8.8.8.8"))

    def test_mixed_dns_answers_are_rejected(self):
        records = [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 443))
            for ip in ("8.8.8.8", "127.0.0.1")
        ]
        with patch.object(web.socket, "getaddrinfo", return_value=records):
            with self.assertRaises(AppException):
                web.resolve_public("example.com")

    def test_strips_executable_and_navigation_content(self):
        title, text = web.extract_page(b"""
          <html><head><title>Admissions</title><script>secret script</script></head>
          <body><nav>menu items</nav><main>Applications close on 30 September.</main>
          <form>private fields</form></body></html>
        """)
        self.assertEqual(title, "Admissions")
        self.assertIn("30 September", text)
        for forbidden in ("secret script", "menu items", "private fields"):
            self.assertNotIn(forbidden, text)

    def test_import_preview_binds_owner_and_exact_text(self):
        owner, other = uuid4(), uuid4()
        text = "Applications close on 30 September."
        token = web.preview_token(
            owner, "https://example.com/admissions", "Admissions", text
        )
        self.assertEqual(web.verify_preview(owner, token, text)["title"], "Admissions")
        for actor, value in ((other, text), (owner, text + "Changed")):
            with self.subTest(actor=actor), self.assertRaises(AppException):
                web.verify_preview(actor, token, value)


class WebsiteFetchTests(IsolatedAsyncioTestCase):
    async def fetch(self, response, checks=None):
        actual = httpx.AsyncClient

        def handler(request):
            if checks:
                checks(request)
            return response

        transport = httpx.MockTransport(handler)
        with (
            patch.object(web, "resolve_public", return_value="8.8.8.8"),
            patch.object(
                web.httpx,
                "AsyncClient",
                side_effect=lambda **kwargs: actual(transport=transport, **kwargs),
            ),
        ):
            return await web.fetch_page("https://example.com/admissions?year=2027")

    async def test_pins_ip_but_keeps_tls_hostname(self):
        def check(request):
            self.assertEqual(request.url.host, "8.8.8.8")
            self.assertEqual(request.headers["host"], "example.com")
            self.assertEqual(request.extensions["sni_hostname"], "example.com")
            self.assertEqual(request.url.query, b"year=2027")

        title, text = await self.fetch(
            httpx.Response(
                200,
                headers={"content-type": "text/html"},
                stream=httpx.ByteStream(
                    b"<title>Admissions</title><main>Applications close on 30 September.</main>"
                ),
            ),
            check,
        )
        self.assertEqual(title, "Admissions")
        self.assertIn("30 September", text)

    async def test_redirects_and_oversized_responses_are_rejected(self):
        for response in [
            httpx.Response(302, headers={"location": "http://169.254.169.254"}),
            httpx.Response(
                200,
                headers={"content-type": "text/html"},
                stream=httpx.ByteStream(b"x" * (web.MAX_BYTES + 1)),
            ),
            httpx.Response(
                200,
                headers={"content-type": "text/html", "content-encoding": "gzip"},
                stream=httpx.ByteStream(b"not accepted"),
            ),
        ]:
            with self.subTest(status=response.status_code):
                with self.assertRaises(AppException):
                    await self.fetch(response)


class OcrBoundaryTests(TestCase):
    def test_accepts_only_bounded_sequential_page_results(self):
        for payload, accepted in [
            ([[1, "Applications close on 30 September."]], True),
            ([[2, "Wrong page number"]], False),
            ([[True, "Boolean page"]], False),
            ([[1, ""]], False),
            ([[1, "x" * 60001]], False),
            ("not a page list", False),
        ]:
            proc = Mock(returncode=0)
            proc.communicate.return_value = (json.dumps(payload).encode(), None)
            with (
                self.subTest(payload_type=type(payload).__name__),
                patch("app.services.ocr.subprocess.Popen", return_value=proc),
            ):
                if accepted:
                    self.assertEqual(extract_ocr_sections(b"fixture")[0][0], 1)
                else:
                    with self.assertRaises(ValueError):
                        extract_ocr_sections(b"fixture")
