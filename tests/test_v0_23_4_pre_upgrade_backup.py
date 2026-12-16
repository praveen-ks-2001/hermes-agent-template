"""The automatic pre-upgrade backup must be exactly what `hermes backup` would produce.

Runs inside the release image so the selection can be compared with hermes' own walk.
"""
from __future__ import annotations

import importlib.util
import json
import os
import time
import re
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch
import zipfile

from server_fixture import ServerFixture

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "template_helpers" / "pre_upgrade_backup.py"
SPEC = importlib.util.spec_from_file_location("pre_upgrade_backup_under_test", SCRIPT)
backup = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(backup)


def build_volume(home: Path) -> None:
    """A used volume, including everything hermes deliberately leaves out of a backup."""
    files = {
        "config.yaml": "_config_version: 50\nmodel:\n  default: m\n",
        ".env": "OPENROUTER_API_KEY=sk-or-test\n",
        "auth.json": "{}",
        "SOUL.md": "soul",
        "memories/MEMORY.md": "remember",
        "skills/research/x/SKILL.md": "skill",
        "skills/research/x/models/weights.txt": "user data in a skill",
        "skills/a/hermes-agent/keep.txt": "nested hermes-agent is user data",
        "platforms/pairing/telegram-approved.json": "{}",
        "cron/jobs.json": "[]",
        "cache/images/photo.png": "img",
        "cache/scratch/tmp.txt": "scratch",
        "cache/bws_cache.json": "secret",
        "bws_cache.json": "secret at root",
        "runtime/provider-plugins/123/plugin.py": "snapshot",
        "platforms/whatsapp/bridge.log": "log",
        "profiles/work/config.yaml": "_config_version: 50\n",
        "profiles/work/installs/x/y.txt": "runtime",
        "profiles/work/cache/audio/a.ogg": "audio",
        "installs/key/facts.json": "{}",
        "tools/python/bin/x": "tool",
        "models/m.gguf": "weights",
        "node_modules/x/index.js": "js",
        "plugins/p/.venv/lib/site.py": "venv",
        "backups/old.zip": "old backup",
        "state-snapshots/s/state.db": "snap",
        "checkpoints/c.json": "{}",
        "browser_profiles/Cookies": "cookies",
        "hermes-agent/README.md": "checkout",
        "__pycache__/x.pyc": "pyc",
        "gateway.pid": "{}",
        ".backup.lock": "",
        "state.db-wal": "wal",
        "state.db.pre-update-emergency-1.bak": "bak",
        # v1.0.x exclusions (hermes_cli/backup.py + home_data_layout.py); without
        # them here the parity check would pass without exercising the new rules.
        "proxy_token": "proxy caller token",
        ".proxy_token.123.tmp": "staged token",
        "profiles/work/proxy_token": "profile token",
        "portal-recovery/r.json": "{}",
        "lost+found/x": "fsck",
        "profiles/.work2.staging-abc/config.yaml": "unpublished profile",
        "state.db.replaced-1": "what the update guard overwrote",
        "skills/x/proxy_token": "same name deeper is user data",
        "skills/x/portal-recovery/keep.txt": "user data",
    }
    for rel, text in files.items():
        path = home / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    for rel in ("state.db", "kanban.db", "profiles/work/state.db"):
        db = sqlite3.connect(home / rel)
        db.execute("CREATE TABLE t (v TEXT)")
        db.execute("INSERT INTO t VALUES ('row')")
        db.commit()
        db.close()
    (home / "link-out").symlink_to("/etc/hostname")


