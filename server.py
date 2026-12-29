"""
Hermes Agent — Railway admin server.

Responsibilities:
  - Admin page at /setup (Starlette + Jinja, cookie-auth guarded): Hermes'
    status and lifecycle, logs, pairing approvals, backups and restore, and a
    read-only overview of what Hermes reports as set up
  - Management API at /setup/api/*
  - Reverse proxy at / and /* (HTTP + an allowlist of WebSockets) → Hermes'
    Webapp, which the gateway serves on 127.0.0.1:9120
  - One managed subprocess, `hermes gateway run` (bots, cron and the Webapp),
    supervised here because nothing else restarts it on Railway
  - Cookie-based session auth at /setup/login (HMAC-signed, 7-day, httponly)

Hermes' own UI is where providers, models, connections and every other Hermes
setting change; /setup only shows them. The Webapp is switched on and pinned to
loopback by Hermes' managed settings, which this server writes at every start
(template_helpers/managed_settings.py).

Auth model: one sign-in, ours. Cookies auto-include on every same-origin request,
so /setup and the proxied Webapp work with a single login; the proxy signs in to
Hermes on the user's behalf (HermesSession). The cookie signing secret is
regenerated on every process start, so an ADMIN_PASSWORD change on Railway
(which triggers a redeploy) invalidates all existing sessions.
"""

# PEP 563 lazy annotations: keeps function/parameter type hints as strings so
# they're never evaluated at import. Avoids the startup DeprecationWarning from
# annotating against websockets.WebSocketClientProtocol (renamed in websockets
# >= 14), and is forward-compatible regardless of the installed websockets
# version. Safe here — nothing in this module introspects annotations at runtime.
from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import shutil
import signal
import stat
import sys
import tempfile
import calendar
import time
import zipfile
from collections import deque
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path

import httpx
import websockets
import websockets.exceptions
from starlette.applications import Starlette
from starlette.background import BackgroundTask
from starlette.datastructures import UploadFile
from starlette.requests import HTTPConnection, Request
from starlette.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from starlette.routing import Route, WebSocketRoute
from starlette.templating import Jinja2Templates
from starlette.websockets import WebSocket, WebSocketDisconnect, WebSocketState

ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;]*m")
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))

HERMES_HOME = os.environ.get("HERMES_HOME", str(Path.home() / ".hermes"))
ENV_FILE = Path(HERMES_HOME) / ".env"

# The Hermes release this image pins. The Dockerfile promotes its `ARG
# HERMES_REF` to an ENV so we can read it here; a Railway service variable of
# the same name (the documented way to pin an older release) shadows that ENV,
# so this always reflects what actually got built rather than a hardcoded
# string that would go stale — or worse, misreport after a deliberate rollback.
HERMES_VERSION = os.environ.get("HERMES_REF", "").strip()
# This template release, shown on /setup next to the Hermes version. Raise it in
# every release with the newest What's New / CHANGELOG entry: deployments track
# `main` or a release branch, and neither name says which release the code is
# (tests/test_setup_page.py fails when the three disagree).
TEMPLATE_RELEASE = "release/v1.0.3/2"
# The automatic pre-upgrade backup runs the first time a volume meets a new
# DATA_RELEASE (template_helpers/pre_upgrade_backup.py compares it with the
# release that last prepared the volume). Every Hermes bump changes it; raise
# TEMPLATE_DATA_VERSION in a template-only release that changes how user data
# is stored or read, so that release takes one too, and never otherwise: a
# redeploy of the same release finds its own marker and takes no second backup.
#   2 = v1.0.3/2, Hermes' Webapp replaces the dashboard.
TEMPLATE_DATA_VERSION = 2
DATA_RELEASE = f"{HERMES_VERSION}-d{TEMPLATE_DATA_VERSION}" if HERMES_VERSION else ""
_DATA_SUFFIX_RE = re.compile(r"-d\d+$")


def _display_release(value: object) -> object:
    """A DATA_RELEASE as users know it: the Hermes version."""
    return _DATA_SUFFIX_RE.sub("", value) if isinstance(value, str) else value

# v0.23.4 added pluggable config backends (hermes_cli/config_backend.py). A
# HERMES_CONFIG_BACKEND Railway variable naming anything but the file backend
# reaches this process's own os.environ, and the Hermes code server.py imports
# then exits it ("Hermes does not start without its remote config") — the
# container restart-loops. Every Setup save writes config.yaml, so this
# template only runs the file backend; drop it before any Hermes import.
if os.environ.get("HERMES_CONFIG_BACKEND", "").strip().lower() not in ("", "file"):
    print(f"[server] ignoring HERMES_CONFIG_BACKEND={os.environ.pop('HERMES_CONFIG_BACKEND')!r}: "
          "Setup stores settings in config.yaml, so Hermes runs its file backend", flush=True)


def _resolve_pairing_dir() -> Path:
    """Locate the pairing store the same way hermes' get_hermes_dir() does.

    hermes resolves ``PAIRING_DIR = get_hermes_dir("platforms/pairing", "pairing")``:
    it honours the legacy ``$HERMES_HOME/pairing/`` ONLY when that dir has
    content, otherwise it uses the consolidated ``platforms/pairing/``. The rule
    changed in **v2026.7.1** — before it (v2026.6.19 and earlier) get_hermes_dir
    used a bare ``old_path.exists()``, so an *empty* ``pairing/`` (which start.sh
    used to seed on every boot) counted as "legacy in use" and both sides agreed
    on ``pairing/``. v2026.7.1 switched to ``_legacy_path_has_content()``, which
    ignores an empty stub (upstream #27602): the gateway now writes pending/
    approved files to ``platforms/pairing/`` while a hard-coded ``pairing/`` here
    would read the wrong (empty) dir — pending users vanish and approvals land
    where the gateway never looks. We mirror the exact rule so this admin panel
    and the gateway never split-brain: a *populated* legacy dir wins (preserves a
    pre-v2026.7.1 deployment's approved users with no migration), else the new
    consolidated path. Re-verify this against get_hermes_dir on the next bump.
    """
    legacy = Path(HERMES_HOME) / "pairing"
    try:
        if legacy.is_dir() and any(legacy.iterdir()):
            return legacy
    except OSError:
        # Can't inspect (e.g. permissions) — assume occupied rather than risk
        # orphaning legacy data, matching hermes' _legacy_path_has_content.
        return legacy
    return Path(HERMES_HOME) / "platforms" / "pairing"


def pairing_dir() -> Path:
    """Resolve the pairing store on every call — never cache it at import.

    `/setup/api/backup/restore` shells out to `hermes import`, which can create
    a *populated* legacy ``pairing/`` mid-process. That flips the dir hermes
    itself resolves (gateway/pairing.py's ``PAIRING_DIR``), so a value frozen at
    import would leave this admin panel reading the dir the gateway abandoned:
    pending users invisible, approvals written where nothing reads them, until
    the next container restart. Costs two stat calls per request.
    """
    return _resolve_pairing_dir()


def _consolidate_pairing_dirs() -> None:
    """Union the inactive pairing dir into the active one, then clear it.

    hermes >= v2026.7.20 added ``_migrate_split_pairing_dirs()``
    (gateway/pairing.py), which copies the inactive dir into the active one on
    EVERY ``PairingStore()`` construction and never prunes the source. A revoke
    therefore only clears the active copy and is silently resurrected from the
    stale one on the next gateway boot — a de-authorized user regains access
    while this panel shows them removed. hermes' own ``revoke()`` has the same
    hole, so calling its API instead would not help; the fix is to make sure a
    second populated dir never survives.

    Only `/setup/api/backup/restore` can create that split here (start.sh seeds
    only the consolidated path), so we run this after a restore and once at
    boot to heal deployments split by an earlier restore.

    Safety: the active dir always wins on key conflict (matching hermes'
    ``_merge_pairing_dir``), and the alternate's files are removed only after
    the union has been written. Deleting them cannot flip the resolution —
    when legacy is active it stays populated; when it is not active it is empty
    by definition.
    """
    active = _resolve_pairing_dir()
    legacy = Path(HERMES_HOME) / "pairing"
    consolidated = Path(HERMES_HOME) / "platforms" / "pairing"
    try:
        alternate = legacy if active.resolve() == consolidated.resolve() else consolidated
        # An old volume may have pairing/ symlinked to platforms/pairing/.
        # Both spellings then refer to the same files: merging followed by
        # unlinking the "alternate" would delete live approvals.
        if alternate.resolve() == active.resolve():
            return
    except (OSError, RuntimeError):
        return
    if not alternate.is_dir():
        return
    for src in sorted(alternate.glob("*.json")):
        if not src.is_file():
            continue
        try:
            stale = _read_pairing_json(src)
        except (OSError, ValueError) as e:
            print(f"[pairing] keeping unreadable alternate {src}: {e}", flush=True)
            continue
        if not stale:
            # An empty leftover is inert: hermes' own merge skips it too.
            continue
        dest = active / src.name
        merged = dict(stale)
        try:
            merged.update(_read_pairing_json(dest))   # live entries win
            _wjson(dest, merged)
        except (OSError, ValueError) as e:
            print(f"[pairing] consolidate failed for {src.name}: {e}", flush=True)
            continue          # leave the source intact — never drop the only copy
        src.unlink(missing_ok=True)
        print(f"[pairing] consolidated {src.name}: {alternate} -> {active}", flush=True)


# ── Global emergency stop / pause (hermes >= v2026.8.13) ─────────────────────
ESTOP_FILE = Path(HERMES_HOME) / "ESTOP"


