"""Railway setup (/setup), redesigned in v1.0.3/2.

- The page shows which template release is running; that name lives in
  server.py, the newest What's New entry and CHANGELOG.md, which must agree.
- /setup serves a fixed list of its own files (logos, the Hermes menu script).
- The proxy adds the "Setup" item script to Hermes' Webapp page, and only there.
- Logs tells Hermes' own output apart from the template's lines.
"""

from __future__ import annotations

import gzip
import os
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

    def test_dockerfile_image_names_the_same_release(self):
        # Forgetting this line would leave Railway deploys of the image on the previous release, with no error.
        constant = re.search(r'^TEMPLATE_RELEASE = "release/([^"]+)"', (ROOT / "server.py").read_text(), re.M).group(1)
        image = re.search(r"^FROM \S+:(\S+)$", (ROOT / "Dockerfile.image").read_text(), re.M).group(1)
        self.assertEqual(image, constant.replace("/", "-"))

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

    async def test_files_people_download_are_never_changed(self):
        # An index.html an agent wrote also holds <div id="root">: a download must stay byte-for-byte.
        self.answers = [self.page(SHELL, **{"content-disposition": 'attachment; filename="index.html"'})]
        self.assertEqual(await _body(await self.document()), SHELL)
        self.answers = [self.page(SHELL)]
        response = await self.server._proxy_to_webapp(_request("GET", "/api/fs/download", headers=[("accept", "text/html")]))
        self.assertEqual(await _body(response), SHELL)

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


class UnavailablePageTests(ServerFixture, unittest.TestCase):
    """While Hermes' app can't answer, the page says what this server knows and shows recent Logs."""

    def test_the_page_shows_hermes_state_and_the_latest_log_lines_escaped(self):
        self.server.gw.logs.append("[gateway] exited (code 1) — supervising restart")
        self.server.gw.logs.append("ERROR <script>alert(1)</script> & more", hermes=True)
        page = self.server._hermes_unavailable(_request("GET", "/", headers=[("accept", "text/html")]))
        body = page.body.decode()
        self.assertEqual(page.status_code, 503)
        self.assertIn("Hermes is not running", body)
        self.assertIn("supervising restart", body)
        self.assertIn("ERROR &lt;script&gt;alert(1)&lt;/script&gt; &amp; more", body)
        self.assertNotIn("<script>alert", body)
        self.assertIn('href="/setup#logs"', body)
        self.assertIn(self.server.TEMPLATE_RELEASE, body)

    def test_only_the_last_lines_are_shown(self):
        for i in range(40):
            self.server.gw.logs.append(f"line {i:02d}", hermes=True)
        body = self.server._hermes_unavailable(_request("GET", "/", headers=[("accept", "text/html")])).body.decode()
        self.assertIn("line 39", body)
        self.assertNotIn(f"line {39 - self.server.UNAVAILABLE_LOG_LINES:02d}", body)

    def test_signed_out_visitors_never_get_the_page_with_logs(self):
        import asyncio
        import httpx as _httpx
        self.server.gw.logs.append("private detail", hermes=True)

        async def visit():
            transport = _httpx.ASGITransport(app=self.server.app)
            async with _httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                page = await client.get("/", headers={"accept": "text/html"})
                api = await client.get("/api/x", headers={"accept": "application/json"})
                return page, api
        page, api = asyncio.run(visit())
        self.assertEqual(page.status_code, 302)
        self.assertTrue(page.headers["location"].startswith("/setup/login"))
        self.assertEqual(api.status_code, 401)
        self.assertNotIn("private detail", page.text + api.text)

    def test_api_clients_still_get_plain_json(self):
        import json
        api = self.server._hermes_unavailable(_request("GET", "/api/x", headers=[("accept", "application/json")]))
        self.assertEqual(json.loads(api.body)["error"], "hermes_unavailable")