class SelectionParityTests(unittest.TestCase):
    def test_selection_is_exactly_what_hermes_backup_archives(self):
        from hermes_cli.backup import _iter_backup_files
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / ".hermes"
            home.mkdir()
            build_volume(home)
            ours = {arc for _path, arc, _size in backup.select_files(home)[0]}
            theirs = {rel.as_posix() for _path, rel in _iter_backup_files(home, Path(tmp) / "out.zip")}
            self.assertEqual(ours, theirs)
            for kept in ("state.db", "config.yaml", ".env", "auth.json", "skills/research/x/models/weights.txt",
                         "skills/a/hermes-agent/keep.txt", "cache/images/photo.png", "profiles/work/state.db",
                         "skills/x/proxy_token", "skills/x/portal-recovery/keep.txt"):
                self.assertIn(kept, ours)
            for left_out in ("proxy_token", "profiles/work/proxy_token", "portal-recovery/r.json",
                             "profiles/.work2.staging-abc/config.yaml", "state.db.replaced-1"):
                self.assertNotIn(left_out, ours)

    def test_backup_staging_dirs_are_never_archived(self):
        # Hermes prunes its own staging dirs by a lease check; we skip the name
        # outright (they never hold user data), which can only archive less.
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            stage = home / (".hermes-backup-stage-" + "a" * 32)
            stage.mkdir()
            (stage / "archive.partial").write_text("x")
            (home / "config.yaml").write_text("_config_version: 50\n")
            self.assertEqual([arc for _p, arc, _s in backup.select_files(home)[0]], ["config.yaml"])


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / ".hermes"
        self.home.mkdir()
        build_volume(self.home)

    def tearDown(self):
        self.tmp.cleanup()

    def run_script(self, target="v0.23.4"):
        # Exactly how server.py runs it: isolated, no site-packages, no hermes.
        return subprocess.run([sys.executable, "-I", "-S", str(SCRIPT), "--home", str(self.home), "--target", target],
                              capture_output=True, text=True, timeout=120)

    def test_archive_is_valid_for_hermes_import_and_keeps_uncheckpointed_wal_rows(self):
        live = sqlite3.connect(self.home / "state.db")
        live.execute("PRAGMA journal_mode=WAL")
        live.execute("PRAGMA wal_autocheckpoint=0")
        live.execute("INSERT INTO t VALUES ('only-in-wal')")
        live.commit()  # left open: the row exists only in state.db-wal
        try:
            result = self.run_script()
        finally:
            live.close()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        record = backup.read_record(self.home)
        self.assertEqual(record["status"], "created", record)
        archive = self.home / "backups" / record["file"]
        from hermes_cli.backup import _find_corrupt_members, _validate_backup_zip
        with zipfile.ZipFile(archive) as zf:
            self.assertEqual(_validate_backup_zip(zf), (True, ""))
            self.assertEqual(_find_corrupt_members(zf, zf.namelist()), [])
            self.assertNotIn("state.db-wal", zf.namelist())
            copy = Path(self.tmp.name) / "restored.db"
            copy.write_bytes(zf.read("state.db"))
        db = sqlite3.connect(copy)
        try:
            self.assertIn(("only-in-wal",), db.execute("SELECT v FROM t").fetchall())
        finally:
            db.close()

    def test_alias_lets_older_setup_list_it_and_earlier_backups_are_kept(self):
        backups = self.home / "backups"
        records = []
        for previous, target in ((None, "v0.23.4"), ("v0.23.4", "v1.0.3"), ("v1.0.3", "v1.1.0")):
            if previous:
                (backups / backup.MARKER_NAME).write_text(previous + "\n")
                time.sleep(1.1)  # archive names and mtimes are per second
            self.assertEqual(self.run_script(target).returncode, 0)
            records.append(backup.read_record(self.home))
        # Rolling back restores an earlier one, so none of three is removed.
        for record in records:
            self.assertTrue((backups / record["file"]).exists())
            self.assertTrue((backups / record["alias"]).exists())
        second = records[-1]
        alias, archive = backups / second["alias"], backups / second["file"]
        self.assertTrue(backup.ALIAS_RE.match(alias.name))
        self.assertEqual(os.stat(alias).st_ino, os.stat(archive).st_ino)  # no second copy on disk
        self.assertEqual(second["from"], "v1.0.3")
        self.assertTrue(archive.name.startswith("upgrade-backup-"))

    def test_only_the_ten_newest_automatic_backups_are_kept(self):
        backups = self.home / "backups"
        backups.mkdir(parents=True, exist_ok=True)
        made = []
        for i in range(12):  # 0 is the oldest; both naming schemes count
            prefix = "pre-upgrade" if i < 2 else "upgrade-backup"
            archive = backups / f"{prefix}-202612{i + 1:02d}T000000Z-to-v1.{i}.0.zip"
            archive.write_bytes(b"zip")
            alias = backups / f"pre-restore-{1000 + i}-{i:08x}.zip"
            os.link(archive, alias)
            os.utime(archive, (1_000_000 + i, 1_000_000 + i))
            made.append((archive, alias))
        backup._remove_older_archives(backups, made[-1][0])
        self.assertEqual(backup.ARCHIVES_KEPT, 3)   # every kind of backup keeps its newest three (v1.0.3/2)
        for archive, alias in made[:9]:
            self.assertFalse(archive.exists())
            self.assertFalse(alias.exists())
        for archive, alias in made[9:]:
            self.assertTrue(archive.exists())
            self.assertTrue(alias.exists())

    def test_v0_23_4_rollback_cleanup_cannot_delete_this_backup(self):
        # Rolling back runs v0.23.4's own copy of this step, whose cleanup is
        # (verbatim, template_helpers/pre_upgrade_backup.py at 99183d4):
        old_glob = "pre-upgrade-*.zip"
        old_re = re.compile(r"pre-upgrade-\d{8}T\d{6}Z-to-[A-Za-z0-9._-]+\.zip\Z")
        self.assertEqual(self.run_script("v1.0.3").returncode, 0)
        record = backup.read_record(self.home)
        backups = self.home / "backups"
        self.assertEqual(list(backups.glob(old_glob)), [])
        self.assertIsNone(old_re.match(record["file"]))
        self.assertTrue(backup.ARCHIVE_RE.match("pre-upgrade-20261128T000000Z-to-v0.23.4.zip"))  # still managed here

    def test_nothing_is_taken_twice_or_on_a_fresh_volume(self):
        self.assertEqual(self.run_script().returncode, 0)
        first = backup.read_record(self.home)
        self.assertEqual(self.run_script().returncode, 0)  # e.g. preparation failed and the container restarted
        self.assertEqual(backup.read_record(self.home)["file"], first["file"])
        with tempfile.TemporaryDirectory() as tmp:
            fresh = Path(tmp) / ".hermes"
            (fresh / "platforms" / "pairing").mkdir(parents=True)
            needed, reason, _ = backup.decide(fresh, "v0.23.4")
            self.assertFalse(needed, reason)
        backup.mark_prepared(self.home, "v0.25.0")
        self.assertFalse(backup.decide(self.home, "v0.25.0")[0])

    def test_low_disk_skips_with_a_record_instead_of_failing_the_boot(self):
        usage = type("usage", (), {"free": 1024})()
        with patch.object(backup.shutil, "disk_usage", return_value=usage):
            backup.run(self.home, "v0.23.4")
        record = backup.read_record(self.home)
        self.assertEqual(record["status"], "skipped")
        self.assertFalse([p for g in backup.ARCHIVE_GLOBS for p in (self.home / "backups").glob(g)])
        self.assertFalse(list((self.home / "backups").glob(".pre-upgrade-*")))


