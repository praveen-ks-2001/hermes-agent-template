"""The template's own touches on Hermes' settings since v1.0.3/2.

Hermes' own UI owns providers, models and connections; /setup only shows them.
What is left for the template: seed its container defaults once, keep the browser
toolset off until a remote browser exists, strip the keys it owns from .env without
rewriting the rest, and a Reset that sets settings aside instead of deleting them.
"""

from __future__ import annotations

import importlib.util
import os
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import hermes_yaml as yaml

from server_fixture import ServerFixture


class SettingsFixture(ServerFixture):
    def setUp(self):
        super().setUp()
        self.repo = Path(self.tmp.name) / "repo"
        self.repo.mkdir()
        (self.repo / "cli-config.yaml.example").write_text("# Hermes example\nmodel:\n  default: ''\n", encoding="utf-8")
        os.environ["HERMES_REPO_ROOT"] = str(self.repo)

    def config(self) -> dict:
        return yaml.safe_load((self.home / "config.yaml").read_text(encoding="utf-8"))


class TemplateConfigTests(SettingsFixture, unittest.TestCase):
    def test_refuses_a_malformed_config_without_writing(self):
        path = self.home / "config.yaml"
        original = "# keep this file for repair\nmodel: [unterminated\n"
        path.write_text(original, encoding="utf-8")
        writer = Mock(side_effect=AssertionError("writer must not run"))
        self.server._write_config_atomic = writer

        with self.assertRaisesRegex(ValueError, "invalid YAML"):
            self.server.apply_template_config()

        self.assertEqual(path.read_text(encoding="utf-8"), original)
        writer.assert_not_called()

    def test_terminal_defaults_are_seeded_once_then_left_to_the_user(self):
        (self.home / "config.yaml").write_text("terminal:\n  backend: local\n  cwd: .\n", encoding="utf-8")

        self.server.apply_template_config()
        seeded = self.config()
        self.assertEqual(seeded["terminal"], {"backend": "local", "cwd": "/tmp", "timeout": 60})
        self.assertEqual(seeded["data_dir"], str(self.home))
        self.assertEqual(seeded[self.server.TEMPLATE_DEFAULTS_KEY], 1)

        # The user changes them in Hermes; the next gateway start must not revert it.
        seeded["terminal"].update(cwd="/data/work", timeout=300)
        (self.home / "config.yaml").write_text(yaml.safe_dump(seeded), encoding="utf-8")
        self.server.apply_template_config()
        self.assertEqual(self.config()["terminal"]["cwd"], "/data/work")
        self.assertEqual(self.config()["terminal"]["timeout"], 300)

    def test_never_touches_model_providers_or_hermes_written_endpoints(self):
        settings = {
            "model": {"default": "anthropic/claude-sonnet-4.5", "provider": "openrouter"},
            "custom_providers": [{"name": "webapp-endpoint", "base_url": "http://10.0.0.5:8000/v1"}],
            "providers": {"my-router": {"api": "https://router.example/v1", "key_env": "MY_ROUTER_KEY"}},
        }
        (self.home / "config.yaml").write_text(yaml.safe_dump(settings), encoding="utf-8")

        self.server.apply_template_config()

        saved = self.config()
        for key, value in settings.items():
            self.assertEqual(saved[key], value)

    def test_browser_toolset_stays_off_until_a_remote_browser_exists(self):
        (self.home / "config.yaml").write_text("{}\n", encoding="utf-8")
        self.server.apply_template_config()
        self.assertIn("browser", self.config()["agent"]["disabled_toolsets"])

        (self.home / ".env").write_text("BROWSERBASE_API_KEY=bb-key\n", encoding="utf-8")
        self.server.apply_template_config()
        self.assertNotIn("browser", self.config()["agent"]["disabled_toolsets"])

    @unittest.skipUnless(importlib.util.find_spec("hermes_cli") is not None, "requires the built Hermes image")
    def test_real_hermes_writer_preserves_comments(self):
        self.server._write_config_atomic = self.real_writer
        path = self.home / "config.yaml"
        path.write_text("# keep this operator note\nmodel:\n  default: old # keep model note\nmcp_servers: {}\n",
                        encoding="utf-8")

        self.server.apply_template_config()

        saved = path.read_text(encoding="utf-8")
        self.assertIn("# keep this operator note", saved)
        self.assertIn("# keep model note", saved)
        self.assertEqual(yaml.safe_load(saved)["model"]["default"], "old")


