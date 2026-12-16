"""Hermes box health check, run as a Hermes no-agent cron job.

Silent when healthy. Prints a Slack message only when a problem appears, is
fixed, or (once a day) is still open. Every run also pings a Healthchecks.io
URL, so a box that stops running this (down, stuck, crashed) raises an alert
from outside.

Install (per box): copy to /data/.hermes/scripts/agent-health.py, then
  hermes cron create "every 60m" --no-agent --script agent-health.py \
    --deliver slack:C0CTW688DR6 --name agent-health
and put the service name + ping URL in /data/.hermes/scripts/agent-health.json:
  {"service": "Hermes-Owners", "ping": "https://hc-ping.com/<uuid>"}
"""

import json
import os
import re
import subprocess
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

HOME = Path("/data/.hermes")
SCRIPTS = HOME / "scripts"
CONFIG = SCRIPTS / "agent-health.json"
STATE = SCRIPTS / ".agent-health-state.json"

MEMORY_LIMIT_GB = 2.5
DISK_LIMIT_PCT = 85
HELPER_COPIES_LIMIT = 2  # same MCP helper command running more than this = pile-up
SLACK_DOWN_MINUTES = 15
REMIND_HOURS = 24

LOG_TS = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})")


def profiles():
    found = [("default", HOME)]
    pdir = HOME / "profiles"
    if pdir.is_dir():
        found += [(p.name, p) for p in sorted(pdir.iterdir()) if p.is_dir()]
    return found


def log_time(line):
    m = LOG_TS.match(line)
    if not m:
        return None
    return datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)


def read_lines(path):
    try:
        return path.read_text(errors="replace").splitlines()
    except OSError:
        return []


def gateway_started_at():
    """When the running gateway started; log entries older than that are stale."""
    try:
        out = subprocess.run(["hermes", "gateway", "status"], capture_output=True,
                             text=True, timeout=60).stdout
        pid = re.search(r"PID:\s*(\d+)", out).group(1)
        etimes = subprocess.run(["ps", "-o", "etimes=", "-p", pid], capture_output=True,
                                text=True, timeout=10).stdout.strip()
        return datetime.now(timezone.utc) - timedelta(seconds=int(etimes))
    except Exception:
        return datetime.now(timezone.utc) - timedelta(hours=24)


def check_box(problems):
    try:
        mem = int(Path("/sys/fs/cgroup/memory.current").read_text()) / 1024**3
        if mem > MEMORY_LIMIT_GB:
            problems["memory"] = (f"Memory is at {mem:.1f} GB (healthy is about 1 GB). "
                                  "Something is leaking; a restart of the service clears it.")
    except (OSError, ValueError):
        pass

    st = os.statvfs("/data")
    used = 100 - st.f_bavail * 100 / st.f_blocks
    if used > DISK_LIMIT_PCT:
        problems["disk"] = f"Disk is {used:.0f}% full."

    ps = subprocess.run(["ps", "-eo", "args"], capture_output=True, text=True).stdout
    counts = {}
    for cmd in ps.splitlines():
        if "mcp" in cmd.lower() and ("npm exec" in cmd or "node " in cmd):
            counts[cmd.strip()] = counts.get(cmd.strip(), 0) + 1
    piled = [c for c, n in counts.items() if n > HELPER_COPIES_LIMIT]
    if piled:
        problems["helpers"] = (f"{len(piled)} background tool helper(s) are piling up "
                               "(the old memory leak). A restart of the service clears them.")

    chrome = next(iter(sorted(HOME.glob("tools/chromium-*/chrome-linux64/chrome"))), None)
    if chrome:
        ldd = subprocess.run(["ldd", str(chrome)], capture_output=True, text=True).stdout
        if "not found" in ldd:
            problems["browser"] = ("The web browser can't start (system libraries missing "
                                   "from the image). Agents can't browse.")


