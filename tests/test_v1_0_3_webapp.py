"""Hermes' Webapp behind the template's proxy (v1.0.3/2: the dashboard is gone).

The gateway serves the Webapp on loopback, switched on and pinned there by Hermes'
managed settings; server.py signs in to it on the user's behalf and proxies it.
"""

from __future__ import annotations

import asyncio
import os
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

from server_fixture import ServerFixture


def _request(method="GET", path="/", headers=(), body=b"", query=b""):
    from starlette.requests import Request

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}
    raw = [(k.lower().encode(), v.encode()) for k, v in headers]
    return Request({"type": "http", "method": method, "path": path, "query_string": query, "headers": raw}, receive)


async def _body(response) -> bytes:
    if hasattr(response, "body_iterator"):
        chunks = [chunk async for chunk in response.body_iterator]
        if response.background is not None:
            await response.background()
        return b"".join(chunk if isinstance(chunk, bytes) else chunk.encode() for chunk in chunks)
    return response.body


class ManagedSettingsTests(ServerFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.managed = Path(self.tmp.name) / "etc-hermes"
        patcher = patch.object(self.server.managed_settings, "MANAGED_DIR", self.managed)
        patcher.start()
        self.addCleanup(patcher.stop)

    def written(self) -> str:
        return (self.managed / "config.yaml").read_text(encoding="utf-8")

    def test_pins_exactly_the_webapp_wiring_with_railways_domain(self):
        with patch.dict(os.environ, {"RAILWAY_PUBLIC_DOMAIN": "bot.up.railway.app"}):
            self.server.managed_settings.write(
                self.server.managed_settings.public_url(os.environ["RAILWAY_PUBLIC_DOMAIN"]), self.managed)
        text = self.written()
        for line in ("webapp:", "  enabled: true", '  host: "127.0.0.1"', "  port: 9120",
                     '  public_url: "https://bot.up.railway.app"'):
            self.assertIn(line, text.splitlines())
        keys = [line.split(":")[0].strip() for line in text.splitlines()
                if line.startswith("  ") and not line.lstrip().startswith("#")]
        self.assertEqual(keys, ["enabled", "host", "port", "public_url"])
        self.assertEqual((self.managed / "config.yaml").stat().st_mode & 0o777, 0o644)

    def test_without_a_domain_a_reserved_placeholder_keeps_the_gate_on(self):
        mod = self.server.managed_settings
        for domain in ("", None, "not a domain/with path"):
            self.assertEqual(mod.public_url(domain), mod.PLACEHOLDER_PUBLIC_URL)
        self.assertTrue(mod.PLACEHOLDER_PUBLIC_URL.endswith(".invalid"))

    def test_server_writes_it_from_the_environment(self):
        with patch.dict(os.environ, {"RAILWAY_PUBLIC_DOMAIN": "hermes.example.com"}):
            self.server.write_managed_settings()
        self.assertIn('public_url: "https://hermes.example.com"', self.written())

    def test_every_hermes_process_gets_the_managed_dir_and_matching_credentials(self):
        with patch.dict(os.environ, {"HERMES_MANAGED_DIR": "/somewhere/else",
                                     "HERMES_DASHBOARD_PUBLIC_URL": "https://stale.example"}):
            env = self.server.build_hermes_env()
        self.assertEqual(env["HERMES_MANAGED_DIR"], str(self.managed))
        self.assertNotIn("HERMES_DASHBOARD_PUBLIC_URL", env)  # the Webapp's URL comes from managed settings
        self.assertEqual(env["HERMES_DASHBOARD_BASIC_AUTH_USERNAME"], "admin")
        self.assertEqual(env["HERMES_DASHBOARD_BASIC_AUTH_PASSWORD"], "test-password")
        self.assertTrue(env["HERMES_DASHBOARD_BASIC_AUTH_SECRET"])


class ProxyTests(ServerFixture, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.server.guard = lambda _: None
        self.server.preparation["state"] = "ready"
        self.seen: list[httpx.Request] = []
        self.answers: list = []

        async def handler(request: httpx.Request) -> httpx.Response:
            self.seen.append(request)
            answer = self.answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        self.server.get_http_client = lambda: self.client
        self.server.hermes_session._cookies = {"__Host-hermes_session_at_abc": "held"}

    async def asyncTearDown(self):
        await self.client.aclose()

    async def test_streams_the_answer_and_keeps_hermes_session_server_side(self):
        self.answers = [httpx.Response(200, headers=[
            ("content-type", "application/json"),
            ("set-cookie", "__Host-hermes_session_at_abc=rotated; Path=/; Secure; HttpOnly"),
            ("set-cookie", "theme=dark; Path=/"),
            ("set-cookie", "lang=en; Path=/"),
        ], stream=httpx.ByteStream(b'{"ok": true}'))]
        request = _request("GET", "/api/status", headers=[
            ("host", "bot.up.railway.app"), ("cookie", f"{self.server.COOKIE_NAME}=ours; x=1"),
            ("x-forwarded-prefix", "/evil")])

        response = await self.server._proxy_to_webapp(request)

        self.assertEqual(await _body(response), b'{"ok": true}')
        upstream = self.seen[0]
        self.assertEqual(str(upstream.url), f"{self.server.HERMES_WEBAPP_URL}/api/status")
        self.assertEqual(upstream.headers["host"], "127.0.0.1:9120")       # Host stripped to loopback
        self.assertNotIn("x-forwarded-prefix", upstream.headers)
        self.assertEqual(upstream.headers["cookie"], "x=1; __Host-hermes_session_at_abc=held")  # ours never leaves
        self.assertEqual(response.headers.getlist("set-cookie"), ["theme=dark; Path=/", "lang=en; Path=/"])
        self.assertEqual(self.server.hermes_session.snapshot()[1]["__Host-hermes_session_at_abc"], "rotated")

    async def test_an_expired_session_signs_in_again_once_and_replays(self):
        self.server.hermes_session.refresh = AsyncMock(return_value=True)
        self.answers = [httpx.Response(401, json={"error": "unauthenticated"}),
                        httpx.Response(200, stream=httpx.ByteStream(b"after sign-in"))]
        response = await self.server._proxy_to_webapp(_request("POST", "/api/thing", body=b"payload"))
        self.assertEqual(await _body(response), b"after sign-in")
        self.server.hermes_session.refresh.assert_awaited_once()
        self.assertEqual([r.content for r in self.seen], [b"payload", b"payload"])

    async def test_still_rejected_shows_our_page_not_hermes_login(self):
        self.server.hermes_session.refresh = AsyncMock(return_value=False)
        self.answers = [httpx.Response(302, headers={"location": "/login?next=/"}),
                        httpx.Response(302, headers={"location": "/login?next=/"})]
        html = await self.server._proxy_to_webapp(_request("GET", "/", headers=[("accept", "text/html")]))
        self.assertEqual(html.status_code, 502)
        self.assertIn(b"Could not sign in to Hermes", html.body)
        self.answers = [httpx.Response(401), httpx.Response(401)]
        api = await self.server._proxy_to_webapp(_request("GET", "/api/x"))
        self.assertEqual(api.status_code, 502)

    async def test_a_hermes_that_is_not_answering_gets_our_page(self):
        self.answers = [httpx.ConnectError("refused")]
        self.server.gw.state = "starting"
        page = await self.server._proxy_to_webapp(_request("GET", "/", headers=[("accept", "text/html")]))
        self.assertEqual(page.status_code, 503)
        self.assertIn(b"Hermes is starting", page.body)
        self.assertIn(b'http-equiv="refresh"', page.body)

        self.answers = [httpx.ConnectError("refused")]
        self.server.gw.state = "stopped"
        self.server.preparation["state"] = "ready"
        page = await self.server._proxy_to_webapp(_request("GET", "/", headers=[("accept", "text/html")]))
        self.assertIn(b"Hermes is not running", page.body)
        self.assertNotIn(b'http-equiv="refresh"', page.body)

        self.answers = [httpx.ConnectError("refused")]
        api = await self.server._proxy_to_webapp(_request("GET", "/api/x"))
        self.assertEqual(api.status_code, 503)
        self.assertIn(b"hermes_unavailable", api.body)

        # A launch that failed ("error" with the operator's intent cleared) is not "starting".
        self.server.gw.state, self.server.gw.desired_running = "error", False
        self.answers = [httpx.ConnectError("refused")]
        page = await self.server._proxy_to_webapp(_request("GET", "/", headers=[("accept", "text/html")]))
        self.assertIn(b"Hermes is not running", page.body)
        self.server.gw.desired_running = True          # an unexpected exit being respawned is
        self.answers = [httpx.ConnectError("refused")]
        page = await self.server._proxy_to_webapp(_request("GET", "/", headers=[("accept", "text/html")]))
        self.assertIn(b"Hermes is starting", page.body)

    async def test_a_warming_up_hermes_gets_our_page_in_a_browser(self):
        self.answers = [httpx.Response(503, json={"error": "gateway_not_ready", "state": "starting"})]
        self.server.gw.state = "running"
        page = await self.server._proxy_to_webapp(_request("GET", "/", headers=[("accept", "text/html")]))
        self.assertEqual(page.status_code, 503)
        self.assertIn(b"Hermes is starting", page.body)
        self.answers = [httpx.Response(503, json={"error": "gateway_not_ready", "state": "starting"})]
        api = await self.server._proxy_to_webapp(_request("GET", "/api/status"))
        self.assertIn(b"gateway_not_ready", api.body)  # Hermes' own answer for its client

    async def test_cross_site_writes_are_refused_before_reaching_hermes(self):
        self.server._proxy_to_webapp = AsyncMock(side_effect=AssertionError("must not forward"))
        response = await self.server.route_proxy(_request("POST", "/api/config", headers=[
            ("host", "bot.up.railway.app"), ("origin", "https://evil.example")]))
        self.assertEqual(response.status_code, 403)

    async def test_same_site_writes_and_custom_domains_pass(self):
        self.server._proxy_to_webapp = AsyncMock(return_value=self.server.JSONResponse({"ok": True}))
        for host, origin in (("bot.up.railway.app", "https://bot.up.railway.app"),
                             ("hermes.mydomain.com", "https://hermes.mydomain.com"),
                             ("localhost:8080", "http://localhost:8080")):
            response = await self.server.route_proxy(_request("PUT", "/api/env", headers=[
                ("host", host), ("origin", origin)]))
            self.assertEqual(response.status_code, 200, host)
        behind_proxy = await self.server.route_proxy(_request("POST", "/api/x", headers=[
            ("host", "10.0.0.5:8080"), ("x-forwarded-host", "bot.up.railway.app"),
            ("origin", "https://bot.up.railway.app")]))
        self.assertEqual(behind_proxy.status_code, 200)

    async def test_native_log_out_signs_out_of_the_template_without_reaching_hermes(self):
        self.server._proxy_to_webapp = AsyncMock(side_effect=AssertionError("must not forward"))
        response = await self.server.route_proxy(_request("POST", "/auth/logout"))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["location"], "/setup/login")
        self.assertIn(f"{self.server.COOKIE_NAME}=", response.headers["set-cookie"])

    async def test_hermes_own_restore_routes_are_refused(self):
        self.server._proxy_to_webapp = AsyncMock(side_effect=AssertionError("must not forward"))
        for path in self.server.NATIVE_RESTORE_PATHS:
            response = await self.server.route_proxy(_request("POST", path))
            self.assertEqual(response.status_code, 409, path)

    async def test_webapp_restart_records_the_operators_intent(self):
        self.server._proxy_to_webapp = AsyncMock(return_value=self.server.JSONResponse({"ok": True}))
        self.server.gw.desired_running = False
        await self.server.route_proxy(_request("POST", "/api/gateway/restart"))
        self.assertTrue(self.server.gw.desired_running)

    def test_catalog_plugin_installs_are_logged(self):
        kind = self.server._in_container_install_kind
        self.assertEqual(kind("POST", "/api/messaging/catalog/feishu/install"), "plugin-install")
        self.assertEqual(kind("POST", "/api/dashboard/agent-plugins/install"), "plugin-install")
        self.assertIsNone(kind("GET", "/api/messaging/catalog/feishu/install"))


class SignInTests(ServerFixture, unittest.IsolatedAsyncioTestCase):
    async def test_sign_in_targets_the_webapp_and_keeps_all_four_cookies(self):
        seen = []

        async def handler(request):
            seen.append(request)
            return httpx.Response(200, headers=[
                ("set-cookie", f"__Host-hermes_session_{part}_gw1=v{part}; Path=/; Secure") for part in ("at", "rt", "provider")
            ] + [("set-cookie", "__Host-hermes_webapp_signin_gw1=bind; Path=/; Secure")])
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with patch.object(self.server, "get_http_client", return_value=client):
                self.assertTrue(await self.server.hermes_session.refresh(0))
        self.assertEqual(str(seen[0].url), f"{self.server.HERMES_WEBAPP_URL}/auth/password-login")
        self.assertEqual(seen[0].headers["x-forwarded-proto"], "https")
        cookies = self.server.hermes_session.snapshot()[1]
        self.assertEqual(len(cookies), 4)
        self.assertIn("__Host-hermes_webapp_signin_gw1", cookies)

    def test_rotated_and_cleared_cookies(self):
        session = self.server.hermes_session
        session._cookies = {"__Host-hermes_session_at_gw1": "old", "__Host-hermes_session_rt_gw1": "r"}
        session.keep_rotated("__Host-hermes_session_at_gw1=new; Path=/; Secure")
        session.keep_rotated("__Host-hermes_session_rt_gw1=; Max-Age=0; Path=/")
        session.keep_rotated("unrelated=1")
        self.assertEqual(session.snapshot()[1], {"__Host-hermes_session_at_gw1": "new"})

    def test_the_browser_never_supplies_hermes_cookies(self):
        merged = self.server._merge_session_cookie(
            "a=1; __Host-hermes_webapp_signin_gw1=forged; hermes_session_at=x", {"__Host-hermes_session_at_gw1": "ours"})
        self.assertEqual(merged, "a=1; __Host-hermes_session_at_gw1=ours")


class WebSocketPolicyTests(ServerFixture, unittest.TestCase):
    def test_allowlist_matches_the_webapp(self):
        paths = set(self.server.PROXIED_WS_PATHS)
        for needed in ("/api/ws", "/api/host-terminal", "/api/audio/speak-stream", "/api/audio/transcribe-stream",
                       "/api/display/ws", "/api/relay/{relay_id}/{path:path}", "/api/plugins/{path:path}"):
            self.assertIn(needed, paths)
        for never in ("/api/pub", "/api/pty", "/api/events", "/api/console"):
            self.assertNotIn(never, paths)
        routed = {route.path for route in self.server.routes if type(route).__name__ == "WebSocketRoute"}
        self.assertEqual(routed, paths)

    def test_same_origin_check(self):
        check = self.server._browser_same_origin
        conn = lambda **h: _request(headers=list(h.items()))  # noqa: E731
        self.assertTrue(check(conn(host="bot.up.railway.app")))                       # no Origin: not a browser page
        self.assertTrue(check(conn(host="bot.up.railway.app", origin="https://bot.up.railway.app")))
        self.assertFalse(check(conn(host="bot.up.railway.app", origin="https://evil.example")))
        self.assertFalse(check(conn(host="bot.up.railway.app", origin="null")))
        self.assertFalse(check(conn(host="bot.up.railway.app", origin="https://bot.up.railway.app.evil.example")))


class _Stdout:
    def __aiter__(self):
        return self

    async def __anext__(self):
        raise StopAsyncIteration


class _Proc:  # weak-referenceable, like asyncio's Process
    def __init__(self, rc, pid=4321):
        self.pid, self.returncode, self.stdout = pid, None, _Stdout()
        self._rc = rc

    async def wait(self):
        self.returncode = self._rc
        return self._rc


class HermesLifecycleTests(ServerFixture, unittest.IsolatedAsyncioTestCase):
    """The Webapp lives in the gateway: its health is the gateway's to watch."""

    def setUp(self):
        super().setUp()
        self.answers = []

        async def handler(request):
            answer = self.answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        self.server.get_http_client = lambda: self.client

    async def asyncTearDown(self):
        await self.client.aclose()

    async def test_health_watcher_tells_starting_serving_and_silently_broken_apart(self):
        gw = self.server.gw
        await self.server._check_webapp_health()
        self.assertIsNone(gw.webapp_state)                       # no gateway, nothing to say

        gw.proc = _Proc(0)
        gw._started_monotonic = self.server.time.monotonic()
        self.answers = [httpx.ConnectError("not yet")]
        await self.server._check_webapp_health()
        self.assertEqual(gw.webapp_state, "starting")

        self.answers = [httpx.Response(200)]
        await self.server._check_webapp_health()
        self.assertEqual(gw.webapp_state, "serving")
        self.assertIn(gw.proc, gw._served)
        self.assertEqual(gw.status()["webapp"], "serving")

        self.answers = [httpx.ReadTimeout("busy"), httpx.Response(200)]   # one slow answer under load
        await self.server._check_webapp_health()
        self.assertEqual(gw.webapp_state, "serving")
        await self.server._check_webapp_health()
        self.assertEqual(gw._webapp_misses, 0)

        self.answers = [httpx.ConnectError("gone"), httpx.ConnectError("still gone"), httpx.ConnectError("gone")]
        await self.server._check_webapp_health()
        self.assertEqual(gw.webapp_state, "serving")                # one miss is not an outage
        await self.server._check_webapp_health()
        await self.server._check_webapp_health()
        self.assertEqual(gw.webapp_state, "unavailable")
        self.assertEqual(sum("pages are not answering" in line for line in gw.logs), 1)  # said once

    async def test_a_webapp_that_never_starts_is_reported_after_the_grace_period(self):
        gw = self.server.gw
        gw.proc, gw.state = _Proc(0), "running"
        gw._started_monotonic = self.server.time.monotonic() - self.server.WEBAPP_START_GRACE_S - 1
        self.answers = [httpx.Response(503), httpx.Response(503)]
        await self.server._check_webapp_health()
        self.assertEqual(gw.webapp_state, "starting")
        await self.server._check_webapp_health()
        self.assertEqual(gw.webapp_state, "unavailable")
        page = self.server._hermes_unavailable(_request("GET", "/", headers=[("accept", "text/html")]))
        self.assertIn(b"pages are not answering", page.body)
        api = self.server._hermes_unavailable(_request("GET", "/api/x"))   # the API says the same
        self.assertIn(b"pages are not answering", api.body)

    async def test_a_restart_hermes_asks_for_is_not_a_crash(self):
        gw = self.server.gw
        served = _Proc(75)
        gw.proc = served
        gw._served.add(served)
        gw._restart_requested = AsyncMock()
        gw._supervise_respawn = AsyncMock()
        await gw._drain(served)
        await asyncio.sleep(0)
        gw._restart_requested.assert_awaited_once_with(served.pid)
        gw._supervise_respawn.assert_not_awaited()
        self.assertEqual(gw._recent_exits, [])

    async def test_an_exit_75_before_ever_serving_still_counts(self):
        # Hermes' startup watchdog exits 75 after 300 s without a live event loop.
        gw = self.server.gw
        stuck = _Proc(75)
        gw.proc = stuck
        gw._restart_requested = AsyncMock()
        gw._supervise_respawn = AsyncMock()
        await gw._drain(stuck)
        await asyncio.sleep(0)
        gw._supervise_respawn.assert_awaited_once()
        gw._restart_requested.assert_not_awaited()


class GuardTests(ServerFixture, unittest.TestCase):
    def test_unauthenticated_hermes_api_calls_point_the_webapp_at_our_sign_in(self):
        response = self.server.guard(_request("GET", "/api/status", headers=[("accept", "application/json")]))
        self.assertEqual(response.status_code, 401)
        self.assertIn(b'"login_url":"/setup/login"', response.body.replace(b" ", b""))
        setup = self.server.guard(_request("GET", "/setup/api/status"))
        self.assertEqual(setup.status_code, 401)
        page = self.server.guard(_request("GET", "/", headers=[("accept", "text/html")]))
        self.assertEqual(page.status_code, 302)


if __name__ == "__main__":
    unittest.main()
