"""Prepare the template image using the pinned release's own PM/build APIs."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tomllib


PAYLOAD = Path("/opt/hermes")
SOURCE = PAYLOAD / "repo"
ENVIRONMENT = PAYLOAD / "venv"
WRAPPER = PAYLOAD / "wrapper-venv"
# v0.23.4's official image bakes fal and documents too. Without fal the first
# FAL image request builds a PM generation on /data (~90 s); without documents
# the bundled microsoft-office skill installs python-docx/pptx/openpyxl on first
# use, because it checks the main interpreter before installing. v1.0.x split
# Matrix into `matrix` (mautrix) and a new `matrix-e2ee` (python-olm, built from
# vendored libolm with the cmake/g++ installed above). Hermes' official image
# bakes both; without them enabling Matrix in Setup builds a PM generation on /data.
EXTRAS = ("all", "messaging", "tts-premium", "bedrock", "anthropic", "edge-tts", "vision",
          "fal", "documents", "matrix", "matrix-e2ee")

TEMPLATE_IMPORTS = (
    ("agent.memory_provider", ("is_core_memory_provider",)),
    ("gateway.config", ("PlatformConfig",)),
    ("gateway.config_loader", ("merge_platform_sections",)),
    ("gateway.pairing", ("_dir_lock_holder", "_matching_ids", "_user_ids_match")),
    ("gateway.run_sessions_only", ("running_gateway_is_sessions_only",)),
    ("gateway.status", ("get_running_pid", "get_running_pid_identity_strict")),
    ("hermes_cli", ("left_core_migration", "memory_provider_migration")),
    # List the functions prepare_hermes CALLS, not only their module: v1.0.x
    # removed memory_provider_migration.configured_provider while this check
    # still passed on the module name alone.
    ("hermes_cli.memory_provider_migration", ("_plugin_choice", "provider_present", "recover_at_startup")),
    ("hermes_cli.default_plugins", ("ensure_defaults",)),
    ("hermes_cli.left_core_migration", ("LEFT_CORE", "defer_startup_notice", "feature_in_use", "plugin_present",
                                        "recover_at_startup")),
    ("hermes_cli.auth", ("_auth_store_lock", "_file_lock", "clear_provider_auth", "resolve_provider")),
    ("hermes_cli.auth_codex", ("_codex_access_token_is_expiring",)),
    ("hermes_cli.backup", ("_EXCLUDED_DIRS", "_in_excluded_root_dir", "_should_exclude", "run_backup")),
    ("hermes_cli.backup_staging", ("is_backup_staging",)),
    ("hermes_cli.config", ("atomic_config_replace",)),
    # v1.0.x: load_env_file's home (agent.secret_scope only re-exports it for old updaters).
    ("hermes_cli.profile_env", ("load_env_file",)),
    ("hermes_cli.profiles_run_elsewhere", ("run_elsewhere_for_home",)),
    ("hermes_cli.runtime_state", ("collect_generations", "recover_publication", "runtime_lock")),
    ("hermes_constants", ("is_launch_only_env_key", "profile_name_for_home")),
    ("plugins.memory", ("find_provider_dir",)),
    ("pm.client", ("sync_venv",)),
    ("pm.environments", ("install_state_dir",)),
    ("pm.install", ("venv_is_current",)),
    ("pm.paths", ("repo_root",)),
    ("pm.recovery", ("refresh_dependencies",)),
    ("pm.runtime", ("collect_runtime_generations",)),
    # v1.0.x moved tools/environments/ to terminal_backends/; the old path is a
    # generated shim kept only while supported old updaters still reach it.
    ("terminal_backends.local", ("served_profile_child_env",)),
    ("tools.skills_sync", ("sync_skills",)),
)


def run(*args: str | Path, **kwargs) -> None:
    subprocess.run([str(arg) for arg in args], **{"cwd": SOURCE, "check": True, **kwargs})


def tools() -> None:
    from pm import ensure, env_for, installed_package, stage_manager_runtime
    from scripts.bundles.payload import seal_pm_runtime
    from scripts.releases.distance import NoReleaseTag, dev_version
    from scripts.write_install_stamp import write_stamp

    for name in ("python", "uv", "npm", "ffmpeg", "ripgrep"):
        ensure(name, explicit=True)
    for command, package in (("python3", "python"), ("node", "node"), ("npm", "npm"),
                             ("ffmpeg", "ffmpeg"), ("rg", "ripgrep")):
        Path("/usr/local/bin", command).symlink_to(installed_package(package).binary)
    npx = shutil.which("npx", path=env_for("npm", base_env={})["PATH"])
    if npx is None:
        raise RuntimeError("Pinned npm does not provide npx")
    Path("/usr/local/bin/npx").symlink_to(npx)
    Path("/usr/local/bin/ffprobe").symlink_to(installed_package("ffmpeg").binary.with_name("ffprobe"))
    python = installed_package("python").binary.resolve()
    stage_manager_runtime(python=python, destination=PAYLOAD / "pm-runtime",
                          project=SOURCE / "pm", cache=PAYLOAD / "uv-cache")
    seal_pm_runtime(PAYLOAD, python)
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=SOURCE, text=True).strip()
    # pyproject intentionally declares 0.0.0. Match the official Docker workflow:
    # resolve the release identity from Git, then persist it before removing Git.
    try:
        display = dev_version(SOURCE)
    except NoReleaseTag:
        display = None
    base = display.partition("+")[0] if display else None
    distance = int(display.partition("+")[2].partition(".")[0]) if display and "+" in display else 0
    stamp = write_stamp(SOURCE / "install-stamp.json", commit=commit, dirty=False,
                        base_version=base, display_version=display, distance=distance, source="docker",
                        distribution="docker", update_mechanism="external",
                        runtime_dir=str(PAYLOAD / "tools"))
    stamp["pmRuntime"] = str(PAYLOAD / "pm-runtime")
    (SOURCE / "install-stamp.json").write_text(json.dumps(stamp, indent=2) + "\n")
    (SOURCE / ".install_method").write_text("docker\n")
    marker = Path("/etc/hermes/image-provenance.json")
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps({"schema": 1, "deployment_kind": "image", "manager": "docker",
                                  "image": "hermes-agent-template", "version": base,
                                  "revision": commit}, sort_keys=True) + "\n")
    marker.chmod(0o444)


def dependencies() -> None:
    run(sys.executable, "-m", "pm.build_env", "--source", SOURCE, "--python", sys.executable,
        "--cache", PAYLOAD / "uv-cache", "--out", ENVIRONMENT,
        "--no-install-project", "--sealed", "--record-selection",
        *(arg for extra in EXTRAS for arg in ("--extra", extra)))
    # The parent owns a fixed image environment. It never activates a writable PM
    # generation; its explicit .pth reuses only the immutable, frozen base graph.
    run(sys.executable, "-m", "venv", "--without-pip", WRAPPER)
    site = next(ENVIRONMENT.glob("lib/python*/site-packages"))
    wrapper_site = next(WRAPPER.glob("lib/python*/site-packages"))
    (wrapper_site / "hermes-template.pth").write_text(f"{site}\n{SOURCE}\n")
    run(WRAPPER / "bin/python", "-I", "-c", """
