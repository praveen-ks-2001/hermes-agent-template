"""Railway setup (/setup), redesigned in v1.0.3/2.

- The page shows which template release is running; that name lives in
  server.py, the newest What's New entry and CHANGELOG.md, which must agree.
- /setup serves a fixed list of its own files (logos, the Hermes menu script).
- The proxy adds the "Setup" item script to Hermes' Webapp page, and only there.
- Logs tells Hermes' own output apart from the template's lines.
"""

from __future__ import annotations

import gzip
import re
import unittest
from pathlib import Path

import httpx

from server_fixture import ServerFixture

ROOT = Path(__file__).resolve().parents[1]
INDEX = (ROOT / "templates" / "index.html").read_text(encoding="utf-8")
SHELL = (b'<!doctype html><html><head><meta charset="utf-8"><title>Hermes</title>'
         b'<script type="module" src="/assets/index.js"></script></head>'
         b'<body><div id="root"></div></body></html>')


def _request(method="GET", path="/", headers=(), body=b""):
    from starlette.requests import Request

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}
    raw = [(k.lower().encode(), v.encode()) for k, v in headers]
    return Request({"type": "http", "method": method, "path": path, "query_string": b"", "headers": raw}, receive)


async def _body(response) -> bytes:
    if hasattr(response, "body_iterator"):
        chunks = [chunk async for chunk in response.body_iterator]
        if response.background is not None:
            await response.background()
        return b"".join(chunk if isinstance(chunk, bytes) else chunk.encode() for chunk in chunks)
    return response.body


class ReleaseNotesTests(unittest.TestCase):
    """What's New (templates/index.html) and CHANGELOG.md name the release server.py reports."""

    def test_template_release_matches_the_newest_whats_new_and_changelog_entry(self):
        constant = re.search(r'^TEMPLATE_RELEASE = "([^"]+)"', (ROOT / "server.py").read_text(), re.M).group(1)
        newest_entry = re.search(r'<div class="changelog-entry (?:major|minor)">.*?<span class="chip tpl">(.*?)</span>',
                                 INDEX, re.S).group(1)
        newest_changelog = re.search(r"^## (\S+) — ", (ROOT / "CHANGELOG.md").read_text(), re.M).group(1)
        self.assertEqual(newest_entry, constant)
        self.assertEqual(newest_changelog, constant)

    def test_every_entry_carries_its_dot_branch_and_hermes_version(self):
        entries = re.findall(r'<div class="changelog-entry (major|minor)">(.*?)\n        </div>', INDEX, re.S)
        self.assertGreaterEqual(len(entries), 16)
        for kind, body in entries:
            branch = re.search(r'<span class="chip tpl">(.*?)</span>', body).group(1)
            self.assertRegex(body, r'<span class="chip hermes">Hermes v[\d.]+</span>', branch)
            if branch.startswith("release/"):
                # /1 is where a Hermes version lands (a filled dot); /2 and up are template updates.
                self.assertEqual(kind, "major" if branch.endswith("/1") else "minor", branch)

    def test_every_group_heading_says_whether_hermes_or_the_template_drove_it(self):
        headings = re.findall(r'<h3 class="changelog-group ([^"]+)">([^<]+)</h3>', INDEX)
        self.assertTrue(headings)
        expected = {"Hermes update": "from-hermes", "Changes to support upstream updates": "from-hermes",
                    "Improvements": "from-tpl", "Bug fixes": "from-tpl"}
        for cls, name in headings:
            self.assertEqual(cls, expected[name], name)


class SetupAssetTests(ServerFixture, unittest.IsolatedAsyncioTestCase):
    def asset(self, name: str):
        return self.server.route_setup_asset(_with_params(f"/setup/assets/{name}", {"name": name}))

    async def test_serves_only_its_own_listed_files(self):
        for name, media_type in self.server.SETUP_ASSETS.items():
            self.assertTrue((self.server.SETUP_ASSETS_DIR / name).is_file(), name)
            response = await self.asset(name)
            self.assertEqual(response.status_code, 200, name)
            self.assertTrue(response.media_type.startswith(media_type.split(";")[0]), name)
        for name in ("index.html", "..", ".hidden", "hermes-link.js.map"):
            self.assertEqual((await self.asset(name)).status_code, 404, name)

    def test_the_asset_route_comes_before_the_setup_catch_all(self):
        paths = [getattr(route, "path", "") for route in self.server.routes]
        self.assertLess(paths.index("/setup/assets/{name}"), paths.index("/setup/{path:path}"))