def estop_state() -> dict | None:
    """Pause details, or None when the bot is accepting work.

    v2026.8.13 added `hermes pause` and the in-chat `/pause`, which write a
    sentinel at ``$HERMES_HOME/ESTOP`` (agent/estop.py). While it exists hermes
    refuses every NEW gateway turn, cron dispatch and kanban dispatch with
    "⏸️ Hermes is paused" — but the process stays alive, so `/health` keeps
    returning 200, `gateway_state.json` still reads "running" and the platform
    still shows the bot online. Without this check the admin panel would show a
    green, healthy deployment while the bot answers nothing.

    Two details make it worse than an ordinary setting, and are why this is
    surfaced rather than ignored: the sentinel lives on the Railway volume, so
    it SURVIVES a redeploy (the reflexive "just redeploy" fix does not clear
    it), and `/pause` is `gateway_only` with no owner gate, so any paired
    messaging user can engage it — it is not necessarily operator-driven.

    Upstream's fail-SAFE bias is copied deliberately: an unreadable sentinel
    counts as paused. Failing open here would report "running" for exactly the
    deployment that is refusing every message. A corrupt or empty body is still
    a pause, with the metadata reported as None (same as upstream get_state()).
    """
    try:
        if not ESTOP_FILE.exists():
            return None
    except OSError:
        return {"reason": None, "engaged_at": None}
    reason = engaged_at = None
    try:
        raw = json.loads(ESTOP_FILE.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            reason = raw.get("reason") or None
            engaged_at = raw.get("engaged_at") or None
    except (OSError, ValueError):
        pass
    return {"reason": reason, "engaged_at": engaged_at}


PAIRING_TTL = 3600

# Hermes' UI is the Webapp (Hermes Desktop in a browser), which the gateway
# serves on loopback. It is switched on, and pinned to the address this proxy
# targets, by the managed settings written at every start
# (template_helpers/managed_settings.py). It replaced the deprecated
# `hermes dashboard` subprocess in v1.0.3/2.
from template_helpers import managed_settings  # noqa: E402
HERMES_WEBAPP_URL = managed_settings.WEBAPP_URL

# Mirror dashboard-ref-only/auth_proxy.py: strip only `host` (httpx sets it)
# and `transfer-encoding` (httpx recomputes it from the body). Keep everything
# else — notably `authorization`, because the SPA uses Bearer tokens against
# hermes's own /api/env/reveal and OAuth endpoints, and keep `cookie` since
# some hermes endpoints read it. Aggressive stripping was masking requests in
# ways that produced spurious 401s.
HOP_BY_HOP = {"host", "transfer-encoding"}

ADMIN_USERNAME = os.environ.get("ADMIN_USERNAME", "admin")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")
if not ADMIN_PASSWORD:
    ADMIN_PASSWORD = secrets.token_urlsafe(16)
    print(f"[server] Admin credentials — username: {ADMIN_USERNAME}  password: {ADMIN_PASSWORD}", flush=True)
else:
    print(f"[server] Admin username: {ADMIN_USERNAME}", flush=True)

# ── .env helpers ──────────────────────────────────────────────────────────────
def read_env(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    out = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in ('"', "'"):
            v = v[1:-1]
        out[k.strip()] = v
    return out


def _read_config_for_write(path: Path) -> dict:
    """Read the whole existing config, refusing to replace a damaged file.

    Hermes v2026.9.24 makes every native config writer fail closed. The admin
    panel and xAI OAuth write this same file, so they must reject a bad read
    before changing either config.yaml or its companion .env/auth.json files.
    """
    import hermes_yaml as yaml

    try:
        mode = path.lstat().st_mode
        if not stat.S_ISREG(mode):
            raise ValueError("config.yaml is not a regular file; existing settings were left untouched")
        content = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise ValueError("Could not read config.yaml; existing settings were left untouched") from exc
    try:
        loaded = yaml.safe_load(content)
    except yaml.YAMLError as exc:
        raise ValueError("config.yaml is invalid YAML; existing settings were left untouched") from exc
    if loaded is None:
        return {}
    if not isinstance(loaded, dict):
        raise ValueError("config.yaml must contain a mapping; existing settings were left untouched")
    return loaded


def _write_config_atomic(path: Path, data: dict) -> None:
    """Use the pinned Hermes writer for atomic, comment-preserving config saves."""
    from hermes_cli.config import atomic_config_replace

    # This is the complete desired state: model switches and provider removal
    # deliberately delete stale fields. atomic_config_write now rejects omissions.
    atomic_config_replace(path, data)


def _atomic_write_text(path: Path, content: str) -> None:
    """Replace a credential file without exposing a truncated intermediate file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        stream = os.fdopen(fd, "w", encoding="utf-8")
        fd = -1  # the stream owns and closes it from here on
        with stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_name, path)
    finally:
        if fd >= 0:
            os.close(fd)
        Path(tmp_name).unlink(missing_ok=True)


def _file_snapshot(path: Path) -> tuple[bytes, int] | None:
    """Keep exact pre-save bytes and mode for a multi-file credential update."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"{path.name} is not a regular file")
        return stream.read(), stat.S_IMODE(info.st_mode)


def _restore_file_snapshot(path: Path, snapshot: tuple[bytes, int] | None) -> None:
    if snapshot is None:
        path.unlink(missing_ok=True)
        return
    contents, mode = snapshot
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.restore.", dir=path.parent)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as stream:
            stream.write(contents)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_name, path)
    finally:
        Path(tmp_name).unlink(missing_ok=True)


# Browsing. v0.22.2 had no usable browser here and the template seeded
# `browser.backend: off`. v0.23.4 removed both the built-in browser tools and
# that key (config step 52); browser_exec is now always offered, and its first
# use downloads ~170 MB of Chromium into an image that lacks its system
# libraries. Upstream's documented off switch for headless/Docker deployments
# is `agent.disabled_toolsets: [browser]` (toolsets.py). The template turns the
# toolset off unless a remote browser is configured (Browser Use or Browserbase
# credentials, an explicit browser.cloud_provider, or a CDP URL), which works
# without a local Chromium. It only ever removes an entry it added itself
# (BROWSER_POLICY_KEY records that), and once the operator re-enables the
# toolset natively it never touches it again.
BROWSER_POLICY_KEY = "_template_browser_policy"
REMOTE_BROWSER_ENV_KEYS = ("BROWSER_USE_API_KEY", "BROWSERBASE_API_KEY", "BROWSER_CDP_URL")


def _remote_browser_configured(config: dict, env_data: dict[str, str]) -> bool:
    browser = config.get("browser") if isinstance(config.get("browser"), dict) else {}
    provider = str(browser.get("cloud_provider") or "").strip().lower()
    if provider and provider != "local":
        return True
    if str(browser.get("cdp_url") or "").strip():
        return True
    return any(str(env_data.get(k) or os.environ.get(k) or "").strip() for k in REMOTE_BROWSER_ENV_KEYS)


def _apply_browser_policy(merged: dict, env_data: dict[str, str]) -> None:
    browser = merged.get("browser")
    if isinstance(browser, dict) and (browser.get("backend") is False
                                      or str(browser.get("backend", "")).strip().lower() == "off"):
        # The template's own pre-v0.23.4 seed; dead since config step 52.
        browser = {k: v for k, v in browser.items() if k != "backend"}
        merged["browser"] = browser
    agent = dict(merged.get("agent") if isinstance(merged.get("agent"), dict) else {})
    disabled = agent.get("disabled_toolsets")
    disabled = [str(x) for x in disabled] if isinstance(disabled, list) else []
    state = merged.get(BROWSER_POLICY_KEY)
    if state == "disabled" and "browser" not in disabled:
        state = "operator"          # re-enabled natively: theirs from now on
    if state != "operator":
        if _remote_browser_configured(merged, env_data):
            if state == "disabled":
                disabled = [x for x in disabled if x != "browser"]
            state = "remote" if state in ("disabled", "remote") else state
        elif "browser" not in disabled:
            disabled.append("browser")
            state = "disabled"
    agent["disabled_toolsets"] = disabled
    merged["agent"] = agent
    if state is None:
        merged.pop(BROWSER_POLICY_KEY, None)
    else:
        merged[BROWSER_POLICY_KEY] = state


TEMPLATE_DEFAULTS_KEY = "_template_defaults"
TERMINAL_DEFAULTS = {"backend": "local", "timeout": 60, "cwd": "/tmp"}


def apply_template_config() -> None:
    """The template's own config.yaml touches. Hermes (the Webapp) owns the rest.

    Until v1.0.3/2 the setup wizard rewrote the model/provider block, a
    custom_providers list and these terminal keys on every gateway start: a
    user's own terminal change reverted at the next restart, and Hermes-written
    custom_providers rows (the Webapp's first-run custom endpoint, `hermes
    model`) were deleted. Now:
      * terminal.backend/timeout/cwd and data_dir are seeded ONCE per home
        (marked by TEMPLATE_DEFAULTS_KEY, an unknown root key Hermes ignores):
        local backend (no Docker in the container), the agent's scratch cwd in
        /tmp rather than on the volume. Existing homes already hold exactly these
        values, so the first run only adds the marker.
      * the browser toolset stays off until a remote browser exists: the image
        ships no Chromium. _apply_browser_policy() hands the choice to the user
        for good once they turn it back on themselves.
    Never touches model, providers or channels."""
    config_path = Path(HERMES_HOME) / "config.yaml"
    existing = _read_config_for_write(config_path)
    merged = dict(existing)
    if merged.get(TEMPLATE_DEFAULTS_KEY) != 1:
        terminal = dict(merged.get("terminal") if isinstance(merged.get("terminal"), dict) else {})
        terminal.update(TERMINAL_DEFAULTS)
        merged["terminal"] = terminal
        merged["data_dir"] = HERMES_HOME
        merged[TEMPLATE_DEFAULTS_KEY] = 1
    _apply_browser_policy(merged, read_env(ENV_FILE))
    if merged != existing:
        _write_config_atomic(config_path, merged)


# ── Hermes' sign-in gate ──────────────────────────────────────────────────────
# The Webapp's public URL (managed settings) turns Hermes' own sign-in gate on
# even for a loopback bind, and is the base Hermes builds MCP OAuth redirect_uris
# from, so OAuth MCP servers redirect to the real host. The gate is satisfied,
# not dodged: Hermes' bundled `basic` provider is configured from the admin
# credentials, and HermesSession signs in on the user's behalf so nobody ever
# sees a second login screen.


def hermes_dashboard_credentials() -> tuple[str, str]:
    """Credentials hermes' `basic` auth provider accepts.

    Single source of truth: the same pair is handed to the gateway, whose
    Webapp signs in with Hermes' `basic` provider (the HERMES_DASHBOARD_* names
    are Hermes' own, shared with the deprecated dashboard), AND used by
    HermesSession to sign in. Resolving them in two places would let them
    drift, and a drift means every proxied page 401s.
    """
    user = os.environ.get("HERMES_DASHBOARD_BASIC_AUTH_USERNAME", "").strip()
    pw = os.environ.get("HERMES_DASHBOARD_BASIC_AUTH_PASSWORD", "").strip()
    return (user or ADMIN_USERNAME), (pw or ADMIN_PASSWORD)


def hermes_dashboard_auth_secret() -> str:
    """Token-signing key for hermes' basic-auth sessions, stable across deploys.

    Generated once and kept on the volume. Without a fixed secret hermes mints a
    random key per process, so every gateway restart would invalidate the
    session HermesSession holds and force a needless re-login.
    """
    explicit = os.environ.get("HERMES_DASHBOARD_BASIC_AUTH_SECRET", "").strip()
    if explicit:
        return explicit
    path = Path(HERMES_HOME) / ".dashboard_auth_secret"
    try:
        existing = path.read_text().strip()
        if existing:
            return existing
    except OSError:
        pass
    secret = secrets.token_hex(32)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(secret)
        path.chmod(0o600)
    except OSError as e:
        # Falls back to a per-process value: sessions then die on each gateway
        # restart, which HermesSession recovers from silently.
        print(f"[server] could not persist dashboard auth secret: {e}", flush=True)
    return secret


def write_managed_settings() -> None:
    """Pin the Webapp wiring (template_helpers/managed_settings.py) before any
    Hermes process starts. The public URL is Railway's domain, as before; with
    none (a local `docker run`) a reserved placeholder keeps Hermes' sign-in
    gate on, which our proxy satisfies on the user's behalf (HermesSession)."""
    url = managed_settings.public_url(os.environ.get("RAILWAY_PUBLIC_DOMAIN"))
    managed_settings.write(url)
    print(f"[server] Hermes Webapp pinned to {HERMES_WEBAPP_URL} (public URL {url})", flush=True)


# ── Keys the template owns ────────────────────────────────────────────────────
# Hermes loads $HERMES_HOME/.env into its own os.environ with override=True at
# startup — AFTER the env build_hermes_env() hands it — so a value in that FILE
# beats anything we pass. The keys below are the template's alone: stripped from
# the file at boot and after a restore (_sanitize_env_file), and the first group
# from every child env too. A restore, a hand edit or Hermes' own key editor can
# put them there.
#
#   HERMES_PARENT_PID            Hermes' Electron orphan guard: a Hermes UI
#                                process carrying it exits once that pid is gone
#                                (v2026.8.13 web_server parent-death watchdog).
#   HERMES_DASHBOARD_PUBLIC_URL  the retired dashboard's public URL. The Webapp's
#                                comes from the managed settings, paired there
#                                with the sign-in below; a stray value is never
#                                handed to Hermes.
STRIPPED_CHILD_KEYS = ("HERMES_PARENT_PID", "HERMES_DASHBOARD_PUBLIC_URL")

# Who Hermes trusts: its `basic` sign-in provider's credentials (the Webapp's
# too, under these dashboard-era names) and a provisioned session token, which
# the Webapp honours for loopback clients. In the FILE they would override the
# credentials HermesSession signs in with (every proxied page 502s with "Could
# not sign in to Hermes") or hand out a standing credential. Only the FILE is
# policed: hermes_dashboard_credentials() honours the basic-auth ones as
# explicit overrides when they arrive as real Railway variables.
SIGN_IN_KEYS = (
    "HERMES_DASHBOARD_BASIC_AUTH_USERNAME",
    "HERMES_DASHBOARD_BASIC_AUTH_PASSWORD",
    "HERMES_DASHBOARD_BASIC_AUTH_PASSWORD_HASH",
    "HERMES_DASHBOARD_BASIC_AUTH_SECRET",
    "HERMES_DASHBOARD_SESSION_TOKEN",
)

# v0.23.4 can read configuration through a pluggable backend
# (hermes_cli/config_backend.py, HERMES_CONFIG_BACKEND=<kind>). The template and
# its backups work on $HERMES_HOME/config.yaml, and a non-file backend refuses
# `hermes backup`/`import` outright. Kept out of both the .env file and the
# child env (a Railway variable gets a log line).
CONFIG_BACKEND_KEY = "HERMES_CONFIG_BACKEND"
# v1.0.x: HERMES_IGNORE_USER_CONFIG=1 (a one-off local debugging switch) makes
# Hermes refuse every config.yaml write (hermes_cli/config_backend.py
# user_config_ignored: no setting in the Webapp could be saved) and
# `backup`/`import` exit 1 ("config.yaml is ignored in this run"). Kept out of
# the .env file and every child env like the config backend. HERMES_SAFE_MODE
# only skips plugins/MCP and stays allowed.
CONFIG_IGNORED_KEY = "HERMES_IGNORE_USER_CONFIG"

ENV_FILE_FORBIDDEN_KEYS = STRIPPED_CHILD_KEYS + SIGN_IN_KEYS + (CONFIG_BACKEND_KEY, CONFIG_IGNORED_KEY)


_config_backend_warned = False


def build_hermes_env() -> dict[str, str]:
    """Merge OS env + HERMES_HOME + .env file contents for a hermes subprocess.

    .env values take priority over Railway env vars. We build the env this way
    so hermes's own dotenv loading (which reads the same file) doesn't shadow
    our values. Shared by every hermes subprocess we spawn (the gateway and
    maintenance CLI runs) — a subprocess started without this (e.g. via a bare
    env=None, which just inherits our own process env from container boot)
    never sees keys saved later in Hermes, since those only ever land in
    HERMES_HOME/.env, not in our own os.environ.
    """
    from template_helpers.migrate_hermes_configs import IMAGE_EXECUTION_ENV_KEYS, validate_profile_execution_environment

    validate_profile_execution_environment(Path(HERMES_HOME))
    env = {**os.environ, "HERMES_HOME": HERMES_HOME}
    # v0.23.4 refuses to let a .env file set its launch-only keys
    # (hermes_constants.LAUNCH_ONLY_ENV_KEYS: HERMES_HOME, HERMES_MANAGED_DIR,
    # GATEWAY_STATUS_REPORT_URL) — they decide which home and status endpoint a
    # process belongs to, so they come from the launcher only. This merge would
    # otherwise launder a hand-edited HERMES_HOME into every child and point
    # the gateway and dashboard at a different home than /setup reads.
    from hermes_constants import is_launch_only_env_key
    env.update({k: v for k, v in read_env(ENV_FILE).items() if not is_launch_only_env_key(k)})
    for key in IMAGE_EXECUTION_ENV_KEYS:
        if key in os.environ:
            env[key] = os.environ[key]
        else:
            env.pop(key, None)
    env.pop("HERMES_LAZY_INSTALL_TARGET", None)
    # Retire hermes' own respawn-storm breaker (new in v2026.7.20,
    # hermes_cli/gateway.py `run_gateway`): once >5 starts land in a rolling
    # 120s window it BLOCKS with time.sleep() before the gateway boots, counted
    # in a persistent ledger ($HERMES_HOME/gateway-starts.log) that this
    # supervisor can neither see nor reset. It duplicates our own crash-loop
    # guard (RESPAWN_MAX_IN_WIN/RESPAWN_WINDOW_S) — except ours deliberately
    # clears its budget on a manual Start/Restart, so six quick /setup saves
    # during first-run setup would otherwise stall the gateway ~10s with the bot
    # offline while Gateway.start() has already reported "running" and /health
    # 200s. `HERMES_GATEWAY_MAX_STARTS` is upstream's documented escape hatch:
    # <= 0 skips the check and the ledger write entirely. setdefault so a
    # Railway service variable or .env can still re-enable it.
    env.setdefault("HERMES_GATEWAY_MAX_STARTS", "0")
    # `agent.restart_after_turn_timeout`. v2026.8.3 made /restart wait up to it
    # (default 21600) for the active turn, parking a wedged bot for 6h; `0` is
    # upstream's documented disable. v0.23.4 rebuilt restarts as "restart when
    # idle" (gateway/restart_when_idle.py): the gateway keeps serving and exits
    # at the first idle moment, and this value became only the interval of its
    # "still waiting on …" warnings (default 1800). It still matters here: the
    # native `hermes gateway restart` CLI waits after_turn + 85 s for the old
    # gateway, so the default would let a dashboard Restart hold our lifecycle
    # for ~31 min. Keep 0. Read before config.yaml and inherited by every
    # restart path. setdefault: set e.g. 120 to re-arm.
    env.setdefault("HERMES_RESTART_AFTER_TURN_TIMEOUT", "0")
    # v2026.8.31 moved the terminal/code-exec scratch root from /tmp to
    # $HERMES_HOME/cache/terminal whenever TERMINAL_TEMP_DIR and TMPDIR are both
    # unset (terminal_backends/local.py since v1.0.x; v1.0.x also writes each
    # terminal command's full text to a file there). Upstream's motive was a tmpfs /tmp
    # filling up; on Railway /tmp is ordinary container disk and $HERMES_HOME is
    # the PERSISTENT VOLUME, so the new default parks sandbox dirs and
    # background-job logs on /data, ships them inside every `hermes backup`
    # (cache/ is not in upstream's _EXCLUDED_DIRS), and lets a locked *.db an
    # agent script leaves there fail _safe_copy_db — which _live_db_names() then
    # reports as an incomplete snapshot and ABORTS the restore. Pin the
    # v2026.8.27 behaviour. Must be an existing absolute dir or hermes ignores it
    # (/tmp always exists here).
    env.setdefault("TERMINAL_TEMP_DIR", "/tmp")
    # v2026.9.21 widened that persistent-scratch default beyond the terminal:
    # hermes_bootstrap now points generic TMPDIR/TMP/TEMP at
    # $HERMES_HOME/cache/scratch for EVERY hermes entry point when none is set.
    # On this Railway image /tmp is ordinary ephemeral container disk, while
    # HERMES_HOME is the durable volume; browser spools, PTY probes and Python
    # tempfile users therefore belong in /tmp for the same reason terminal
    # sandboxes do. Setting only TMPDIR is sufficient: upstream treats any
    # user-supplied temp variable as authoritative and leaves all three alone.
    # setdefault preserves an explicit Railway/.env override.
    env.setdefault("TMPDIR", "/tmp")
    # Pin every hermes subprocess to the root profile. hermes_cli/main.py's
    # _apply_profile_override() runs at IMPORT — before argparse — so the
    # `--external-supervisor` flag we pass (which only sets
    # HERMES_GATEWAY_EXTERNAL_SUPERVISOR after parsing) is too late to stop it.
    # It follows $HERMES_HOME/active_profile, which hermes' own dashboard and a
    # `hermes profile use` in the Chat terminal both write. One such switch would
    # silently re-home the gateway, the dashboard AND the dashboard's detached
    # restart under profiles/<name>: pairing, config and the pid record then
    # diverge from what this admin panel reads, and the next `--replace` refuses
    # with "pid record belongs to a different HERMES_HOME". v2026.8.31 added this
    # generic marker (#74872) as the opt-out; it is read ONLY by that guard
    # (main.py `_under_gateway_supervisor`), never by is_gateway_supervisor_process()
    # or the s6 redirect, so it cannot alter the exit-75 restart contract.
    env.setdefault("HERMES_SUPERVISED_CHILD", "1")
    # Keep hermes' per-token gateway locks OFF the Railway volume. They are
    # MACHINE-local by intent (gateway/status.py `_get_lock_dir`), but they
    # default to $HOME/.local/state/hermes/gateway-locks and the Dockerfile sets
    # HOME=/data — so they land on the volume and outlive a redeploy, while
    # start.sh only sweeps gateway.pid/.lock/.sock under $HERMES_HOME. That
    # matters more since v2026.9.11: `is_global_startup_conflict`
    # (gateway/restart.py, new) reclassifies a `<scope>_lock` conflict at STARTUP
    # from retryable to fatal, so a single-platform deployment whose one adapter
    # hits it exits 78 — which this supervisor deliberately never respawns. One
    # container runs exactly one gateway, so the lock only ever needs to live as
    # long as the container. /tmp gives it that and nothing more; hermes mkdirs
    # the path itself. setdefault, so a Railway variable can move it back.
    env.setdefault("HERMES_GATEWAY_LOCK_DIR", "/tmp/hermes-gateway-locks")
    # Drop inbound values first: the template is the only thing allowed to
    # decide these (this pop covers a Railway service variable, which lands in
    # our own os.environ; _sanitize_env_file() covers the .env file).
    for key in (*STRIPPED_CHILD_KEYS, CONFIG_IGNORED_KEY):
        env.pop(key, None)
    backend = env.get(CONFIG_BACKEND_KEY, "").strip().lower()
    if backend and backend != "file":
        env.pop(CONFIG_BACKEND_KEY)
        global _config_backend_warned
        if not _config_backend_warned:
            _config_backend_warned = True
            print(f"[server] ignoring {CONFIG_BACKEND_KEY}={backend!r}: Setup stores settings in "
                  f"config.yaml, so Hermes is started with its file backend", flush=True)
    # Configure hermes' own auth provider, then declare the public URL. The URL
    # engages hermes' auth gate, and the gate SystemExits at startup unless a
    # provider is registered — so it is only ever set alongside credentials that
    # satisfy it. ADMIN_PASSWORD is always populated (generated when unset), so
    # in practice this is always on; the guard keeps the ordering explicit.
    # The managed settings that pin the Webapp (and its public URL, which turns
    # the sign-in gate on) live where Hermes looks by default; force it so a
    # Railway variable cannot point every Hermes process somewhere else.
    env["HERMES_MANAGED_DIR"] = str(managed_settings.MANAGED_DIR)
    user, password = hermes_dashboard_credentials()
    env["HERMES_DASHBOARD_BASIC_AUTH_USERNAME"] = user
    env["HERMES_DASHBOARD_BASIC_AUTH_PASSWORD"] = password
    env["HERMES_DASHBOARD_BASIC_AUTH_SECRET"] = hermes_dashboard_auth_secret()
    return env


def _sanitize_env_file() -> None:
    """Drop .env keys the template owns: they would stop Hermes or break its sign-in."""
    # Line-based on purpose: every other line is kept exactly as written.
    # The wizard-era writer re-rendered the whole file, which dropped Hermes'
    # quoting (a value with " #", quotes or spaces came back changed).
    try:
        lines = ENV_FILE.read_text(encoding="utf-8").splitlines(keepends=True)
    except FileNotFoundError:
        return
    except (OSError, ValueError) as e:
        print(f"[server] could not read .env to check it: {e}", flush=True)
        return
    kept, removed = [], []
    for line in lines:
        key = line.strip().removeprefix("export ").partition("=")[0].strip()
        if "=" in line and not line.lstrip().startswith("#") and key in ENV_FILE_FORBIDDEN_KEYS:
            removed.append(key)
        else:
            kept.append(line)
    if not removed:
        return
    try:
        _atomic_write_text(ENV_FILE, "".join(kept))
    except OSError as e:
        print(f"[server] could not strip {removed} from .env: {e}", flush=True)
        return
    print(f"[server] removed {', '.join(removed)} from .env — the template owns these: "
          f"they would stop Hermes from starting or break its sign-in", flush=True)


# ── Auth (cookie-based) ───────────────────────────────────────────────────────
# We use HMAC-signed cookies instead of HTTP Basic Auth because:
#   1. Basic auth's per-directory protection space means browsers cache creds
#      for /setup/* separately from /*, forcing re-prompt on navigation.
#   2. Browser behavior for sending Basic auth on XHR/fetch is inconsistent;
#      the Hermes React SPA's plain fetch() calls don't reliably include it,
#      causing every proxied API call to 401.
# Cookies are auto-included on every same-origin request (navigation + XHR)
# so both the admin page and the proxied Hermes Webapp work with one login.
#
# The SECRET is regenerated on every process start. That means any ADMIN_PASSWORD
# change via Railway → redeploy → all existing cookies invalidate → users re-login.
import hashlib as _hashlib
import hmac as _hmac
from urllib.parse import quote as _url_quote, urlparse as _urlparse

COOKIE_NAME = "hermes_auth"
COOKIE_MAX_AGE = 7 * 86400  # 7 days
COOKIE_SECRET = secrets.token_bytes(32)

# Public paths — no auth required. Everything else is behind the cookie gate.
PUBLIC_PATHS = {"/health", "/setup/login", "/logout"}


def _make_auth_token() -> str:
    """Build a cookie value: `<expires>.<hmac-sha256>`."""
    expires = str(int(time.time()) + COOKIE_MAX_AGE)
    sig = _hmac.new(COOKIE_SECRET, expires.encode(), _hashlib.sha256).hexdigest()
    return f"{expires}.{sig}"


def _verify_auth_token(token: str) -> bool:
    try:
        expires_s, sig = token.rsplit(".", 1)
        if int(expires_s) < time.time():
            return False
        expected = _hmac.new(COOKIE_SECRET, expires_s.encode(), _hashlib.sha256).hexdigest()
        return _hmac.compare_digest(sig, expected)
    except Exception:
        return False


def _is_authenticated(request: Request) -> bool:
    return _verify_auth_token(request.cookies.get(COOKIE_NAME, ""))


def _safe_return_to(value: str) -> str:
    """Reject open-redirect attempts — only allow same-origin relative paths."""
    if not value or not value.startswith("/") or value.startswith("//"):
        return "/"
    # Strip any scheme/netloc that slipped through.
    p = _urlparse(value)
    if p.scheme or p.netloc:
        return "/"
    return value


def guard(request: Request) -> Response | None:
    """Enforce auth on protected routes.

    - HTML navigation: 302 to /setup/login?returnTo=<path>
    - API / XHR: 401 JSON (so the SPA's fetch() can surface it cleanly)
    """
    if _is_authenticated(request):
        recovery_restore = (
            request.url.path == "/setup/api/backup/restore"
            and preparation["state"] == "failed"
            and (_preparation_task is None or _preparation_task.done())
        )
        if (getattr(request, "method", "GET") not in {"GET", "HEAD", "OPTIONS"}
                and preparation["state"] != "ready" and not recovery_restore
                and request.url.path != "/setup/api/preparation/retry"):
            return JSONResponse({"error": "Hermes preparation must finish before making changes. Railway setup shows its progress.",
                                 "preparation": preparation["state"]}, status_code=503)
        return None
    accept = request.headers.get("accept", "").lower()
    wants_html = "text/html" in accept
    if wants_html:
        rt = request.url.path
        if request.url.query:
            rt = f"{rt}?{request.url.query}"
        return RedirectResponse(f"/setup/login?returnTo={_url_quote(rt)}", status_code=302)
    if request.url.path.startswith("/setup/"):
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
    # Hermes' Webapp follows `login_url` on an unauthenticated API answer.
    return JSONResponse({"error": "unauthenticated", "login_url": "/setup/login"}, status_code=401)


LOGIN_PAGE_HTML = """<!DOCTYPE html>
<html lang="en"><head>
<meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Sign in to Railway setup</title>
<link rel="icon" href="/setup/assets/hermes.png">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=IBM+Plex+Mono:wght@400;500&family=IBM+Plex+Sans:wght@400;500;600&display=swap" rel="stylesheet">
<style>
*{box-sizing:border-box;margin:0;padding:0}
body{background:#0d0f14;color:#e6e9ef;font:15px/1.6 'IBM Plex Sans',system-ui,-apple-system,'Segoe UI',sans-serif;
  min-height:100vh;display:flex;align-items:center;justify-content:center;padding:20px}
.card{background:#12161d;border:1px solid #222a37;border-radius:12px;padding:32px 28px;width:100%;max-width:380px}
.brand{display:flex;align-items:center;gap:12px}
.brand img{width:36px;height:36px;border-radius:9px}
.brand-name{font-weight:600;font-size:19px}
.sub{color:#9aa3b2;margin:8px 0 20px;font-size:14.5px}
label{display:block;font-size:13.5px;color:#9aa3b2;margin:14px 0 6px}
input{width:100%;background:#0d0f14;border:1px solid #2d3648;border-radius:8px;color:#e6e9ef;
  font:inherit;padding:9px 12px;outline:none;transition:border-color .15s}
input:focus{border-color:#6272ff}
button{width:100%;margin-top:22px;height:40px;background:#6272ff;border:0;border-radius:8px;color:#fff;
  font:inherit;font-weight:500;cursor:pointer;transition:background .15s}
button:hover{background:#5466f7}
.err{background:rgba(248,81,73,0.09);border:1px solid rgba(248,81,73,0.32);border-radius:8px;
  color:#f85149;font-size:14px;padding:9px 12px;margin-bottom:4px}
.footnote{margin-top:18px;font-size:13px;color:#7d8699;line-height:1.6}
.footnote code{font-family:'IBM Plex Mono',monospace;font-size:12.5px;color:#9aa3b2}
</style></head>
<body>
<div class="card">
  <div class="brand"><img src="/setup/assets/hermes.png" alt=""><span class="brand-name">Railway setup</span></div>
  <p class="sub">Sign in to manage your Hermes.</p>
  __ERROR__
  <form method="POST" action="/setup/login">
    <input type="hidden" name="returnTo" value="__RETURN_TO__">
    <label for="username">Username</label>
    <input id="username" name="username" type="text" autocomplete="username" autofocus required>
    <label for="password">Password</label>
    <input id="password" name="password" type="password" autocomplete="current-password" required>
    <button type="submit">Sign in</button>
  </form>
  <p class="footnote">They are the <code>ADMIN_USERNAME</code> and <code>ADMIN_PASSWORD</code> variables of your Railway service.</p>
</div>
</body></html>"""


def _html_escape(s: str) -> str:
    return (s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
             .replace('"', "&quot;").replace("'", "&#39;"))


async def page_login(request: Request) -> Response:
    """GET /setup/login — render the sign-in form."""
    # Already signed in? Bounce to returnTo (or /).
    if _is_authenticated(request):
        return RedirectResponse(_safe_return_to(request.query_params.get("returnTo", "/")), status_code=302)
    rt = _safe_return_to(request.query_params.get("returnTo", "/"))
    error_html = ('<div class="err">Invalid username or password</div>'
                  if request.query_params.get("error") else "")
    html = (LOGIN_PAGE_HTML
            .replace("__ERROR__", error_html)
            .replace("__RETURN_TO__", _html_escape(rt)))
    return HTMLResponse(html)


async def login_post(request: Request) -> Response:
    """POST /setup/login — validate creds and set the auth cookie."""
    form = await request.form()
    username = str(form.get("username", ""))
    password = str(form.get("password", ""))
    return_to = _safe_return_to(str(form.get("returnTo", "/")))

    valid_user = _hmac.compare_digest(username, ADMIN_USERNAME)
    valid_pw = _hmac.compare_digest(password, ADMIN_PASSWORD)
    if valid_user and valid_pw:
        resp = RedirectResponse(return_to, status_code=302)
        resp.set_cookie(
            COOKIE_NAME,
            _make_auth_token(),
            max_age=COOKIE_MAX_AGE,
            httponly=True,
            samesite="lax",
            path="/",
        )
        return resp
    return RedirectResponse(f"/setup/login?returnTo={_url_quote(return_to)}&error=1", status_code=302)


async def login_redirect(request: Request) -> Response:
    """GET /login — keep old bookmarks working after the move to /setup/login."""
    rt = request.query_params.get("returnTo") or request.query_params.get("next") or "/"
    return RedirectResponse(
        f"/setup/login?returnTo={_url_quote(_safe_return_to(rt))}", status_code=302
    )


async def logout(request: Request) -> Response:
    """GET /logout — clear cookie and bounce to login."""
    resp = RedirectResponse("/setup/login", status_code=302)
    resp.delete_cookie(COOKIE_NAME, path="/")
    return resp


# ── Gateway manager ───────────────────────────────────────────────────────────
# Auto-respawn tuning. When the gateway exits unexpectedly — an in-band
# `/restart` (inside a container hermes exits 75 expecting a supervisor to
# bring it back; verified it takes the exit-75 path, NOT a detached
# self-restart, when /run/.containerenv or /.dockerenv exists), a crash, or an
# OOM kill — server.py is that supervisor and must restart it. A clean exit 0
# from Hermes' native Stop is intentional and stays stopped. Nothing else
# revives unexpected exits, and /health stays 200, so the bot would otherwise
# sit silently dead.
# A crash-loop guard stops us hammering a gateway that genuinely can't stay up
# (e.g. a bad provider key / model).
RESPAWN_WINDOW_S   = 120     # rolling window (s) for counting unexpected exits
RESPAWN_MAX_IN_WIN = 5       # give up auto-restart after this many exits in window
RESPAWN_BASE_DELAY = 2.0     # first backoff (seconds)
RESPAWN_MAX_DELAY  = 30.0    # backoff cap

# The window above only ever sees loops FASTER than itself: a failure cycle
# longer than RESPAWN_WINDOW_S / RESPAWN_MAX_IN_WIN (~24s) drops its own history
# on the next prune, so the counter never reaches the threshold and the guard
# never fires. v2026.9.11 made that reachable: hermes_startup_watchdog.py (new)
# os._exit(75)s a gateway that hasn't reached a live event loop in 300s, which
# is a ~5-minute cycle — the bot never answers, /health stays 200, and the only
# symptom is one log line every 5 minutes, forever. Upstream hit the same shape
# and says so in gateway/restart_loop_guard.py: "A fixed-window prune only sees
# cycles faster than the window (a slower loop drops its history every boot and
# never trips)". So we also CHAIN exits that are close together AND short-lived.
# Both conditions matter: the gap bound keeps unrelated failures days apart from
# chaining, and the uptime bound means a gateway that actually served for a
# while (an in-band /restart, say) breaks the chain instead of extending it.
RESPAWN_CHAIN_GAP_S    = 1800   # exits further apart than this start a new chain
RESPAWN_CHAIN_UPTIME_S = 600    # an exit after MORE uptime than this breaks the chain
RESPAWN_MAX_CHAIN      = 8      # give up after this many chained short-lived exits


# v2026.8.27's cross-profile ownership gate (gateway/run.py) logs this and
# exits 1 rather than displacing a PID it cannot attribute to this HERMES_HOME.
REPLACE_REFUSED_MARKER = "Refusing --replace"


class LogBuffer(deque):
    """The Logs panel's ring buffer. Lines stay plain strings (the supervisor
    matches exit text in them); a parallel deque records which lines are
    Hermes' own output, so /setup can tell them apart from the template's."""

    def __init__(self, maxlen: int):
        super().__init__(maxlen=maxlen)
        self.from_hermes: deque[bool] = deque(maxlen=maxlen)

    def append(self, line: str, *, hermes: bool = False) -> None:
        super().append(line)
        self.from_hermes.append(hermes)

    def clear(self) -> None:
        super().clear()
        self.from_hermes.clear()


class Gateway:
    def __init__(self):
        from weakref import WeakSet

        self.proc: asyncio.subprocess.Process | None = None
        self.state = "stopped"
        self.logs = LogBuffer(maxlen=500)
        self.started_at: float | None = None
        self.restarts = 0
        # True while a deliberate stop()/restart()/reset is in flight, so the
        # exiting process's _drain() doesn't fire an auto-respawn that races the
        # intentional lifecycle.
        self._stopping = False
        # _stopping is reset when a new start begins, possibly before the old
        # process's stdout reaches EOF. Keep the stop verdict on the process
        # itself so that delayed drain cannot charge a planned SIGTERM as a
        # crash. Weak references avoid retaining an already-drained old child.
        self._planned_stops = WeakSet()
        # Processes whose Webapp answered at least once (_webapp_health_watcher).
        # Their exit 75 is a restart Hermes asked for (Settings ▸ System ▸
        # Restart, /restart), not a crash; one that never served may be Hermes'
        # own startup watchdog (exit 75 after 300 s without a live event loop),
        # which the crash-loop guard must keep counting.
        self._served = WeakSet()
        # Hermes' pages, as the health watcher last saw them: "starting",
        # "serving", "unavailable" (the gateway runs but its Webapp does not
        # answer: Hermes keeps the bots running and falls back to a private
        # listener when the Webapp cannot start, with one log line), or None
        # while no gateway runs.
        self.webapp_state: str | None = None
        # Consecutive failed Webapp probes (see WEBAPP_UNAVAILABLE_AFTER).
        self._webapp_misses = 0
        # Monotonic timestamps of recent unexpected exits (crash-loop guard).
        self._recent_exits: list[float] = []
        # Slow-loop guard: consecutive short-lived exits, and when the last one
        # landed. Monotonic (never wall clock) so an NTP step can't extend a chain.
        self._exit_chain = 0
        self._last_exit_at: float | None = None
        self._started_monotonic: float | None = None
        # Whether the operator wants a gateway running, independent of whether
        # one currently is. v0.23.4 clients (kanban workers, dashboard Cron "Run
        # now", named-profile Chat, a `hermes` command in the terminal) spawn
        # their own unsupervised `gateway run --idle-exit` whenever none is
        # running, and with a messaging channel enabled it never idles out —
        # so after Stop the bot kept answering while Setup said "stopped".
        # _stray_gateway_watcher() reconciles reality with this flag.
        self.desired_running = False

    async def start(self, *, reset_budget: bool = True):
        self.desired_running = True
        if self.proc and self.proc.returncode is None:
            return True
        # A manual Start/Restart (or boot) grants a fresh crash-loop budget; the
        # auto-respawn path passes reset_budget=False so repeated crashes keep
        # accumulating toward the give-up threshold.
        if reset_budget:
            self._recent_exits.clear()
            self._exit_chain = 0
            self._last_exit_at = None
        self.state = "starting"
        self._stopping = False
        try:
            env = build_hermes_env()
            # Hermes runs with or without an AI provider: provider, model and
            # channel setup live in its own UI, which asks for a provider itself.
            async with cfg_lock:
                try:
                    apply_template_config()
                except (OSError, ValueError) as exc:
                    # A damaged config.yaml is Hermes' to report; don't block the start on it.
                    self.logs.append(f"[gateway] template config defaults not applied: {exc}")
            # --replace: force-displace any existing gateway.pid lock holder
            # before claiming it. Without this, a lock left behind by a prior
            # incarnation this supervisor doesn't recognize as "our" dead
            # process (e.g. hermes' own dashboard spawns its own detached
            # `hermes gateway restart` via its native /api/gateway/restart
            # action, entirely outside this class's tracking) makes every
            # subsequent plain `hermes gateway` invocation refuse to start
            # ("Another gateway instance is already running"), which
            # _clear_stale_pidfile() can never self-heal since it only clears
            # a pid file matching the exact pid THIS supervisor just watched
            # die. --replace is hermes' own blessed fix for exactly this
            # class of stuck-lock — it force-kills whatever holds the lock
            # (graceful SIGTERM, escalating to SIGKILL) before claiming it.
            # --external-supervisor: tells hermes a process manager owns this
            # gateway. v2026.8.27 narrowed its self-stop guard from the inherited
            # _HERMES_GATEWAY marker to _is_supervised_gateway_process(), which
            # also requires a supervisor marker — none of systemd/launchd/s6
            # applies here, so without this flag the agent's own terminal and
            # execute_code tools will happily run `hermes gateway stop` on
            # themselves (they run in-process, so they satisfy the PID-file
            # ownership half). It does not change the exit-75 restart contract:
            # /restart already takes the via_service branch on container
            # detection (gateway/slash_commands.py), which this only ORs with.
            self.proc = await asyncio.create_subprocess_exec(
                "hermes", "gateway", "run", "--replace", "--external-supervisor",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env=env,
            )
            self.state = "running"
            self.started_at = time.time()
            self._started_monotonic = time.monotonic()
            asyncio.create_task(self._drain(self.proc))
            return True
        except Exception as e:
            self.state = "error"
            self.desired_running = False
            self.logs.append(f"[error] Failed to start: {e}")
            return False

    async def stop(self):
        self._stopping = True
        self.desired_running = False
        proc = self.proc
        if proc is not None:
            # The process may already have exited while its stdout is still
            # draining. Mark it even in that case before restart() calls start().
            self._planned_stops.add(proc)
        if not proc or proc.returncode is not None:
            self.state = "stopped"
            return
        self.state = "stopping"
        proc.terminate()
        try:
            # 70s, not 45s. The stop path is a chain, not one timeout:
            # `agent.cron_drain_timeout` (30) waits out an in-flight cron job,
            # + CRON_DRAIN_CLEANUP_RESERVE_S (10), + the new v2026.8.31
            # `gateway.signal_interrupt_grace_timeout`, + adapter teardown (~5s
            # each for Telegram/Discord/Slack) + a bounded MCP shutdown + a
            # PASSIVE WAL checkpoint in SessionDB.close(). With a cron job in
            # flight that runs ~56s, so 45s landed our SIGKILL mid-teardown.
            # v2026.8.31 sizes its OWN supervisors at
            # max(60, max(drain, cron+10) + 30) = 70s
            # (gateway/restart.py resolve_systemd_timeout_stop_sec) and raised
            # its orphan-reaper grace 5s -> 30s after a SIGKILL during that
            # checkpoint corrupted state.db (the 2026-08-31 incident named in
            # hermes_cli/gateway.py). Matching 70 puts us BEHIND hermes' own 60s
            # shutdown watchdog, which hard-exits and releases the pid file and
            # lock itself — so this SIGKILL should now never fire, and the
            # pid-file mess _clear_stale_pidfile() mops up stops happening.
            # On a container stop Railway's own grace period is the real
            # deadline; this bound only governs Restart / config-save.
            await asyncio.wait_for(proc.wait(), timeout=70)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
        self.state = "stopped"
        self.started_at = None

    async def restart(self):
        await self.stop()
        self.restarts += 1
        return await self.start()

    async def _drain(self, proc: asyncio.subprocess.Process):
        assert proc.stdout
        async for raw in proc.stdout:
            line = ANSI_ESCAPE.sub("", raw.decode(errors="replace").rstrip())
            self.logs.append(line, hermes=True)
        # Pipe EOF can arrive before asyncio has published returncode. Wait for
        # the process verdict so a native stop (exit 0) is not mistaken
        # for an unexpected exit and immediately respawned.
        rc = await proc.wait()
        planned_stop = proc in self._planned_stops
        self._planned_stops.discard(proc)
        # Ignore the drain of a process we've already replaced (e.g. via restart()).
        if proc is not self.proc:
            return
        # A deliberate stop()/restart()/reset owns its own lifecycle — don't respawn.
        if planned_stop or self._stopping:
            return
        # A native stop (`hermes gateway stop`, e.g. typed in Hermes' terminal)
        # writes a planned-stop marker before signalling the gateway. A clean stop exits 0; respect that verdict
        # even though this wrapper did not initiate the stop itself. Restarts
        # still exit 75, while crashes and unexpected signals exit nonzero.
        if rc == 0:
            self.state = "stopped"
            self.started_at = None
            self.desired_running = False
            self.logs.append("[gateway] exited cleanly — stopped")
            return
        # Exit 78 = GATEWAY_FATAL_CONFIG_EXIT_CODE (gateway/restart.py): a
        # config error that no retry can fix — an invalid multiplexer config, or
        # every enabled platform failing non-retryably. Upstream's own generated
        # systemd unit pairs Restart=always with
        # RestartPreventExitStatus=78 for exactly this, and deliberately does
        # NOT use 78 when the failure is mixed/transient, so honouring it here
        # cannot suppress a recoverable restart. Respawning would just burn the
        # crash-loop budget on the same error and bury the reason.
        if rc == 78:
            self.state = "crashed"
            self.desired_running = False
            # v0.23.4 adds new 78 sources: a profile claimed by another host
            # ($HERMES_HOME/profiles_run_elsewhere/<profile>.json, e.g. from a
            # restored desktop backup) and a WhatsApp passkey challenge, which
            # cannot be completed from Railway, on a WhatsApp-only gateway.
            # v1.0.x adds three more: an invalid gateway.api_port
            # (gateway/run_runtime_listener.py), the gateway's own listener
            # refusing to start because the public URL turns on sign-in with
            # no provider (gateway/run_bootstrap.py; build_hermes_env() pairs the
            # URL with basic-auth credentials, so it needs a hand-made change),
            # and a dependency repair out of retries (hermes_cli/venv_sync.py;
            # unreachable while the image is stamped update_mechanism=external).
            msg = ("[gateway] exited (code 78: fatal config) — not respawning. "
                   "Check the Logs panel for the reason (an invalid platform, "
                   "multiplexer or gateway.api_port setting, a profile marked as "
                   "running elsewhere, a WhatsApp passkey challenge, a sign-in "
                   "sign-in setting, or a dependency repair that needs "
                   "`hermes pm repair`), fix it, then Start the gateway.")
            self.logs.append(msg)
            print(msg, flush=True)
            return
        if rc == 75 and proc in self._served:
            # A restart Hermes asked for (its Restart button, /restart) from a
            # gateway that was up and serving: bring it straight back, outside
            # the crash-loop budget.
            self.state = "starting"
            msg = "[gateway] Hermes asked for a restart (exit 75) — restarting"
            self.logs.append(msg)
            print(msg, flush=True)
            asyncio.create_task(self._restart_requested(proc.pid))
            return
        # Unexpected exit: in-band `/restart` (exit 75), a crash, or an OOM kill.
        # On Railway nothing else brings the gateway back, so we supervise it.
        self.state = "error"
        # print() as well as the ring buffer: an unexpected exit is the one
        # supervisor event worth having in `railway logs` without opening /setup.
        self.logs.append(f"[gateway] exited (code {rc}) — supervising restart")
        print(f"[gateway] exited (code {rc}) — supervising restart", flush=True)
        asyncio.create_task(self._supervise_respawn(proc.pid))

    async def _supervise_respawn(self, dead_pid: int | None):
        # Crash-loop guard: count unexpected exits inside a rolling window and
        # give up (rather than hammer) once they exceed the threshold.
        now = time.monotonic()
        self._recent_exits = [t for t in self._recent_exits if now - t < RESPAWN_WINDOW_S]
        self._recent_exits.append(now)
        # Chain short-lived exits that arrive close together (see RESPAWN_CHAIN_*).
        uptime = now - self._started_monotonic if self._started_monotonic is not None else 0.0
        gap = now - self._last_exit_at if self._last_exit_at is not None else None
        if uptime > RESPAWN_CHAIN_UPTIME_S or (gap is not None and gap > RESPAWN_CHAIN_GAP_S):
            self._exit_chain = 1
        else:
            self._exit_chain += 1
        self._last_exit_at = now
        if len(self._recent_exits) > RESPAWN_MAX_IN_WIN or self._exit_chain > RESPAWN_MAX_CHAIN:
            self.state = "crashed"
            self.desired_running = False
            if self._exit_chain > RESPAWN_MAX_CHAIN:
                detail = (f"{self._exit_chain} short-lived exits in a row "
                          f"(each under {RESPAWN_CHAIN_UPTIME_S}s of uptime)")
            else:
                detail = f"{len(self._recent_exits)} exits in {RESPAWN_WINDOW_S}s"
            msg = (f"[gateway] crash-looping ({detail}) — giving up auto-restart. "
                   f"Check the Logs panel, fix the cause, then Start/Restart the gateway.")
            self.logs.append(msg)
            # print() too: a give-up is the terminal state of the supervisor and
            # must be visible in `railway logs` without opening /setup.
            print(msg, flush=True)
            return
        attempt = max(len(self._recent_exits), self._exit_chain)
        delay = min(RESPAWN_BASE_DELAY * 2 ** (attempt - 1), RESPAWN_MAX_DELAY)
        self.logs.append(f"[gateway] restarting in {int(delay)}s (attempt {attempt})")
        await asyncio.sleep(delay)
        # Re-check the deliberate-lifecycle conditions AFTER the backoff sleep: a
        # Stop, Reset, or shutdown issued during the wait must win over the respawn.
        if self._stopping:
            self.logs.append("[gateway] restart cancelled (stopped/reconfigured)")
            return
        if self.proc and self.proc.returncode is None:
            return  # a manual Start already brought a live gateway back
        # Clear a pid file left stale by a hard crash (SIGKILL/OOM skips hermes'
        # atexit cleanup) so the respawn's own O_EXCL pid claim can't bail with
        # "PID file race lost". Scoped to the pid we just buried — never disturbs
        # a live gateway's lock.
        self._clear_stale_pidfile(dead_pid)
        self._warn_if_replace_refused()
        self.restarts += 1
        await self.start(reset_budget=False)

    async def _restart_requested(self, dead_pid: int | None) -> None:
        if self._stopping or (self.proc and self.proc.returncode is None):
            return  # a Stop, Reset or manual Start already decided
        self._exit_chain = 0
        self._clear_stale_pidfile(dead_pid)
        self.restarts += 1
        await self.start(reset_budget=False)

    def _warn_if_replace_refused(self) -> None:
        """Surface v2026.8.27's `--replace` ownership gate, which no retry clears.

        The gate refuses to displace a live PID it cannot attribute to this
        HERMES_HOME and exits 1, so the respawn loop would otherwise burn its
        whole budget printing nothing an operator can act on. A container
        restart is the fix — start.sh sweeps the runtime records at boot.
        """
        recent = list(self.logs)[-30:]  # this exit's output, not the whole buffer
        if not any(REPLACE_REFUSED_MARKER in line for line in recent):
            return
        self.logs.append(
            "[gateway] hermes refused --replace: a live gateway holds the pid "
            "record and cannot be proven to belong to this profile. Redeploy "
            "the service to clear it (start.sh sweeps gateway.pid/lock/sock)."
        )

    def _clear_stale_pidfile(self, dead_pid: int | None) -> None:
        if dead_pid is None:
            return
        pid_file = Path(HERMES_HOME) / "gateway.pid"
        try:
            rec = json.loads(pid_file.read_text())
        except Exception:
            return
        if rec.get("pid") == dead_pid:
            try:
                pid_file.unlink()
                self.logs.append(f"[gateway] cleared stale pid file (pid {dead_pid})")
            except OSError:
                pass

    def serving_state(self) -> str | None:
        """Hermes' own verdict for our live child, from gateway_state.json.

        v0.23.4 publishes "running" (or "degraded" when some platform failed)
        only once adapters are connected; until then the record says
        "starting". Display only: a pid match against our live child is what
        makes the file trustworthy here — never use it to decide a respawn
        (it goes stale on a hard crash, see _supervise_respawn)."""
        proc = self.proc
        if proc is None or proc.returncode is not None:
            return None
        try:
            record = json.loads((Path(HERMES_HOME) / "gateway_state.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(record, dict) or record.get("pid") != proc.pid:
            return None
        state = record.get("gateway_state")
        return state if isinstance(state, str) else None

    def status(self) -> dict:
        uptime = int(time.time() - self.started_at) if self.started_at and self.state == "running" else None
        serving = self.serving_state() if self.state == "running" else None
        # Process spawned is not bot answering: show "starting" until Hermes
        # says it is serving, so a message sent during boot is not a surprise.
        reported = "starting" if self.state == "running" and serving not in ("running", "degraded") else self.state
        return {
            "state":    reported,
            "serving":  serving,
            "pid":      self.proc.pid if self.proc and self.proc.returncode is None else None,
            "uptime":   uptime,
            "restarts": self.restarts,
            # A gateway this supervisor did not start currently holds the root
            # pid record (see _stray_gateway_watcher); None when there is none.
            "foreign_pid": self.foreign_pid,
            "webapp": self.webapp_state if self.proc and self.proc.returncode is None else None,
        }

    foreign_pid: int | None = None


gw = Gateway()
cfg_lock = asyncio.Lock()
lifecycle_lock = asyncio.Lock()

STRAY_GATEWAY_POLL_S = 10.0
WEBAPP_HEALTH_POLL_S = 5.0
# How long a fresh gateway may take before its Webapp answers. Hermes binds it
# within seconds but only reports ready after MCP discovery (up to 120 s) and
# its warm-up gate (~20 s).
WEBAPP_START_GRACE_S = 180.0
# Failed probes in a row before Status says the pages are not answering. One
# probe is a 3 s timeout; Hermes serves the Webapp from the gateway's own event
# loop, so a single slow answer under load is not an outage (~10 s is).
WEBAPP_UNAVAILABLE_AFTER = 2


async def _check_webapp_health() -> None:
    """One pass of the Webapp health watcher (see Gateway.webapp_state)."""
    proc = gw.proc
    if proc is None or proc.returncode is not None:
        gw.webapp_state = None
        gw._webapp_misses = 0
        return
    try:
        response = await get_http_client().get(f"{HERMES_WEBAPP_URL}/api/health",
                                                timeout=httpx.Timeout(3.0, connect=1.0))
        answering = response.status_code == 200
    except httpx.RequestError:
        answering = False
    if answering:
        gw._served.add(proc)
        gw._webapp_misses = 0
        gw.webapp_state = "serving"
        return
    started = gw._started_monotonic or time.monotonic()
    if proc not in gw._served and time.monotonic() - started < WEBAPP_START_GRACE_S:
        gw.webapp_state = "starting"
        return
    gw._webapp_misses += 1
    if gw._webapp_misses < WEBAPP_UNAVAILABLE_AFTER:
        gw.webapp_state = gw.webapp_state or "starting"  # keep the last word until the next probe
        return
    if gw.webapp_state != "unavailable":
        msg = ("[gateway] Hermes is running but its pages are not answering. The Logs panel "
               "names the reason; Restart usually fixes it.")
        gw.logs.append(msg)
        print(msg, flush=True)
    gw.webapp_state = "unavailable"


async def _webapp_health_watcher() -> None:
    while True:
        await asyncio.sleep(WEBAPP_HEALTH_POLL_S)
        try:
            await _check_webapp_health()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # the watcher must never die quietly
            print(f"[gateway] Webapp health check failed: {exc!r}", flush=True)


async def _reconcile_stray_gateway() -> None:
    """One pass of the stray-gateway watcher (see Gateway.desired_running).

    A gateway is "stray" when it holds the root pid record but is not our
    child. Wanted running → Start: --replace displaces it and our supervised
    gateway takes over, so a crash is respawned again. Not wanted → a plain
    `hermes gateway stop`, which v0.23.4 refuses while a turn is in flight, so
    a Cron "Run now" or Kanban job finishes first and the stop lands on a
    later pass. Stop means all of Hermes, so a chat-only `--sessions-only`
    gateway a Hermes client started is stopped too (it would also serve the
    Webapp: the managed settings apply to every gateway). Hermes' own Restart
    updates desired_running in route_proxy, so both UIs agree on what the
    operator asked for."""
    if (preparation["state"] != "ready" or backup_lock.locked() or lifecycle_lock.locked()
            or gw.state in ("starting", "stopping", "error")):
        return  # maintenance, a lifecycle change or a pending respawn owns this moment
    try:
        pid = await asyncio.to_thread(_verified_root_gateway_pid)
    except (ImportError, OSError, RuntimeError, ValueError):
        return
    ours = gw.proc.pid if gw.proc is not None and gw.proc.returncode is None else None
    if pid is None or pid == ours:
        gw.foreign_pid = None
        return
    gw.foreign_pid = pid
    try:
        if await _native_gateway_action_busy(pid):
            return  # a native Start/Stop/Restart is still settling
    except (OSError, RuntimeError, ValueError, httpx.HTTPError):
        return
    async with lifecycle_lock:
        if gw.proc is not None and gw.proc.returncode is None:
            return
        if gw.desired_running:
            msg = f"[gateway] taking over a gateway started outside Setup (pid {pid})"
            gw.logs.append(msg)
            print(msg, flush=True)
            await gw.start()
            return
        rc, output = await _run_hermes_cli("gateway", "stop", timeout=GATEWAY_STOP_TIMEOUT)
        if rc == 0:
            msg = (f"[gateway] stopped a gateway started outside Setup (pid {pid}) "
                   "because the gateway is stopped in Setup")
            gw.foreign_pid = None
        else:
            msg = (f"[gateway] a gateway started outside Setup (pid {pid}) is busy; "
                   "it will be stopped when its current work finishes")
        if not gw.logs or gw.logs[-1] != msg:
            gw.logs.append(msg)
            print(msg, flush=True)


async def _stray_gateway_watcher() -> None:
    while True:
        await asyncio.sleep(STRAY_GATEWAY_POLL_S)
        try:
            await _reconcile_stray_gateway()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # the watcher must never die quietly
            print(f"[gateway] stray-gateway check failed: {exc!r}", flush=True)

# The admin server binds before volume preparation. Network-bound PM work must
# not consume Railway's pre-bind health deadline or leave users without progress.
preparation = {"state": "ready", "phase": "idle", "message": "", "warnings": [], "integrations": []}
_preparation_task: asyncio.Task | None = None
_preparation_mode = "startup"
PREPARATION_TIMEOUT = 900


async def _terminate_process_group(proc: asyncio.subprocess.Process) -> None:
    """Stop an owned command and any acquisition workers it launched."""
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        await asyncio.wait_for(proc.wait(), timeout=5)
    except asyncio.TimeoutError:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        await proc.wait()
    # The immediate process may have exited before its children did.
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


async def _prepare_hermes(mode: str) -> bool:
    global _preparation_mode
    _preparation_mode = mode
    preparation.update(state="running", phase="starting", message="Preparing Hermes data and dependencies…",
                       warnings=[], integrations=[], requires_restore=False)
    proc = None
    readers = []
    failure_reason: list[str] = []
    last_plain_line: list[str] = []
    try:
        proc = await asyncio.create_subprocess_exec(
            os.environ.get("HERMES_PYTHON", sys.executable),
            "-E", "-s", str(Path(__file__).parent / "template_helpers" / "prepare_hermes.py"), "--mode", mode,
            # TMPDIR: build_hermes_env() pins /tmp for the children; the worker
            # needs it too. Without one, Hermes points every profile child env
            # (migrator, integration checks, v1.0.x default-plugin installs) at
            # $HERMES_HOME/cache/scratch on the volume and spawns a detached
            # scratch pruner (hermes_constants.apply_scratch_tmp_env); an inherited
            # value is respected.
            env={"TMPDIR": "/tmp",
                 **{k: v for k, v in os.environ.items()
                    if k != CONFIG_IGNORED_KEY
                    and (k != CONFIG_BACKEND_KEY or v.strip().lower() in ("", "file"))},
                 "HERMES_HOME": HERMES_HOME},
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )

        async def drain(stream, *, events=False):
            async for raw in stream:
                line = raw.decode(errors="replace").rstrip()
                print(f"[preparation] {line}", flush=True)
                if not events:
                    if line.strip():
                        last_plain_line[:] = [line.strip()]
                    continue
                try:
                    event = json.loads(line)
                except ValueError:
                    if line.strip():
                        last_plain_line[:] = [line.strip()]
                    continue
                if not isinstance(event, dict):
                    continue
                if event.get("phase") == "failed" and event.get("message"):
                    failure_reason.append(str(event["message"]))
                for key in ("phase", "message", "integrations", "warnings"):
                    if key in event:
                        preparation[key] = event[key]
                if event.get("warning"):
                    preparation["warnings"] = [*preparation["warnings"][-19:], str(event.get("message", event["warning"]))]

        readers = [asyncio.create_task(drain(proc.stdout, events=True)),
                   asyncio.create_task(drain(proc.stderr))]
        await asyncio.wait_for(asyncio.gather(proc.wait(), *readers), timeout=PREPARATION_TIMEOUT)
        if proc.returncode:
            # The worker reports why in its final "failed" event; keep that as
            # the headline instead of burying it in the warnings list.
            # A crash before any event (Hermes refusing to start, a traceback)
            # leaves its explanation as the last plain line it printed.
            reason = (failure_reason[-1] if failure_reason
                      else last_plain_line[-1][:300] if last_plain_line
                      else "Check the deployment logs before retrying.")
            raise RuntimeError(f"Preparation stopped: {reason}")
        preparation.update(state="ready", phase="complete", message="Hermes preparation complete.")
        return True
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        message = (f"Preparation exceeded {PREPARATION_TIMEOUT} seconds. Check deployment logs and retry."
                   if isinstance(exc, asyncio.TimeoutError) else str(exc))
        preparation.update(state="failed", phase="failed", message=message)
        print(f"[preparation] ERROR: {message}", flush=True)
        return False
    finally:
        # Includes PM workers/git children: an orphan must not publish later
        # while an operator retries or restores this volume.
        if proc is not None:
            await _terminate_process_group(proc)
        for reader in readers:
            reader.cancel()
        await asyncio.gather(*readers, return_exceptions=True)


# ── Loopback HTTP client ──────────────────────────────────────────────────────
# Shared async HTTP client for the reverse proxy and hermes_api(). Created
# lazily so it picks up the running event loop, torn down in lifespan.
_http_client: httpx.AsyncClient | None = None


def get_http_client() -> httpx.AsyncClient:
    global _http_client
    if _http_client is None:
        _http_client = httpx.AsyncClient(
            timeout=httpx.Timeout(30.0, connect=5.0),
            follow_redirects=False,
            # Every call is loopback to Hermes. With the default
            # trust_env an HTTP(S)_PROXY / ALL_PROXY Railway variable would
            # send them to that proxy, and every proxied page would fail.
            trust_env=False,
        )
    return _http_client




# ── Route handlers ────────────────────────────────────────────────────────────
async def page_index(request: Request):
    if err := guard(request): return err
    return templates.TemplateResponse(request, "index.html")


async def route_health(request: Request):
    return JSONResponse({"status": "ok", "gateway": gw.state, "preparation": preparation["state"]})


async def _hermes_storage_status() -> dict[str, str]:
    """Hermes' own bounded state.db check, without making /setup depend on it.

    Only its storage verdict and the documented `corrupt` reason are copied;
    never the larger upstream status payload. "unknown" while Hermes is down."""
    unknown = {"status": "unknown"}
    try:
        response = await hermes_api("GET", "/api/status", timeout=3.0)
        if response.status_code != 200:
            return unknown
        payload = response.json()
    except (httpx.RequestError, ValueError):
        return unknown
    components = payload.get("components") if isinstance(payload, dict) else None
    storage = components.get("storage") if isinstance(components, dict) else None
    if not isinstance(storage, dict) or storage.get("status") not in {"ok", "degraded"}:
        return unknown
    result = {"status": storage["status"]}
    if storage["status"] == "degraded" and storage.get("reason") == "corrupt":
        result["reason"] = "corrupt"
    return result


def _volume_usage() -> dict[str, int] | None:
    """Space on the volume that holds $HERMES_HOME: read from the filesystem, so
    it works while Hermes is stopped — exactly when a full volume is the cause."""
    try:
        usage = shutil.disk_usage(HERMES_HOME)
    except OSError:
        return None
    return {"total": usage.total, "used": usage.used, "free": usage.free}


def _profile_config_paths() -> list[Path]:
    """Read-only roster for upgrade notices; never follow profile links."""
    root = Path(HERMES_HOME)
    configs = [root / "config.yaml"]
    profiles = root / "profiles"
    try:
        if not profiles.is_symlink() and profiles.is_dir():
            tombstones = profiles / ".deleted"
            has_tombstones = not tombstones.is_symlink() and tombstones.is_dir()
            for entry in profiles.iterdir():
                if entry.name == "default" or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", entry.name):
                    continue
                if entry.is_symlink() or not entry.is_dir():
                    continue
                marker = tombstones / entry.name
                if has_tombstones and (marker.is_symlink() or marker.exists()):
                    continue
                configs.append(entry / "config.yaml")
    except OSError:
        pass  # Informational notice only; Status remains available.
    return configs


def _hindsight_configured() -> bool:
    for path in _profile_config_paths():
        try:
            cfg = _read_config_for_write(path)
        except (OSError, ValueError):
            continue
        memory = cfg.get("memory")
        if isinstance(memory, dict) and str(memory.get("provider") or "").strip().lower() == "hindsight":
            return True
    return False


def _email_authserv_missing() -> list[str]:
    from gateway.config import PlatformConfig
    from gateway.config_loader import merge_platform_sections

    profiles = []
    for path in _profile_config_paths():
        try:
            cfg = _read_config_for_write(path)
            env = read_env(path.with_name(".env"))
            legacy = _file_snapshot(path.with_name("gateway.json"))
            base = json.loads(legacy[0].decode("utf-8-sig")) if legacy else {}
            if not isinstance(base, dict):
                base = {}
            platforms = merge_platform_sections(cfg, cfg.get("gateway"), base, also=frozenset({"email"}))
            email = PlatformConfig.from_dict(platforms.get("email", {})).extra
        except (OSError, ValueError):
            continue
        if path.parent == Path(HERMES_HOME):
            env = {**os.environ, **env}
        enabled = env.get("EMAIL_ADDRESS") or email.get("address")
        required = email.get("require_authenticated_sender")
        if required is None:
            required = str(env.get("EMAIL_TRUST_FROM_HEADER", "")).lower() not in {"1", "true", "yes", "on"}
        if enabled and required and not str(email.get("authserv_id") or env.get("EMAIL_AUTHSERV_ID", "")).strip():
            profiles.append("default" if path.parent == Path(HERMES_HOME) else path.parent.name)
    return profiles


async def api_status(request: Request):
    if err := guard(request): return err
    return JSONResponse({"gateway": gw.status(), "hermes_version": HERMES_VERSION,
                         "template_release": TEMPLATE_RELEASE,
                         "storage": await _hermes_storage_status(),
                         "disk": _volume_usage(),
                         "preparation": preparation,
                         "hindsight_configured": _hindsight_configured(),
                         "email_authserv_missing": _email_authserv_missing(),
                         # None when running; a dict (possibly with null fields)
                         # when hermes' ESTOP sentinel is engaged — see
                         # estop_state() for why a green panel would otherwise
                         # be actively misleading.
                         "paused": estop_state(),
                         "run_elsewhere": _run_elsewhere_notice()})


# What Hermes says is configured, shown read-only on /setup. Hermes' own UI is
# the only place these are changed (since v1.0.3/2), so /setup never parses
# Hermes' files or keeps a provider list of its own: it asks Hermes, through the
# two routes the Webapp's own Settings ▸ Providers and Connections ▸ Messaging
# pages call (GET /api/model/options?explicit_only=1 has a generated,
# contract-tested type upstream). Reading them is not free: model options can
# probe the current custom endpoint for a few seconds, so read on demand and
# cache briefly; never poll.
OVERVIEW_CACHE_S = 30.0
_overview_cache: tuple[float, dict] | None = None


def _overview_providers(options: dict) -> list[dict]:
    rows = options.get("providers") if isinstance(options.get("providers"), list) else []
    providers = []
    for row in rows:
        if not isinstance(row, dict) or row.get("authenticated") is False:
            continue
        slug = str(row.get("slug") or "").strip()
        providers.append({"id": slug, "name": str(row.get("name") or slug), "current": bool(row.get("is_current"))})
    return providers


def _overview_connections(platforms: dict) -> list[dict]:
    rows = platforms.get("platforms") if isinstance(platforms.get("platforms"), list) else []
    connections = []
    for row in rows:
        if not isinstance(row, dict) or not (row.get("enabled") or row.get("configured")):
            continue
        connections.append({
            "id": str(row.get("id") or ""),
            "name": str(row.get("name") or row.get("id") or ""),
            "enabled": bool(row.get("enabled")),
            "state": row.get("state") if isinstance(row.get("state"), str) else None,
            "error": row.get("error_message") if isinstance(row.get("error_message"), str) else None,
        })
    return connections


async def _read_hermes_overview() -> dict:
    try:
        options, platforms = await asyncio.gather(
            hermes_api("GET", "/api/model/options?explicit_only=1", timeout=10.0),
            hermes_api("GET", "/api/messaging/platforms", timeout=10.0),
        )
    except httpx.RequestError:
        if gw.webapp_state == "unavailable":
            return {"available": False, "reason": "Hermes is running, but its pages are not answering. "
                                                  "Check Logs; Restart usually fixes it."}
        return {"available": False, "reason": "Hermes is not running or still starting."}
    if options.status_code != 200 or platforms.status_code != 200:
        print(f"[overview] Hermes answered {options.status_code}/{platforms.status_code}", flush=True)
        return {"available": False, "reason": "Hermes did not return its settings. See Logs."}
    try:
        options_body, platforms_body = options.json(), platforms.json()
    except ValueError:
        return {"available": False, "reason": "Hermes returned an unexpected answer. See Logs."}
    if not isinstance(options_body, dict) or not isinstance(platforms_body, dict):
        return {"available": False, "reason": "Hermes returned an unexpected answer. See Logs."}
    model = options_body.get("model") if isinstance(options_body.get("model"), str) else ""
    provider = options_body.get("provider") if isinstance(options_body.get("provider"), str) else ""
    return {"available": True,
            "model": {"name": model, "provider": provider},
            "providers": _overview_providers(options_body),
            "connections": _overview_connections(platforms_body)}


async def api_hermes_overview(request: Request):
    if err := guard(request): return err
    global _overview_cache
    now = time.monotonic()
    if (request.query_params.get("refresh") != "1" and _overview_cache is not None
            and now - _overview_cache[0] < OVERVIEW_CACHE_S):
        return JSONResponse(_overview_cache[1])
    payload = await _read_hermes_overview()
    _overview_cache = (now, payload) if payload.get("available") else None
    return JSONResponse(payload)


def _run_elsewhere_notice() -> str | None:
    """Hermes' own explanation when the default profile is marked to run elsewhere.

    v0.23.4 reads $HERMES_HOME/profiles_run_elsewhere/<profile>.json (written by
    a plugin, so here it can only arrive inside a restored backup) and then
    exits 78 before reading any config: the gateway is not respawned and the
    reason would otherwise exist only in the Logs panel."""
    try:
        from hermes_cli.profiles_run_elsewhere import run_elsewhere_for_home
        marker = run_elsewhere_for_home(Path(HERMES_HOME))
        return marker.message() if marker is not None else None
    except Exception:
        return None


async def api_estop_resume(request: Request):
    """Clear the pause sentinel — the "Resume" control in the admin panel.

    Mirrors hermes' own `hermes resume` / `/pause off`, which is just
    ``disengage()`` unlinking ``$HERMES_HOME/ESTOP`` (agent/estop.py). hermes
    re-stats the sentinel on every check with no caching, so the next inbound
    message is served immediately — deliberately no gateway restart here, which
    would drop adapter connections for no reason.

    Resuming something that was never paused is a success, not an error: the
    button exists to guarantee the end state, and a 404 would be a confusing
    way to say "already running".
    """
    if err := guard(request): return err
    try:
        ESTOP_FILE.unlink()
    except FileNotFoundError:
        return JSONResponse({"ok": True, "resumed": False})
    except OSError as e:
        return JSONResponse({"error": f"Could not clear the pause: {e}"}, status_code=500)
    print("[estop] pause cleared from the admin panel", flush=True)
    return JSONResponse({"ok": True, "resumed": True})


async def api_logs(request: Request):
    if err := guard(request): return err
    lines = list(gw.logs)
    flags = list(getattr(gw.logs, "from_hermes", ()))
    # Logs marks each line as Hermes' own output or the template's.
    sources = ["hermes" if flag else "setup" for flag in flags] if len(flags) == len(lines) else []
    return JSONResponse({"lines": lines, "sources": sources})


async def api_gw_start(request: Request):
    if err := guard(request): return err
    async with lifecycle_lock:
        if err := guard(request): return err
        if await gw.start() is False:
            return JSONResponse({"error": "Hermes could not start. Check Logs."}, status_code=503)
    return JSONResponse({"ok": True})


async def api_gw_stop(request: Request):
    if err := guard(request): return err
    async with lifecycle_lock:
        if err := guard(request): return err
        _, error = await _gateway_maintenance_check()
        if error is not None:
            return error
        try:
            await _stop_gateway_for_maintenance()
        except (ImportError, OSError, RuntimeError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=503)
    return JSONResponse({"ok": True})


async def api_gw_restart(request: Request):
    if err := guard(request): return err
    async with lifecycle_lock:
        if err := guard(request): return err
        if await gw.restart() is False:
            return JSONResponse({"error": "Hermes could not start. Check Logs."}, status_code=503)
    return JSONResponse({"ok": True})


NATIVE_GATEWAY_ACTIONS = ("gateway-start", "gateway-stop", "gateway-restart", "gateway-migrate")
NATIVE_GATEWAY_LIFECYCLE_PATHS = frozenset({
    "/api/gateway/start", "/api/gateway/stop", "/api/gateway/restart",
    "/api/gateway/migrate", "/api/gateway/drain", "/api/webhooks/enable",
    # v0.23.4's "Move to a single Hermes" card (web_routers/backend_migration.py);
    # in a container its plan reports unsupported, but apply/restore still stop
    # and start gateways, so they share the lifecycle lock.
    "/api/gateway/migrate/backends/apply", "/api/gateway/migrate/backends/restore",
})
# Hermes' own restore/import routes (web_routers/ops.py, transfer.py; the Webapp's
# Backup & Transfer calls them).
# They run `hermes import` with the gateway live and skip
# everything Setup → Backup does around a restore: the pre-restore safety
# snapshot, stopping Hermes, the .env sanitising, pairing-dir consolidation and
# the restore-state record that survives a redeploy. Refused here so a restore
# always takes the safe path.
NATIVE_RESTORE_PATHS = frozenset({"/api/ops/import", "/api/ops/import-upload", "/api/ops/transfer/restore"})
NATIVE_SETUP_WRITE_PATHS = frozenset({"/api/config", "/api/env", "/api/model/set"})
NATIVE_GATEWAY_ONBOARDING_PATH = re.compile(r"/api/messaging/(?:telegram|whatsapp)/onboarding/[^/]+/apply")
GATEWAY_STOP_TIMEOUT = 70.0


def _verified_root_gateway_pid() -> int | None:
    """Read native live-process identity; ambiguity is never an absent gateway."""
    from gateway.status import get_running_pid, get_running_pid_identity_strict

    path = Path(HERMES_HOME) / "gateway.pid"
    identity = get_running_pid_identity_strict(path)
    scoped_pid = get_running_pid(path, cleanup_stale=False)
    if (identity[0] if identity is not None else None) != scoped_pid:
        raise RuntimeError("Gateway identity or home could not be verified. Check deployment logs before retrying.")
    return scoped_pid


async def _native_gateway_action_busy(gateway_pid: int | None) -> str | None:
    """Check Hermes' native action registry (Webapp Restart and friends) before
    maintenance stops the gateway. The registry lives in the gateway's own
    process, so a gateway that is not answering has none to consult: nothing
    can be in flight there, and every native action that outlives it still ends
    in our supervisor (exit 75), which maintenance holds off via _stopping."""
    if gateway_pid is None:
        return None
    for name in NATIVE_GATEWAY_ACTIONS:
        try:
            response = await hermes_api("GET", f"/api/actions/{name}/status?lines=1", timeout=3.0)
        except httpx.RequestError:
            return None
        if response.status_code != 200:
            raise RuntimeError("Could not verify Hermes' native actions. Wait a moment and retry.")
        payload = response.json()
        if (not isinstance(payload, dict) or payload.get("name") != name
                or not isinstance(payload.get("running"), bool)):
            raise RuntimeError("Native gateway action status is invalid; maintenance was not started.")
        if payload["running"]:
            # The manual restart fallback becomes the gateway itself. Its
            # action stays running forever; its verified PID is safe to stop.
            if name == "gateway-restart" and gateway_pid is not None and payload.get("pid") == gateway_pid:
                continue
            return name
    return None


async def _gateway_maintenance_check() -> tuple[int | None, Response | None]:
    """Called under lifecycle_lock, before stopping either child or importing."""
    try:
        pid = await asyncio.to_thread(_verified_root_gateway_pid)
        action = await _native_gateway_action_busy(pid)
    except (ImportError, OSError, RuntimeError, ValueError, httpx.RequestError) as exc:
        return None, JSONResponse({"error": str(exc)}, status_code=503)
    if action:
        return pid, JSONResponse({"error": f"Native {action} is still running. Wait for it to finish before retrying."}, status_code=409)
    return pid, None


async def _stop_gateway_for_maintenance() -> None:
    """Stop owned and native-detached root gateways, then prove safe absence."""
    deadline = time.monotonic() + GATEWAY_STOP_TIMEOUT
    await gw.stop()
    pid = await asyncio.to_thread(_verified_root_gateway_pid)
    if pid is not None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError("Gateway did not stop within its graceful shutdown limit. No restore or reload was started.")
        # v0.23.4 refuses a non-interactive `gateway stop` while sessions are
        # live (gateway_lifecycle_guards.refuse_while_sessions_live) unless
        # told to interrupt them. This is a deliberate maintenance stop.
        rc, output = await _run_hermes_cli("gateway", "stop", "--yes", timeout=remaining)
        if rc != 0:
            detail = " ".join(str(output or "").split())[-300:]
            raise RuntimeError("Native gateway stop failed. No restore or reload was started"
                               + (f": {detail}" if detail else "; check deployment logs."))
    # The native stop command may return after ten seconds while the gateway
    # continues draining. Exit zero alone is not authority to overwrite data.
    while await asyncio.to_thread(_verified_root_gateway_pid) is not None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError("Gateway is still draining. No restore or reload was started; retry once it stops.")
        await asyncio.sleep(min(0.2, remaining))


async def api_preparation_retry(request: Request):
    if err := guard(request): return err
    global _preparation_task
    if preparation.get("requires_restore"):
        return JSONResponse({"error": "Restore did not finish. Restore the pre-restore safety snapshot before starting Hermes."}, status_code=409)
    if preparation["state"] != "failed" or (_preparation_task and not _preparation_task.done()):
        return JSONResponse({"error": "Preparation is not waiting for a retry."}, status_code=409)
    preparation.update(state="running", phase="starting", message="Retrying Hermes preparation…")
    _preparation_task = asyncio.create_task(_initialize_hermes(_preparation_mode))
    return JSONResponse({"ok": True}, status_code=202)


# Settings files a Reset sets aside. The wizard-era Reset deleted .env and
# wiped the model block. Settings now live in Hermes' own UI, so Reset is a
# recovery tool (a bad setting that stops Hermes, with its Webapp down too):
# move Hermes' settings and keys aside — never delete them — and start Hermes
# from its own defaults, as on a new deployment. Chats, memory and skills stay.
RESET_SETTINGS_FILES = ("config.yaml", ".env", "auth.json")


async def api_config_reset(request: Request):
    if err := guard(request): return err
    if backup_lock.locked():
        return JSONResponse({"error": "Wait for the backup or restore to finish."}, status_code=409)
    async with backup_lock, lifecycle_lock:
        if err := guard(request): return err
        _, error = await _gateway_maintenance_check()
        if error is not None:
            return error
        try:
            await _stop_gateway_for_maintenance()
        except (ImportError, OSError, RuntimeError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=503)
        home = Path(HERMES_HOME)
        aside = BACKUP_DIR / time.strftime("settings-before-reset-%Y%m%dT%H%M%SZ", time.gmtime())
        try:
            aside.mkdir(parents=True, exist_ok=False)
            aside.chmod(0o700)
            for name in RESET_SETTINGS_FILES:
                if (home / name).exists():
                    os.replace(home / name, aside / name)
            example = Path(os.environ.get("HERMES_REPO_ROOT", "/opt/hermes/repo")) / "cli-config.yaml.example"
            _atomic_write_text(home / "config.yaml", example.read_text(encoding="utf-8"))
            _atomic_write_text(home / ".env", "")
        except OSError as exc:
            return JSONResponse({"error": f"Reset stopped part-way: {exc}. Hermes was left stopped; "
                                          f"the previous settings are in {aside}."}, status_code=500)
        print(f"[server] settings reset — previous settings kept in {aside}", flush=True)
        ok = await gw.start()
    return JSONResponse({"ok": True, "kept_in": str(aside.relative_to(home)), "started": ok is not False})


# ── Pairing ───────────────────────────────────────────────────────────────────
# Pending-request file format (hermes >= v0.15 / v2026.5.29.x, gateway/pairing.py):
# each `{platform}-pending.json` entry is keyed by a random opaque `entry_id`
# (secrets.token_hex), and the user-facing pairing code is stored only as a
# salted hash ({hash, salt, user_id, user_name, created_at}) — the plaintext
# code is never on disk. Our admin-approval flow is code-agnostic: the dashboard
# is already cookie-authed, so we approve by moving an entry from pending →
# approved keyed off that `entry_id` (round-tripped from the pending list as
# `code`), reading `user_id`/`user_name` straight from the entry. We must NOT
# uppercase that key — entry_ids are lowercase hex, and uppercasing them was
# what silently broke approve/deny on the v0.15 upgrade. Older plaintext-keyed
# entries still work here because we treat the key as an opaque handle.
def _pjson(path: Path) -> dict:
    try:
        return _read_pairing_json(path)
    except Exception:
        return {}


def _read_pairing_json(path: Path) -> dict:
    """Read a pairing object for a write; preserve malformed files for recovery."""
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {}
    except (json.JSONDecodeError, UnicodeError) as e:
        raise ValueError(f"invalid pairing JSON in {path.name}") from e
    if not isinstance(data, dict):
        raise ValueError(f"pairing JSON in {path.name} is not an object")
    return data


def _wjson(path: Path, data: dict):
    """Replace a pairing file only after a complete private, synced JSON write."""
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(data, indent=2, ensure_ascii=False)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.stem}-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(serialized)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_name, path)
    finally:
        Path(tmp_name).unlink(missing_ok=True)


# v0.23.4 serializes every pairing load→mutate→save behind an flock on
# <pairing dir>/.lock (PairingStore._locked, gateway/pairing.py), because the
# gateway, the dashboard and CLI processes all write the same JSON files. Our
# unlocked read-modify-write raced them: an approval landing between our read
# and our write was silently dropped. Take the same lock through hermes' own
# helper so the semantics (reentrancy, holder stamp, timeout) stay identical.
PAIRING_LOCK_TIMEOUT = 10.0


@contextmanager
def _pairing_store_lock(directory: Path):
    from gateway.pairing import _dir_lock_holder
    from hermes_cli.auth import _file_lock
    with _file_lock(directory / ".lock", _dir_lock_holder(directory), PAIRING_LOCK_TIMEOUT,
                    f"Timed out waiting for the pairing store lock ({directory})"):
        yield


async def _locked_pairing_change(directory: Path, change) -> Response:
    """Run a sync pairing mutation under the store lock, off the event loop."""
    def run():
        with _pairing_store_lock(directory):
            return change()
    try:
        return await asyncio.to_thread(run)
    except TimeoutError as e:
        return JSONResponse({"error": f"{e}. Retry in a moment."}, status_code=503)


def _platforms(suffix: str) -> list[str]:
    d = pairing_dir()
    if not d.exists(): return []
    return [f.stem.rsplit(f"-{suffix}", 1)[0] for f in d.glob(f"*-{suffix}.json")]


async def api_pairing_pending(request: Request):
    if err := guard(request): return err
    now = time.time()
    out = []
    for p in _platforms("pending"):
        for code, info in _pjson(pairing_dir() / f"{p}-pending.json").items():
            if now - info.get("created_at", now) <= PAIRING_TTL:
                out.append({"platform": p, "code": code,
                            "user_id": info.get("user_id",""), "user_name": info.get("user_name",""),
                            "age_minutes": int((now - info.get("created_at", now)) / 60)})
    return JSONResponse({"pending": out})


async def api_pairing_approve(request: Request):
    if err := guard(request): return err
    try: body = await request.json()
    except Exception: return JSONResponse({"error": "Invalid JSON"}, status_code=400)
    if err := guard(request): return err
    platform, code = body.get("platform",""), body.get("code","").strip()
    if not platform or not code:
        return JSONResponse({"error": "platform and code required"}, status_code=400)
    store = pairing_dir()

    def approve() -> Response:
        pending_path = store / f"{platform}-pending.json"
        approved_path = store / f"{platform}-approved.json"
        try:
            pending = _read_pairing_json(pending_path)
            approved = _read_pairing_json(approved_path)
        except (OSError, ValueError) as e:
            return JSONResponse({"error": f"Could not read pairing data: {e}"}, status_code=500)
        if code not in pending:
            return JSONResponse({"error": "Code not found"}, status_code=404)
        entry = pending[code]
        user_id = (entry.get("user_id") or "").strip() if isinstance(entry, dict) else ""
        if not user_id:
            # Malformed/legacy entry without a user_id — leave it in pending (we
            # haven't written the pop yet) rather than silently discarding it.
            return JSONResponse({"error": "Pending entry has no user_id"}, status_code=422)
        approved[user_id] = {"user_name": entry.get("user_name",""), "approved_at": time.time()}
        # Approval must be durable before deleting the pending request. If the
        # second write fails, a retry can finish cleanup without losing the grant.
        try:
            _wjson(approved_path, approved)
            del pending[code]
            _wjson(pending_path, pending)
        except (OSError, ValueError) as e:
            return JSONResponse({"error": f"Could not finish pairing approval; retry safely: {e}"}, status_code=500)
        return JSONResponse({"ok": True})

    return await _locked_pairing_change(store, approve)


async def api_pairing_deny(request: Request):
    if err := guard(request): return err
    try: body = await request.json()
    except Exception: return JSONResponse({"error": "Invalid JSON"}, status_code=400)
    if err := guard(request): return err
    platform, code = body.get("platform",""), body.get("code","").strip()
    store = pairing_dir()

    def deny() -> Response:
        p = store / f"{platform}-pending.json"
        try:
            pending = _read_pairing_json(p)
        except (OSError, ValueError) as e:
            return JSONResponse({"error": f"Could not read pairing data: {e}"}, status_code=500)
        if code in pending:
            del pending[code]
            try:
                _wjson(p, pending)
            except (OSError, ValueError) as e:
                return JSONResponse({"error": f"Could not deny pairing request: {e}"}, status_code=500)
        return JSONResponse({"ok": True})

    return await _locked_pairing_change(store, deny)


async def api_pairing_approved(request: Request):
    if err := guard(request): return err
    out = []
    for p in _platforms("approved"):
        for uid, info in _pjson(pairing_dir() / f"{p}-approved.json").items():
            out.append({"platform": p, "user_id": uid,
                        "user_name": info.get("user_name",""), "approved_at": info.get("approved_at",0)})
    return JSONResponse({"approved": out})


# These names mirror each platform's allowlist variable (PlatformEntry.
# allowed_users_env in its plugins/platforms/<name>/ manifest since v1.0.x).
# Entries for platforms that left core (feishu, dingtalk, wecom, weixin, qqbot,
# yuanbao) are their former in-core names; their catalog plugins are external and
# unverified here. The gateway authorizes pairing and static allowlists as a union. Removing a
# pairing row cannot honestly be called a revoke while another grant remains.
_PAIRING_ALLOWLIST_ENV = {
    "telegram": "TELEGRAM_ALLOWED_USERS", "discord": "DISCORD_ALLOWED_USERS",
    "whatsapp": "WHATSAPP_ALLOWED_USERS", "whatsapp_cloud": "WHATSAPP_CLOUD_ALLOWED_USERS",
    "slack": "SLACK_ALLOWED_USERS", "signal": "SIGNAL_ALLOWED_USERS",
    "email": "EMAIL_ALLOWED_USERS", "sms": "SMS_ALLOWED_USERS",
    "mattermost": "MATTERMOST_ALLOWED_USERS", "matrix": "MATRIX_ALLOWED_USERS",
    "dingtalk": "DINGTALK_ALLOWED_USERS", "feishu": "FEISHU_ALLOWED_USERS",
    "wecom": "WECOM_ALLOWED_USERS", "wecom_callback": "WECOM_CALLBACK_ALLOWED_USERS",
    "weixin": "WEIXIN_ALLOWED_USERS", "bluebubbles": "BLUEBUBBLES_ALLOWED_USERS",
    "qqbot": "QQ_ALLOWED_USERS", "yuanbao": "YUANBAO_ALLOWED_USERS",
    "buzz": "BUZZ_ALLOWED_USERS", "simplex": "SIMPLEX_ALLOWED_USERS",
}


def _pairing_matching_ids(platform: str, approved: dict, user_id: str) -> list[str]:
    """Use upstream's transitive phone/LID aliases for WhatsApp revocation."""
    if platform in {"whatsapp", "whatsapp_cloud"}:
        # LID mappings can make different numeric IDs the same person. A local
        # string comparison could leave a second approved alias authorized.
        from gateway.pairing import _matching_ids
        return _matching_ids(platform, approved, user_id)
    return [user_id] if user_id in approved else []


def _pairing_allowlist_ids(raw: str) -> set[str]:
    """Parse Hermes' CSV or JSON-list allowlist spellings conservatively."""
    raw = raw.strip()
    if raw.startswith("["):
        try:
            parsed = json.loads(raw)
        except ValueError:
            return {"*"}  # An unknown nonempty policy must block a false revoke.
        if isinstance(parsed, list):
            return {str(value).strip() for value in parsed if str(value).strip()}
        return {"*"}
    return {part.strip() for part in raw.split(",") if part.strip()}


def _pairing_config_allowlist_ids(value: object) -> set[str]:
    if value is None or value == "":
        return set()
    if isinstance(value, str):
        # Hermes expands ${VAR} / ${env:VAR} before authorization. Comparing a
        # raw template to a user ID would miss a live grant; fail closed.
        if "${" in value:
            return {"*"}
        return _pairing_allowlist_ids(value)
    if isinstance(value, list):
        if any(isinstance(item, (dict, list, bool)) or item is None for item in value):
            return {"*"}
        if any("${" in str(item) for item in value):
            return {"*"}
        return {str(item).strip() for item in value if str(item).strip()}
    # A malformed or unfamiliar nonempty policy must not certify a revoke.
    return {"*"}


# Platforms whose allowlist entries can name a user other than by the raw ID the
# pairing store holds. v1.0.x Discord accepts pasted mentions (`<@123>`,
# `<@!123>`), `user:123` and usernames resolved at connect
# (plugins/platforms/discord/adapter_live_gates.py, gateway/authz_mixin.py), so a
# revoke there can only warn that an allowlist entry may still admit the user.
ALLOWLIST_ALIAS_PLATFORMS = frozenset({"buzz", "simplex", "discord"})


def _pairing_revoke_grants(platform: str, user_id: str) -> tuple[list[str], list[str]]:
    """Return proven direct grants and separate context-dependent policies."""
    env = {**os.environ, **read_env(ENV_FILE)}
    platform_key = _PAIRING_ALLOWLIST_ENV.get(platform, f"{platform.upper()}_ALLOWED_USERS")
    candidates = [platform_key, "GATEWAY_ALLOWED_USERS"]
    blockers = []
    advisories = []
    for key in ("GATEWAY_ALLOW_ALL_USERS", platform_key.replace("_ALLOWED_USERS", "_ALLOW_ALL_USERS")):
        if env.get(key, "").strip().lower() in {"true", "1", "yes"}:
            blockers.append(key)
    for key in candidates:
        allowed = _pairing_allowlist_ids(env.get(key, ""))
        if "*" in allowed or _pairing_matching_ids(platform, dict.fromkeys(allowed), user_id):
            blockers.append(key)
        elif allowed and platform in ALLOWLIST_ALIAS_PLATFORMS:
            # Upstream also matches Buzz npub/hex, SimpleX display names and
            # (v1.0.x) Discord `<@id>`/`<@!id>`/`user:id` entries and usernames.
            # A raw ID alone cannot prove whether a different entry matches.
            advisories.append(key)
    # Group/chat/role rules may grant access in a different context, but a
    # configured group alone does not prove this DM user is admitted. Let the
    # admin remove the pairing row and report the possible remaining rule.
    if platform == "telegram":
        advisories.extend(key for key in ("TELEGRAM_GROUP_ALLOWED_USERS", "TELEGRAM_GROUP_ALLOWED_CHATS")
                          if env.get(key, "").strip())
    if platform == "discord" and env.get("DISCORD_ALLOWED_ROLES", "").strip():
        advisories.append("DISCORD_ALLOWED_ROLES")

    # Native dashboard and plugin settings can grant access independently of
    # the template's .env. Upstream authz_mixin reads these from platform extra.
    config = _read_config_for_write(Path(HERMES_HOME) / "config.yaml")
    gateway = config.get("gateway")
    platforms = gateway.get("platforms") if isinstance(gateway, dict) else None
    settings = platforms.get(platform) if isinstance(platforms, dict) else None
    extra = settings.get("extra") if isinstance(settings, dict) else None
    if isinstance(extra, dict):
        for key in ("allow_from", "allowed_users"):
            allowed = _pairing_config_allowlist_ids(extra.get(key))
            if "*" in allowed or _pairing_matching_ids(platform, dict.fromkeys(allowed), user_id):
                blockers.append(f"config.yaml gateway.platforms.{platform}.extra.{key}")
            elif allowed and platform in ALLOWLIST_ALIAS_PLATFORMS:
                advisories.append(f"config.yaml gateway.platforms.{platform}.extra.{key}")
        for key in ("group_allow_from", "group_allowed_chats", "groups", "allowed_roles"):
            if extra.get(key):
                advisories.append(f"config.yaml gateway.platforms.{platform}.extra.{key}")
    return blockers, advisories


async def api_pairing_revoke(request: Request):
    if err := guard(request): return err
    try: body = await request.json()
    except Exception: return JSONResponse({"error": "Invalid JSON"}, status_code=400)
    if err := guard(request): return err
    platform, uid = body.get("platform",""), body.get("user_id","")
    if not platform or not uid:
        return JSONResponse({"error": "platform and user_id required"}, status_code=400)
    store = pairing_dir()

    def revoke() -> Response:
        p = store / f"{platform}-approved.json"
        try:
            approved = _read_pairing_json(p)
            matching = _pairing_matching_ids(platform, approved, uid)
            if not matching:
                return JSONResponse({"error": "Pairing approval no longer exists"}, status_code=404)
            blockers, advisories = _pairing_revoke_grants(platform, uid)
        except (OSError, ValueError, ImportError) as e:
            return JSONResponse({"error": f"Could not verify pairing access safely: {e}"}, status_code=500)
        if blockers:
            return JSONResponse(
                {"error": f"Access may also be granted by {', '.join(blockers)}. Remove that rule in "
                          "Hermes settings or Railway variables, restart the gateway, then revoke the pairing approval."},
                status_code=409,
            )
        # v0.23.4's PairingStore.revoke() also invalidates the user's pending
        # codes: an unexpired code issued before the revoke would otherwise
        # re-grant access on approval without a fresh request. Written before
        # the approved record (as upstream does) so a failed write leaves the
        # revoke retryable. An unreadable pending file is reset, matching
        # upstream: nothing can tell which codes in it belong to this user.
        from gateway.pairing import _user_ids_match
        pending_path = store / f"{platform}-pending.json"
        try:
            pending = _read_pairing_json(pending_path)
            readable = True
        except ValueError:
            pending, readable = {}, False
        except OSError as e:
            return JSONResponse({"error": f"Could not read pending pairing requests: {e}"}, status_code=500)
        stale = [code for code, entry in pending.items()
                 if isinstance(entry, dict) and _user_ids_match(platform, str(entry.get("user_id", "")), uid)]
        for code in stale:
            del pending[code]
        try:
            if stale or not readable:
                if not readable:
                    print(f"[pairing] revoke {platform}:{uid}: {pending_path.name} unreadable; "
                          "discarding all pending codes", flush=True)
                _wjson(pending_path, pending)
            for approved_id in matching:
                del approved[approved_id]
            _wjson(p, approved)
        except (OSError, ValueError) as e:
            return JSONResponse({"error": f"Could not revoke pairing approval: {e}"}, status_code=500)
        result = {"ok": True, "scope": "pairing"}
        if advisories:
            result["warning"] = (
                "Pairing approval removed. Other access rules may still apply through "
                + ", ".join(advisories) + "."
            )
        return JSONResponse(result)

    return await _locked_pairing_change(store, revoke)


# ── Backup & Restore ─────────────────────────────────────────────────────────
# Thin wrapper around hermes' OWN `hermes backup` / `hermes import` CLI
# (hermes_cli/backup.py, verified against v2026.7.1) rather than reimplementing
# file selection: it already excludes code checkouts/caches/venvs/lock files
# from the walk, protects against zip-slip on extract, and — critically — skips
# re-writing gateway_state.json/gateway.pid/cron.pid/gateway.lock/processes.json
# even when present in the archive (_IMPORT_SKIP_NAMES). That's exactly the
# "don't let a foreign pid file wedge the supervisor" concern invariant 6
# already documents — we deliberately do not duplicate either behavior
# ourselves. Re-verify both on a future Hermes version bump, same as every
# other upstream-CLI assumption this template makes.
BACKUP_DIR = Path(HERMES_HOME) / "backups"   # hermes' own pre-update-backup convention;
                                              # this dir is itself in hermes' backup
                                              # exclusion list, so snapshots here never
                                              # bloat a future full backup.
PRE_RESTORE_KEEP = 3
BACKUP_SUBPROCESS_TIMEOUT = 600  # 10 min ceiling for both `hermes backup` and `hermes import`

# v2026.9.21 makes a partial archive an explicit result: the zip is kept, but
# `hermes backup` exits 1 so unattended timers never publish it as a success.
# The manual download endpoint intentionally still hands useful config/keys/
# memories to the operator with a warning; the pre-restore safety snapshot
# remains fail-closed on every non-zero rc.
BACKUP_INCOMPLETE_RC = 1

# hermes >= v2026.8.13 serializes backups across processes: `run_backup` takes a
# flock on $HERMES_HOME/.backup.lock with a 0.25s acquire timeout and, on a
# miss, raises SystemExit(2) after printing "another Hermes backup is already
# running". Our own asyncio `backup_lock` cannot prevent this — it only
# serializes OUR two callers, while hermes' snapshot path is reachable
# independently (e.g. `/backup snapshot` — `/snapshot` before v1.0.x — typed in the proxied Chat tab, or the native
# Hermes UI's own detached backup action). Distinguishing rc 2 matters most on
# the restore path, where a generic failure is reported as "could not create a
# complete pre-restore safety snapshot" — which reads as "your data is
# unbackupable" when the real cause is a quarter-second lock collision that
# succeeds on retry.
BACKUP_BUSY_RC = 2
# rc 2 alone is NOT sufficient evidence of a lock collision: argparse also exits
# 2 on an unrecognised flag (verified — `hermes backup --nonsense` -> rc 2).
# Our argv is fixed, so that can only happen if a future hermes renames `-o`,
# but then we would be telling the user "another backup is running" forever
# while the real problem is a broken CLI. Require upstream's marker text too and
# fall back to the generic failure (which prints the real output) otherwise —
# an upstream reword degrades to today's behaviour, never to a false diagnosis.
BACKUP_BUSY_MARKER = "already running"
BACKUP_BUSY_MESSAGE = ("Another Hermes backup or snapshot is running right now "
                       "(they cannot run at the same time). Try again in a moment.")


def _is_backup_busy(rc: int, output: str) -> bool:
    """True when `hermes backup` bailed because it lost the cross-process lock."""
    return rc == BACKUP_BUSY_RC and BACKUP_BUSY_MARKER in (output or "").lower()
SNAPSHOT_NAME_RE = re.compile(r"^pre-restore-\d+-[0-9a-f]+\.zip$")

backup_lock = asyncio.Lock()

# Backups you make use a short create request, a polled job, and a separate
# download: Railway closes an HTTP request after 5 minutes without response bytes,
# and creating the whole ZIP inside GET /download can exceed that. Since v1.0.3/2
# each is kept on the volume in its own folder (backups/manual/<id>/: the ZIP and its
# build log), like the automatic backups, so it survives redeploys; before, the ZIP
# sat on /tmp for 6 hours and every redeploy lost it. One rule for every kind of
# backup: each keeps its newest three (MANUAL_BACKUP_KEEP_READY, PRE_RESTORE_KEEP,
# pre_upgrade_backup.ARCHIVES_KEPT) and removes older ones to save space, and a new
# one is refused when the volume lacks room. Hermes never puts `backups/` in a
# backup, so backups never nest; the ZIP is named backup.zip, never Hermes' own
# "hermes-backup-" prefix, which `hermes backup` prunes in its output folder.
MANUAL_BACKUP_INDEX = BACKUP_DIR / ".template-manual-backup-jobs.json"
MANUAL_BACKUP_ROOT = BACKUP_DIR / "manual"
MANUAL_BACKUP_ID_RE = re.compile(r"^[0-9a-f]{24}$")
MANUAL_BACKUP_TIMEOUT = 30 * 60
MANUAL_BACKUP_KEEP_READY = 3
MANUAL_BACKUP_KEEP_RECORDS = 6   # the three kept, and a few failed ones that explain themselves
_manual_backup_start_lock = asyncio.Lock()
_manual_backup_task: asyncio.Task | None = None
_manual_backup_active_id: str | None = None
_manual_backup_downloads: set[str] = set()


def _manual_backup_paths(job_id: str) -> tuple[Path, Path, Path]:
    if not MANUAL_BACKUP_ID_RE.fullmatch(job_id):
        raise ValueError("Invalid backup job ID")
    directory = MANUAL_BACKUP_ROOT / job_id
    return directory, directory / "backup.zip", directory / "output.log"


def _manual_backup_jobs_read() -> list[dict]:
    try:
        mode = MANUAL_BACKUP_INDEX.lstat().st_mode
        if not stat.S_ISREG(mode):
            raise ValueError("Backup job state is not a regular file")
        data = json.loads(MANUAL_BACKUP_INDEX.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as exc:
        raise ValueError("Could not read backup job state safely") from exc
    if not isinstance(data, list) or any(
        not isinstance(job, dict)
        or not MANUAL_BACKUP_ID_RE.fullmatch(str(job.get("id", "")))
        or job.get("status") not in {"running", "ready", "failed", "expired"}
        or not isinstance(job.get("started_at"), (int, float))
        or (job.get("finished_at") is not None and not isinstance(job["finished_at"], (int, float)))
        for job in data
    ):
        raise ValueError("Backup job state has an unrecognized format")
    return data


def _manual_backup_jobs_write(jobs: list[dict]) -> None:
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    if not stat.S_ISDIR(BACKUP_DIR.lstat().st_mode):
        raise ValueError("Backup directory is not a real directory")
    _atomic_write_text(MANUAL_BACKUP_INDEX, json.dumps(jobs, separators=(",", ":")) + "\n")


def _manual_backup_remove_artifact(job_id: str) -> bool:
    if job_id in _manual_backup_downloads:
        return False
    directory, _, _ = _manual_backup_paths(job_id)
    if directory.is_symlink():
        raise ValueError("Backup job directory is linked")
    shutil.rmtree(directory, ignore_errors=True)
    return True


def _manual_backup_jobs_reconcile(jobs: list[dict]) -> list[dict]:
    """Explain interrupted or lost backups and keep the newest three, on every read."""
    now = time.time()
    changed = False
    jobs.sort(key=lambda job: float(job.get("started_at") or 0), reverse=True)
    for job in jobs:
        job_id = job["id"]
        _, archive, _ = _manual_backup_paths(job_id)
        if job["status"] == "running" and job_id != _manual_backup_active_id:
            job.update(status="failed", phase="failed", finished_at=now,
                       error="Backup was interrupted by a service restart. Create another backup.")
            _manual_backup_remove_artifact(job_id)
            changed = True
        elif job["status"] == "expired" and archive.is_file():
            # An older release (v1.0.3/1 and before) looks for these ZIPs on /tmp, so a
            # rollback marks ours expired; back here the file is still on the volume.
            job.update(status="ready", phase="ready", error=None)
            changed = True
        elif job["status"] == "ready" and not archive.is_file() and job_id not in _manual_backup_downloads:
            # Made before v1.0.3/2 kept backups on the volume (the ZIP was on /tmp),
            # or its file was removed outside Railway setup.
            job.update(status="expired", phase="expired",
                       error="Its file is gone: backups made before this release were lost on restart. "
                             "Create another backup.")
            changed = True
    for job in [item for item in jobs if item["status"] == "ready"][MANUAL_BACKUP_KEEP_READY:]:
        if _manual_backup_remove_artifact(job["id"]):     # older than the newest three
            jobs.remove(job)
            changed = True
    # A folder no record lists (an older release dropped the record after a rollback,
    # or a crash between the two writes) would hold a full copy forever. Start creates
    # the folder and its record with no await between them, so a just-started job is
    # never caught here; the age check is a second guard.
    listed = {job["id"] for job in jobs} | {_manual_backup_active_id} | _manual_backup_downloads
    if MANUAL_BACKUP_ROOT.is_dir() and not MANUAL_BACKUP_ROOT.is_symlink():
        for folder in MANUAL_BACKUP_ROOT.iterdir():
            try:
                stale = now - folder.lstat().st_mtime > 300
            except OSError:
                continue
            if (MANUAL_BACKUP_ID_RE.fullmatch(folder.name) and folder.name not in listed and stale
                    and folder.is_dir() and not folder.is_symlink()):
                shutil.rmtree(folder, ignore_errors=True)
    extra = len(jobs) - MANUAL_BACKUP_KEEP_RECORDS
    for job in [item for item in jobs if item["status"] in ("failed", "expired")][::-1]:   # oldest first
        if extra <= 0:
            break
        if _manual_backup_remove_artifact(job["id"]):
            jobs.remove(job)
            extra -= 1
            changed = True
    if changed:
        _manual_backup_jobs_write(jobs)
    return jobs


def _fmt_bytes(size: int) -> str:
    for unit in ("bytes", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "bytes" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GB"


def _manual_backup_room() -> tuple[int, int]:
    """(needed, free) bytes for one more backup on the volume: the automatic backup's
    estimate (template_helpers/pre_upgrade_backup.py), every file plus room for the
    largest database's snapshot and a margin."""
    from template_helpers.pre_upgrade_backup import FREE_SPACE_MARGIN, select_files
    files, _ = select_files(Path(HERMES_HOME))
    total = sum(size for _, _, size in files)
    largest_db = max((size for _, arc, size in files if arc.endswith(".db")), default=0)
    return total + largest_db + FREE_SPACE_MARGIN, shutil.disk_usage(BACKUP_DIR).free


def _manual_backup_job_update(job_id: str, **changes) -> dict:
    jobs = _manual_backup_jobs_read()
    job = next((item for item in jobs if item["id"] == job_id), None)
    if job is None:
        raise ValueError("Backup job record disappeared")
    job.update(changes)
    _manual_backup_jobs_write(jobs)
    return job


def _manual_backup_log_progress(job_id: str) -> tuple[str, int | None, int | None]:
    """Read only a bounded log tail; Hermes reports file counts every 500 files."""
    _, _, log_path = _manual_backup_paths(job_id)
    try:
        with log_path.open("rb") as stream:
            stream.seek(0, os.SEEK_END)
            stream.seek(max(0, stream.tell() - 64 * 1024))
            lines = stream.read().decode("utf-8", errors="replace").splitlines()
    except FileNotFoundError:
        return "preparing", None, None
    phase, completed, total = "scanning", None, None
    for line in lines:
        stripped = line.strip()
        if match := re.fullmatch(r"Backing up (\d+) files \.\.\.", stripped):
            phase, total = "archiving", int(match.group(1))
        elif match := re.fullmatch(r"(\d+)/(\d+) files \.\.\.", stripped):
            phase, completed, total = "archiving", int(match.group(1)), int(match.group(2))
    return phase, completed, total


def _manual_backup_job_public(job: dict) -> dict:
    status = job["status"]
    phase, completed, total = _manual_backup_log_progress(job["id"]) if status == "running" else (
        job.get("phase", status), job.get("completed_files"), job.get("total_files"))
    if status == "running" and job.get("phase") == "verifying":
        phase = "verifying"
    result = {key: job.get(key) for key in (
        "id", "status", "started_at", "finished_at", "size_bytes", "warning", "error"
    )}
    result.update(phase=phase, completed_files=completed, total_files=total,
                  elapsed_seconds=max(0, int((job.get("finished_at") or time.time()) - float(job["started_at"]))))
    if status == "ready":
        result["download_url"] = f"/setup/api/backup/jobs/{job['id']}/download"
    return result


def build_maintenance_env() -> dict[str, str]:
    """build_hermes_env() for the template's own maintenance CLI runs (stop, backup, import).

    v1.0.x boot bootstrap re-checks default catalog plugins on EVERY `hermes` start
    (boot_bootstrap._recheck_default_plugins) and may spawn a detached installer
    that writes plugins/, installs/ and config.yaml and takes no ownership lock,
    so `hermes import`'s exclusive maintenance does not keep it out. A restore's
    own pre-restore `hermes backup` could start one seconds before the import.
    Upstream's documented opt-out turns that off for these runs only; backup and
    import never install anything themselves. Preparation installs defaults instead.
    """
    return {**build_hermes_env(), "HERMES_DISABLE_LAZY_INSTALLS": "1"}


async def _run_hermes_cli(*args: str, timeout: float = BACKUP_SUBPROCESS_TIMEOUT) -> tuple[int, str]:
    """Run a `hermes <args>` subcommand, capturing combined stdout+stderr.

    Shares build_hermes_env() with the Gateway so the CLI sees keys saved in
    Hermes (not just our own os.environ). Never raises — like Gateway.start(),
    a failed spawn (missing binary, bad env)
    is reported as a (rc, message) pair so every caller gets one uniform error
    shape instead of an unhandled exception surfacing as a generic 500.
    """
    try:
        proc = await asyncio.create_subprocess_exec(
            "hermes", *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env=build_maintenance_env(),
            start_new_session=True,
        )
    except OSError as e:
        return 127, f"Could not launch hermes {' '.join(args)}: {e}"
    try:
        raw, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        await _terminate_process_group(proc)
        return 124, f"hermes {' '.join(args)} timed out after {timeout}s"
    except BaseException:
        await _terminate_process_group(proc)
        raise
    return proc.returncode, raw.decode(errors="replace")


async def _hermes_version() -> str:
    """Best-effort `hermes --version`, used only for the restore-time compat hint."""
    try:
        rc, out = await _run_hermes_cli("--version", timeout=15)
        return out.strip() if rc == 0 else "unknown"
    except Exception:
        return "unknown"


RESTORE_STATE_NAME = "template-restore-state.json"


def _restore_state() -> dict | None:
    snapshot = _file_snapshot(BACKUP_DIR / RESTORE_STATE_NAME)
    if snapshot is None:
        return None
    state = json.loads(snapshot[0].decode("utf-8"))
    if (not isinstance(state, dict) or state.get("phase") not in {"importing", "imported"}
            or not isinstance(state.get("snapshot"), str) or not SNAPSHOT_NAME_RE.fullmatch(state["snapshot"])):
        raise ValueError("Invalid restore recovery record. Keep the safety snapshots and check deployment logs.")
    return state


def _write_restore_state(state: dict | None) -> None:
    path = BACKUP_DIR / RESTORE_STATE_NAME
    if state is None:
        path.unlink(missing_ok=True)
    else:
        _atomic_write_text(path, json.dumps(state) + "\n")
    fd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _prune_pre_restore_snapshots(protected_name: str | None = None) -> None:
    pending = _restore_state()
    automatic_ids = _automatic_backup_ids()   # see there: never counted or deleted here
    snaps = sorted((p for p in BACKUP_DIR.glob("pre-restore-*.zip") if _file_id(p) not in automatic_ids),
                   key=lambda p: p.stat().st_mtime, reverse=True)
    for stale in snaps[PRE_RESTORE_KEEP:]:
        if stale.name == protected_name or (pending and stale.name == pending["snapshot"]):
            continue
        try:
            stale.unlink()
        except OSError:
            pass


def _sweep_stale_backup_tmpdirs() -> None:
    """Clean up /tmp/hermes-backup-* left behind by a client aborting a download
    mid-stream (the BackgroundTask cleanup then never runs). Safe: this prefix
    is only ever used by api_backup_download, and /tmp is ephemeral anyway —
    this just bounds growth across many downloads within one long-lived container.
    """
    for stale in Path(tempfile.gettempdir()).glob("hermes-backup-*"):
        shutil.rmtree(stale, ignore_errors=True)

    # v2026.8.13 made `hermes backup -o` atomic: it builds the archive at
    # `.<name>.<pid>-<tid>.partial` beside the target and os.replace()s it on a
    # clean close. Good change — a failed backup no longer leaves a truncated
    # zip — but a hard kill (OOM, redeploy mid-snapshot) strands the partial,
    # and it is invisible to every cleanup we have: both
    # _prune_pre_restore_snapshots() and api_backup_snapshots() glob
    # `pre-restore-*.zip`, which never matches a dot-prefixed name. Left alone
    # these accumulate on the volume forever.
    #
    # Age guard, not a blanket delete: our own calls are serialized by
    # backup_lock, but Hermes' UI has its own detached `hermes backup`
    # action, so a fresh partial may belong to a run that is still writing.
    # One hour is far beyond BACKUP_SUBPROCESS_TIMEOUT (10 min), so anything
    # older cannot still be in flight.
    cutoff = time.time() - 3600
    try:
        for partial in [*BACKUP_DIR.glob(".pre-restore-*.partial"), *BACKUP_DIR.glob(".pre-upgrade-*.partial"),
                        *BACKUP_DIR.glob(".pre-upgrade-*.db.tmp")]:
            try:
                if partial.stat().st_mtime < cutoff:
                    partial.unlink(missing_ok=True)
                    print(f"[backup] removed stale partial {partial.name}", flush=True)
            except OSError:
                pass
    except OSError:
        pass


# Which files `hermes backup` archives is decided by hermes' own walk policy
# (hermes_cli/backup.py: _EXCLUDED_DIRS, _in_excluded_root_dir, _should_exclude
# and the backup-staging pruner). _live_db_names() must agree with it exactly:
# a database we demand that hermes deliberately skips turns into a false
# "incomplete" that ABORTS a restore. This used to be a hand-kept mirror of four
# constant sets; every bump grew another mechanism, and v0.23.4 added three at
# once (runtime/provider-plugins snapshots, root-level secret caches and bridge
# logs, plus .hermes-backup-stage-<hex> staging dirs) — so it now calls the
# upstream predicates directly. build_hermes_image.py imports them at build
# time, so a rename upstream fails the image build rather than a restore.
def _hermes_backup_policy():
    from hermes_cli import backup as hermes_backup
    from hermes_cli.backup_staging import is_backup_staging
    return hermes_backup, is_backup_staging


def _in_excluded_root_dir(rel: Path) -> bool:
    """Hermes' own profile-root exclusion (`rel` is HERMES_HOME-relative)."""
    hermes_backup, _ = _hermes_backup_policy()
    return hermes_backup._in_excluded_root_dir(rel)


def _live_db_names() -> set[str]:
    """Home-relative paths of SQLite DBs that Hermes backup should contain.

    Was hardcoded to state.db. v2026.8.13 keeps adding databases beside it
    (cron/notepad.db is new; kanban.db, cron/executions.db, projects.db,
    response_store.db and verification_evidence.db already existed), and
    hermes' `_safe_copy_db` fails CLOSED — it drops a database it cannot
    snapshot from the archive while `hermes backup` still exits 0. A check
    naming only state.db therefore certifies an archive as sound while other
    databases are silently absent from it.

    Full paths matter: root and named profiles can each have response_store.db.
    A root copy must never hide a missing profile copy in a pre-restore snapshot.
    The legacy function name is retained for existing callers.
    """
    root = Path(HERMES_HOME)
    if not root.is_dir():
        raise OSError(f"Hermes home is not a readable directory: {root}")
    hermes_backup, is_backup_staging = _hermes_backup_policy()
    found: set[str] = set()

    def scan_error(error: OSError) -> None:
        raise error

    # Same walk as hermes' _iter_backup_files (os.walk(followlinks=False), the
    # root-only hermes-agent carve-out, profile-root trees, staging dirs), but
    # read-only: its own pruner also reclaims stale staging dirs. onerror is
    # mandatory: its default silently skips unreadable trees, which could
    # certify a partial safety snapshot as complete.
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False, onerror=scan_error):
        rel_dir = Path(dirpath).relative_to(root)
        is_root = rel_dir == Path(".")
        dirnames[:] = [
            name for name in dirnames
            if (name not in hermes_backup._EXCLUDED_DIRS or (name == "hermes-agent" and not is_root))
            and not hermes_backup._in_excluded_root_dir(rel_dir / name)
            and not is_backup_staging(Path(dirpath) / name)
        ]
        for name in filenames:
            if not name.endswith(".db"):
                continue
            rel = rel_dir / name
            if hermes_backup._should_exclude(rel):
                continue
            path = root / rel
            if stat.S_ISREG(path.lstat().st_mode):
                found.add(rel.as_posix())
    return found


def _incomplete_backup_reason(zip_path: Path) -> str | None:
    """Why `zip_path` is not a trustworthy backup, or None when it looks sound.

    `rc == 0` stopped proving that in hermes v2026.7.20: `_safe_copy_db`
    (hermes_cli/backup.py) lost its raw-copy fallback and now fails CLOSED, so a
    SQLite snapshot that can't be taken is DROPPED from the archive while
    `hermes backup` still exits 0 — the only trace is the word "incomplete" in
    its summary. That matters most for the pre-restore safety snapshot, the one
    copy standing between a bad restore and permanent data loss.

    We inspect the artifact rather than grepping the summary text, so an
    upstream reword can't silently disable the guard. state.db is required only
    when the live deployment actually has one — a bot that has never held a
    conversation legitimately has no session DB yet, and must still be able to
    back up.
    """
    try:
        with zipfile.ZipFile(zip_path) as zf:
            names = {Path(n).as_posix() for n in zf.namelist()}
    except Exception as e:
        return f"the archive could not be read back ({e})"
    try:
        missing = sorted(_live_db_names() - names)
    except OSError as e:
        # Download still returns the useful partial archive with a warning;
        # pre-restore treats this reason as a hard stop before changing data.
        return f"could not inspect live databases ({e})"
    if not missing:
        return None
    if "state.db" in missing:
        # Name the one users recognise first — it is the sessions/chat history.
        others = [m for m in missing if m != "state.db"]
        tail = f" (also {', '.join(others)})" if others else ""
        return f"state.db (sessions and chat history) is missing from the archive{tail}"
    return f"{', '.join(missing)} missing from the archive"


def _manual_backup_prepare_dir(job_id: str) -> Path:
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    MANUAL_BACKUP_ROOT.mkdir(mode=0o700, exist_ok=True)
    if not stat.S_ISDIR(MANUAL_BACKUP_ROOT.lstat().st_mode):
        raise ValueError("Backup directory is not a real directory")
    directory, archive, _ = _manual_backup_paths(job_id)
    directory.mkdir(mode=0o700)
    return archive


def _manual_backup_log_tail(job_id: str) -> str:
    _, _, log_path = _manual_backup_paths(job_id)
    try:
        with log_path.open("rb") as stream:
            stream.seek(0, os.SEEK_END)
            stream.seek(max(0, stream.tell() - 16 * 1024))
            return stream.read().decode("utf-8", errors="replace")
    except FileNotFoundError:
        return ""


def _manual_backup_failed(job_id: str, message: str) -> None:
    try:
        _manual_backup_job_update(job_id, status="failed", phase="failed",
                                  finished_at=time.time(), error=message)
    except (OSError, ValueError) as exc:
        print(f"[backup-job] could not persist failure for {job_id}: {exc}", flush=True)
    try:
        _manual_backup_remove_artifact(job_id)
    except (OSError, ValueError) as exc:
        print(f"[backup-job] could not remove failed artifact for {job_id}: {exc}", flush=True)
    print(f"[backup-job] {job_id} failed: {message}", flush=True)


async def _manual_backup_run(job_id: str) -> None:
    """Build one ZIP off-request so the browser never waits through generation."""
    global _manual_backup_active_id, _manual_backup_task
    _, archive, log_path = _manual_backup_paths(job_id)
    proc = None
    try:
        needed, free = await asyncio.to_thread(_manual_backup_room)
        if free < needed:
            _manual_backup_failed(job_id, f"Not enough free space on the volume for another backup: it needs about "
                                          f"{_fmt_bytes(needed)} and {_fmt_bytes(free)} is free. Remove an older "
                                          "backup, then try again.")
            return
        env = {**build_maintenance_env(), "PYTHONUNBUFFERED": "1"}
        with log_path.open("wb") as stream:
            os.fchmod(stream.fileno(), 0o600)
            proc = await asyncio.create_subprocess_exec(
                "hermes", "backup", "-o", str(archive),
                stdout=stream, stderr=asyncio.subprocess.STDOUT, env=env,
            )
            print(f"[backup-job] {job_id} started pid={proc.pid}", flush=True)
            try:
                rc = await asyncio.wait_for(proc.wait(), timeout=MANUAL_BACKUP_TIMEOUT)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
                _manual_backup_failed(job_id, "Backup exceeded 30 minutes. Check deployment logs and try again.")
                return

        output = _manual_backup_log_tail(job_id)
        if _is_backup_busy(rc, output):
            _manual_backup_failed(job_id, BACKUP_BUSY_MESSAGE)
            return
        incomplete_exit = rc == BACKUP_INCOMPLETE_RC and archive.is_file()
        if (rc != 0 and not incomplete_exit) or not archive.is_file():
            _manual_backup_failed(job_id, f"Hermes backup failed (exit {rc}). Check deployment logs and try again.")
            return

        _manual_backup_job_update(job_id, phase="verifying")
        def verify_archive() -> None:
            with zipfile.ZipFile(archive) as zf:
                if zf.testzip() is not None:
                    raise ValueError("Archive contains a damaged member")
        try:
            await asyncio.to_thread(verify_archive)
        except Exception:
            _manual_backup_failed(job_id, "Backup ZIP could not be read back. Nothing was offered for download.")
            return

        # Preserve the legacy endpoint's version hint and partial-backup checks.
        try:
            version = await _hermes_version()
            def add_manifest() -> None:
                with zipfile.ZipFile(archive, "a") as zf:
                    zf.writestr("template_manifest.json", json.dumps({
                        "hermes_version": version,
                        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                        "template": "hermes-agent-railway-template",
                    }))
            await asyncio.to_thread(add_manifest)
        except Exception as exc:
            print(f"[backup-job] {job_id} manifest hint skipped: {exc}", flush=True)

        warning_parts = []
        if incomplete_exit:
            warning_parts.append("Hermes reported that one or more files could not be included")
        if reason := await asyncio.to_thread(_incomplete_backup_reason, archive):
            warning_parts.append(reason)
        phase, completed, total = _manual_backup_log_progress(job_id)
        warning = "; ".join(warning_parts) or None
        _manual_backup_job_update(
            job_id, status="ready", phase="ready", finished_at=time.time(),
            completed_files=total if total is not None else completed,
            total_files=total, size_bytes=archive.stat().st_size, warning=warning,
        )
        print(f"[backup-job] {job_id} ready bytes={archive.stat().st_size} warning={bool(warning)}", flush=True)
        try:
            _manual_backup_jobs_reconcile(_manual_backup_jobs_read())
        except (OSError, ValueError) as exc:
            print(f"[backup-job] cleanup after {job_id} failed: {exc}", flush=True)
    except asyncio.CancelledError:
        if proc is not None and proc.returncode is None:
            proc.kill()
            await proc.wait()
        _manual_backup_failed(job_id, "Backup was interrupted by a service restart. Create another backup.")
        raise
    except Exception as exc:
        _manual_backup_failed(job_id, f"Could not finish backup: {exc}")
    finally:
        _manual_backup_active_id = None
        _manual_backup_task = None
        backup_lock.release()


async def api_backup_jobs_get(request: Request) -> Response:
    if err := guard(request): return err
    try:
        jobs = _manual_backup_jobs_reconcile(_manual_backup_jobs_read())
        return JSONResponse({"jobs": [_manual_backup_job_public(job) for job in jobs]},
                            headers={"Cache-Control": "private, no-store"})
    except (OSError, ValueError) as exc:
        return JSONResponse({"error": f"Could not inspect backup jobs: {exc}"}, status_code=500)


async def api_backup_jobs_start(request: Request) -> Response:
    global _manual_backup_active_id, _manual_backup_task
    if err := guard(request): return err
    async with _manual_backup_start_lock:
        try:
            jobs = _manual_backup_jobs_reconcile(_manual_backup_jobs_read())
            active = next((job for job in jobs if job["status"] == "running"), None)
            if active is not None:
                return JSONResponse({"job": _manual_backup_job_public(active)}, status_code=202,
                                    headers={"Cache-Control": "private, no-store"})
            if backup_lock.locked():
                return JSONResponse({"error": "A backup or restore is already in progress"}, status_code=409)
            await backup_lock.acquire()
            job_id = None
            try:
                job_id = secrets.token_hex(12)
                _manual_backup_prepare_dir(job_id)
                job = {"id": job_id, "status": "running", "phase": "preparing",
                       "started_at": time.time(), "finished_at": None,
                       "size_bytes": None, "warning": None, "error": None}
                jobs.insert(0, job)
                _manual_backup_jobs_write(jobs)
                _manual_backup_active_id = job_id
                _manual_backup_task = asyncio.create_task(_manual_backup_run(job_id))
            except Exception:
                _manual_backup_active_id = None
                _manual_backup_task = None
                try:
                    if job_id is not None:
                        _manual_backup_remove_artifact(job_id)
                except (OSError, ValueError) as exc:
                    print(f"[backup-job] could not clean failed start: {exc}", flush=True)
                finally:
                    backup_lock.release()
                raise
            return JSONResponse({"job": _manual_backup_job_public(job)}, status_code=202,
                                headers={"Cache-Control": "private, no-store"})
        except (OSError, ValueError) as exc:
            return JSONResponse({"error": f"Could not start backup: {exc}"}, status_code=500)


async def api_backup_job_delete(request: Request) -> Response:
    if err := guard(request): return err
    job_id = request.path_params.get("job_id", "")
    if not MANUAL_BACKUP_ID_RE.fullmatch(job_id):
        return JSONResponse({"error": "Invalid backup job ID"}, status_code=404)
    try:
        jobs = _manual_backup_jobs_reconcile(_manual_backup_jobs_read())
        job = next((item for item in jobs if item["id"] == job_id), None)
        if job is None:
            return JSONResponse({"error": "Backup job not found"}, status_code=404)
        if job["status"] == "running":
            return JSONResponse({"error": "Wait for this backup to finish before removing it."}, status_code=409)
        if not _manual_backup_remove_artifact(job_id):
            return JSONResponse({"error": "This backup is being downloaded. Try again when the download finishes."},
                                status_code=409)
        directory, _, _ = _manual_backup_paths(job_id)
        if directory.exists():
            raise OSError("Could not remove the prepared backup file")
        _manual_backup_jobs_write([item for item in jobs if item["id"] != job_id])
        return JSONResponse({"ok": True}, headers={"Cache-Control": "private, no-store"})
    except (OSError, ValueError) as exc:
        return JSONResponse({"error": f"Could not remove backup: {exc}"}, status_code=500)


async def api_backup_job_download(request: Request) -> Response:
    if err := guard(request): return err
    job_id = request.path_params.get("job_id", "")
    if not MANUAL_BACKUP_ID_RE.fullmatch(job_id):
        return JSONResponse({"error": "Invalid backup job ID"}, status_code=404)
    try:
        jobs = _manual_backup_jobs_reconcile(_manual_backup_jobs_read())
        job = next((item for item in jobs if item["id"] == job_id), None)
        if job is None:
            return JSONResponse({"error": "Backup job not found"}, status_code=404)
        if job["status"] != "ready":
            return JSONResponse({"error": "Backup is not available for download; check its status."}, status_code=409)
        directory, archive, _ = _manual_backup_paths(job_id)
        if directory.is_symlink() or not stat.S_ISREG(archive.lstat().st_mode):
            raise ValueError("Backup archive is not a regular file")
        headers = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}
        if job.get("warning"):
            headers["X-Backup-Warning"] = "Backup is incomplete: " + str(job["warning"])[:500]
        _manual_backup_downloads.add(job_id)
        return FileResponse(
            archive, filename=f"hermes-backup-{int(job['started_at'])}.zip",
            media_type="application/zip", headers=headers,
            background=BackgroundTask(_manual_backup_downloads.discard, job_id),
        )
    except (OSError, ValueError) as exc:
        return JSONResponse({"error": f"Could not download backup: {exc}"}, status_code=500)


async def api_backup_download(request: Request) -> Response:
    if err := guard(request): return err
    if backup_lock.locked():
        return JSONResponse({"error": "A backup or restore is already in progress"}, status_code=409)
    async with backup_lock:
        tmp_dir = tempfile.mkdtemp(prefix="hermes-backup-")
        zip_path = Path(tmp_dir) / "backup.zip"
        # NOTE: v2026.9.11 gave `hermes backup` a `-k/--keep` (default 3) that
        # DELETES older archives in the output directory. It is gated on the
        # output filename starting with hermes' own "hermes-backup-" prefix, so
        # "backup.zip" here is inert — but that is the only thing making it
        # inert. Do not rename these outputs to the upstream prefix shape.
        rc, output = await _run_hermes_cli("backup", "-o", str(zip_path))
        if _is_backup_busy(rc, output):
            shutil.rmtree(tmp_dir, ignore_errors=True)
            return JSONResponse({"error": BACKUP_BUSY_MESSAGE, "output": output[-2000:]},
                                status_code=409)
        # rc 1 with a real zip is v2026.9.21's explicit "archive kept, but
        # incomplete" result. It is useful for a MANUAL export and is surfaced
        # below with a warning. All other non-zero exits remain hard failures.
        incomplete_exit = rc == BACKUP_INCOMPLETE_RC and zip_path.exists()
        if (rc != 0 and not incomplete_exit) or not zip_path.exists():
            shutil.rmtree(tmp_dir, ignore_errors=True)
            return JSONResponse({"error": "Backup failed", "output": output[-2000:]}, status_code=500)

        # An exit-1 path is useful only if Hermes actually closed a readable
        # archive. Parsing the central directory is cheap and prevents us from
        # sending a truncated/corrupt file merely because it exists.
        try:
            with zipfile.ZipFile(zip_path) as zf:
                zf.infolist()
        except Exception as e:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            return JSONResponse(
                {"error": f"Backup archive could not be read back: {e}", "output": output[-2000:]},
                status_code=500,
            )

        # Best-effort manifest entry for the restore-time version hint — never
        # fails the download if this step errors.
        try:
            version = await _hermes_version()
            with zipfile.ZipFile(zip_path, "a") as zf:
                zf.writestr("template_manifest.json", json.dumps({
                    "hermes_version": version,
                    "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "template": "hermes-agent-railway-template",
                }))
        except Exception:
            pass

        filename = f"hermes-backup-{int(time.time())}.zip"
        headers = {}
        warning_parts: list[str] = []
        if incomplete_exit:
            # The omitted item may be a non-DB file, which the artifact-level DB
            # check below cannot name. Preserve that information even when every
            # live SQLite database is present.
            warning_parts.append("Hermes reported that one or more files could not be included")
        # Surface a partial archive instead of handing over a file the user
        # would only discover is incomplete when a restore fails. Warn rather
        # than block: config, keys and memories are still worth exporting even
        # when the session DB could not be snapshotted.
        if reason := _incomplete_backup_reason(zip_path):
            warning_parts.append(reason)
        if warning_parts:
            warning = "; ".join(warning_parts)
            print(f"[backup] incomplete archive — {warning}", flush=True)
            headers["X-Backup-Warning"] = f"Backup is incomplete: {warning}."
        return FileResponse(
            zip_path,
            filename=filename,
            media_type="application/zip",
            headers=headers,
            background=BackgroundTask(shutil.rmtree, tmp_dir, ignore_errors=True),
        )


def _file_id(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return st.st_dev, st.st_ino


def _automatic_backups() -> list[tuple[Path, os.stat_result]]:
    """The automatic backups taken when a release first starts on existing data
    (template_helpers/pre_upgrade_backup.py keeps the newest three), newest first."""
    from template_helpers.pre_upgrade_backup import ARCHIVE_GLOBS, ARCHIVE_RE
    found = []
    for pattern in ARCHIVE_GLOBS:
        for path in BACKUP_DIR.glob(pattern):
            if ARCHIVE_RE.match(path.name):
                try:
                    found.append((path, path.stat()))
                except OSError:
                    continue
    return sorted(found, key=lambda item: item[0].name.split("-to-")[0][-16:], reverse=True)


def _automatic_backup_ids() -> set[tuple[int, int]]:
    """Each automatic backup also has a `pre-restore-*` name, so an OLDER release's Setup
    lists it among its safety snapshots after a rollback (v1.0.3/1). That name is the
    automatic backup, not a restore's safety copy: never counted or deleted as one, and
    listed with the automatic backups. Before v1.0.3/2's fix it took one of the three
    safety-copy places, showed as "Safety copy before a restore", and a few restores
    could delete it, leaving the older release nothing to list."""
    return {(st.st_dev, st.st_ino) for _, st in _automatic_backups()}


_ARCHIVE_PARTS = re.compile(r"-(\d{8}T\d{6}Z)-to-(.+)\.zip\Z")


async def api_backup_snapshots(request: Request) -> Response:
    if err := guard(request): return err
    automatic_ids = _automatic_backup_ids()
    out = []
    if BACKUP_DIR.exists():
        for p in sorted(BACKUP_DIR.glob("pre-restore-*.zip"), key=lambda p: p.stat().st_mtime, reverse=True):
            st = p.stat()
            if (st.st_dev, st.st_ino) in automatic_ids:
                continue  # an automatic backup's name for older releases' Setup
            out.append({"name": p.name, "size": st.st_size, "created_at": st.st_mtime})
    automatic = []
    for path, st in _automatic_backups():
        parts = _ARCHIVE_PARTS.search(path.name)
        try:
            taken = calendar.timegm(time.strptime(parts.group(1), "%Y%m%dT%H%M%SZ")) if parts else st.st_mtime
        except ValueError:
            taken = st.st_mtime
        automatic.append({"name": path.name, "size": st.st_size, "created_at": taken,
                          "to": _display_release(parts.group(2)) if parts else None})
    return JSONResponse({"snapshots": out, "automatic": automatic})


async def api_backup_automatic_download(request: Request) -> Response:
    """Any kept automatic backup, by its own name (Backups → Saved automatically)."""
    if err := guard(request): return err
    from template_helpers.pre_upgrade_backup import ARCHIVE_RE
    name = request.path_params.get("name", "")
    path = BACKUP_DIR / name
    if not ARCHIVE_RE.match(name) or not path.is_file():
        return Response("Not Found", status_code=404, media_type="text/plain")
    return FileResponse(path, filename=name, media_type="application/zip")


def _pre_upgrade_archive() -> Path | None:
    from template_helpers.pre_upgrade_backup import ARCHIVE_RE, read_record
    record = read_record(HERMES_HOME) or {}
    name = record.get("file")
    if not isinstance(name, str) or not ARCHIVE_RE.match(name):
        return None
    path = BACKUP_DIR / name
    return path if path.is_file() else None


async def api_backup_pre_upgrade(request: Request) -> Response:
    """The automatic pre-upgrade backup record shown on the Backup page."""
    if err := guard(request): return err
    from template_helpers.pre_upgrade_backup import read_record
    record = read_record(HERMES_HOME)
    if not record:
        return JSONResponse({"backup": None})
    archive = _pre_upgrade_archive()
    keys = ("status", "to", "from", "started_at", "finished_at", "size", "files", "databases",
            "missing_databases", "warnings", "reason", "needed_bytes", "free_bytes")
    return JSONResponse({"backup": {**{k: _display_release(record.get(k)) if k in ("to", "from") else record.get(k)
                                       for k in keys},
                                    "available": archive is not None,
                                    "name": archive.name if archive else None}})


async def api_backup_pre_upgrade_download(request: Request) -> Response:
    if err := guard(request): return err
    archive = _pre_upgrade_archive()
    if archive is None:
        return Response("Not Found", status_code=404, media_type="text/plain")
    return FileResponse(archive, filename=archive.name, media_type="application/zip")


async def api_backup_snapshot_download(request: Request) -> Response:
    if err := guard(request): return err
    name = request.path_params.get("name", "")
    if not SNAPSHOT_NAME_RE.match(name):
        return Response("Not Found", status_code=404, media_type="text/plain")
    path = BACKUP_DIR / name
    try:
        path.resolve().relative_to(BACKUP_DIR.resolve())
    except ValueError:
        return Response("Not Found", status_code=404, media_type="text/plain")
    if not path.is_file():
        return Response("Not Found", status_code=404, media_type="text/plain")
    return FileResponse(path, filename=name, media_type="application/zip")


async def api_backup_restore(request: Request) -> Response:
    if err := guard(request): return err
    if backup_lock.locked():
        return JSONResponse({"error": "A backup or restore is already in progress"}, status_code=409)

    form = await request.form()
    upload = form.get("file")
    if not isinstance(upload, UploadFile):
        return JSONResponse({"error": "No file uploaded"}, status_code=400)

    async with backup_lock, lifecycle_lock, cfg_lock:
        if err := guard(request): return err
        previous_preparation = dict(preparation)
        tmp_fd, tmp_name = tempfile.mkstemp(suffix=".zip", prefix="hermes-restore-")
        upload_path = Path(tmp_name)
        try:
            with os.fdopen(tmp_fd, "wb") as f:
                while chunk := await upload.read(1024 * 1024):
                    f.write(chunk)

            if not zipfile.is_zipfile(upload_path):
                return JSONResponse({"error": "Uploaded file is not a valid zip archive"}, status_code=400)

            warning = None
            with zipfile.ZipFile(upload_path) as zf:
                names = {Path(n).name for n in zf.namelist()}
                if RESTORE_STATE_NAME in names:
                    return JSONResponse({"error": "Archive contains local restore recovery state; it cannot be imported."}, status_code=400)
                if not names & {"config.yaml", ".env", "state.db"}:
                    return JSONResponse(
                        {"error": "This doesn't look like a hermes backup (no config.yaml/.env/state.db found)"},
                        status_code=400,
                    )
                if "template_manifest.json" in names:
                    try:
                        manifest = json.loads(zf.read("template_manifest.json"))
                        backup_version = manifest.get("hermes_version", "")
                        current_version = await _hermes_version()
                        if backup_version and current_version != "unknown" and backup_version != current_version:
                            warning = (
                                f"Backup was created with hermes {backup_version}, this deployment runs "
                                f"{current_version} — some settings may not carry over cleanly."
                            )
                    except Exception:
                        pass

            # Safety snapshot BEFORE touching anything live — abort rather than
            # overwrite state with no undo copy behind it.
            BACKUP_DIR.mkdir(parents=True, exist_ok=True)
            # secrets suffix avoids a same-second collision silently clobbering
            # a distinct prior snapshot (two restores fired back-to-back).
            snap_path = BACKUP_DIR / f"pre-restore-{int(time.time())}-{secrets.token_hex(4)}.zip"
            # "pre-restore-*" deliberately does not match hermes' own
            # "hermes-backup-" prefix, so its v2026.9.11 `--keep 3` auto-prune
            # never touches these; _prune_pre_restore_snapshots() owns them.
            preparation.update(state="running", phase="safety_backup", message="Creating the pre-restore safety snapshot…")
            print("[restore] creating pre-restore safety snapshot", flush=True)
            rc, output = await _run_hermes_cli("backup", "-o", str(snap_path))
            # A lock collision is transient and retryable — say so, instead of
            # reporting it as "the backup command failed", which reads as data
            # loss. Nothing has been touched yet at this point, so the restore
            # is simply not started. 409, matching the in-progress guard above.
            if _is_backup_busy(rc, output):
                snap_path.unlink(missing_ok=True)
                return JSONResponse(
                    {"error": f"{BACKUP_BUSY_MESSAGE} Nothing was changed — the restore did not start.",
                     "output": output[-2000:]},
                    status_code=409,
                )
            # rc alone is no longer sufficient — see _incomplete_backup_reason().
            # A snapshot missing a live database is not an undo copy, so treat
            # it the same as a failed one and refuse to touch live state.
            snap_problem = _incomplete_backup_reason(snap_path) if rc == 0 else None
            if rc != 0 or snap_problem:
                # The snapshot is taken while the bot still runs, so a file it
                # rewrites mid-copy makes `hermes backup` report "incomplete"
                # (seen once on v1.0.3 right after a gateway start). Nothing has
                # been touched yet: one more attempt before giving up.
                print("[restore] safety snapshot incomplete; retrying once", flush=True)
                snap_path.unlink(missing_ok=True)
                await asyncio.sleep(3)
                rc, output = await _run_hermes_cli("backup", "-o", str(snap_path))
                snap_problem = _incomplete_backup_reason(snap_path) if rc == 0 else None
            if rc != 0 or snap_problem:
                detail = snap_problem or "the backup command failed"
                snap_path.unlink(missing_ok=True)
                return JSONResponse(
                    {"error": f"Could not create a complete pre-restore safety snapshot ({detail}); "
                              f"restore aborted so nothing is overwritten without an undo copy.",
                     "output": output[-2000:]},
                    status_code=500,
                )
            _, error = await _gateway_maintenance_check()
            if error is not None:
                return error
            pending_restore = _restore_state()
            _prune_pre_restore_snapshots(protected_name=snap_path.name)
            # Keep the original complete copy across failed recovery attempts;
            # a new snapshot may describe an already partially imported home.
            restore_state = {"phase": "importing", "snapshot": pending_restore["snapshot"] if pending_restore else snap_path.name}
            try:
                _write_restore_state(restore_state)
            except (OSError, ValueError) as publication_error:
                # The rename can succeed before directory fsync fails. No
                # importer ran, so restore the prior authority if it can be
                # made durable; otherwise keep activation gated.
                try:
                    _write_restore_state(pending_restore)
                except (OSError, ValueError) as rollback_error:
                    # Rollback may itself remove/replace the marker before its
                    # sync fails. Leave the importing gate present if possible.
                    try:
                        _write_restore_state(restore_state)
                    except (OSError, ValueError) as gate_error:
                        print(f"[restore] recovery record durability remains uncertain: {gate_error}", flush=True)
                    message = f"No import was started, but restore recovery state could not be made durable: {rollback_error}. Keep the safety snapshot and check deployment logs."
                    preparation.update(state="failed", phase="failed", requires_restore=True, message=message)
                    return JSONResponse({"error": message}, status_code=503)
                preparation.update(previous_preparation)
                return JSONResponse({"error": f"No import was started; the prior restore recovery state was retained: {publication_error}"}, status_code=503)
            preparation.update(state="running", phase="restore", message="Stopping Hermes before import…")
            # Close native lifecycle admission before stopping the real root
            # gateway. A detached native restart may not be self.proc.
            gateway_was_running = (gw.state == "starting" or (gw.proc is not None and gw.proc.returncode is None)
                                   or await asyncio.to_thread(_verified_root_gateway_pid) is not None)
            try:
                await _stop_gateway_for_maintenance()
            except (ImportError, OSError, RuntimeError, ValueError) as exc:
                preparation.update(previous_preparation)
                try:
                    _write_restore_state(pending_restore)
                except (OSError, ValueError) as rollback_error:
                    message = f"No import was started, but the restore recovery record could not be reset: {rollback_error}. Keep the safety snapshot and check deployment logs."
                    preparation.update(state="failed", phase="failed", requires_restore=True, message=message)
                    return JSONResponse({"error": message}, status_code=503)
                # A failed recovery can already contain partial imported data.
                # Only resume a previously ready, unchanged installation.
                if (previous_preparation["state"] == "ready"
                        and not previous_preparation.get("requires_restore")
                        and gateway_was_running and await gw.start() is False):
                    preparation.update(state="failed", phase="failed", requires_restore=False,
                                       message="No import was started, but Hermes could not restart. Retry preparation after checking deployment logs.")
                return JSONResponse({"error": str(exc)}, status_code=503)
            preparation.update(state="running", phase="restore", message="Importing backup; Hermes is stopped…")
            rc, output = await _run_hermes_cli("import", str(upload_path), "--force")
            if rc != 0 and "Import refused; no files restored" in output:
                # v0.23.4 runs the import under exclusive maintenance and
                # refuses while another Hermes process (e.g. a client-spawned
                # gateway) still holds the home. Stop again and retry once.
                print("[restore] import refused before writing; stopping Hermes again and retrying once", flush=True)
                try:
                    await _stop_gateway_for_maintenance()
                    rc, output = await _run_hermes_cli("import", str(upload_path), "--force")
                except (ImportError, OSError, RuntimeError, ValueError) as exc:
                    output = f"{output}\n{exc}"
            if rc != 0 and IMPORT_RERUN_LINE in output:
                # v1.0.x restores an archive's `_external/` files (data a memory
                # provider such as Honcho keeps outside $HERMES_HOME) only under paths
                # a provider INSTALLED when the import starts declares
                # (hermes_cli/backup_restore.py). On a fresh volume that provider's
                # plugin arrives with this very archive, so the first run restores
                # everything else, exits 1 and asks for this second run.
                print("[restore] Hermes asked to run the import again for memory-provider files; retrying once", flush=True)
                rc, output = await _run_hermes_cli("import", str(upload_path), "--force")
                if rc != 0 and IMPORT_RERUN_LINE in output:
                    # Hermes prints this exact line only when nothing else failed:
                    # every other file is restored, so do not keep Hermes off over it.
                    rc = 0
                    note = ("Restored, except some files a memory provider keeps outside Hermes' folder; "
                            "check that provider in Hermes after it starts.")
                    warning = f"{warning} {note}" if warning else note
            if rc != 0 and _import_changed_nothing(rc, output):
                # Nothing was written, so the live home is exactly as it was:
                # put the previous state back instead of latching
                # requires_restore, which would keep Hermes off until an
                # operator restored a snapshot that is identical to it.
                _write_restore_state(pending_restore)
                preparation.update(previous_preparation)
                restarted = previous_preparation["state"] == "ready" and not previous_preparation.get("requires_restore")
                if restarted and gateway_was_running and await gw.start() is False:
                    preparation.update(state="failed", phase="failed", requires_restore=False,
                                       message="Nothing was restored, but Hermes could not restart. Retry preparation after checking deployment logs.")
                reason = next((line.strip() for line in output.splitlines()
                               if "Import refused" in line or "Error:" in line), "Hermes refused the archive.")
                return JSONResponse(
                    {"error": f"Nothing was changed — Hermes refused the import before restoring any file. {reason}",
                     "output": output[-2000:]},
                    status_code=409,
                )
            if rc != 0:
                preparation.update(state="failed", phase="failed", requires_restore=True,
                                   message="Restore did not finish. Restore the pre-restore safety snapshot before starting Hermes.")
                return JSONResponse({"error": preparation["message"], "output": output[-2000:]}, status_code=500)
            _write_restore_state({**restore_state, "phase": "imported"})
            # Import can restore an older schema after native boot maintenance
            # has already completed for this exact code identity. Migrate it
            # explicitly before either child reads the restored state. Run the
            # bounded worker after this response so a slow PM refresh does not
            # turn a successful import into a proxy timeout.
            global _preparation_task, _preparation_mode
            _preparation_mode = "restore"
            preparation.update(state="running", phase="restore", message="Archive imported; preparing restored Hermes state…")
            _preparation_task = asyncio.create_task(_initialize_hermes("restore"))

            resp = {"ok": True, "preparing": True, "output": output[-2000:]}
            if warning:
                resp["warning"] = warning
            return JSONResponse(resp)
        except asyncio.CancelledError:
            if preparation["phase"] == "restore":
                preparation.update(state="failed", phase="failed", requires_restore=True,
                                   message="Restore was interrupted. Restore the pre-restore safety snapshot before starting Hermes.")
            raise
        except Exception as e:
            if preparation["state"] == "running" and preparation["phase"] == "restore":
                preparation.update(state="failed", phase="failed", requires_restore=True,
                                   message=f"Restore was interrupted: {e}. Keep the pre-restore safety snapshot and check deployment logs.")
            return JSONResponse({"error": str(e)}, status_code=500)
        finally:
            # Before the importing marker is published, the home is unchanged.
            # A failed/busy/cancelled safety copy must not strand a loading state.
            if preparation["phase"] == "safety_backup":
                preparation.update(previous_preparation)
            upload_path.unlink(missing_ok=True)


# hermes_cli/backup_restore.py RERUN_LINE (v1.0.x): the closing line of an import
# that left memory-provider files out and found nothing else wrong.
IMPORT_RERUN_LINE = "Run the same import again; it may restore them."


def _import_changed_nothing(rc: int, output: str) -> bool:
    """True when `hermes import` provably exited before writing any file.

    Only hermes' own explicit messages count (hermes_cli/backup.py run_import):
    the exclusive-maintenance refusal, the pre-extract integrity check, and the
    validation errors printed before "Backup contains N files". A timeout or a
    crash proves nothing, so those still latch requires_restore."""
    if rc in (124, 127) or rc == 0:
        return False
    if "Import refused; no files restored" in output or "nothing was restored" in output:
        return True
    return "Backup contains" not in output and any(
        line.startswith("Error: ") for line in output.splitlines())


# ── Reverse proxy → Hermes' Webapp ────────────────────────────────────────────
# Everything outside /setup is Hermes' own UI, served by the gateway at
# HERMES_WEBAPP_URL. This proxy is the real gate: our cookie sign-in (guard()),
# our same-origin check on writes and sockets, Host stripped to loopback
# (HOP_BY_HOP; Hermes 400s any other Host on a loopback bind). Hermes' own
# sign-in gate is on too (the pinned public URL turns it on) and HermesSession
# satisfies it on the user's behalf, so nobody meets a second login.
# Hermes UI actions that can install software at runtime (the Webapp calls the
# same routes the dashboard did; it runs on the same backend). Their persistence is
# provider-specific: PM selections and tool installs can live on the data
# volume, while some provider hooks still mutate the disposable image.
# The MCP catalog install route is gone (v1.0.x answers 410 at
# /api/mcp/catalog/install); MCP servers installed earlier under
# $HERMES_HOME/mcp-installs stay on the volume and keep working.
_IN_CONTAINER_INSTALL_RE = re.compile(
    r"^/api/(?:memory/providers/[^/]+/setup|tools/toolsets/[^/]+/post-setup)$"
)

# v2026.8.13 added a SECOND way to start an install from the Tools tab, on a
# different verb: PUT /api/tools/toolsets/<name> ("install-on-enable",
# hermes_cli/web_routers/tools.py). Flipping a toolset ON now spawns
# `hermes tools post-setup <key>` in the background whenever that toolset's
# provider has a post_setup hook with an UNSATISFIED install-state predicate.
# Today `_POST_SETUP_INSTALLED` (hermes_cli/tools_config.py) holds exactly one
# entry — cua_driver, i.e. Computer Use — but upstream documents that dict as a
# list to extend, so this will grow silently on future bumps. Re-verified on
# v2026.8.31: still just cua_driver. Do not confuse it with `_POST_SETUP_READY`
# in the same file, which DID gain entries (lightpanda) — that one only gates an
# interactive `hermes tools` prompt and never runs from an HTTP request.
#
# This is log-only: cua_driver's external installer may target ~/.local/bin,
# which is on /data here, and a toolset toggle is not a clear install consent
# moment. The POST warning below now describes mixed persistence accurately.
_IN_CONTAINER_INSTALL_PUT_RE = re.compile(r"^/api/tools/toolsets/[^/]+$")

# Catalog plugin installs from Hermes' UI: v1.0.x's Messaging setup installs
# official/verified platform plugins on pick (web_routers/messaging.py), through
# the same installer as the agent-plugins route. Both land in
# $HERMES_HOME/plugins + installs/ on the volume, so log-only.
_PLUGIN_INSTALL_RE = re.compile(r"^/api/(?:messaging/catalog/[^/]+/install|dashboard/agent-plugins/install)$")


def _in_container_install_kind(method: str, path: str) -> str | None:
    """Name the in-container install this request starts, or None.

    Method-aware because the two families differ: the memory-provider and
    post-setup endpoints are POST, while install-on-enable is a PUT on a path
    that has no POST equivalent (a GET of the same shape is the read side).
    """
    verb = method.upper()
    if verb == "POST" and _IN_CONTAINER_INSTALL_RE.match(path):
        return "warned"
    if verb == "PUT" and _IN_CONTAINER_INSTALL_PUT_RE.match(path):
        return "install-on-enable"
    if verb == "POST" and _PLUGIN_INSTALL_RE.match(path):
        return "plugin-install"
    return None

HERMES_SESSION_COOKIE_RE = re.compile(r"(?:__Host-|__Secure-)?hermes_(?:session|webapp_signin)")

# Request headers the HTTP proxy drops on top of HOP_BY_HOP. Hermes' cookie
# reader names the session cookie from the request shape: a forwarded prefix
# turns __Host- into __Secure-, which would no longer match the session we
# minted. The Webapp is mounted at "/" here, so a prefix is never genuine.
PROXY_DROPPED_REQUEST_HEADERS = HOP_BY_HOP | {"x-forwarded-prefix"}
# Response headers never passed back: hop-by-hop, and a length that no longer
# holds once the body is streamed through.
PROXY_DROPPED_RESPONSE_HEADERS = HOP_BY_HOP | {"content-length", "connection", "keep-alive"}
# A proxied response may stream for a long time (exports, file downloads,
# remote-machine relays); only a silent upstream counts as stuck.
PROXY_TIMEOUT = httpx.Timeout(connect=5.0, read=300.0, write=60.0, pool=5.0)


class HermesSession:
    """The Hermes sign-in this proxy holds on the user's behalf.

    Users sign in once, at our own /setup/login. Hermes' sign-in gate is on
    because the Webapp has a public URL (managed settings), so the proxy signs
    in to Hermes' bundled `basic` provider with the credentials it handed the
    gateway (hermes_dashboard_credentials()) and presents that session on every
    proxied request. The browser never holds Hermes' cookies: session cookies
    Hermes rotates on a response are kept here instead.

    Recovery is always possible because we hold the password — an expired or
    invalidated session is just a re-login. Callers pass the generation they
    last saw so a burst of concurrent 401s triggers ONE login.
    """

    def __init__(self) -> None:
        self._cookies: dict[str, str] = {}
        self._generation = 0
        self._lock = asyncio.Lock()
        self._failed_note = False

    def snapshot(self) -> tuple[int, dict[str, str]]:
        """Current (generation, cookies) — cheap, lock-free read path."""
        return self._generation, dict(self._cookies)

    def keep_rotated(self, set_cookie: str) -> None:
        """Adopt a session cookie Hermes set on a proxied response (a refreshed
        access token, say), so the next request presents the current one."""
        pair = set_cookie.split(";", 1)[0]
        name, sep, value = pair.partition("=")
        name = name.strip()
        if not sep or not HERMES_SESSION_COOKIE_RE.match(name):
            return
        attributes = set_cookie.lower()
        if not value or "max-age=0" in attributes or "expires=thu, 01 jan 1970" in attributes:
            self._cookies.pop(name, None)
        else:
            self._cookies[name] = value.strip()

    async def refresh(self, seen_generation: int) -> bool:
        """Sign in unless another caller already did since `seen_generation`."""
        async with self._lock:
            if self._generation != seen_generation:
                return bool(self._cookies)
            if self._cookies:
                # Expected after a gateway restart or the access-token TTL.
                print("[hermes-auth] Hermes rejected the held session — signing in again", flush=True)
            if await self._login():
                self._generation += 1
                return True
            return False

    async def _login(self) -> bool:
        user, password = hermes_dashboard_credentials()
        try:
            # Hermes reads only the __Host- cookie names on a request it sees
            # as HTTPS, which every browser request through Railway's edge is
            # (X-Forwarded-Proto: https, trusted from loopback). Mint the session
            # for that shape; plain-HTTP reads (local Docker) accept every name.
            resp = await get_http_client().post(
                f"{HERMES_WEBAPP_URL}/auth/password-login",
                json={"provider": "basic", "username": user, "password": password},
                headers={"x-forwarded-proto": "https"},
            )
        except httpx.RequestError as e:
            print(f"[hermes-auth] sign-in request failed: {e!r}", flush=True)
            return False
        if resp.status_code != 200:
            if not self._failed_note:
                self._failed_note = True
                print(f"[hermes-auth] Hermes rejected the sign-in ({resp.status_code}). Hermes pages will "
                      f"401 until Hermes restarts with the current ADMIN_PASSWORD (or the explicit "
                      f"HERMES_DASHBOARD_BASIC_AUTH_* variables).", flush=True)
            return False
        # All four cookies matter, including hermes_webapp_signin: without that
        # binding the Webapp answers 401 signed_out.
        self._cookies = {k: v for k, v in resp.cookies.items()}
        self._failed_note = False
        print(f"[hermes-auth] signed in as {user!r} ({len(self._cookies)} cookies)", flush=True)
        return bool(self._cookies)


hermes_session = HermesSession()


async def hermes_api(method: str, path: str, *, timeout: float = 5.0) -> httpx.Response:
    """Call Hermes' own HTTP API over loopback as the signed-in owner.

    The one way server.py talks to Hermes' UI backend (storage health, the
    settings overview, native action checks): HermesSession's cookies,
    presented in the shape they were minted for (X-Forwarded-Proto: https),
    with one re-login on a 401. Raises httpx.RequestError when Hermes is not
    answering."""
    async def send(session: dict[str, str]) -> httpx.Response:
        headers = {"x-forwarded-proto": "https"}
        if session:
            headers["cookie"] = "; ".join(f"{key}={value}" for key, value in session.items())
        return await get_http_client().request(method, f"{HERMES_WEBAPP_URL}{path}", headers=headers,
                                               timeout=httpx.Timeout(timeout, connect=0.5))

    generation, session = hermes_session.snapshot()
    response = await send(session)
    if _needs_hermes_login(response.status_code, response.headers.get("location", "")):
        if await hermes_session.refresh(generation):
            _, session = hermes_session.snapshot()
            response = await send(session)
    return response


def _merge_session_cookie(header: str | None, session: dict[str, str]) -> str:
    """The Cookie header Hermes gets: the browser's own cookies, minus our
    sign-in cookie (Hermes has no business with it) and any Hermes session
    cookie, plus the session we hold."""
    kept = []
    for part in (header or "").split(";"):
        part = part.strip()
        name = part.split("=", 1)[0].strip()
        if part and name != COOKIE_NAME and not HERMES_SESSION_COOKIE_RE.match(name):
            kept.append(part)
    kept.extend(f"{k}={v}" for k, v in session.items())
    return "; ".join(kept)


def _needs_hermes_login(status: int, location: str) -> bool:
    """True when Hermes says the injected session is not (or no longer) valid."""
    if status == 401:
        return True
    return status in (302, 303, 307) and location.split("?", 1)[0].endswith("/login")


def _browser_same_origin(conn: HTTPConnection) -> bool:
    """Our own CSRF/CSWSH check: a browser's Origin, when sent, must name the
    address the browser itself addressed (Host, or X-Forwarded-Host behind a
    proxy). Hermes' own Origin checks compare against its public URL, which a
    custom domain or a local run does not match, so the proxy decides here and
    does not forward Origin on sockets (Hermes allows a missing one)."""
    origin = conn.headers.get("origin")
    if not origin:
        return True
    try:
        netloc = _urlparse(origin).netloc.lower()
    except ValueError:
        return False
    addressed = {conn.headers.get("host", "").strip().lower()}
    addressed.update(h.strip().lower() for h in conn.headers.get("x-forwarded-host", "").split(","))
    return bool(netloc) and netloc in addressed


def _hermes_page(title: str, heading: str, body: str, *, refresh_s: int | None = None, details: str = "") -> str:
    """Our own small page for moments Hermes' UI cannot answer. `details` (what this
    server knows right now, see _unavailable_details) widens the card and adds a
    link to the full Logs."""
    meta = f'<meta http-equiv="refresh" content="{refresh_s}">' if refresh_s else ""
    card = "card wide" if details else "card"
    logs_link = '<a class="secondary" href="/setup#logs">See all logs</a>' if details else ""
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1">
{meta}<title>{title}</title><link rel="icon" href="/setup/assets/hermes.png">
<style>body{{background:#0d0f14;color:#e6e9ef;font-family:'IBM Plex Sans',system-ui,-apple-system,'Segoe UI',sans-serif;
display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0;padding:16px}}
.card{{max-width:440px;padding:32px;border:1px solid #222a37;border-radius:12px;background:#12161d;text-align:center}}
img{{width:44px;height:44px;border-radius:10px;margin:0 0 14px}}
h1{{font-size:19px;line-height:1.3;margin:0 0 10px;font-weight:600}}
p{{font-size:14.5px;color:#9aa3b2;line-height:1.6;margin:0 0 18px}}
a{{display:inline-block;color:#fff;background:#6272ff;text-decoration:none;border-radius:8px;padding:8px 16px;font-size:14px;font-weight:500}}
a:hover{{background:#5466f7}}
.card.wide{{max-width:680px;width:100%}}
.state{{display:grid;grid-template-columns:auto 1fr;gap:4px 16px;margin:0 0 18px;font-size:13.5px;text-align:left}}
.state dt{{color:#7d8699}}.state dd{{margin:0;color:#e6e9ef;overflow-wrap:anywhere}}
.log-head{{text-align:left;font-size:13px;color:#7d8699;margin:0 0 6px}}
.log{{text-align:left;background:#0a0c10;border:1px solid #222a37;border-radius:8px;padding:10px 12px;margin:0 0 8px;max-height:260px;overflow:auto;
font:12px/1.6 'IBM Plex Mono',ui-monospace,Menlo,monospace;color:#c9d1d9;white-space:pre-wrap;overflow-wrap:anywhere}}
p.hint{{text-align:left;font-size:12.5px;color:#7d8699;margin:0 0 18px}}
.btns{{display:flex;gap:8px;justify-content:center;flex-wrap:wrap}}
a.secondary{{background:#181d27;border:1px solid #2d3648;color:#e6e9ef}}a.secondary:hover{{background:#222a37}}</style></head>
<body><div class="{card}"><img src="/setup/assets/hermes.png" alt=""><h1>{heading}</h1>{body}{details}<div class="btns"><a href="/setup">Open Railway setup</a>{logs_link}</div></div></body></html>"""


HERMES_AUTH_FAILED_HTML = _hermes_page(
    "Hermes sign-in failed", "Could not sign in to Hermes",
    "<p>Railway setup is fine; only Hermes rejected the template's sign-in. This usually means the "
    "admin password changed after Hermes started. Restart Hermes from Railway setup, or redeploy.</p>")


# What the browser and API clients are told while the Webapp cannot answer:
# (page heading, page text, API detail). One table, so the page and the JSON
# never disagree.
_UNAVAILABLE_COPY = {
    "starting": ("Hermes is starting…",
                 "<p>Hermes is starting or restarting, which usually takes under a minute. "
                 "This page reloads by itself.</p>",
                 "Hermes is starting."),
    "unavailable": ("Hermes' pages are not answering",
                    "<p>Hermes is running, but its pages did not start. Check Logs in Railway setup "
                    "for the reason; Restart usually fixes it.</p>",
                    "Hermes is running, but its pages are not answering. Check Logs; Restart usually fixes it."),
    "stopped": ("Hermes is not running",
                "<p>Start it from Railway setup, or check Logs there for why it stopped.</p>",
                "Hermes is not running."),
}


# The page shown while Hermes' app can't answer also says what this server knows:
# Hermes' state and the latest Logs lines. A stuck start is then visible, and can be
# screenshotted into an issue, without opening Railway setup. Only signed-in browsers
# get it: both callers are behind _proxy_to_webapp's guard().
UNAVAILABLE_LOG_LINES = 12
_WEBAPP_WORDS = {"starting": "starting", "serving": "answering", "unavailable": "not answering"}
_STATE_WORDS = {"error": "could not start", "crashed": "stopped unexpectedly"}
# Hermes' startup banner is drawn with box characters: decoration, left out of this short excerpt.
_BANNER_LINE = re.compile(r"^\s*[┌┐└┘├┤│─═╔╗╚╝║]")


def _fmt_secs(seconds: int) -> str:
    if seconds < 60:
        return f"{seconds} s"
    if seconds < 3600:
        return f"{seconds // 60} min {seconds % 60} s"
    return f"{seconds // 3600} h {seconds % 3600 // 60} min"


def _unavailable_details(status: dict, app: str | None = None) -> str:
    """`app` is what happened to this request (the health watcher's last word can be
    up to 5 s old, and read "answering" just after a restart)."""
    state = status.get("state") or "unknown"
    uptime = status.get("uptime")
    hermes = _STATE_WORDS.get(state, state)
    rows = [("Hermes", f"{hermes}, started {_fmt_secs(uptime)} ago" if uptime is not None else hermes)]
    if app or status.get("webapp"):
        rows.append(("Its app", app or _WEBAPP_WORDS.get(status["webapp"], status["webapp"])))
    if preparation.get("state") != "ready":
        rows.append(("Preparation", preparation.get("message") or str(preparation.get("state"))))
    rows.append(("Versions", f"Hermes {HERMES_VERSION or 'unknown'}, template {TEMPLATE_RELEASE}"))
    lines = [line for line in gw.logs if line.strip() and not _BANNER_LINE.match(line)][-UNAVAILABLE_LOG_LINES:]
    log = "\n".join(_html_escape(line) for line in lines) if lines else "No log lines yet."
    facts = "".join(f"<div><dt>{_html_escape(k)}</dt><dd>{_html_escape(v)}</dd></div>" for k, v in rows)
    return (f'<dl class="state">{facts}</dl><div class="log-head">Latest from Logs</div>'
            f'<pre class="log">{log}</pre>'
            '<p class="hint">Sharing a screenshot in an issue? Check these lines for anything private first.</p>')


def _hermes_unavailable(request: Request, app: str | None = None) -> Response:
    """What the browser gets while the Webapp is not answering: our page or a
    JSON error, never a raw proxy failure. A starting or restarting Hermes
    gets a page that reloads itself; a stopped or failed one points at /setup."""
    status = gw.status()
    state = status.get("state")
    if status.get("webapp") == "unavailable":
        kind = "unavailable"
    # "error" is also a failed launch (desired_running off), which is not coming back.
    elif (state in ("starting", "running") or (state == "error" and gw.desired_running)
          or preparation["state"] == "running"):
        kind = "starting"
    else:
        kind = "stopped"
    heading, body, detail = _UNAVAILABLE_COPY[kind]
    if "text/html" not in request.headers.get("accept", "").lower():
        return JSONResponse({"error": "hermes_unavailable", "state": state, "detail": detail}, status_code=503)
    return HTMLResponse(_hermes_page(heading, heading, body, refresh_s=4 if kind == "starting" else None,
                                     details=_unavailable_details(status, app)),
                        status_code=503)


# Files /setup serves itself from templates/assets: the Hermes logo, the Heimdall
# credit icon and the script that adds a Railway setup item to Hermes' menu. Public like
# any static file (the sign-in page shows the logo before anyone signs in), and a
# fixed list, so nothing else under templates/ is reachable.
SETUP_ASSETS_DIR = Path(__file__).parent / "templates" / "assets"
SETUP_ASSETS = {"hermes.png": "image/png", "heimdall.svg": "image/svg+xml",
                "hermes-link.js": "text/javascript; charset=utf-8"}


async def route_setup_asset(request: Request) -> Response:
    media_type = SETUP_ASSETS.get(request.path_params["name"])
    if media_type is None:
        return JSONResponse({"error": "Not found"}, status_code=404)
    return FileResponse(SETUP_ASSETS_DIR / request.path_params["name"], media_type=media_type,
                        headers={"Cache-Control": "public, max-age=3600", "X-Content-Type-Options": "nosniff"})


# Hermes' Webapp has no way to add a link of our own, so the proxy adds one
# same-origin script to the Webapp's page, and the script puts a "Railway setup"
# item in Hermes' menu (templates/assets/hermes-link.js). Its CSP allows script-src
# 'self' and blocks inline code, hence a file. Only the app shell (the page
# holding Hermes' #root) is touched: handoff pages carry a nonce-only policy, and
# files people download (Content-Disposition, anything under /api/) are never
# changed, even an index.html an agent wrote that also holds a #root div.
WEBAPP_SHELL_MARKER = b'<div id="root"'
WEBAPP_SHELL_MAX_BYTES = 512 * 1024


def _asset_version(name: str) -> str:
    """A short hash of the file, for its URL: browsers cache assets for an hour, and a
    changed script must reach them at once, even within the same release."""
    try:
        return _hashlib.sha256((SETUP_ASSETS_DIR / name).read_bytes()).hexdigest()[:12]
    except OSError:
        return TEMPLATE_RELEASE.replace("/", "-")


SETUP_LINK_SCRIPT = (f'<script src="/setup/assets/hermes-link.js?v={_asset_version("hermes-link.js")}" '
                     'defer></script>').encode()


def _is_document_request(request: Request) -> bool:
    return request.method == "GET" and "text/html" in request.headers.get("accept", "").lower()


def _with_setup_link(html: bytes) -> bytes | None:
    """The Webapp's page with the Setup-link script added, or None to leave it as it is."""
    if WEBAPP_SHELL_MARKER not in html or b"/setup/assets/hermes-link.js" in html:
        return None
    head_end = html.find(b"</head>")
    if head_end < 0:
        return None
    return html[:head_end] + SETUP_LINK_SCRIPT + html[head_end:]


def _small_html(upstream: httpx.Response) -> bool:
    length = upstream.headers.get("content-length", "")
    return (upstream.headers.get("content-type", "").lower().startswith("text/html")
            and length.isdigit() and int(length) <= WEBAPP_SHELL_MAX_BYTES)


async def _proxy_to_webapp(request: Request) -> Response:
    """Forward an authenticated request to Hermes' Webapp and stream the answer back."""
    client = get_http_client()
    target = f"{HERMES_WEBAPP_URL}{request.url.path}"
    if request.url.query:
        target = f"{target}?{request.url.query}"
    req_headers = {k: v for k, v in request.headers.items() if k.lower() not in PROXY_DROPPED_REQUEST_HEADERS}
    document = _is_document_request(request)
    if document:
        # Plain bytes for the page the Setup link may be added to (a few KB).
        req_headers["accept-encoding"] = "identity"
    body = await request.body()

    async def send(session: dict[str, str]) -> httpx.Response:
        headers = dict(req_headers)
        merged = _merge_session_cookie(headers.pop("cookie", None), session)
        if merged:
            headers["cookie"] = merged
        upstream_request = client.build_request(request.method, target, headers=headers, content=body,
                                                timeout=PROXY_TIMEOUT)
        return await client.send(upstream_request, stream=True)

    generation, session = hermes_session.snapshot()
    try:
        upstream = await send(session)
        # A 401 (or a bounce to /login) means the session we injected is absent
        # or expired: sign in again and replay once. The browser must never get
        # Hermes' /login: our sign-in is /setup/login.
        if _needs_hermes_login(upstream.status_code, upstream.headers.get("location", "")):
            await upstream.aclose()
            if await hermes_session.refresh(generation):
                _, session = hermes_session.snapshot()
            upstream = await send(session)
    except httpx.RequestError as e:
        if not isinstance(e, (httpx.ConnectError, httpx.ConnectTimeout)):
            print(f"[proxy] upstream error for {request.method} {request.url.path}: {e!r}", flush=True)
        return _hermes_unavailable(request, app="not answering yet")

    if _needs_hermes_login(upstream.status_code, upstream.headers.get("location", "")):
        await upstream.aclose()
        user, _ = hermes_dashboard_credentials()
        print(f"[hermes-auth] still unauthenticated after signing in as {user!r} — {request.method} "
              f"{request.url.path}. Hermes was started with different credentials; restart it from Railway setup "
              f"or redeploy.", flush=True)
        if "text/html" in request.headers.get("accept", "").lower():
            return HTMLResponse(HERMES_AUTH_FAILED_HTML, status_code=502)
        return JSONResponse({"error": "hermes_signin_failed",
                             "detail": "Hermes rejected the template's sign-in. Restart Hermes from Railway setup."},
                            status_code=502)

    headers: list[tuple[str, str]] = []
    for key, value in upstream.headers.multi_items():
        lower = key.lower()
        if lower in PROXY_DROPPED_RESPONSE_HEADERS:
            continue
        if lower == "set-cookie" and HERMES_SESSION_COOKIE_RE.match(value.split("=", 1)[0].strip()):
            hermes_session.keep_rotated(value)   # Hermes' session stays server-side
            continue
        headers.append((key, value))

    if upstream.status_code >= 400:
        # Small by nature: read it whole and leave a trail in `railway logs`.
        content = await upstream.aread()
        await upstream.aclose()
        if upstream.status_code == 503 and "text/html" in request.headers.get("accept", "").lower():
            # Hermes answers its first seconds after a (re)start with a JSON
            # "gateway_not_ready"; a browser gets our page that reloads itself.
            return _hermes_unavailable(request, app="warming up: Hermes said it isn't ready yet")
        print(f"[proxy] {request.method} {request.url.path} -> {upstream.status_code} "
              f"body={content[:200].decode('utf-8', errors='replace')!r}", flush=True)
        response = Response(content=content, status_code=upstream.status_code)
    elif (document and upstream.status_code == 200 and _small_html(upstream)
          and not request.url.path.startswith("/api/") and "content-disposition" not in upstream.headers):
        content = await upstream.aread()   # decoded, whatever encoding Hermes chose
        await upstream.aclose()
        patched = _with_setup_link(content)
        # The body is no longer the one Hermes' encoding and validators describe.
        dropped = {"content-encoding", "etag", "last-modified"} if patched else {"content-encoding"}
        headers = [(key, value) for key, value in headers if key.lower() not in dropped]
        response = Response(content=patched or content, status_code=200)
    else:
        response = StreamingResponse(upstream.aiter_raw(), status_code=upstream.status_code,
                                     background=BackgroundTask(upstream.aclose))
    for key, value in headers:
        response.headers.append(key, value)
    return response


async def route_root(request: Request) -> Response:
    """GET /: Hermes' Webapp, once preparation is done (it asks for an AI
    provider itself when none is set up). Old `/?force=1` links still work."""
    if err := guard(request): return err
    if preparation["state"] != "ready":
        return RedirectResponse("/setup", status_code=302)
    return await _proxy_to_webapp(request)


async def route_proxy(request: Request) -> Response:
    """Catch-all: forward any unmatched path to Hermes' Webapp."""
    if err := guard(request): return err
    if request.method not in ("GET", "HEAD", "OPTIONS") and not _browser_same_origin(request):
        return JSONResponse({"error": "cross_origin", "detail": "Refused a request from another site."},
                            status_code=403)
    if request.method == "POST" and request.url.path == "/auth/logout":
        # Hermes' own Log out: its logout would revoke the session HermesSession
        # shares for every proxied request. Our sign-in is the real gate, so
        # sign out of the template instead.
        return await logout(request)
    if request.method == "POST" and request.url.path in NATIVE_RESTORE_PATHS:
        return JSONResponse(
            {"detail": "On this Railway template, restore backups from Railway setup → Backups "
                       "(/setup). It takes a safety snapshot and stops Hermes first.",
             "error": "use_setup_restore"},
            status_code=409,
        )
    lifecycle_change = request.method == "POST" and (
        request.url.path in NATIVE_GATEWAY_LIFECYCLE_PATHS
        or NATIVE_GATEWAY_ONBOARDING_PATH.fullmatch(request.url.path)
    )
    if lifecycle_change:
        # Hermes' own Restart (Settings ▸ System) and the onboarding/webhook
        # routes launch detached lifecycle commands. Serialize their admission
        # with Start/Stop/Restore, and record the operator's intent.
        async with lifecycle_lock:
            if err := guard(request): return err
            response = await _proxy_to_webapp(request)
            if response.status_code < 400:
                if request.url.path in ("/api/gateway/start", "/api/gateway/restart"):
                    gw.desired_running = True
                elif request.url.path == "/api/gateway/stop":
                    gw.desired_running = False
            return response
    # Leave a trail when an in-container install runs: the only record in
    # `railway logs` of why something works now and is gone after a redeploy.
    kind = _in_container_install_kind(request.method, request.url.path)
    if kind == "warned":
        print(f"[proxy] runtime setup requested: {request.url.path} — "
              "persistence depends on the install target", flush=True)
    elif kind == "install-on-enable":
        print(f"[proxy] toolset enable may trigger an install-on-enable: "
              f"{request.method} {request.url.path}", flush=True)
    elif kind == "plugin-install":
        print(f"[proxy] plugin install requested: {request.url.path} — installs onto the volume", flush=True)
    return await _proxy_to_webapp(request)


async def route_setup_404(request: Request) -> Response:
    """Typos under /setup/* should 404 here — not fall through to the proxy."""
    if err := guard(request): return err
    return Response("Not Found", status_code=404, media_type="text/plain")


# ── App lifecycle ─────────────────────────────────────────────────────────────
# The first boot of a new Hermes release over existing data takes one automatic
# backup BEFORE any Hermes code runs (template_helpers/pre_upgrade_backup.py,
# stdlib only, `python -I -S`): the preparation worker below migrates config
# and the children migrate state.db, and an older release cannot take either
# back. The archive is hermes' own backup format, so Setup → Backup & Restore
# restores it on the old release and the new one. A large volume can take a
# while; /setup and /health stay up and show progress meanwhile.
PRE_UPGRADE_BACKUP_TIMEOUT = 6 * 3600
PRE_UPGRADE_SCRIPT = Path(__file__).parent / "template_helpers" / "pre_upgrade_backup.py"


async def _run_pre_upgrade_backup() -> None:
    if not DATA_RELEASE:
        return
    preparation.update(state="running", phase="pre_upgrade_backup",
                       message="Checking whether an automatic pre-upgrade backup is needed…")
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-I", "-S", str(PRE_UPGRADE_SCRIPT), "--home", HERMES_HOME, "--target", DATA_RELEASE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, start_new_session=True,
    )

    async def drain():
        assert proc.stdout is not None
        async for raw in proc.stdout:
            line = raw.decode(errors="replace").rstrip()
            print(f"[pre-upgrade-backup] {line}", flush=True)
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict) and event.get("message"):
                preparation["message"] = str(event["message"])

    try:
        await asyncio.wait_for(asyncio.gather(proc.wait(), drain()), timeout=PRE_UPGRADE_BACKUP_TIMEOUT)
    except asyncio.TimeoutError:
        print("[pre-upgrade-backup] timed out; continuing without it", flush=True)
    finally:
        await _terminate_process_group(proc)
    if proc.returncode not in (0, None):
        print(f"[pre-upgrade-backup] exited {proc.returncode}; continuing the upgrade", flush=True)


def _pre_upgrade_warning() -> str | None:
    """A Setup warning when this upgrade's automatic backup is missing or partial."""
    from template_helpers.pre_upgrade_backup import read_record
    record = read_record(HERMES_HOME)
    if not record or record.get("to") != DATA_RELEASE:
        return None
    status = record.get("status")
    if status == "skipped":
        return ("No automatic pre-upgrade backup was made: the volume did not have enough free space. "
                "Going back to the previous release would need a backup you made yourself.")
    if status == "failed":
        return f"The automatic pre-upgrade backup failed ({record.get('reason')}). See Backups."
    if status == "incomplete":
        return "The automatic pre-upgrade backup is missing some files. See Backups for details."
    return None


async def _initialize_hermes(mode: str = "startup"):
    async with backup_lock, lifecycle_lock:
        try:
            try:
                pending = _restore_state()
            except (OSError, ValueError) as exc:
                preparation.update(state="failed", phase="failed", requires_restore=True, message=str(exc))
                return
            if pending and pending["phase"] == "importing":
                preparation.update(state="failed", phase="failed", requires_restore=True,
                                   message=f"A restore was interrupted. Restore safety snapshot {pending['snapshot']} before starting Hermes.")
                return
            if pending:
                mode = "restore"
            if mode == "startup":
                try:
                    await _run_pre_upgrade_backup()
                except (OSError, ValueError) as exc:
                    print(f"[pre-upgrade-backup] could not run: {exc}; continuing the upgrade", flush=True)
            async with cfg_lock:
                # The preparation worker runs Hermes code, and Hermes loads
                # $HERMES_HOME/.env into its own environment (override=True).
                # A forbidden key there must be gone BEFORE that: e.g.
                # HERMES_CONFIG_BACKEND=remote makes the worker exit with
                # "Hermes does not start without its remote config". Also
                # covers an .env a restore just imported.
                _sanitize_env_file()
                if not await _prepare_hermes(mode):
                    return
                if DATA_RELEASE:
                    from template_helpers.pre_upgrade_backup import mark_prepared
                    try:
                        mark_prepared(HERMES_HOME, DATA_RELEASE)
                    except OSError as exc:
                        print(f"[pre-upgrade-backup] could not record the prepared release: {exc}", flush=True)
                if warning := _pre_upgrade_warning():
                    preparation["warnings"] = [*preparation.get("warnings", []), warning]
                _sanitize_env_file()
                _consolidate_pairing_dirs()
                if pending:
                    _write_restore_state(None)
            if await gw.start() is False:
                raise RuntimeError("Hermes could not start. Check Logs.")
        except Exception as exc:
            preparation.update(state="failed", phase="failed", message=str(exc))
            print(f"[preparation] ERROR: {exc}", flush=True)


@asynccontextmanager
async def lifespan(app):
    global _preparation_task
    _sweep_stale_backup_tmpdirs()
    try:
        _manual_backup_jobs_reconcile(_manual_backup_jobs_read())
    except (OSError, ValueError) as exc:
        print(f"[backup-job] could not reconcile jobs at boot: {exc}", flush=True)
    try:
        write_managed_settings()
    except OSError as exc:
        # Without it the gateway would run with its Webapp off: say so loudly.
        print(f"[server] ERROR: could not write Hermes' managed settings: {exc} — "
              f"Hermes' pages will be unavailable", flush=True)
    preparation.update(state="running", phase="starting", message="Preparing Hermes…")
    _preparation_task = asyncio.create_task(_initialize_hermes())
    watchers = [asyncio.create_task(_stray_gateway_watcher()), asyncio.create_task(_webapp_health_watcher())]
    try:
        yield
    finally:
        for watcher in watchers:
            watcher.cancel()
        await asyncio.gather(*watchers, return_exceptions=True)
        if _preparation_task is not None:
            _preparation_task.cancel()
            await asyncio.gather(_preparation_task, return_exceptions=True)
        if _manual_backup_task is not None:
            _manual_backup_task.cancel()
            await asyncio.gather(_manual_backup_task, return_exceptions=True)
        await asyncio.gather(gw.stop(), return_exceptions=True)
        global _http_client
        if _http_client is not None:
            await _http_client.aclose()
            _http_client = None


# ── WebSocket reverse proxy ──────────────────────────────────────────────────
# The Webapp's live connections. A fail-closed allowlist (invariant 1): a socket
# Hermes adds later 403s at our uvicorn until listed here — re-derive it from
# the Webapp bundle (apps/desktop/src) on every Hermes bump. v1.0.3:
#   /api/ws                         the gateway's JSON-RPC socket: chat, sessions, settings
#   /api/host-terminal              the built-in terminal (View ⌄ → Terminal): a shell here
#   /api/audio/speak-stream         spoken replies
#   /api/audio/transcribe-stream    voice input
#   /api/display/ws                 Agent Screen
#   /api/relay/<id>/<path>          connections relayed to other machines
#   /api/plugins/<name>/...         plugin sockets (Kanban's live board feed)
# /api/pub (a loopback-only publisher) is deliberately not proxied, and the
# dashboard-era /api/pty, /api/events and /api/console, which the Webapp does
# not use, no longer are.
#
# Auth: our cookie at the edge plus our own same-origin check
# (_browser_same_origin). Upstream, the Webapp presents a single-use ticket in
# Sec-WebSocket-Protocol (hermes-gateway-v1 + hermes-gateway-ticket.<t>; plugin
# sockets hermes-plugin-v1; a ticket in the query string is refused), so the
# requested subprotocols are forwarded and the one Hermes selects is echoed back.
# Neither Origin nor cookies go upstream: the ticket is the credential, and
# Hermes accepts a socket without Origin (ws_host_origin_reason) where a custom
# domain's or a local run's Origin would not match its public URL.
PROXIED_WS_PATHS = (
    "/api/ws", "/api/host-terminal", "/api/audio/speak-stream", "/api/audio/transcribe-stream",
    "/api/display/ws", "/api/relay/{relay_id}/{path:path}", "/api/plugins/{path:path}",
)

# Mirrors hermes' own ws_max_size (v2026.8.3, web_server.py) so this proxy is
# never the narrow end. Our hops default lower — 1 MiB inbound from hermes, 16
# MiB from the browser — and an oversized frame just closes the socket, so a
# chat or terminal vanishes mid-message with nothing in the logs. Same "both
# ends must agree" trap as the keepalive pairing below. A cap, not a
# preallocation.
HERMES_WS_MAX_BYTES = 384 * 1024 * 1024

# RFC 6455 reserves 1005/1006/1015 for local reporting; an endpoint must never
# put them on the wire. Uvicorn sends 1012 while the gateway shuts down for a
# restart. Normalizing these restart/abrupt-loss cases to 1001 (server going
# away) makes every client reconnect; application codes (4xxx) pass through.
_WS_CLOSE_CODES_REQUIRING_BROWSER_RECONNECT = frozenset({1005, 1006, 1012, 1015})


def _browser_ws_close_code(upstream_code: object) -> int:
    try:
        code = int(upstream_code)
    except (TypeError, ValueError):
        return 1001
    if code in _WS_CLOSE_CODES_REQUIRING_BROWSER_RECONNECT or not 1000 <= code <= 4999:
        return 1001
    return code


async def _ws_pump_client_to_upstream(
    client: WebSocket,
    upstream: websockets.WebSocketClientProtocol,
) -> None:
    """Forward client → upstream until the client side disconnects.

    Handles both binary (PTY bytes) and text (JSON-RPC) frames.
    """
    try:
        while True:
            msg = await client.receive()
            if msg.get("type") == "websocket.disconnect":
                return
            data = msg.get("bytes")
            if data is not None:
                await upstream.send(data)
                continue
            text = msg.get("text")
            if text is not None:
                await upstream.send(text)
    except (WebSocketDisconnect, websockets.exceptions.ConnectionClosed):
        return
    except Exception as e:
        print(f"[ws-proxy] client→upstream error on {client.url.path}: {e!r}", flush=True)
        return


async def _ws_pump_upstream_to_client(
    upstream: websockets.WebSocketClientProtocol,
    client: WebSocket,
) -> None:
    """Forward upstream → client until upstream closes."""
    try:
        async for msg in upstream:
            if isinstance(msg, bytes):
                await client.send_bytes(msg)
            else:
                await client.send_text(msg)
    except (websockets.exceptions.ConnectionClosed, WebSocketDisconnect):
        return
    except Exception as e:
        print(f"[ws-proxy] upstream→client error on {client.url.path}: {e!r}", flush=True)
        return


async def ws_proxy(websocket: WebSocket) -> None:
    """Reverse-proxy one WebSocket from the browser to Hermes' Webapp.

    Connect upstream BEFORE accepting the client, so a refused or wedged
    upstream closes the browser's socket with a meaningful code instead of an
    accept-then-drop. Then pump both ways until either side ends.
    """
    if preparation["state"] != "ready":
        await websocket.close(code=1013)
        return
    if not _is_authenticated(websocket):
        await websocket.close(code=4401)
        return
    if not _browser_same_origin(websocket):
        print(f"[ws-proxy] refused a cross-origin socket for {websocket.url.path}", flush=True)
        await websocket.close(code=4403)
        return

    path = websocket.url.path
    upstream_url = f"ws://{managed_settings.WEBAPP_HOST}:{managed_settings.WEBAPP_PORT}{path}"
    if websocket.url.query:
        upstream_url = f"{upstream_url}?{websocket.url.query}"
    subprotocols = list(websocket.scope.get("subprotocols") or ())

    try:
        upstream = await websockets.connect(
            upstream_url,
            open_timeout=5,
            subprotocols=subprotocols or None,
            # No keepalive on the loopback hop: Hermes disables its own pings on
            # a loopback bind because a long agent turn can stall its event
            # loop, and a ping would then kill a healthy socket. A dead Hermes
            # still closes the socket for real; the browser-facing hop keeps
            # uvicorn's ping.
            ping_interval=None,
            ping_timeout=None,
            max_size=HERMES_WS_MAX_BYTES,
            # websockets >= 15 honours HTTP(S)_PROXY by default; this hop is
            # loopback and must never leave the container.
            proxy=None,
            compression=None,
        )
    except (asyncio.TimeoutError, OSError, websockets.exceptions.WebSocketException) as e:
        # Hermes restarting, or the upgrade refused (a spent or missing ticket).
        print(f"[ws-proxy] upstream connect failed for {path}: {e!r}", flush=True)
        await websocket.close(code=1011)
        return

    await websocket.accept(subprotocol=upstream.subprotocol)

    pump_in = asyncio.create_task(_ws_pump_client_to_upstream(websocket, upstream))
    pump_out = asyncio.create_task(_ws_pump_upstream_to_client(upstream, websocket))
    try:
        done, pending = await asyncio.wait((pump_in, pump_out), return_when=asyncio.FIRST_COMPLETED)
        for task in pending:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
    finally:
        upstream_close_code = getattr(upstream, "close_code", None)
        try:
            await upstream.close()
        except Exception:
            pass
        if websocket.client_state == WebSocketState.CONNECTED:
            try:
                await websocket.close(code=_browser_ws_close_code(upstream_close_code))
            except Exception:
                pass


ANY_METHOD = ["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"]

routes = [
    # Public — no auth required.
    Route("/health",                            route_health),
    # Our sign-in lives under /setup/* so the bare /login path stays free.
    # hermes' own gated dashboard redirects unauthenticated requests there, and
    # a route of ours at /login would answer instead — the browser would bounce
    # between the two forever (reproduced on v2026.8.27: 8 redirects, then the
    # browser gives up). The proxy re-logins internally so that redirect should
    # never reach a browser, but the path stays clear regardless.
    Route("/login",                             login_redirect,      methods=["GET"]),
    Route("/logout",                            logout),

    # Our setup wizard + management API, all under /setup/* (cookie-auth guarded).
    # /setup/login must precede the /setup/{path:path} catch-all further down.
    Route("/setup/login",                       page_login,          methods=["GET"]),
    Route("/setup/login",                       login_post,          methods=["POST"]),
    Route("/setup",                             page_index),
    Route("/setup/",                            page_index),
    Route("/setup/api/status",                  api_status),
    Route("/setup/api/hermes/overview",         api_hermes_overview),
    Route("/setup/api/preparation/retry",       api_preparation_retry, methods=["POST"]),
    Route("/setup/api/logs",                    api_logs),
    Route("/setup/api/gateway/start",           api_gw_start,        methods=["POST"]),
    Route("/setup/api/gateway/stop",            api_gw_stop,         methods=["POST"]),
    Route("/setup/api/gateway/restart",         api_gw_restart,      methods=["POST"]),
    Route("/setup/api/config/reset",            api_config_reset,    methods=["POST"]),
    Route("/setup/api/pause/resume",            api_estop_resume,    methods=["POST"]),
    Route("/setup/api/pairing/pending",         api_pairing_pending),
    Route("/setup/api/pairing/approve",         api_pairing_approve, methods=["POST"]),
    Route("/setup/api/pairing/deny",            api_pairing_deny,    methods=["POST"]),
    Route("/setup/api/pairing/approved",        api_pairing_approved),
    Route("/setup/api/pairing/revoke",          api_pairing_revoke,  methods=["POST"]),
    Route("/setup/api/backup/jobs",             api_backup_jobs_get, methods=["GET"]),
    Route("/setup/api/backup/jobs",             api_backup_jobs_start, methods=["POST"]),
    Route("/setup/api/backup/jobs/{job_id}",    api_backup_job_delete, methods=["DELETE"]),
    Route("/setup/api/backup/jobs/{job_id}/download", api_backup_job_download),
    Route("/setup/api/backup/download",         api_backup_download),
    Route("/setup/api/backup/restore",          api_backup_restore,  methods=["POST"]),
    Route("/setup/api/backup/snapshots",        api_backup_snapshots),
    Route("/setup/api/backup/pre-upgrade",      api_backup_pre_upgrade),
    Route("/setup/api/backup/pre-upgrade/download", api_backup_pre_upgrade_download),
    Route("/setup/api/backup/snapshots/{name}", api_backup_snapshot_download),
    Route("/setup/api/backup/automatic/{name}", api_backup_automatic_download),

    # /setup/* typos return a real 404 — not a silent proxy fallthrough.
    Route("/setup/assets/{name}",               route_setup_asset,   methods=["GET"]),
    Route("/setup/{path:path}",                 route_setup_404,     methods=ANY_METHOD),

    # Hermes' Webapp sockets: only the PROXIED_WS_PATHS allowlist is forwarded.
    *(WebSocketRoute(path, ws_proxy) for path in PROXIED_WS_PATHS),

    # Root and everything else: Hermes' Webapp.
    Route("/",                                  route_root,          methods=ANY_METHOD),
    Route("/{path:path}",                       route_proxy,         methods=ANY_METHOD),
]

# No middleware — auth is enforced per-handler via guard(). This keeps /health
# and /login truly unauthenticated without middleware gymnastics.
# Optional Store CEO MCP, independently OAuth-authenticated. Disabled by default.
try:
    from template_helpers.hermes_control import control_routes
    routes = control_routes(_is_authenticated, lambda: preparation["state"] == "ready" and not estop_state(), HERMES_HOME) + routes
except Exception as exc:
    # Never make the normal dashboard unavailable due to optional control setup.
    print(f"[hermes-control] initialization refused: {type(exc).__name__}", flush=True)

app = Starlette(routes=routes, lifespan=lifespan)

if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("PORT", "8080"))
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    # ws_max_size: browser -> us leg of the same pairing (uvicorn defaults 16 MiB).
    config = uvicorn.Config(app, host="0.0.0.0", port=port, log_level="info", loop="asyncio",
                            ws_max_size=HERMES_WS_MAX_BYTES)
    server = uvicorn.Server(config)

    def _shutdown():
        loop.create_task(gw.stop())
        server.should_exit = True

    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, _shutdown)

    loop.run_until_complete(server.serve())