from importlib.metadata import version
from pathlib import Path
from packaging.requirements import Requirement
for line in Path('/app/requirements.txt').read_text().splitlines():
    if not line.strip() or line.lstrip().startswith('#'):
        continue
    requirement = Requirement(line)
    if requirement.marker is None or requirement.marker.evaluate():
        assert version(requirement.name) in requirement.specifier, requirement
import httpx, jinja2, multipart, starlette, uvicorn, websockets, hermes_yaml
from hermes_cli.config import atomic_config_replace
""")


def frontends() -> None:
    from pm import ensure, installed_package
    from pm.packages import pnpm_env

    run(ENVIRONMENT / "bin/python", "-I", SOURCE / "scripts/generate_icons.py",
        "--source", SOURCE, "--out", "/tmp/hermes-icons")
    # v0.23.4 moved the workspaces from npm to pnpm: node-deps.mjs refuses with
    # "pnpm is required on PATH". Like the official image, pnpm is a build-only
    # tool here; its store goes under /root/.hermes/cache/pnpm (pnpm_env), which
    # the Dockerfile removes with the rest of the build caches.
    ensure("pnpm", explicit=True)
    pnpm_dir = installed_package("pnpm").binary.parent
    env = pnpm_env({**os.environ, "PATH": f"{pnpm_dir}{os.pathsep}{os.environ['PATH']}"})
    run("node", "scripts/build/node-deps.mjs", "--source", SOURCE,
        "--workspace", "ui-tui", "--workspace", "web", env=env)
    run("node", "scripts/build/tui.mjs", "--source", SOURCE, "--out", "/tmp/hermes-products/tui", env=env)
    run("node", "scripts/build/web.mjs", "--source", SOURCE,
        "--icons", "/tmp/hermes-icons", "--out", "/tmp/hermes-products/web", env=env)
    shutil.copytree("/tmp/hermes-products/tui", PAYLOAD / "ui-tui")
    shutil.copytree("/tmp/hermes-products/web", SOURCE / "hermes_cli/web_dist", dirs_exist_ok=True)
    # The Webapp (Hermes Desktop in a browser, served by the gateway) replaces
    # the deprecated dashboard. Upstream's own image recipe: install the Desktop
    # workspace's dependencies, then build. Both run in a private workspace
    # under .build/, and the bundle lands in apps/desktop/dist-webapp, which
    # assemble() registers as the "webapp" product. HERMES_WEBAPP_DIST
    # (Dockerfile) then makes Hermes serve it as a packaged bundle it never
    # tries to rebuild in the container.
    run("node", "apps/desktop/scripts/build-webapp.mjs", "--deps-only", env=env)
    run("node", "apps/desktop/scripts/build-webapp.mjs", env=env)
    # WhatsApp's Node bridge: without node_modules the first pairing spends
    # minutes in `npm install`, and the adapter reinstalls on its first connect
    # after every redeploy, because the install tree is part of the image. Bake
    # it the way Hermes checks it: npm's own node_modules/.package-lock.json
    # (`hermes whatsapp`) and the adapter's package.json stamp, the first 16 hex
    # of its SHA-256 (adapter._file_content_hash; verify() compares the two).
    bridge = SOURCE / "scripts/whatsapp-bridge"
    run("npm", "ci", "--no-audit", "--no-fund", "--fetch-retries=5", cwd=bridge)
    (bridge / "node_modules/.hermes-pkg-hash").write_text(
        hashlib.sha256((bridge / "package.json").read_bytes()).hexdigest()[:16], encoding="utf-8")
    # Keep TypeScript for the native linting feature; bundler dependencies are
    # build inputs, and the compiled TUI includes its runtime JS dependencies.
    # Under pnpm, node_modules/typescript is a link into the virtual store that
    # is deleted below, so copy it dereferenced (upstream: `cp -RL`).
    typescript = Path("/tmp/hermes-typescript")
    shutil.copytree(SOURCE / "node_modules/typescript", typescript, symlinks=False)
    for name in ("node_modules", "web", "ui-tui", "apps/shared/node_modules", "apps/desktop/node_modules",
                 ".build", ".cache"):
        target = SOURCE / name
        if target.is_symlink() or target.is_file():
            target.unlink()
        elif target.exists():
            shutil.rmtree(target)
    shutil.move(typescript, SOURCE / "node_modules/typescript")
    (SOURCE / "node_modules/.bin").mkdir()
    (SOURCE / "node_modules/.bin/tsc").symlink_to("../typescript/bin/tsc")
    shutil.rmtree("/tmp/hermes-products")
    shutil.rmtree("/tmp/hermes-icons")


def assemble() -> None:
    from hermes_cli._launchers import stage_launcher
    from pm import installed_package
    from pm.store import current_target
    from scripts.build.agent import assemble as assemble_agent
    from scripts.build.inputs import AgentInputs, RESOURCE_ENV

    assemble_agent(AgentInputs(
        project=SOURCE / "pyproject.toml", code=SOURCE, repo="repo", placement="contained",
        target=current_target(), python=installed_package("python").binary.resolve(),
        site_packages=next(ENVIRONMENT.glob("lib/python*/site-packages")),
        environment=ENVIRONMENT, tools=PAYLOAD / "tools", pm_runtime=PAYLOAD / "pm-runtime",
        resources={name: SOURCE / name for name in RESOURCE_ENV},
        frontends={"tui": PAYLOAD / "ui-tui", "web": SOURCE / "hermes_cli/web_dist",
                   "webapp": SOURCE / "apps/desktop/dist-webapp"},
        stamp=SOURCE / "install-stamp.json",
    ), PAYLOAD)
    # The generic assembler's inline bootstrap is not recognized by this
    # release's live gateway identity matcher. Use the native publisher for
    # both PATH commands and installation_command()'s source-local commands.
    for directory in (PAYLOAD / "bin", SOURCE / ".hermes/bin"):
        directory.mkdir(parents=True, exist_ok=True)
        for name in ("hermes", "hermes-acp"):
            if stage_launcher(name, SOURCE, directory) is None:
                raise RuntimeError(f"Cannot publish native launcher: {directory / name}")
    # Retain the template's established code path for migration hooks/operators.
    Path("/opt/hermes-agent").symlink_to(SOURCE, target_is_directory=True)
    shutil.rmtree(SOURCE / ".git")


def verify() -> None:
    from pm import installed_package
    from pm.environments import payload_venv
    from pm.runtime import _resident_runtime

    assert payload_venv(SOURCE) == ENVIRONMENT
    python, site = _resident_runtime()
    run(python, "-I", "-S", "-c",
        f"import sys; sys.path[:0] = {[str(site), str(SOURCE)]!r}; "
        "import packaging, tomli_w, truststore; from ruamel.yaml import YAML")
    sqlite_check = """
