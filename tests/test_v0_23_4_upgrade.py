"""Regressions for the Hermes v0.22.2 -> v0.23.4 template upgrade.

Runs inside the release image (it imports the real v0.23.4 hermes modules):
    docker run --rm -v "$PWD:/src:ro" -w /src --entrypoint /opt/hermes/wrapper-venv/bin/python \
        <image> -m unittest discover -s /src/tests -p 'test_*.py'
"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, Mock, patch

from test_v2026_9_24_config_safety import ConfigSafetyFixture


def json_request(body: dict, path: str = "/setup/api/x"):
    return SimpleNamespace(json=AsyncMock(return_value=body), headers={}, url=SimpleNamespace(path=path))


class DashboardSignInTests(ConfigSafetyFixture, unittest.IsolatedAsyncioTestCase):
    async def test_login_mints_the_https_cookie_shape_railway_requests_use(self):
        # v0.23.4 reads only __Host- names on a request it sees as HTTPS (every
        # browser request through Railway's edge carries X-Forwarded-Proto).
        response = SimpleNamespace(status_code=200, cookies={"__Host-hermes_session_at": "token"})
        client = SimpleNamespace(post=AsyncMock(return_value=response))
        with patch.object(self.server, "get_http_client", return_value=client):
            self.assertTrue(await self.server.HermesSession()._login())
        self.assertEqual(client.post.call_args.kwargs["headers"], {"x-forwarded-proto": "https"})

    def test_every_session_cookie_variant_from_the_browser_is_replaced(self):
        merged = self.server._merge_session_cookie(
            "theme=dark; hermes_session_at=a; __Host-hermes_session_rt=b; __Secure-hermes_session_provider=c",
            {"__Host-hermes_session_at": "ours"},
        )
        self.assertEqual(merged, "theme=dark; __Host-hermes_session_at=ours")

    def test_forwarded_prefix_is_never_proxied(self):
        # A prefix flips hermes' cookie name to __Secure-, which our session lacks.
        self.assertIn("x-forwarded-prefix", self.server.PROXY_DROPPED_REQUEST_HEADERS)
        self.assertIn("host", self.server.PROXY_DROPPED_REQUEST_HEADERS)

    def test_loopback_http_client_ignores_proxy_variables(self):
        self.server._http_client = None
        with patch.dict(os.environ, {"HTTPS_PROXY": "http://10.255.255.1:3128", "HTTP_PROXY": "http://10.255.255.1:3128"}):
            client = self.server.get_http_client()
        self.assertFalse(client._trust_env)


class EnvironmentTests(ConfigSafetyFixture, unittest.TestCase):
    def test_env_file_cannot_relaunch_hermes_in_another_home(self):
        (self.home / ".env").write_text(
            "HERMES_HOME=/tmp/elsewhere\nHERMES_MANAGED_DIR=/tmp/managed\nGATEWAY_STATUS_REPORT_URL=http://x\n"
            "OPENROUTER_API_KEY=sk-or-test\n",
            encoding="utf-8",
        )
        env = self.server.build_hermes_env()
        self.assertEqual(env["HERMES_HOME"], str(self.home))
        self.assertNotIn("HERMES_MANAGED_DIR", env)
        self.assertNotIn("GATEWAY_STATUS_REPORT_URL", env)
        self.assertEqual(env["OPENROUTER_API_KEY"], "sk-or-test")

    def test_non_file_config_backend_is_never_passed_to_hermes(self):
        self.assertIn("HERMES_CONFIG_BACKEND", self.server.ENV_FILE_FORBIDDEN_KEYS)
        with patch.dict(os.environ, {"HERMES_CONFIG_BACKEND": "remote"}):
            self.assertNotIn("HERMES_CONFIG_BACKEND", self.server.build_hermes_env())

    def test_public_url_always_travels_with_dashboard_credentials(self):
        # v0.23.4's gateway hosts a gated dashboard listener too: a URL without
        # credentials makes it exit at startup, in the gateway env as well.
        with patch.dict(os.environ, {"RAILWAY_PUBLIC_DOMAIN": "bot.up.railway.app"}):
            for env in (self.server.build_hermes_env(), self.server.build_dashboard_env()):
                self.assertTrue(env["HERMES_DASHBOARD_PUBLIC_URL"].startswith("https://"))
                self.assertTrue(env["HERMES_DASHBOARD_BASIC_AUTH_USERNAME"])
                self.assertTrue(env["HERMES_DASHBOARD_BASIC_AUTH_PASSWORD"])
        self.assertNotIn("HERMES_DASHBOARD_PUBLIC_URL", self.server.build_hermes_env())


class ConfigBackendStartupTests(unittest.TestCase):
    def test_a_remote_config_backend_variable_cannot_stop_the_server(self):
        # Hermes code imported by server.py exits the process under a non-file
        # backend ("Hermes does not start without its remote config").
        import importlib.util, tempfile, uuid
        from test_v2026_9_24_config_safety import ROOT
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
                os.environ, {"ADMIN_PASSWORD": "x", "HERMES_HOME": tmp, "HERMES_CONFIG_BACKEND": "remote"}):
            spec = importlib.util.spec_from_file_location(f"srv_{uuid.uuid4().hex}", ROOT / "server.py")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            self.assertNotIn("HERMES_CONFIG_BACKEND", os.environ)


class PreparationReasonTests(ConfigSafetyFixture, unittest.IsolatedAsyncioTestCase):
    async def test_a_crash_before_any_event_reports_its_last_line(self):
        script = Path(self.tmp.name) / "prepare_hermes.py"
        script.write_text("import sys\nprint('Remote Config: Hermes does not start without its remote config.')\nsys.exit(1)\n")
        helpers = Path(self.tmp.name) / "template_helpers"
        helpers.mkdir()
        (helpers / "prepare_hermes.py").write_text(script.read_text())
        with patch.object(self.server, "__file__", str(Path(self.tmp.name) / "server.py")):
            self.assertFalse(await self.server._prepare_hermes("startup"))
        self.assertIn("does not start without its remote config", self.server.preparation["message"])


class GeneratedSecretTests(ConfigSafetyFixture, unittest.TestCase):
    KEY = "HERMES_CUSTOM_API_EXAMPLE_COM_06731698_API_KEY"

    def test_hermes_generated_key_names_are_masked_and_round_trip(self):
        masked = self.server.mask({self.KEY: "sk-live-1234567890", "HERMES_MODEL_API_KEY": "abc", "LLM_MODEL": "m"})
        self.assertTrue(masked[self.KEY].endswith("***"))
        self.assertNotIn("1234567890", masked[self.KEY])
        self.assertEqual(masked["HERMES_MODEL_API_KEY"], "***")
        self.assertEqual(masked["LLM_MODEL"], "m")
        restored = self.server.unmask({self.KEY: masked[self.KEY]}, {self.KEY: "sk-live-1234567890"})
        self.assertEqual(restored[self.KEY], "sk-live-1234567890")

    def test_removing_a_provider_drops_hermes_copies_of_that_key_only(self):
        provider = sorted(self.server.SECRET_KEYS)[0]
        existing = {provider: "sk-removed", self.KEY: "sk-removed",
                    "HERMES_CUSTOM_OTHER_HOST_00000000_API_KEY": "sk-other"}
        merged = {**existing, provider: ""}
        self.server.drop_generated_key_copies(existing, merged)
        self.assertEqual(merged[self.KEY], "")
        self.assertEqual(merged["HERMES_CUSTOM_OTHER_HOST_00000000_API_KEY"], "sk-other")


class PairingTests(ConfigSafetyFixture, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.server.guard = lambda _request: None
        self.store = self.server.pairing_dir()
        self.store.mkdir(parents=True, exist_ok=True)

    def write(self, name: str, data: dict) -> None:
        (self.store / name).write_text(json.dumps(data), encoding="utf-8")

    def read(self, name: str) -> dict:
        return json.loads((self.store / name).read_text(encoding="utf-8"))

    async def test_revoke_also_invalidates_that_users_pending_codes(self):
        import time
        self.write("telegram-approved.json", {"42": {"user_name": "a"}, "7": {"user_name": "b"}})
        self.write("telegram-pending.json", {
            "OLDCODE": {"user_id": "42", "created_at": time.time()},
            "OTHER": {"user_id": "7", "created_at": time.time()},
        })
        with patch.object(self.server, "_pairing_revoke_grants", return_value=([], [])):
            response = await self.server.api_pairing_revoke(json_request({"platform": "telegram", "user_id": "42"}))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(set(self.read("telegram-approved.json")), {"7"})
        self.assertEqual(set(self.read("telegram-pending.json")), {"OTHER"})

    async def test_approve_takes_hermes_pairing_store_lock(self):
        import time
        self.write("telegram-pending.json", {"CODE": {"user_id": "42", "user_name": "a", "created_at": time.time()}})
        taken = []
        real = self.server._pairing_store_lock

        def spy(directory):
            taken.append(directory)
            return real(directory)

        with patch.object(self.server, "_pairing_store_lock", side_effect=spy):
            response = await self.server.api_pairing_approve(json_request({"platform": "telegram", "code": "CODE"}))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(taken, [self.store])
        self.assertIn("42", self.read("telegram-approved.json"))
        self.assertTrue((self.store / ".lock").exists())

    async def test_lock_timeout_is_a_retryable_503(self):
        with patch.object(self.server, "_pairing_store_lock", side_effect=TimeoutError("Timed out waiting")):
            response = await self.server.api_pairing_deny(json_request({"platform": "telegram", "code": "X"}))
        self.assertEqual(response.status_code, 503)


class BackupPolicyTests(ConfigSafetyFixture, unittest.TestCase):
    def touch(self, rel: str) -> None:
        path = self.home / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()

    def test_live_databases_match_what_hermes_backup_archives(self):
        # Every .db hermes' own walk archives must be demanded, and nothing it
        # skips: v0.23.4 added provider-plugin snapshots, root secret caches and
        # bridge logs, and a demanded-but-skipped db aborts every restore.
        for rel in ("state.db", "kanban.db", "cron/executions.db", "profiles/work/state.db",
                    "runtime/provider-plugins/copilot/cache.db", "profiles/work/runtime/provider-plugins/x/y.db",
                    "cache/scratch/tmp.db", "cache/images/keep.db", "models/m.db", "skills/s/models/user.db",
                    "backups/old.db", "state-snapshots/s.db"):
            self.touch(rel)
        from hermes_cli.backup import _iter_backup_files
        archived = {rel.as_posix() for _abs, rel in _iter_backup_files(self.home, self.home / "out.zip")
                    if rel.name.endswith(".db")}
        self.assertEqual(self.server._live_db_names(), archived)
        self.assertNotIn("runtime/provider-plugins/copilot/cache.db", archived)
        self.assertIn("skills/s/models/user.db", archived)


class RestoreRefusalTests(unittest.TestCase):
    def setUp(self):
        from test_v2026_9_24_config_safety import ROOT
        import importlib.util, uuid
        spec = importlib.util.spec_from_file_location(f"srv_{uuid.uuid4().hex}", ROOT / "server.py")
        with patch.dict(os.environ, {"ADMIN_PASSWORD": "x", "HERMES_HOME": "/tmp/hermes-restore-refusal"}):
            self.server = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(self.server)

    def test_only_hermes_explicit_no_write_messages_count_as_unchanged(self):
        unchanged = self.server._import_changed_nothing
        self.assertTrue(unchanged(1, "Backup contains 9 files\n\nImport refused; no files restored: busy"))
        self.assertTrue(unchanged(1, "Error: backup archive is damaged (1 member(s) ...); nothing was restored:"))
        self.assertTrue(unchanged(1, "Error: Not a valid zip file: /tmp/x.zip"))
        self.assertFalse(unchanged(1, "Backup contains 9 files\nImporting 9 files ...\nTraceback"))
        self.assertFalse(unchanged(124, "hermes import timed out after 600s"))
        self.assertFalse(unchanged(0, "Import complete"))


class StrayGatewayTests(ConfigSafetyFixture, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.server.preparation.update(state="ready")
        self.server._native_gateway_action_busy = AsyncMock(return_value=None)
        self.server.is_config_complete = Mock(return_value=True)

    async def test_stray_gateway_is_stopped_while_setup_says_stopped(self):
        self.server.gw.desired_running = False
        self.server._verified_root_gateway_pid = Mock(return_value=4242)
        self.server._run_hermes_cli = AsyncMock(return_value=(0, "stopped"))
        await self.server._reconcile_stray_gateway()
        self.assertEqual(self.server._run_hermes_cli.await_args.args, ("gateway", "stop"))
        self.assertIsNone(self.server.gw.foreign_pid)

    async def test_busy_stray_is_retried_not_interrupted(self):
        self.server.gw.desired_running = False
        self.server._verified_root_gateway_pid = Mock(return_value=4242)
        self.server._run_hermes_cli = AsyncMock(return_value=(1, "sessions are live"))
        await self.server._reconcile_stray_gateway()
        self.assertNotIn("--yes", self.server._run_hermes_cli.await_args.args)
        self.assertEqual(self.server.gw.foreign_pid, 4242)

    async def test_stray_is_taken_over_when_the_gateway_should_run(self):
        self.server.gw.desired_running = True
        self.server._verified_root_gateway_pid = Mock(return_value=4242)
        self.server.gw.start = AsyncMock(return_value=True)
        await self.server._reconcile_stray_gateway()
        self.server.gw.start.assert_awaited_once_with(write_config=False)

    async def test_our_own_gateway_and_maintenance_are_left_alone(self):
        self.server.gw.proc = SimpleNamespace(pid=4242, returncode=None)
        self.server.gw.state = "running"
        self.server._verified_root_gateway_pid = Mock(return_value=4242)
        self.server._run_hermes_cli = AsyncMock()
        await self.server._reconcile_stray_gateway()
        self.server._run_hermes_cli.assert_not_awaited()
        self.server.gw.proc = None
        self.server.gw.state = "stopped"
        async with self.server.backup_lock:
            self.server._verified_root_gateway_pid = Mock(side_effect=AssertionError("must not look"))
            await self.server._reconcile_stray_gateway()

    async def test_stop_clears_intent_and_start_sets_it(self):
        gw = self.server.gw
        gw.desired_running = True
        await gw.stop()
        self.assertFalse(gw.desired_running)


class ReadinessTests(ConfigSafetyFixture, unittest.TestCase):
    def test_status_says_starting_until_hermes_records_serving(self):
        gw = self.server.gw
        gw.proc = SimpleNamespace(pid=555, returncode=None)
        gw.state = "running"
        record = self.home / "gateway_state.json"
        self.assertEqual(gw.status()["state"], "starting")
        record.write_text(json.dumps({"pid": 555, "gateway_state": "starting"}))
        self.assertEqual(gw.status()["state"], "starting")
        record.write_text(json.dumps({"pid": 555, "gateway_state": "running"}))
        self.assertEqual(gw.status()["state"], "running")
        record.write_text(json.dumps({"pid": 999, "gateway_state": "running"}))  # someone else's record
        self.assertEqual(gw.status()["state"], "starting")


class MaintenanceStopTests(ConfigSafetyFixture, unittest.IsolatedAsyncioTestCase):
    async def test_stop_failure_reports_hermes_reason(self):
        self.server._verified_root_gateway_pid = Mock(return_value=77)
        self.server._run_hermes_cli = AsyncMock(return_value=(1, "Refusing: 2 sessions are live"))
        with self.assertRaisesRegex(RuntimeError, "2 sessions are live"):
            await self.server._stop_gateway_for_maintenance(dashboard_stopped=True)
        self.assertEqual(self.server._run_hermes_cli.await_args.args, ("gateway", "stop", "--yes"))


class BrowserPolicyTests(ConfigSafetyFixture, unittest.TestCase):
    def policy(self, config: dict, env: dict | None = None) -> dict:
        config = json.loads(json.dumps(config))
        self.server._apply_browser_policy(config, env or {})
        return config

    def test_browsing_is_off_without_a_remote_browser_and_dead_key_is_dropped(self):
        out = self.policy({"browser": {"backend": "off", "cdp_url": ""}, "agent": {"disabled_toolsets": ["x"]}})
        self.assertNotIn("backend", out["browser"])
        self.assertEqual(out["agent"]["disabled_toolsets"], ["x", "browser"])
        self.assertEqual(out[self.server.BROWSER_POLICY_KEY], "disabled")

    def test_a_cloud_browser_turns_it_back_on_and_removal_turns_it_off(self):
        off = self.policy({})
        on = self.policy(off, {"BROWSERBASE_API_KEY": "bb-key"})
        self.assertNotIn("browser", on["agent"]["disabled_toolsets"])
        self.assertEqual(self.policy(on)["agent"]["disabled_toolsets"], ["browser"])
        self.assertNotIn("browser", self.policy(off, {"BROWSER_USE_API_KEY": "bu"})["agent"]["disabled_toolsets"])

    def test_operator_choices_are_never_overridden(self):
        # Their own disable survives a cloud key; a native re-enable is final.
        theirs = self.policy({"agent": {"disabled_toolsets": ["browser"]}}, {"BROWSERBASE_API_KEY": "k"})
        self.assertEqual(theirs["agent"]["disabled_toolsets"], ["browser"])
        reenabled = self.policy({"agent": {"disabled_toolsets": []}, self.server.BROWSER_POLICY_KEY: "disabled"})
        self.assertEqual(reenabled["agent"]["disabled_toolsets"], [])
        self.assertEqual(self.policy(reenabled)["agent"]["disabled_toolsets"], [])


class CopilotTests(ConfigSafetyFixture, unittest.TestCase):
    def test_copilot_cannot_be_selected_but_existing_volumes_stay_configured(self):
        self.assertNotIn("COPILOT_GITHUB_TOKEN", self.server.HERMES_PROVIDER_IDS)
        self.assertIn("COPILOT_GITHUB_TOKEN", self.server.PROVIDER_KEYS)
        page = (Path(__file__).resolve().parents[1] / "templates" / "index.html").read_text(encoding="utf-8")
        self.assertNotIn("'GitHub Copilot'", page)


class NativeRestoreTests(ConfigSafetyFixture, unittest.IsolatedAsyncioTestCase):
    async def test_dashboard_restore_routes_point_to_setup(self):
        self.server.guard = lambda _request: None
        self.server._proxy_to_dashboard = AsyncMock(side_effect=AssertionError("must not reach Hermes"))
        for path in ("/api/ops/import", "/api/ops/import-upload", "/api/ops/transfer/restore"):
            request = SimpleNamespace(method="POST", url=SimpleNamespace(path=path), headers={})
            response = await self.server.route_proxy(request)
            self.assertEqual(response.status_code, 409, path)

    def test_backend_migration_shares_the_lifecycle_lock(self):
        for path in ("/api/gateway/migrate/backends/apply", "/api/gateway/migrate/backends/restore"):
            self.assertIn(path, self.server.NATIVE_GATEWAY_LIFECYCLE_PATHS)


if __name__ == "__main__":
    unittest.main(verbosity=2)
