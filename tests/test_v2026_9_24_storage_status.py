"""Admin Status reports Hermes' storage check without changing liveness."""

from __future__ import annotations

import importlib.util
import json
import os
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import httpx


ROOT = Path(__file__).resolve().parents[1]


class StorageStatusTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="hermes-v24-storage-")
        self.addCleanup(self.tmp.cleanup)
        home = Path(self.tmp.name) / ".hermes"
        home.mkdir()
        self.home = home
        env = patch.dict(os.environ, {
            "HERMES_HOME": str(home), "ADMIN_PASSWORD": "test-password",
            "HERMES_REF": "v2026.9.24",
        }, clear=True)
        env.start()
        self.addCleanup(env.stop)
        spec = importlib.util.spec_from_file_location(
            f"hermes_storage_test_{uuid.uuid4().hex}", ROOT / "server.py"
        )
        assert spec and spec.loader
        self.server = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.server)
        self.server.guard = lambda _request: None
        self.client = Mock()
        self.client.request = AsyncMock()
        self.server.get_http_client = lambda: self.client

    def upstream(self, payload, status_code=200):
        response = Mock(status_code=status_code, headers={})
        response.json.return_value = payload
        self.client.request.return_value = response

    async def test_admin_status_reports_only_storage_status_and_known_reason(self):
        self.upstream({
            "components": {"storage": {"status": "degraded", "reason": "corrupt"}},
            "gateway_pid": 1234,
            "hermes_home": "/private/path",
        })

        response = await self.server.api_status(None)
        payload = json.loads(response.body)

        self.assertEqual(payload["storage"], {"status": "degraded", "reason": "corrupt"})
        self.assertEqual(payload["gateway"]["state"], "stopped")
        self.assertNotIn("gateway_pid", payload)
        self.assertNotIn("hermes_home", payload)
        args, kwargs = self.client.request.await_args
        self.assertEqual(args, ("GET", f"{self.server.HERMES_DASHBOARD_URL}/api/status"))
        # Through the one Hermes API client: signed-in owner, HTTPS cookie shape.
        self.assertEqual(kwargs["headers"]["x-forwarded-proto"], "https")
        self.assertLessEqual(kwargs["timeout"].read, 3.0)
        self.assertGreater(payload["disk"]["total"], 0)
        self.assertLessEqual(payload["disk"]["used"], payload["disk"]["total"])

    async def test_storage_ok_and_unrecognized_reason_is_not_forwarded(self):
        self.upstream({"components": {"storage": {"status": "ok", "reason": "not initialized"}}})
        self.assertEqual(await self.server._hermes_storage_status(), {"status": "ok"})
        self.upstream({"components": {"storage": {"status": "ok", "reason": "corrupt"}}})
        self.assertEqual(await self.server._hermes_storage_status(), {"status": "ok"})
        self.upstream({"components": {"storage": {"status": "degraded", "reason": "private/path"}}})
        self.assertEqual(await self.server._hermes_storage_status(), {"status": "degraded"})

    async def test_dashboard_failures_are_unknown_and_health_stays_live(self):
        self.upstream({}, status_code=503)
        self.assertEqual(await self.server._hermes_storage_status(), {"status": "unknown"})
        self.client.request.side_effect = httpx.ConnectError("Hermes unavailable")
        response = await self.server.api_status(None)
        self.assertEqual(json.loads(response.body)["storage"], {"status": "unknown"})
        health = await self.server.route_health(None)
        self.assertEqual(health.status_code, 200)
        self.assertEqual(json.loads(health.body)["status"], "ok")

    async def test_missing_or_malformed_upstream_storage_is_unknown(self):
        for payload in ({}, {"components": {}}, {"components": {"storage": {"status": "bad"}}}, []):
            with self.subTest(payload=payload):
                self.upstream(payload)
                self.assertEqual(await self.server._hermes_storage_status(), {"status": "unknown"})
        self.client.request.return_value.json.side_effect = ValueError("invalid JSON")
        self.assertEqual(await self.server._hermes_storage_status(), {"status": "unknown"})

    async def test_hindsight_notice_tracks_root_and_live_named_profiles(self):
        self.upstream({})
        self.assertFalse(json.loads((await self.server.api_status(None)).body)["hindsight_configured"])

        profiles = self.home / "profiles"
        work = profiles / "work"
        work.mkdir(parents=True)
        (work / "config.yaml").write_text("memory:\n  provider: hindsight\n", encoding="utf-8")
        self.assertTrue(json.loads((await self.server.api_status(None)).body)["hindsight_configured"])

        tombstones = profiles / ".deleted"
        tombstones.mkdir()
        (tombstones / "work").write_text("deleted\n", encoding="utf-8")
        self.assertFalse(json.loads((await self.server.api_status(None)).body)["hindsight_configured"])

        (self.home / "config.yaml").write_text("memory:\n  provider: hindsight\n", encoding="utf-8")
        self.assertTrue(json.loads((await self.server.api_status(None)).body)["hindsight_configured"])