import json, sqlite3, sys, tempfile
from pathlib import Path
assert sqlite3.sqlite_version_info >= (3, 51, 3), sqlite3.sqlite_version
if sys.argv[1]:
    assert sqlite3.sqlite_version == sys.argv[1], sqlite3.sqlite_version
with tempfile.TemporaryDirectory() as directory:
    with sqlite3.connect(Path(directory) / 'test.db') as db:
        assert db.execute('PRAGMA journal_mode=WAL').fetchone()[0] == 'wal'
        db.execute("CREATE VIRTUAL TABLE docs USING fts5(content, tokenize='trigram')")
        db.execute("INSERT INTO docs VALUES ('hermes')")
        assert db.execute("SELECT count(*) FROM docs WHERE docs MATCH 'erm'").fetchone()[0] == 1
        assert db.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
"""
    # The PM Python embeds SQLite3.53.1. It already includes the WAL-reset fix
    # (SQLite3.51.3/3.53.0); replacing the distro shared library cannot affect it.
    # Exercise Hermes' actual FTS triggers/flush probe, rather than only imports.
    # v0.23.4 moved session storage behind the persistence interface:
    # hermes_state is a deprecation shim and hermes_state_repair is gone, so
    # drive the store and its write-health probe through the public API.
    native_check = f"""
