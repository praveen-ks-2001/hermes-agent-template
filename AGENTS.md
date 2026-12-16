# AGENTS.md — notes for coding agents working on this fork

This is gldnlab's fork of praveen-ks-2001/hermes-agent-template. It deploys real Railway instances, so changes here redeploy live agents on push to `main`.

## What this fork adds over upstream

Since 2026-12-06 (Hermes v0.23.4) the fork is **upstream + Dockerfile blocks in the "gldnlab fork" section**: (1) the Claude Code CLI install, needed by the `claude-subscription-directsdk-experimental` provider plugin; (2) since 2026-12-15, the shared libraries Hermes' Chromium needs for the browser tool (upstream template omits them; package list copied from Hermes' official Dockerfile). Keep it that way — every other difference makes the next upstream merge painful.

Dropped in that upgrade (no longer needed):
- `HERMES_EXTRA_PROFILES` multi-profile supervision. Hermes' default gateway multiplexes every named profile itself (`gateway.multiplex_profiles`), and no profile uses `gateway.standalone`. The env var is still set on Owners/Team but is now ignored.
- "config.yaml owns the model" patch — upstream fixed it (`preserve_model=True` on gateway start).
- Dashboard themes (`clear`, `clear-team`) — already seeded onto each /data volume, which is what Hermes reads.

## Updating

`git fetch upstream && git merge upstream/main` (upstream: https://github.com/praveen-ks-2001/hermes-agent-template). Upstream pins `HERMES_REF` and its build helper to a specific Hermes release, so follow upstream's pin rather than bumping `HERMES_REF` on our own. Pushing `main` redeploys Hermes-Owners and Hermes-Team (project `hermes`) and Hermes-Mia (project `mia-alphaclaw`). Hermes-Cap is NOT on main: it is deployed with `railway up` from branch `cap/silent-redundant-runs`, which carries Cap-specific Hermes patches.

## Operational gotchas learned in production

- **Gateway auto-start needs a provider API key in /data/.hermes/.env** (upstream's `is_config_complete`), even though our model provider is the Claude subscription plugin. All boxes currently pass via GLM_API_KEY / OPENROUTER_API_KEY. If you remove those keys, the gateway won't start on boot.
- **Memory leaks come from MCP subprocesses, not Hermes itself.** MCP integrations (e.g. remote mail MCPs, `npx`-launched servers) each run as an `npm exec` → `sh` → `node` process tree of ~100–170 MB. Orphans can accumulate across agent sessions and grow the container by gigabytes over weeks (observed: 7 GB on a container whose healthy footprint is ~0.7 GB). A gateway restart reaps them. On metered hosts (Railway bills per GB-minute), consider a container memory cap so accumulation triggers a self-healing restart instead of a growing bill.
- Config, credentials, pairings, and memories all live on the `/data` volume — container restarts and redeploys never lose them.
- The admin dashboard is two layers: this template's login/setup/supervision wrapper, reverse-proxying Hermes's own native web dashboard (`hermes dashboard`, loopback :9119).

## Health watch (ops/agent-health.py)

Not part of the image. A copy lives on each box at `/data/.hermes/scripts/agent-health.py`, run hourly by a no-agent cron job named `agent-health` (default profile). It posts only when a problem appears, is fixed, or is still open after 24h, and pings Healthchecks.io each run (URL in `/data/.hermes/scripts/agent-health.json`, not in git). Owners and Team post to Slack `#agent-health` (C0CTW688DR6); Mia's bot is in another workspace, so it posts to her DM with Derek (D0AAEC6PS6T). After editing the script here, copy it to every box again.
