"""Shared test fixture: a fresh server.py module per test, on a throwaway HERMES_HOME.

Each test loads server.py under a unique module name so module state (the
gateway supervisor, locks, caches) never leaks between tests.
"""

from __future__ import annotations

import importlib.util
import os
import tempfile
import uuid
from pathlib import Path
from unittest.mock import patch

import hermes_yaml as yaml


ROOT = Path(__file__).resolve().parents[1]


class ServerFixture:
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="hermes-template-test-")
        self.home = Path(self.tmp.name) / ".hermes"
        self.home.mkdir()
        self.environ = patch.dict(
            os.environ,
            {"HERMES_HOME": str(self.home), "ADMIN_PASSWORD": "test-password", "HERMES_REF": "v2026.9.24"},
            clear=True,
        )
        self.environ.start()
        name = f"server_under_test_{uuid.uuid4().hex}"
        spec = importlib.util.spec_from_file_location(name, ROOT / "server.py")
        assert spec and spec.loader
        self.server = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.server)
        self.real_writer = self.server._write_config_atomic
        if importlib.util.find_spec("hermes_cli") is None:
            # The merge/error tests run from the checkout without Hermes; the
            # image-only tests exercise the real upstream writer.
            self.server._write_config_atomic = lambda path, data: path.write_text(
                yaml.safe_dump(data, sort_keys=False), encoding="utf-8"
            )

    def tearDown(self):
        self.environ.stop()
        self.tmp.cleanup()