sys.path.insert(0, {str(SOURCE)!r})
from pm.environments import activate_dependencies
activate_dependencies(Path({str(SOURCE)!r}))
from persistence.conversation.messages import NewMessage
from persistence.conversation.sessions import NewSession
from persistence_assembly import open_persistence, open_store_admin, profile_scope
with tempfile.TemporaryDirectory() as directory:
    path = Path(directory) / 'state.db'
    store = open_persistence(profile_scope(home=Path(directory)), eager=True)
    try:
        store.sessions.create(NewSession(session_id='image-sqlite-check', source='cli'))
        store.messages.append('image-sqlite-check',
                              NewMessage.from_live({{'role': 'user', 'content': 'Hermes SQLite image test'}}))
    finally:
        store.close()
    issue = open_store_admin(path).write_health_reason(should_fix=False)
    assert issue is None, issue
    with sqlite3.connect(path) as conn:
        assert conn.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
        assert conn.execute('SELECT count(*) FROM messages').fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM messages_fts_trigram WHERE messages_fts_trigram MATCH 'erm'").fetchone()[0] == 1
print(json.dumps({{'python': sys.executable, 'sqlite': sqlite3.sqlite_version,
                  'wal_fts5_trigram_integrity': 'ok', 'native_write_health_flush': 'ok'}}))
"""
    check_env = {**os.environ, "HERMES_HOME": "/tmp/hermes-image-check",
                 "HERMES_DISABLE_LAZY_INSTALLS": "1"}
    # The PM Python's embedded SQLite per verified release; an override ref only
    # gets the >= 3.51.3 floor check.
    expected_sqlite = {"v0.22.2": "3.53.1", "v0.23.4": "3.53.1", "v1.0.3": "3.53.1"}.get(
        os.environ.get("HERMES_REF", ""), "")
    for executable in (installed_package("python").binary, ENVIRONMENT / "bin/python", WRAPPER / "bin/python"):
        run(executable, "-I", "-c", sqlite_check + native_check, expected_sqlite, env=check_env)
    # Keep the fixed shared library for distro Python and other dynamic clients.
    run("/usr/bin/python3", "-I", "-c", sqlite_check, "3.53.4")
    run(ENVIRONMENT / "bin/python", "-I", "-c", """
import shlex
from pathlib import Path
from gateway.status import _gateway_command_subcommand
for directory in (Path('/opt/hermes/bin'), Path('/opt/hermes/repo/.hermes/bin')):
    tokens = shlex.split((directory / 'hermes').read_text(), comments=True)
    assert tokens[0] == 'exec' and tokens[-1] == '$@'
    for verb in ('run', 'restart'):
        command = tokens[1:-1] + ['-p', 'default', 'gateway', verb]
        assert _gateway_command_subcommand(' '.join(command)) == verb, directory