def _with_params(path: str, params: dict):
    request = _request("GET", path)
    request.scope["path_params"] = params
    return request


class SetupLinkTests(ServerFixture, unittest.IsolatedAsyncioTestCase):
    """The proxy adds the Setup-item script to the Webapp's page (templates/assets/hermes-link.js)."""

    def setUp(self):
        super().setUp()
        self.server.preparation["state"] = "ready"
        self.seen: list[httpx.Request] = []
        self.answers: list[httpx.Response] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            self.seen.append(request)
            return self.answers.pop(0)
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        self.server.get_http_client = lambda: self.client
        self.server.hermes_session._cookies = {"__Host-hermes_session_at_abc": "held"}

    async def asyncTearDown(self):
        await self.client.aclose()

    def page(self, body: bytes, **headers) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/html; charset=utf-8",
                                            "content-length": str(len(body)), **headers},
                              stream=httpx.ByteStream(body))

    async def document(self):
        return await self.server._proxy_to_webapp(_request("GET", "/", headers=[
            ("accept", "text/html,application/xhtml+xml"), ("accept-encoding", "gzip, br")]))

    async def test_the_app_page_gets_the_script_once_before_head_ends(self):
        self.answers = [self.page(SHELL, etag='"abc"', **{"last-modified": "Wed, 16 Dec 2026 05:00:00 GMT"})]
        response = await self.document()
        body = await _body(response)
        self.assertEqual(body.count(self.server.SETUP_LINK_SCRIPT), 1)
        self.assertLess(body.index(self.server.SETUP_LINK_SCRIPT), body.index(b"</head>"))
        self.assertEqual(self.seen[0].headers["accept-encoding"], "identity")
        self.assertNotIn("etag", response.headers)            # validators describe Hermes' bytes, not ours
        self.assertNotIn("last-modified", response.headers)
        self.assertEqual(int(response.headers["content-length"]), len(body))

    async def test_a_compressed_page_is_decoded_before_the_script_is_added(self):
        packed = gzip.compress(SHELL)
        self.answers = [self.page(packed, **{"content-encoding": "gzip"})]
        response = await self.document()
        body = await _body(response)
        self.assertIn(self.server.SETUP_LINK_SCRIPT, body)
        self.assertNotIn("content-encoding", response.headers)

    async def test_pages_without_hermes_app_root_are_left_alone(self):
        handoff = b"<html><head><title>Connected</title></head><body>You can close this tab.</body></html>"
        self.answers = [self.page(handoff)]
        self.assertEqual(await _body(await self.document()), handoff)

    async def test_a_page_that_already_has_the_script_is_not_given_a_second(self):
        once = self.server._with_setup_link(SHELL)
        self.assertIsNone(self.server._with_setup_link(once))

    async def test_other_requests_stream_through_untouched(self):
        self.answers = [httpx.Response(200, headers={"content-type": "text/html"}, stream=httpx.ByteStream(SHELL))]
        response = await self.server._proxy_to_webapp(_request("GET", "/", headers=[("accept", "*/*"),
                                                                                      ("accept-encoding", "gzip")]))
        self.assertEqual(await _body(response), SHELL)
        self.assertEqual(self.seen[0].headers["accept-encoding"], "gzip")


class LogSourceTests(ServerFixture, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.server.guard = lambda _: None

    async def logs(self) -> dict:
        import json
        return json.loads((await self.server.api_logs(_request("GET", "/setup/api/logs"))).body)

    async def test_hermes_output_and_template_lines_are_told_apart(self):
        self.server.gw.logs.append("[gateway] started (pid 412)")
        self.server.gw.logs.append("INFO gateway.run: Connected to telegram", hermes=True)
        payload = await self.logs()
        self.assertEqual(payload["lines"], ["[gateway] started (pid 412)", "INFO gateway.run: Connected to telegram"])
        self.assertEqual(payload["sources"], ["setup", "hermes"])

    async def test_sources_stay_aligned_when_the_ring_buffer_wraps(self):
        logs = self.server.gw.logs
        for i in range(logs.maxlen + 37):
            logs.append(f"line {i}", hermes=bool(i % 2))
        payload = await self.logs()
        self.assertEqual(len(payload["lines"]), logs.maxlen)
        self.assertEqual(len(payload["sources"]), logs.maxlen)
        last = logs.maxlen + 36
        self.assertEqual(payload["lines"][-1], f"line {last}")
        self.assertEqual(payload["sources"][-1], "hermes" if last % 2 else "setup")
        self.assertIn(f"line {last}", logs)   # still a deque of plain strings for the supervisor


if __name__ == "__main__":
    unittest.main()