class EnvSanitizeTests(SettingsFixture, unittest.TestCase):
    def test_only_forbidden_lines_go_and_every_other_line_stays_byte_for_byte(self):
        kept = ('# my notes\n'
                'OPENROUTER_API_KEY="sk-or-abc #not-a-comment"\n'
                "PASSWORD_WITH_SPACE='a b c'\n"
                'export TELEGRAM_BOT_TOKEN=123:abc\n')
        (self.home / ".env").write_text(
            kept[:11] + "HERMES_DASHBOARD_BASIC_AUTH_PASSWORD=evil\n" + kept[11:]
            + "export HERMES_CONFIG_BACKEND=remote\n", encoding="utf-8")

        self.server._sanitize_env_file()

        self.assertEqual((self.home / ".env").read_text(encoding="utf-8"), kept)

    def test_a_clean_file_is_not_rewritten(self):
        env = self.home / ".env"
        env.write_text("OPENROUTER_API_KEY=x\n", encoding="utf-8")
        before = env.stat().st_mtime_ns
        self.server._sanitize_env_file()
        self.assertEqual(env.stat().st_mtime_ns, before)


class ResetTests(SettingsFixture, unittest.IsolatedAsyncioTestCase):
    async def test_reset_sets_settings_aside_and_starts_hermes_from_its_defaults(self):
        (self.home / "config.yaml").write_text("model: [unterminated\n", encoding="utf-8")
        (self.home / ".env").write_text("OPENROUTER_API_KEY=old\n", encoding="utf-8")
        (self.home / "auth.json").write_text('{"providers": {}}', encoding="utf-8")
        (self.home / "state.db").write_bytes(b"chats")
        self.server.guard = lambda _: None
        self.server._gateway_maintenance_check = AsyncMock(return_value=(None, None))
        self.server._stop_gateway_for_maintenance = AsyncMock()
        self.server.gw.start = AsyncMock(return_value=True)

        response = await self.server.api_config_reset(object())

        self.assertEqual(response.status_code, 200)
        aside = [p for p in (self.home / "backups").iterdir() if p.name.startswith("settings-before-reset-")]
        self.assertEqual(len(aside), 1)
        self.assertEqual((aside[0] / ".env").read_text(encoding="utf-8"), "OPENROUTER_API_KEY=old\n")
        self.assertEqual((aside[0] / "config.yaml").read_text(encoding="utf-8"), "model: [unterminated\n")
        self.assertTrue((aside[0] / "auth.json").exists())
        self.assertFalse((self.home / "auth.json").exists())
        self.assertEqual((self.home / "config.yaml").read_text(encoding="utf-8"),
                         (self.repo / "cli-config.yaml.example").read_text(encoding="utf-8"))
        self.assertEqual((self.home / ".env").read_text(encoding="utf-8"), "")
        self.assertEqual((self.home / "state.db").read_bytes(), b"chats")
        self.server._stop_gateway_for_maintenance.assert_awaited_once()
        self.server.gw.start.assert_awaited_once()

    async def test_reset_waits_for_a_backup_or_restore(self):
        (self.home / ".env").write_text("OPENROUTER_API_KEY=old\n", encoding="utf-8")
        self.server.guard = lambda _: None
        self.server.gw.stop = AsyncMock()
        async with self.server.backup_lock:
            response = await self.server.api_config_reset(object())
        self.assertEqual(response.status_code, 409)
        self.assertEqual((self.home / ".env").read_text(encoding="utf-8"), "OPENROUTER_API_KEY=old\n")
        self.server.gw.stop.assert_not_awaited()

    async def test_a_failed_stop_changes_nothing(self):
        (self.home / ".env").write_text("OPENROUTER_API_KEY=old\n", encoding="utf-8")
        self.server.guard = lambda _: None
        self.server._gateway_maintenance_check = AsyncMock(return_value=(None, None))
        self.server._stop_gateway_for_maintenance = AsyncMock(side_effect=RuntimeError("still draining"))
        response = await self.server.api_config_reset(object())
        self.assertEqual(response.status_code, 503)
        self.assertEqual((self.home / ".env").read_text(encoding="utf-8"), "OPENROUTER_API_KEY=old\n")


if __name__ == "__main__":
    unittest.main()
