"""Regressions for the Hermes v0.23.4 -> v1.0.3 template upgrade.

Runs inside the release image (it imports the real v1.0.3 hermes modules):
    docker run --rm -v "$PWD:/src" -w /src --entrypoint /opt/hermes/wrapper-venv/bin/python \
        hermes-template:<tag> -m unittest discover -s tests -p 'test_v1_0_3_*.py'
"""
from __future__ import annotations

import json
import subprocess
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from test_v2026_9_24_config_safety import ROOT, ConfigSafetyFixture


class PreparationTests(ConfigSafetyFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        from template_helpers import prepare_hermes
        self.prepare = prepare_hermes
        self.events = []
        self.emit = patch.object(prepare_hermes, "emit",
                                 side_effect=lambda phase, message, **fields: self.events.append((phase, message, fields)))
        self.emit.start()

    def tearDown(self):
        self.emit.stop()
        super().tearDown()

    def test_memory_provider_check_uses_the_reader_upstream_recovery_uses(self):
        # v1.0.x removed configured_provider(); the image build now lists every
        # called function, so a second removal fails the build, not every boot.
        from hermes_cli import memory_provider_migration
        self.assertFalse(hasattr(memory_provider_migration, "configured_provider"))
        helper = (ROOT / "template_helpers" / "build_hermes_image.py").read_text(encoding="utf-8")
        self.assertIn('("_plugin_choice", "provider_present", "recover_at_startup")', helper)
        with patch("hermes_cli.left_core_migration.recover_at_startup"), \
                patch("hermes_cli.left_core_migration.LEFT_CORE", ()), \
                patch("hermes_cli.memory_provider_migration._plugin_choice",
                      return_value=SimpleNamespace(selected="honcho", disabled=frozenset())), \
                patch("hermes_cli.memory_provider_migration.provider_present", return_value=True), \
                patch("hermes_cli.memory_provider_migration.recover_at_startup") as recover:
            self.prepare.prepare_integrations(self.home)
        recover.assert_not_called()
        self.assertEqual(self.events[-1][2]["integration"]["status"], "present")

    def test_disabled_memory_provider_is_not_reported_or_installed(self):
        with patch("hermes_cli.left_core_migration.recover_at_startup"), \
                patch("hermes_cli.left_core_migration.LEFT_CORE", ()), \
                patch("hermes_cli.memory_provider_migration._plugin_choice",
                      return_value=SimpleNamespace(selected="honcho", disabled=frozenset({"honcho"}))), \
                patch("hermes_cli.memory_provider_migration.recover_at_startup") as recover:
            self.prepare.prepare_integrations(self.home)
        recover.assert_not_called()
        self.assertFalse([event for event in self.events if "integration" in event[2]])

    def test_unused_dependency_generations_are_collected_without_grace(self):
        removed = [Path("/data/.hermes/installs/x/environments/old")]
        with patch("hermes_cli.runtime_state.collect_generations", return_value=removed) as collect, \
                patch("pm.runtime.collect_runtime_generations", return_value=[]) as runtimes, \
                patch("pm.environments.install_state_dir", return_value=Path("/state")):
            self.prepare.collect_unused_generations(Path("/opt/hermes/repo"))
        collect.assert_called_once_with(Path("/opt/hermes/repo"), min_age_seconds=0)
        runtimes.assert_called_once_with(Path("/state/pm-runtime"))
        self.assertIn("Removed 1 unused dependency environment", self.events[-1][1])

    def test_generation_cleanup_failure_never_blocks_preparation(self):
        with patch("hermes_cli.runtime_state.collect_generations", side_effect=OSError("busy")):
            self.prepare.collect_unused_generations(Path("/opt/hermes/repo"))
        self.assertEqual(self.events, [])

    def _ensure(self, returncode, payload):
        result = subprocess.CompletedProcess([], returncode, stdout=json.dumps(payload) + "\n")
        with patch.object(self.prepare.subprocess, "run", return_value=result) as run:
            warnings = self.prepare.ensure_default_plugins()
        argv = run.call_args.args[0]
        self.assertEqual(argv[-6:], ["-m", "hermes_cli.default_plugins", "ensure", "--json", "--timeout", "300"])
        return warnings

    def test_default_plugins_installed_before_children_is_not_a_warning(self):
        self.assertEqual(self._ensure(0, {"state": "installed", "installed": ["google"], "owed": []}), [])
        self.assertIn("google", self.events[-1][1])
        self.assertEqual(self._ensure(4, {"state": "skipped", "installed": [], "owed": []}), [])

    def test_owed_or_timed_out_default_plugins_warn_but_do_not_fail(self):
        warnings = self._ensure(2, {"state": "owed", "installed": [], "owed": ["live catalog"]})
        self.assertEqual(len(warnings), 1)
        self.assertIn("google plugin", warnings[0])
        self.assertIn("timed out", self._ensure(3, {"state": "timeout", "installed": [], "owed": ["google"]})[0])


class ConfigWriterTests(ConfigSafetyFixture, unittest.TestCase):
    def test_setup_save_no_longer_seeds_an_unread_turn_cap(self):
        # Hermes reads agent.max_turns (unset = unlimited); agent.max_iterations
        # was never read. An existing copy is left untouched.
        config = self.home / "config.yaml"
        config.write_text("_config_version: 58\nagent:\n  max_iterations: 50\n", encoding="utf-8")
        self.server.write_config_yaml({"OPENROUTER_API_KEY": "synthetic-key", "LLM_MODEL": "openrouter/auto"})
        agent = self.server._read_config_for_write(config)["agent"]
        self.assertEqual(agent.get("max_iterations"), 50)
        self.assertNotIn("max_turns", agent)
        config.write_text("_config_version: 58\n", encoding="utf-8")
        self.server.write_config_yaml({"OPENROUTER_API_KEY": "synthetic-key", "LLM_MODEL": "openrouter/auto"})
        agent = self.server._read_config_for_write(config)["agent"]
        self.assertNotIn("max_iterations", agent)


class ChatOnlyGatewayTests(ConfigSafetyFixture, unittest.IsolatedAsyncioTestCase):
    """v1.0.x dashboard Chat runs in a gateway and starts a --sessions-only one when none runs."""

    def setUp(self):
        super().setUp()
        self.server.preparation.update(state="ready")
        self.server._native_gateway_action_busy = AsyncMock(return_value=None)
        self.server.is_config_complete = Mock(return_value=True)
        self.server._verified_root_gateway_pid = Mock(return_value=4242)
        self.server._run_hermes_cli = AsyncMock(return_value=(0, "stopped"))

    def _record(self, argv):
        (self.home / "gateway.pid").write_text(json.dumps({"pid": 4242, "argv": argv}), encoding="utf-8")

    async def test_chat_only_gateway_is_left_alone_while_the_bots_are_stopped(self):
        self.server.gw.desired_running = False
        with patch("gateway.run_sessions_only.running_gateway_is_sessions_only", return_value=True) as probe:
            await self.server._reconcile_stray_gateway()
        probe.assert_called_once_with(self.home, 4242)
        self.server._run_hermes_cli.assert_not_awaited()
        self.assertTrue(self.server.gw.status()["chat_only"])

    async def test_real_pid_record_argv_decides_chat_only(self):
        # The real upstream probe reads the pid record's argv; get_running_pid
        # also has to see a live pid, so pin it to the record's.
        self.server.gw.desired_running = False
        self._record(["hermes", "gateway", "run", "--quiet", "--idle-exit", "--sessions-only"])
        with patch("gateway.status.get_running_pid", return_value=4242):
            await self.server._reconcile_stray_gateway()
        self.server._run_hermes_cli.assert_not_awaited()
        self._record(["hermes", "gateway", "run", "--idle-exit"])  # a kanban/terminal stray runs the bots
        with patch("gateway.status.get_running_pid", return_value=4242):
            await self.server._reconcile_stray_gateway()
        self.assertEqual(self.server._run_hermes_cli.await_args.args, ("gateway", "stop"))
        self.assertFalse(self.server.gw.status()["chat_only"])

    async def test_full_gateway_still_replaces_chat_only_one_when_bots_should_run(self):
        self.server.gw.desired_running = True
        self.server.gw.start = AsyncMock(return_value=True)
        with patch("gateway.run_sessions_only.running_gateway_is_sessions_only", return_value=True):
            await self.server._reconcile_stray_gateway()
        self.server.gw.start.assert_awaited_once_with(write_config=False)

    async def test_gateway_starts_before_dashboard_and_never_keeps_it_down(self):
        order = []
        self.server.gw.start = AsyncMock(side_effect=lambda **_: order.append("gateway") or False)
        self.server.dash.start = AsyncMock(side_effect=lambda: order.append("dashboard") or True)
        self.assertEqual(await self.server._start_children(gateway=True), (False, True))
        self.assertEqual(order, ["gateway", "dashboard"])
        order.clear()
        self.assertEqual(await self.server._start_children(gateway=False), (True, True))
        self.assertEqual(order, ["dashboard"])

    async def test_maintenance_cli_runs_cannot_spawn_the_default_plugin_installer(self):
        env = self.server.build_maintenance_env()
        self.assertEqual(env["HERMES_DISABLE_LAZY_INSTALLS"], "1")
        self.assertNotIn("HERMES_DISABLE_LAZY_INSTALLS", self.server.build_hermes_env())
        source = (ROOT / "server.py").read_text(encoding="utf-8")
        self.assertIn("env=build_maintenance_env()", source)  # _run_hermes_cli
        self.assertIn('{**build_maintenance_env(), "PYTHONUNBUFFERED": "1"}', source)  # manual backup job


class DashboardConnectionTests(ConfigSafetyFixture, unittest.IsolatedAsyncioTestCase):
    """v1.0.x no longer puts the session token into dashboard HTML."""

    def setUp(self):
        super().setUp()
        self.server.guard = lambda _: None

    def _request(self, method, path):
        from starlette.requests import Request

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}
        return Request({"type": "http", "method": method, "path": path, "query_string": b"", "headers": []}, receive)

    async def _proxied_html(self):
        import httpx
        html = b"<html><body><div id=root></div></body></html>"

        class Client:
            async def request(self, method, url, headers=None, content=None):
                return httpx.Response(200, headers={"content-type": "text/html"}, content=html)
        self.server.get_http_client = lambda: Client()
        return (await self.server._proxy_to_dashboard(self._request("GET", "/"))).body.decode()

    async def test_server_calls_use_the_token_the_template_provisions(self):
        self.assertEqual(await self.server._get_hermes_session_token(), self.server._DASHBOARD_SESSION_TOKEN)
        self.assertEqual(self.server.build_dashboard_env()["HERMES_DASHBOARD_SESSION_TOKEN"],
                         self.server._DASHBOARD_SESSION_TOKEN)

    async def test_ungated_page_gets_its_token_and_the_deprecation_banner_is_hidden(self):
        body = await self._proxied_html()
        self.assertIn(f'window.__HERMES_SESSION_TOKEN__="{self.server._DASHBOARD_SESSION_TOKEN}"', body)
        self.assertIn('[data-testid="dashboard-deprecated-banner"]{display:none', body)
        self.assertLess(body.index("__HERMES_SESSION_TOKEN__"), body.index("</body>"))

    async def test_gated_page_never_carries_the_token(self):
        with patch.dict("os.environ", {"RAILWAY_PUBLIC_DOMAIN": "bot.example.com"}):
            body = await self._proxied_html()
        self.assertNotIn("__HERMES_SESSION_TOKEN__", body)
        self.assertIn("dashboard-deprecated-banner", body)

    async def test_native_log_out_signs_out_of_the_template_without_reaching_hermes(self):
        self.server._proxy_to_dashboard = AsyncMock(side_effect=AssertionError("must not forward"))
        response = await self.server.route_proxy(self._request("POST", "/auth/logout"))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["location"], "/setup/login")
        self.assertIn(f"{self.server.COOKIE_NAME}=", response.headers["set-cookie"])

    async def test_catalog_plugin_installs_are_logged(self):
        kind = self.server._in_container_install_kind
        self.assertEqual(kind("POST", "/api/messaging/catalog/feishu/install"), "plugin-install")
        self.assertEqual(kind("POST", "/api/dashboard/agent-plugins/install"), "plugin-install")
        self.assertIsNone(kind("GET", "/api/messaging/catalog/feishu/install"))