class OverviewTests(unittest.IsolatedAsyncioTestCase):
    """/setup shows what Hermes reports as configured; it never edits it."""

    def setUp(self):
        StorageStatusTests.setUp(self)
        self.calls = []

        async def hermes_api(method, path, *, timeout=5.0):
            self.calls.append(path)
            return self.answers[path.split("?")[0]]
        self.server.hermes_api = hermes_api

    def answer(self, path, payload, status_code=200):
        response = Mock(status_code=status_code)
        response.json.return_value = payload
        self.answers[path] = response

    async def overview(self, query=""):
        request = Mock(query_params={"refresh": "1"} if query == "refresh" else {})
        return json.loads((await self.server.api_hermes_overview(request)).body)

    async def test_shows_what_hermes_reports_and_nothing_else(self):
        self.answers = {}
        self.answer("/api/model/options", {
            "model": "anthropic/claude-sonnet-4.5", "provider": "openrouter",
            "providers": [
                {"slug": "openrouter", "name": "OpenRouter", "is_current": True, "authenticated": True,
                 "key_env": "OPENROUTER_API_KEY", "models": ["a", "b"]},
                {"slug": "nous", "name": "Nous Portal", "is_current": False, "authenticated": True},
                {"slug": "xai-oauth", "name": "xAI", "authenticated": False},
                "not-a-row",
            ]})
        self.answer("/api/messaging/platforms", {"platforms": [
            {"id": "telegram", "name": "Telegram", "enabled": True, "configured": True, "state": "connected",
             "env_vars": [{"key": "TELEGRAM_BOT_TOKEN", "value": "secret"}]},
            {"id": "discord", "name": "Discord", "enabled": False, "configured": False},
            {"id": "whatsapp", "name": "WhatsApp", "enabled": True, "configured": False,
             "error_message": "WhatsApp enabled but not paired"},
        ]})

        payload = await self.overview()

        self.assertEqual(self.calls, ["/api/model/options?explicit_only=1", "/api/messaging/platforms"])
        self.assertTrue(payload["available"])
        self.assertEqual(payload["model"], {"name": "anthropic/claude-sonnet-4.5", "provider": "openrouter"})
        self.assertEqual(payload["providers"], [
            {"id": "openrouter", "name": "OpenRouter", "current": True},
            {"id": "nous", "name": "Nous Portal", "current": False},
        ])
        self.assertEqual([c["id"] for c in payload["connections"]], ["telegram", "whatsapp"])
        self.assertNotIn("secret", json.dumps(payload))  # only names and states leave Hermes
        self.assertEqual(payload["connections"][1]["error"], "WhatsApp enabled but not paired")

    async def test_is_cached_briefly_and_refresh_rereads(self):
        self.answers = {}
        self.answer("/api/model/options", {"providers": []})
        self.answer("/api/messaging/platforms", {"platforms": []})
        await self.overview()
        await self.overview()
        self.assertEqual(len(self.calls), 2)
        await self.overview("refresh")
        self.assertEqual(len(self.calls), 4)

    async def test_hermes_down_or_odd_answers_are_reported_not_cached(self):
        async def down(method, path, *, timeout=5.0):
            self.calls.append(path)
            raise httpx.ConnectError("not running")
        self.server.hermes_api = down
        payload = await self.overview()
        self.assertFalse(payload["available"])
        self.assertIn("not running", payload["reason"])
        await self.overview()
        self.assertEqual(len(self.calls), 4)  # an unavailable answer is never cached

        self.server.hermes_api = lambda *a, **k: None
        self.answers = {}
        self.answer("/api/model/options", {}, status_code=401)
        self.answer("/api/messaging/platforms", {})

        async def answered(method, path, *, timeout=5.0):
            return self.answers[path.split("?")[0]]
        self.server.hermes_api = answered
        self.assertFalse((await self.overview())["available"])
        self.answer("/api/model/options", ["not", "a", "dict"])
        self.assertFalse((await self.overview())["available"])


if __name__ == "__main__":
    unittest.main()
