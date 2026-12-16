# Hermes Agent — Railway Template

Deploy [Hermes Agent](https://github.com/NousResearch/hermes-agent) on [Railway](https://railway.app) with **Railway setup**: a page for Hermes' status, who can message your bots, backups and logs.

[![Deploy on Railway](https://railway.com/button.svg)](https://railway.com/deploy/hermes-agent-ai?referralCode=QXdhdr&utm_medium=integration&utm_source=template&utm_campaign=generic)

> Hermes Agent is an autonomous AI agent by [Nous Research](https://nousresearch.com/) that lives on your server, connects to your messaging channels (Telegram, Discord, Slack, etc.), and gets more capable the longer it runs.

## Community deployments

For Dockhold, see the [community template](https://github.com/dockhold/hermes-agent-starter), maintained separately by the Dockhold team.

## Features

- **Hermes in your browser** — Hermes' own app (the Webapp: chat, AI providers, connections, skills, routines, agents and every setting) at `/`, behind the template's login
- **Railway setup** at `/setup` — Home shows whether Hermes is running (Start / Stop / Restart, and an automatic restart if it crashes), what Hermes is set up with, disk space and chat-history checks; plus Logs, What's new and Help. It works on phones, and Hermes' own menu has a **Railway setup** item that leads back to it
- **People** — approve or deny people who message your bots, with how access works explained on the page; remove approvals, and see when a separate access rule still lets someone in
- **Backups** — create a background backup, see its progress after reload, download the prepared zip of Hermes-home data (config, credentials, chat history, skills, and supported provider files), or remove an individual backup after confirmation. It is not encrypted. Backups you make, the automatic ones and the safety copy taken before every restore are all kept on the volume, so they survive redeploys; each kind keeps its newest three and removes older ones to save space. External memory services and Hindsight's embedded PostgreSQL data are outside this zip.
- **Automatic backups before upgrades** — taken before a new release (or an earlier one you go back to) first starts, from the data exactly as the previous release left it
- **Password-Protected** — one cookie-based login guards both Railway setup and Hermes
- **Reset settings** (on Backups) — sets Hermes' settings, keys and sign-ins aside on the volume and starts Hermes from its defaults, for when a setting stops Hermes from starting

## Getting Started

### 1. Deploy to Railway

1. Click the **Deploy on Railway** button above
2. Choose the username and password you'll sign in with (`ADMIN_USERNAME` and `ADMIN_PASSWORD`). Without a password, a random one is printed to the deploy logs
3. Deploy. The template keeps everything on a **volume** at `/data`, so it survives redeploys (deploying this repo yourself? attach a volume at `/data`)
4. Open your app's URL and sign in. Hermes opens; **Railway setup** is at `/setup`, and the **Railway setup** item in Hermes' menu leads there

### 2. Choose an AI provider

Open Hermes (the app URL, or **Open Hermes** in Railway setup). The first time, it asks you to connect a model provider:

- **Sign in with an account** — Nous Portal, or a ChatGPT subscription under “Other providers”: Hermes shows a short code to confirm and connects by itself.
- **Or use an API key** — choose **I have an API key** and pick your provider (OpenRouter, Anthropic, OpenAI, Gemini, MiniMax and many more), or **Local / custom endpoint** for any OpenAI-compatible service. A free start: create a key at [OpenRouter](https://openrouter.ai/keys) and pick a free model from the [model list](https://openrouter.ai/models?order=pricing-low-to-high).

Change it any time in Hermes → Settings → **Providers**.

### 3. Connect a chat app (optional)

In Hermes, open **Connections → Messaging** and choose **Telegram**. The quickest way is **Create with QR**: scan it in Telegram and confirm, and Hermes creates the bot. Or create one with [@BotFather](https://t.me/BotFather) (`/newbot`) and paste its token. Turn the connection on; changes apply straight away.

WhatsApp pairs from Hermes' terminal: top-right ⌄ menu → **Terminal**, run `hermes whatsapp`, and scan the code with WhatsApp → Settings → Linked devices.

### 4. Start Chatting

Message your bot in a direct message. It replies with a pairing code, and your request appears in Railway setup under **People** (and in Hermes' connection settings) — click **Approve**, and you're in. Anyone else who messages your bots waits there for your approval too.

## Environment Variables

| Variable | Default | Description |
|----------|---------|-------------|
| `PORT` | `8080` | Web server port (set automatically by Railway) |
| `ADMIN_USERNAME` | `admin` | Login username |
| `ADMIN_PASSWORD` | *(auto-generated)* | Login password — if unset, a random password is printed to the deploy logs. Changing it redeploys the service, which signs everyone out. |
| `HERMES_REF` | *(pinned in Dockerfile)* | Development override for the Hermes Agent git ref. For production upgrades, use the matching template release branch so version-specific compatibility changes ship with it — see [Updating Hermes](#updating-hermes). |

All other configuration (AI providers, models, chat apps, tools) is managed in Hermes itself.

## Providers, chat apps and tools

Everything Hermes supports is set up in Hermes itself: dozens of AI providers (API keys and account sign-ins such as Nous Portal and ChatGPT), any OpenAI-compatible endpoint (routers such as 9Router or OmniRoute included), Telegram, Discord, Slack, WhatsApp, Email, Matrix and many more chat apps, and tool integrations. Railway setup's **Home** shows what Hermes reports as set up.

Settings made with earlier releases of this template carry over unchanged: they live in Hermes' own files on the volume, which Hermes reads directly. Web browsing stays off until a cloud browser (Browserbase or Browser Use) is set up, since the image has no local browser.

## Architecture

Build and startup utilities live in `template_helpers/`; `server.py` and `start.sh` are the application and entrypoint.

One container runs a single public process that fronts one managed Hermes process:

```
Railway Container
└── server.py — Starlette + Uvicorn on 0.0.0.0:$PORT   (the only public surface)
    ├── /setup/login, /logout — cookie login (7-day, httponly)
    ├── /health               — health check (no auth)
    ├── /setup                — Railway setup, the template's own page
    ├── /setup/assets/*       — its logos, and the script that adds Railway setup to Hermes' menu
    ├── /setup/api/*          — status, logs, lifecycle, pairing, backup, overview
    ├── /  and  /*            — reverse-proxied to Hermes' Webapp
    │
    └── hermes gateway        — the agent (Telegram, Discord, …, routines) and its Webapp
                                on 127.0.0.1:9120, auto-restarted
```

Hermes' Webapp is **never exposed directly** — it binds loopback and is reachable only through the proxy, so one login covers both. The template switches it on and pins it there through Hermes' managed settings (`/etc/hermes/config.yaml` inside the container, rewritten at every start, never on the volume). The gateway is supervised: if it crashes or is OOM-killed, `server.py` restarts it with backoff, giving up only if it fails repeatedly (Railway would not restart it on its own, because `server.py` is still alive and healthy). Stop in Railway setup turns all of Hermes off, including its pages; Railway setup stays up to start it again. The proxy adds one small script to Hermes' page that puts a **Railway setup** item in Hermes' menu; nothing else in Hermes is changed.

Hermes uses its managed Python runtime with SQLite 3.53.1, which includes the WAL-reset fix. The image also builds shared SQLite 3.53.4 for Debian's dynamically linked consumers. Build checks exercise session databases, WAL and FTS with the actual application interpreter.

Hermes can serve all live named profiles (Hermes calls them agents) from this one gateway. Railway setup shows the default profile; configure other agents in Hermes. Start, Stop, and Restart act on the shared gateway and therefore affect every profile it serves.

Config lives on the `/data` volume at `/data/.hermes/` (`.env`, `config.yaml`, `auth.json`, sessions, pairing state) and survives redeploys. Gateway output is captured into a ring buffer and shown in Railway setup's Logs, marked apart from the template's own lines.

## Running Locally

```bash
docker build -t hermes-agent .
docker run --rm -it -p 8080:8080 -e PORT=8080 -e ADMIN_PASSWORD=changeme -v hermes-data:/data hermes-agent
```

Open `http://localhost:8080` and log in with `admin` / `changeme`.

## Updating Hermes

This template pins a specific Hermes Agent release in the `Dockerfile` (`ARG HERMES_REF`, currently `v1.0.3`). To upgrade:

- **Recommended:** deploy the template's `release/<version>/<n>` branch for the Hermes version you want, choosing the highest available `<n>`. Each release includes changes needed for that upstream version; see the matching entry in What's New or `CHANGELOG.md` before upgrading an existing volume.
- **To prepare a new template release:** audit the new upstream tag and update the Dockerfile pin together with any required compatibility code before publishing its release branch.
- **For experimentation:** set a `HERMES_REF` service variable to override the Dockerfile's build arg. A version-only override skips the template compatibility changes and may break an existing volume. Older calendar-tag releases need their matching template branch; this release’s build uses the new PM runtime.

Before upgrading an existing volume, download a complete backup while its selected memory provider is still working. Also keep a consistent full `/data` volume backup with the gateway stopped, plus separate backups of external memory services. The Hermes ZIP covers Hermes-home data and supported provider files; a missing provider can prevent its external files from being discovered. It does not include external services or embedded PostgreSQL under `/data/.pg0`.

On startup, Setup and health checks remain reachable while Hermes settles interrupted dependency work, refreshes the selected packages for this image, and safely migrates root and named-profile settings. Railway setup shows progress, warnings and any preparation failure. Chat stays stopped on a preparation failure; check deployment logs and use Retry preparation after resolving the cause. Python 3.12’s old `lazy-packages` files remain on the volume for rollback but are not loaded into the new Python 3.14 runtime. Installed plugins also have their accepted dependency manifests checked against the new runtime; existing plugin source is not replaced. If acquisition is disabled or unavailable, Railway setup shows the pending dependencies and an explicit native Console command.

If a hand-edited or restored `.env` pins a different `HERMES_PYTHON`, `HERMES_RUNTIME_DIR`, `PYTHONPATH`, `PYTHONHOME` or `VIRTUAL_ENV`, preparation stops with the conflicting key names. The file and its credentials are preserved. Remove or update those runtime overrides through an operator volume edit to match the image, then retry preparation; normal provider and channel settings are unaffected.

After an optional integration asks for a restart, use **Restart** (Railway setup's Home, or Hermes → Settings → System). Restore also prepares and migrates imported settings before chat starts, even when the backup has an older schema than the currently deployed image.

For Email with authenticated senders, open Hermes → **Connections → Messaging → Email → Receiving MTA authserv-id** and enter the exact identifier from your receiving server’s topmost `Authentication-Results` header. Railway setup flags agents missing this pin. An account can connect while rejecting incoming messages without it; send a new test email after saving. Do not infer the identifier from the IMAP hostname.

Changing the release branch later changes the image, not the `/data` volume: an older image refuses a newer config schema, and changing the image does not reverse database migrations. So the first time a new Hermes release (or a template release that changes how data is used, such as the move to Hermes' Webapp) starts on a volume that already has data, the template saves an **automatic pre-upgrade backup** before any Hermes code runs. Redeploying the same release never takes a second one. It is a standard Hermes backup ZIP, kept in `/data/.hermes/backups/` and shown in **Railway setup → Backups** with a Download button. To go back: download it, point the service at the previous release branch, and restore it from that release's Setup (which also lists it under Safety Snapshots). It holds the data as it was before the upgrade, so later changes are not in it; ChatGPT/xAI may need signing in again. If the volume lacks space for a second copy, the backup is skipped and Railway setup says so — download a backup yourself before upgrading a nearly full volume.

If you use named profiles, check each profile's `state.db` for outgoing final replies still marked `pending`, `attempting`, or `failed` before upgrading from v2026.9.21. v2026.9.21 could write these replies to a named profile's ledger even though boot recovery already checked the root ledger; v2026.9.24 fixes new writes but does not move old rows. The new image logs an advisory and continues when it finds such rows. A sender can make a new request, but that starts a new agent turn and may repeat tool calls or actions; a reply marked `attempting` may already have been delivered. Resolve important outstanding replies before redeploying, and do not copy rows between databases without a tested recovery plan.

Run `python3 template_helpers/check_pending_deliveries.py --hermes-home /path/to/stopped-volume-copy` on a consistent copy of the old volume. It prints counts without message contents and exits `0` when clear, `2` for advisory outstanding replies, or `3` when a profile could not be checked. Startup continues on `2` and stops on `3`; an unreadable ledger has an unknown impact. Do not treat a live file copy without its SQLite WAL files as a reliable clear result.

Hermes v2026.9.24 distributes Hindsight as a catalog plugin instead of bundling it. Removing the old package from this image does not delete your memory bank or saved Hindsight settings. If any profile selects `memory.provider: hindsight`, Railway setup shows a notice to check that profile's Memory status and test real recall and retention after the first turn and after a redeploy. Startup checks selected catalog integrations and shows recovery commands. Installation needs lazy installs and network access; if either is unavailable, install Hindsight from the Hermes plugin catalog for each affected profile. Older Hindsight source can still use dependency helpers removed in v0.22.2; review its native plugin update before setup or repair, preserving any custom changes. Source presence alone does not verify recall or external backup coverage. This image runs as root by default, and Hindsight's `local_embedded` mode refuses root; use a supported external or cloud mode unless you have customized the runtime user.

Hermes' Agent Screen needs desktop packages this Railway image does not include; everything else in the Webapp works.

Hermes' own update is a **no-op on Railway** (it detects a container install and refuses) — the image is immutable, so a runtime self-update wouldn't survive a redeploy. Use a matching template release branch and redeploy instead. When preparing a new Hermes release for this template, re-check install extras and every integration with upstream.

## Credits

- [Hermes Agent](https://github.com/NousResearch/hermes-agent) by [Nous Research](https://nousresearch.com/)
- UI inspired by [OpenClaw](https://github.com/praveen-ks-2001/openclaw-railway) admin template