def check_profiles(problems, since):
    now = datetime.now(timezone.utc)
    for name, home in profiles():
        logs = home / "logs"

        # Slack: is the latest Socket Mode event a disconnect that never recovered?
        # Reconnects are logged by slack_bolt in agent.log ("A new session ...
        # has been established"), not in gateway.log, so read both.
        events = []
        for fname in ("gateway.log", "agent.log"):
            for line in read_lines(logs / fname):
                if "Socket Mode unhealthy" in line:
                    kind = "down"
                elif ("Socket Mode connected" in line or "slack connected" in line
                      or ("slack_bolt" in line and "has been established" in line)):
                    kind = "up"
                else:
                    continue
                at = log_time(line)
                if at:
                    # same-second tie: count "up" after "down"
                    events.append((at, kind == "up", kind))
        last_state, last_at = None, None
        if events:
            last_at, _, last_state = max(events)
        if last_state == "down" and last_at and now - last_at > timedelta(minutes=SLACK_DOWN_MINUTES):
            problems[f"slack:{name}"] = f"{name}: disconnected from Slack since {last_at:%H:%M} UTC."

        # Errors logged since the gateway started.
        for line in read_lines(logs / "errors.log"):
            at = log_time(line)
            if not at or at < since:
                continue
            m = re.search(r"MCP server '([^']+)' failed initial authentication", line)
            if m:
                problems[f"login:{name}:{m.group(1)}"] = (
                    f"{name}: {m.group(1)} needs you to log in again "
                    f"(`hermes -p {name} mcp login {m.group(1)}`).")
            m = re.search(r"MCP server '([^']+)': \$\{(\w+)\} in url/headers is not set", line)
            if m:
                problems[f"key:{name}:{m.group(1)}"] = (
                    f"{name}: {m.group(1)} isn't set up (missing {m.group(2)} in its .env).")
            if re.search(r"invalid_auth|token_revoked|account_inactive|not_authed", line):
                problems[f"slackauth:{name}"] = f"{name}: Slack rejected its login token."

        # Scheduled jobs that failed on their last run.
        try:
            jobs = json.loads((home / "cron" / "jobs.json").read_text()).get("jobs", [])
        except (OSError, ValueError, AttributeError):
            jobs = []
        for job in jobs:
            if job.get("enabled") and job.get("state") != "paused" and job.get("last_status") == "error":
                err = (job.get("last_error") or "").splitlines()[0][:120]
                problems[f"job:{name}:{job.get('id')}"] = (
                    f"{name}: scheduled job \"{job.get('name')}\" failed its last run ({err}).")


def main():
    cfg = json.loads(CONFIG.read_text()) if CONFIG.exists() else {}
    service = cfg.get("service", "Hermes")
    state = json.loads(STATE.read_text()) if STATE.exists() else None
    first_run = state is None
    state = state or {"open": {}}
    now = time.time()

    problems = {}
    check_box(problems)
    check_profiles(problems, gateway_started_at())

    new, reminders, fixed = [], [], []
    open_ = state["open"]
    for key, text in problems.items():
        if key not in open_:
            new.append(text)
            open_[key] = {"text": text, "alerted": now}
        elif now - open_[key]["alerted"] > REMIND_HOURS * 3600:
            reminders.append(text)
            open_[key] = {"text": text, "alerted": now}
    for key in [k for k in open_ if k not in problems]:
        fixed.append(open_.pop(key)["text"])

    STATE.write_text(json.dumps(state))

    out = []
    if first_run:
        out.append(f"Health watch is on for {service}. I'll post here only when something breaks or gets fixed."
                   + ("" if problems else " Everything looks good right now."))
    if new:
        out.append(f"⚠️ *{service}*: new problem{'s' if len(new) > 1 else ''}\n" + "\n".join(f"• {t}" for t in new))
    if reminders:
        out.append(f"🔁 *{service}*: still open\n" + "\n".join(f"• {t}" for t in reminders))
    if fixed:
        out.append(f"✅ *{service}*: fixed\n" + "\n".join(f"• {t}" for t in fixed))
    if out:
        print("\n\n".join(out))

    if cfg.get("ping"):
        try:
            urllib.request.urlopen(cfg["ping"], timeout=10)
        except Exception:
            pass  # Healthchecks.io alerts on its own if pings stop arriving


if __name__ == "__main__":
    main()