""")
    run(PAYLOAD / "bin/hermes", "--version", env=check_env)
    # A fresh native detached action selects the bare store interpreter. Verify
    # that it can activate the recognized base before any writable generation.
    run(python, "-I", "-c",
        f"import sys; from pathlib import Path; sys.path.insert(0, {str(SOURCE)!r}); "
        f"from pm.environments import activate_dependencies; activate_dependencies(Path({str(SOURCE)!r})); "
        "import fastapi, hermes_yaml; from pm import ensure; ensure('node')",
        env=check_env)
    run(WRAPPER / "bin/python", "-I", "-c",
        "from importlib.metadata import version; assert version('hermes-agent') == "
        + repr(tomllib.loads((SOURCE / "pyproject.toml").read_text())["project"]["version"]))
    run(WRAPPER / "bin/python", "-I", "-c", """
import json, os, re
from pathlib import Path
from hermes_cli.version_info import get_version_info
stamp = json.loads(Path('/opt/hermes/repo/install-stamp.json').read_text())
info = get_version_info()
assert info.commit == stamp['commit']
assert info.base_version == (stamp['baseVersion'] or 'unknown')
ref = os.environ.get('HERMES_REF', '')
if re.fullmatch(r'v\\d+\\.\\d+\\.\\d+', ref):
    assert info.base_version == ref[1:], info
""")
    # server.py and template_helpers import these Hermes internals directly; a
    # rename upstream must fail the build, not the first request that needs it.
    run(ENVIRONMENT / "bin/python", "-I", "-c", "\n".join(
        f"from {module} import {', '.join(names)}" for module, names in TEMPLATE_IMPORTS), env=check_env)
    # The template's whole UI path, proven against this release before any user
    # gets it: the pinned settings server.py writes (template_helpers/
    # managed_settings.py) must still turn the Webapp on at the exact address it
    # proxies to, gated by the public URL, with every key locked; the bundle must
    # be the packaged one; and the baked WhatsApp bridge must pass both of
    # Hermes' freshness checks. A renamed key or moved check fails the build.
    run(ENVIRONMENT / "bin/python", "-I", "-c", f"""
import os, sys, tempfile
from pathlib import Path
sys.path[:0] = [{str(SOURCE)!r}, '/app/template_helpers']
import managed_settings
url = 'https://example.up.railway.app'
with tempfile.TemporaryDirectory() as root:
    home = Path(root) / 'home'
    home.mkdir()
    os.environ.update(HERMES_HOME=str(home), HERMES_MANAGED_DIR=str(Path(root) / 'managed'))
    managed_settings.write(url, Path(root) / 'managed')
    from gateway.webapp_listener import webapp_settings
    from hermes_cli.managed_scope import is_key_managed
    s = webapp_settings(home)
    assert (s.enabled, s.host, s.port, s.public_url, s.reason) == (
        True, managed_settings.WEBAPP_HOST, managed_settings.WEBAPP_PORT, url, None), s
    assert all(is_key_managed(key) for key in managed_settings.PINNED_KEYS)
    from hermes_cli.web_server_boundary import public_hosts_engage_gate, public_url_hosts
    for gated in (url, managed_settings.PLACEHOLDER_PUBLIC_URL):
        assert public_hosts_engage_gate(public_url_hosts(gated)), gated
from hermes_cli.webapp import packaged_webapp_dist
dist = packaged_webapp_dist()
assert dist and (dist / 'index.html').is_file(), dist
from hermes_cli.main_platform_setup import _whatsapp_bridge_dependencies_current
from plugins.platforms.whatsapp.adapter import _file_content_hash
bridge = Path({str(SOURCE / "scripts/whatsapp-bridge")!r})
assert _whatsapp_bridge_dependencies_current(bridge)
assert (bridge / 'node_modules/.hermes-pkg-hash').read_text().strip() == _file_content_hash(bridge / 'package.json')
""", env={**check_env, "HERMES_WEBAPP_DIST": str(SOURCE / "apps/desktop/dist-webapp")})
    run("node", "--version")
    run("npm", "--version")
    run("ffmpeg", "-version", stdout=subprocess.DEVNULL)
    run("ffprobe", "-version", stdout=subprocess.DEVNULL)
    run("rg", "--version", stdout=subprocess.DEVNULL)
    shutil.rmtree("/tmp/hermes-image-check", ignore_errors=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("step", choices=("tools", "dependencies", "frontends", "assemble", "verify"))
    args = parser.parse_args()
    sys.path.insert(0, str(SOURCE))
    globals()[args.step]()
