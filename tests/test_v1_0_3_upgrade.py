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
from unittest.mock import patch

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


if __name__ == "__main__":
    unittest.main()