class RestoreRerunTests(ConfigSafetyFixture, unittest.IsolatedAsyncioTestCase):
    """v1.0.x `hermes import` asks for a second run when a memory provider arrived with the archive."""

    def setUp(self):
        super().setUp()
        self.server.guard = lambda _: None
        self.server._verified_root_gateway_pid = Mock(return_value=None)
        self.server.gw.stop = AsyncMock()
        self.server.dash.stop = AsyncMock()
        self.server.dash.start = AsyncMock()
        self.server.gw.start = AsyncMock()
        self.server._prepare_hermes = AsyncMock(return_value=False)
        self.imports = []

    async def _restore(self, *import_results, snapshot_results=None):
        """snapshot_results: per `hermes backup` call, an (rc, output) to return
        instead of writing a good archive, or None for a good one."""
        import io
        import zipfile
        from starlette.datastructures import UploadFile
        incoming = io.BytesIO()
        with zipfile.ZipFile(incoming, "w") as zf:
            zf.writestr("config.yaml", "_config_version: 54\n")
        upload = UploadFile(filename="backup.zip", file=io.BytesIO(incoming.getvalue()))
        results = list(import_results)
        snapshots = list(snapshot_results or [])
        self.snapshot_attempts = 0

        class Restore:
            async def form(self):
                return {"file": upload}

        async def cli(*args, **kwargs):
            if args[0] == "backup":
                self.snapshot_attempts += 1
                canned = snapshots.pop(0) if snapshots else None
                if canned is not None:
                    return canned
                with zipfile.ZipFile(args[2], "w") as zf:
                    zf.writestr("config.yaml", "_config_version: 58\n")
                return 0, "ok"
            if args[0] == "import":
                self.imports.append(args)
                return results.pop(0)
            return 0, ""

        self.server._run_hermes_cli = cli
        response = await self.server.api_backup_restore(Restore())
        if self.server._preparation_task is not None:
            await self.server._preparation_task
        return response

    async def test_second_run_restores_memory_provider_files(self):
        rerun = self.server.IMPORT_RERUN_LINE
        response = await self._restore((1, f"Import incomplete: 2 file(s) ...\n{rerun}"), (0, "Done."))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(self.imports), 2)
        self.assertNotIn("warning", json.loads(response.body))

    async def test_only_external_files_left_out_does_not_keep_hermes_off(self):
        rerun = self.server.IMPORT_RERUN_LINE
        response = await self._restore((1, rerun), (1, rerun))
        self.assertEqual(response.status_code, 200)
        self.assertIn("memory provider", json.loads(response.body)["warning"])
        self.assertFalse(self.server.preparation.get("requires_restore"))

    async def test_an_incomplete_safety_snapshot_is_retried_once(self):
        # The snapshot runs while the bot is live; a file rewritten mid-copy
        # makes it "incomplete" once. Nothing is touched yet, so retry.
        response = await self._restore((0, "Done."), snapshot_results=[(1, "Backup incomplete"), None])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(self.imports), 1)
        self.assertEqual(self.snapshot_attempts, 2)

    async def test_other_failures_still_ask_for_the_safety_snapshot(self):
        response = await self._restore((1, "Import incomplete: 3 file(s) were not restored. Fix the cause and re-run the import."))
        self.assertEqual(response.status_code, 500)
        self.assertEqual(len(self.imports), 1)
        self.assertTrue(self.server.preparation["requires_restore"])