class ServerIntegrationTests(ServerFixture, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.server.guard = lambda _request: None
        self.server.HERMES_VERSION = "v0.23.4"
        self.server.DATA_RELEASE = "v0.23.4-d2"
        build_volume(self.home)

    async def test_backup_runs_before_preparation_and_the_release_is_recorded_after(self):
        order = []
        real = self.server._run_pre_upgrade_backup

        async def backup_step():
            order.append("backup")
            await real()

        async def prepare(mode):
            order.append(f"prepare:{mode}")
            self.assertTrue(list((self.home / "backups").glob("upgrade-backup-*.zip")))
            return True

        self.server._run_pre_upgrade_backup = backup_step
        self.server._prepare_hermes = prepare
        self.server.gw.start = AsyncMock(return_value=True)
        await self.server._initialize_hermes()
        self.assertEqual(order, ["backup", "prepare:startup"])
        self.assertEqual(backup.read_marker(self.home), "v0.23.4-d2")

    async def test_env_file_is_cleaned_before_preparation_runs_hermes_code(self):
        (self.home / ".env").write_text("OPENROUTER_API_KEY=k\nHERMES_CONFIG_BACKEND=remote\n")
        seen = []

        async def prepare(mode):
            seen.append((self.home / ".env").read_text())
            return True

        self.server._run_pre_upgrade_backup = AsyncMock()
        self.server._prepare_hermes = prepare
        self.server.gw.start = AsyncMock(return_value=True)
        await self.server._initialize_hermes()
        self.assertNotIn("HERMES_CONFIG_BACKEND", seen[0])
        self.assertIn("OPENROUTER_API_KEY=k", seen[0])

    async def test_setup_lists_the_backup_once_and_serves_it(self):
        await self.server._run_pre_upgrade_backup()
        snapshots = json.loads((await self.server.api_backup_snapshots(object())).body)["snapshots"]
        self.assertEqual(snapshots, [])  # the alias is for older releases' Setup only
        info = json.loads((await self.server.api_backup_pre_upgrade(object())).body)["backup"]
        self.assertTrue(info["available"])
        self.assertEqual(info["to"], "v0.23.4")  # shown as the Hermes version users know
        response = await self.server.api_backup_pre_upgrade_download(object())
        self.assertEqual(Path(response.path).name, info["name"])
        record = backup.read_record(self.home)
        self.assertTrue(self.server.SNAPSHOT_NAME_RE.match(record["alias"]))


class DataReleaseTests(unittest.TestCase):
    """A template-only release that changes how data is used takes its own backup (v1.0.3/2)."""

    def test_data_version_bump_backs_up_once_and_rollbacks_too(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / ".hermes"
            build_volume(home)
            backup.mark_prepared(home, "v1.0.3")                    # prepared by release/v1.0.3/1
            self.assertTrue(backup.decide(home, "v1.0.3-d2")[0])    # /2 changes how data is used
            backup.run(home, "v1.0.3-d2")
            backup.mark_prepared(home, "v1.0.3-d2")
            self.assertFalse(backup.decide(home, "v1.0.3-d2")[0])   # a redeploy of /2: no second backup
            self.assertTrue(backup.decide(home, "v1.0.3")[0])       # going back to /1 protects /2's data
            self.assertTrue(backup.ARCHIVE_RE.match(next((home / "backups").glob("upgrade-backup-*.zip")).name))

    def test_server_keys_the_backup_on_the_data_release(self):
        from server_fixture import ServerFixture

        class Probe(ServerFixture, unittest.TestCase):
            def runTest(self):
                pass
        probe = Probe()
        probe.setUp()
        try:
            server = probe.server
            self.assertEqual(server.DATA_RELEASE, f"{server.HERMES_VERSION}-d{server.TEMPLATE_DATA_VERSION}")
            self.assertGreaterEqual(server.TEMPLATE_DATA_VERSION, 2)
            self.assertEqual(server._display_release("v1.0.3-d2"), "v1.0.3")
            self.assertEqual(server._display_release("v2026.9.24"), "v2026.9.24")
        finally:
            probe.tearDown()


if __name__ == "__main__":
    unittest.main(verbosity=2)
