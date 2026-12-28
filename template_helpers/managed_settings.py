"""The Hermes settings this template pins, through Hermes' own "managed scope".

Hermes reads administrator-pinned config from ``/etc/hermes/config.yaml`` (or ``$HERMES_MANAGED_DIR``) and lays
it over the user's ``$HERMES_HOME/config.yaml`` key by key; ``hermes config set`` and the Webapp refuse to change
a pinned key and name the file (hermes_cli/managed_scope.py, docs user-guide/managed-scope.md). The template pins
exactly the wiring between server.py and the gateway-hosted Webapp, nothing a user would want to change:

  webapp.enabled     the Webapp (Hermes Desktop in a browser) is Hermes' only UI here
  webapp.host        loopback: server.py is its only client, and our cookie sign-in is the real gate
  webapp.port        the address server.py proxies to
  webapp.public_url  the public address. A non-loopback one turns Hermes' sign-in gate on for the loopback
                     bind (web_server_boundary.public_hosts_engage_gate), and it is the base of MCP OAuth
                     callbacks. Ungated mode cannot work behind our proxy (the Webapp's CSP blocks the token
                     script the dashboard era injected), so without a Railway domain a reserved placeholder
                     keeps the gate on.

Why pinned rather than written into the user's config.yaml: these are the documented Docker keys (docs
user-guide/docker.md, "Running the Webapp"), the file lives in the container (rewritten at every start, never on
the volume or in a backup), so new and existing users take the same path and an older release never sees it.
Why not ``gateway run --listen``: with webapp.public_url unset its public URL falls back to the deprecated
dashboard's HERMES_DASHBOARD_PUBLIC_URL, an undocumented side path tied to the part Hermes is removing.

Standard library only: template_helpers/build_hermes_image.py imports it to prove at build time that the pinned
release still honours these keys.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

MANAGED_DIR = Path("/etc/hermes")
WEBAPP_HOST = "127.0.0.1"
WEBAPP_PORT = 9120
WEBAPP_URL = f"http://{WEBAPP_HOST}:{WEBAPP_PORT}"
# RFC 2606 reserves .invalid: it never resolves, so it can only ever name "no public address".
PLACEHOLDER_PUBLIC_URL = "https://no-public-domain.invalid"
PINNED_KEYS = ("webapp.enabled", "webapp.host", "webapp.port", "webapp.public_url")

_DOMAIN_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?(?::[0-9]{1,5})?")


def public_url(domain: str | None) -> str:
    """``https://<domain>`` for Railway's public domain, else the placeholder (also for a malformed value,
    which Hermes would refuse and then keep the whole Webapp off)."""
    domain = (domain or "").strip()
    return f"https://{domain}" if domain and _DOMAIN_RE.fullmatch(domain) else PLACEHOLDER_PUBLIC_URL


def render(url: str) -> str:
    """The managed config.yaml. JSON strings are valid YAML double-quoted scalars."""
    return "\n".join((
        "# Written by the Railway template at every start; changes here are replaced.",
        "# Pins only the wiring between the template's server and Hermes' Webapp.",
        "webapp:",
        "  enabled: true",
        f"  host: {json.dumps(WEBAPP_HOST)}",
        f"  port: {WEBAPP_PORT}",
        f"  public_url: {json.dumps(url)}",
        "",
    ))


def write(url: str, directory: Path | None = None) -> Path:
    """Atomically (re)write ``<directory>/config.yaml`` (default MANAGED_DIR): directory 0755, file 0644,
    as the docs prescribe."""
    directory = MANAGED_DIR if directory is None else directory
    directory.mkdir(parents=True, exist_ok=True)
    directory.chmod(0o755)
    target = directory / "config.yaml"
    tmp = directory / f".config.yaml.{os.getpid()}.tmp"
    tmp.write_text(render(url), encoding="utf-8")
    tmp.chmod(0o644)
    os.replace(tmp, target)
    return target