class AutomaticBackupListingTests(ServerFixture, unittest.IsolatedAsyncioTestCase):
    """Each automatic backup also has a `pre-restore-*` name for older releases' Setup.
    That name must not count as, be listed as, or be deleted as a restore's safety copy."""

    STAMPS = {"06:00": 1797400800, "06:05": 1797401100, "06:10": 1797401400,
              "07:19": 1797405560, "09:30": 1797413418, "09:40": 1797414000}

    def setUp(self):
        super().setUp()
        self.server.guard = lambda _: None
        self.backups = self.server.BACKUP_DIR
        self.backups.mkdir(parents=True, exist_ok=True)
        self.automatic = {}
        for name, at in (("upgrade-backup-20261216T071920Z-to-v1.0.3-d2.zip", "07:19"),
                         ("upgrade-backup-20261216T093018Z-to-v1.0.3.zip", "09:30")):
            archive = self.write(name, at)
            alias = self.backups / f"pre-restore-{self.STAMPS[at]}-{at.replace(':', '')}aa.zip"
            os.link(archive, alias)
            self.automatic[name] = alias.name
        self.safety = [self.write(f"pre-restore-{self.STAMPS[at]}-{at.replace(':', '')}ff.zip", at).name
                       for at in ("06:00", "06:05", "06:10", "09:40")]

    def write(self, name: str, at: str) -> Path:
        path = self.backups / name
        path.write_bytes(b"PK\x05\x06" + bytes(18) + name.encode())
        os.utime(path, (self.STAMPS[at], self.STAMPS[at]))
        return path

    async def listing(self) -> dict:
        import json
        return json.loads((await self.server.api_backup_snapshots(_request("GET", "/setup/api/backup/snapshots"))).body)

    async def test_safety_copies_and_automatic_backups_are_listed_apart(self):
        listed = await self.listing()
        self.assertEqual([s["name"] for s in listed["snapshots"]], self.safety[::-1])   # newest first, no aliases
        self.assertEqual([b["name"] for b in listed["automatic"]],
                         ["upgrade-backup-20261216T093018Z-to-v1.0.3.zip", "upgrade-backup-20261216T071920Z-to-v1.0.3-d2.zip"])
        self.assertEqual([b["to"] for b in listed["automatic"]], ["v1.0.3", "v1.0.3"])
        self.assertEqual(listed["automatic"][0]["created_at"], 1797413418)

    async def test_the_cleanup_keeps_three_real_safety_copies_and_never_an_automatic_backup(self):
        # Before v1.0.3/2's fix the two aliases took two of the three places (and could be
        # deleted): only one real safety copy would have stayed.
        self.server._prune_pre_restore_snapshots()
        left = sorted(p.name for p in self.backups.glob("pre-restore-*.zip"))
        self.assertEqual(left, sorted([*self.automatic.values(), *self.safety[1:]]))
        listed = await self.listing()
        self.assertEqual(len(listed["snapshots"]), self.server.PRE_RESTORE_KEEP)
        self.assertEqual(len(listed["automatic"]), 2)

    async def test_a_hand_made_file_with_an_impossible_date_does_not_break_the_list(self):
        self.write("upgrade-backup-20261399T999999Z-to-v1.0.3.zip", "06:00")
        listed = await self.listing()
        self.assertIn("upgrade-backup-20261399T999999Z-to-v1.0.3.zip", [b["name"] for b in listed["automatic"]])

    async def test_each_automatic_backup_downloads_by_its_own_name_only(self):
        def get(name):
            return self.server.api_backup_automatic_download(_with_params(f"/setup/api/backup/automatic/{name}", {"name": name}))
        ok = await get("upgrade-backup-20261216T071920Z-to-v1.0.3-d2.zip")
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(Path(ok.path).name, "upgrade-backup-20261216T071920Z-to-v1.0.3-d2.zip")
        for name in (self.safety[0], "upgrade-backup-x.zip", "..", "upgrade-backup-20261216T071920Z-to-v9.9.9.zip"):
            self.assertEqual((await get(name)).status_code, 404, name)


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