class RevokeAndBannerTests(ConfigSafetyFixture, unittest.TestCase):
    def test_discord_allowlist_spellings_make_a_revoke_advisory(self):
        with patch.dict("os.environ", {"DISCORD_ALLOWED_USERS": "<@123>"}):
            blockers, advisories = self.server._pairing_revoke_grants("discord", "123")
        self.assertEqual(blockers, [])
        self.assertIn("DISCORD_ALLOWED_USERS", advisories)
        with patch.dict("os.environ", {"DISCORD_ALLOWED_USERS": "123"}):
            blockers, _ = self.server._pairing_revoke_grants("discord", "123")
        self.assertIn("DISCORD_ALLOWED_USERS", blockers)

    def test_every_start_prints_backup_advice_in_the_deploy_logs(self):
        script = (ROOT / "start.sh").read_text(encoding="utf-8")
        self.assertLess(script.index("Before upgrading to a newer release, download a backup"),
                        script.index("mkdir -p /data/.hermes/cron"))
        self.assertIn("redeploy your previous release and restore the backup there", script)


class IgnoredConfigTests(ConfigSafetyFixture, unittest.TestCase):
    def test_ignore_user_config_switch_never_reaches_hermes(self):
        self.assertIn("HERMES_IGNORE_USER_CONFIG", self.server.ENV_FILE_FORBIDDEN_KEYS)
        with patch.dict("os.environ", {"HERMES_IGNORE_USER_CONFIG": "1", "HERMES_SAFE_MODE": "1"}):
            env = self.server.build_hermes_env()
        self.assertNotIn("HERMES_IGNORE_USER_CONFIG", env)
        self.assertEqual(env["HERMES_SAFE_MODE"], "1")  # plugins/MCP-only debugging stays allowed

    def test_exit_78_message_names_the_new_v1_causes(self):
        import asyncio

        class Stdout:
            def __aiter__(self):
                return self

            async def __anext__(self):
                raise StopAsyncIteration

        class Proc:  # weak-referenceable, like asyncio's Process (Gateway._planned_stops)
            pid, returncode, stdout = 1234, 78, Stdout()

            async def wait(self):
                return 78
        gw = self.server.gw
        gw.proc = Proc()
        asyncio.run(gw._drain(gw.proc))
        message = gw.logs[-1]
        self.assertEqual(gw.state, "crashed")
        for cause in ("gateway.api_port", "dashboard sign-in setting", "hermes pm repair"):
            self.assertIn(cause, message)


if __name__ == "__main__":
    unittest.main()
