#!/usr/bin/env python3
"""
SignUpGenius moonlighting shift monitor.

Checks one or more SignUpGenius sheets and sends a push notification to your
phone (via the free ntfy app) plus a Mac notification whenever a shift opens up:
  - REOPENED: a slot that was filled has become available (someone dropped it)
  - NEW:      a slot that wasn't on the sheet before appears with an opening

Run by launchd every few minutes (see install.sh). Uses only the Python
standard library plus macOS's built-in curl and osascript.

Usage:
  sug_monitor.py            normal check (what launchd runs)
  sug_monitor.py --test     send a test notification and exit
  sug_monitor.py --status   print the open/filled counts for each sheet
"""

import json
import os
import subprocess
import sys
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(HERE, "config.json")
STATE_PATH = os.path.join(HERE, "state.json")
LOG_PATH = os.path.join(HERE, "monitor.log")

API = "https://www.signupgenius.com/SUGboxAPI.cfm?go=s.getSignupInfo"
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/130.0 Safari/537.36")
FAIL_ALERT_AFTER = 5  # consecutive failed checks before a "monitor is having trouble" push


# ---------------------------------------------------------------- helpers

def log(msg):
    line = f"{datetime.now():%Y-%m-%d %H:%M:%S}  {msg}"
    print(line)
    try:
        with open(LOG_PATH, "a") as f:
            f.write(line + "\n")
        # keep the log from growing forever
        if os.path.getsize(LOG_PATH) > 2_000_000:
            with open(LOG_PATH) as f:
                tail = f.readlines()[-2000:]
            with open(LOG_PATH, "w") as f:
                f.writelines(tail)
    except OSError:
        pass


def load_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=1)
    os.replace(tmp, path)


def curl(args, data=None, timeout=30):
    cmd = ["/usr/bin/curl", "-sS", "--fail", "--max-time", str(timeout)] + args
    r = subprocess.run(cmd, input=data, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"curl exit {r.returncode}: {r.stderr.strip()[:200]}")
    return r.stdout


def parse_time(s):
    # SignUpGenius format: "December, 05 2026 17:00:00"
    try:
        return datetime.strptime(s, "%B, %d %Y %H:%M:%S")
    except (TypeError, ValueError):
        return None


def fmt_shift(start, end):
    if not start:
        return "date unknown"
    out = start.strftime("%a %m/%d %-I:%M%p")
    if end:
        out += end.strftime("–%-I:%M%p")
    return out


# ---------------------------------------------------------------- notify

def notify(cfg, title, body, url=None, priority="high"):
    topic = (cfg.get("ntfy_topic") or "").strip()
    if topic:
        server = cfg.get("ntfy_server", "https://ntfy.sh").rstrip("/")
        headers = ["-H", f"Title: {title}", "-H", f"Priority: {priority}",
                   "-H", "Tags: hospital"]
        if url:
            headers += ["-H", f"Click: {url}"]
        try:
            curl(headers + ["--data-binary", "@-", f"{server}/{topic}"], data=body)
        except Exception as e:  # noqa: BLE001
            log(f"ntfy push failed: {e}")
    if cfg.get("mac_notification", True):
        script = ('display notification {} with title {} sound name "Glass"'
                  .format(json.dumps(body[:250]), json.dumps(title)))
        subprocess.run(["/usr/bin/osascript", "-e", script], capture_output=True)


# ---------------------------------------------------------------- core

def fetch_sheet(urlid):
    body = json.dumps({"forSignUpView": True, "urlid": urlid, "portalid": 0})
    raw = curl(["-X", "POST", "-H", "Content-Type: application/json",
                "-H", f"User-Agent: {UA}", "--data-binary", "@-", API], data=body)
    j = json.loads(raw)
    data = j.get("DATA") or {}
    if not isinstance(data, dict) or "slots" not in data:
        raise RuntimeError(f"unexpected response: {str(j.get('MESSAGE'))[:200]}")
    return data


def slot_items(data):
    """Yield one dict per (slot, item) — i.e. per shift line on the sheet."""
    slots = data.get("slots") or {}
    if isinstance(slots, dict):
        slots = slots.values()
    for s in slots:
        start, end = parse_time(s.get("starttime")), parse_time(s.get("endtime"))
        for it in s.get("items") or []:
            qty = int(it.get("qty") or 0)
            taken = int(it.get("qtyTaken") or 0)
            yield {
                "id": str(it.get("slotitemid")),
                "name": (it.get("item") or "").strip(),
                "note": (it.get("itemcomment") or "").strip(),
                "start": start,
                "end": end,
                "qty": qty,
                "taken": taken,
                "open": max(qty - taken, 0) if qty else 0,
                "locked": bool(it.get("isAddLocked")),
                "hidden": bool(it.get("donotshow")),
            }


def check_sheet(cfg, urlid, state, now, first_run):
    data = fetch_sheet(urlid)
    title = (data.get("title") or data.get("slotTitle") or "SignUpGenius").strip()
    link = data.get("fullurl") or f"https://www.signupgenius.com/go/{urlid}#/"
    if link.startswith("//"):
        link = "https:" + link

    prev = state.setdefault("sheets", {}).setdefault(urlid, {})
    seen = prev.setdefault("items", {})
    new_seen = {}
    alerts = []

    for it in slot_items(data):
        if it["hidden"]:
            continue
        if it["start"] and it["start"] < now:
            continue  # shift already started; ignore
        old = seen.get(it["id"])
        new_seen[it["id"]] = {"open": it["open"], "name": it["name"],
                              "start": it["start"].isoformat() if it["start"] else None}
        if it["open"] <= 0 or first_run:
            continue
        if old is None:
            alerts.append(("NEW", it))
        elif it["open"] > int(old.get("open", 0)):
            alerts.append(("REOPENED", it))

    prev["items"] = new_seen
    prev["title"] = title
    prev["link"] = link

    total = len(new_seen)
    open_now = sum(1 for v in new_seen.values() if v["open"] > 0)
    log(f"[{urlid[-20:]}] {total} upcoming shifts, {open_now} open, {len(alerts)} alert(s)")

    filt = [w.lower() for w in cfg.get("only_if_name_contains", []) if w.strip()]
    if filt:
        alerts = [a for a in alerts if any(w in a[1]["name"].lower() for w in filt)]

    alerts.sort(key=lambda a: a[1]["start"] or datetime.max)
    if alerts:
        lines = []
        for kind, it in alerts:
            extra = " (locked)" if it["locked"] else ""
            note = f" – {it['note']}" if it["note"] else ""
            lines.append(f"{'↩︎ Reopened' if kind == 'REOPENED' else '✚ New'}: "
                         f"{it['name']} · {fmt_shift(it['start'], it['end'])}{note}{extra}")
        n = len(alerts)
        head = f"{n} moonlighting shift{'s' if n > 1 else ''} open"
        notify(cfg, head, "\n".join(lines), url=link, priority="urgent")
        for l in lines:
            log("  ALERT " + l)
    return total, open_now


IN_ACTIONS = os.environ.get("GITHUB_ACTIONS") == "true"


def main():
    cfg = load_json(CONFIG_PATH, {})
    if IN_ACTIONS:
        # On GitHub: topic comes from a repo secret, no Mac banner
        cfg["ntfy_topic"] = os.environ.get("NTFY_TOPIC", cfg.get("ntfy_topic", ""))
        cfg["mac_notification"] = False
    urlids = cfg.get("signup_urlids") or []
    if not urlids:
        print("No signup_urlids in config.json")
        return 1

    if "--test" in sys.argv:
        notify(cfg, "Shift monitor test",
               "If you can read this on your phone, notifications are working.",
               url=f"https://www.signupgenius.com/go/{urlids[0]}#/")
        print("Test notification sent.")
        return 0

    state = load_json(STATE_PATH, {})
    now = datetime.now()
    failures = int(state.get("consecutive_failures", 0))
    any_ok = False

    for urlid in urlids:
        first_run = urlid not in state.get("sheets", {})
        try:
            total, open_now = check_sheet(cfg, urlid, state, now, first_run)
            any_ok = True
            if first_run:
                notify(cfg, "Shift monitor is running",
                       f"Watching {total} upcoming shifts ({open_now} open right now). "
                       "You'll get a push when one opens up.",
                       url=state["sheets"][urlid].get("link"), priority="default")
            if "--status" in sys.argv:
                print(f"{state['sheets'][urlid].get('title')}: "
                      f"{total} upcoming, {open_now} open")
        except Exception as e:  # noqa: BLE001
            log(f"[{urlid[-20:]}] check failed: {e}")

    if IN_ACTIONS:
        # only shift data is saved (so the repo is committed only when shifts change);
        # a failed run exits non-zero and GitHub emails you about it
        state.pop("consecutive_failures", None)
        state.pop("last_check", None)
        save_json(STATE_PATH, state)
        return 0 if any_ok else 1

    if any_ok:
        if failures >= FAIL_ALERT_AFTER:
            notify(cfg, "Shift monitor recovered", "Checks are working again.",
                   priority="low")
        state["consecutive_failures"] = 0
    else:
        failures += 1
        state["consecutive_failures"] = failures
        if failures == FAIL_ALERT_AFTER:
            notify(cfg, "Shift monitor is having trouble",
                   f"The last {failures} checks failed (no internet, or SignUpGenius "
                   "changed something). See monitor.log.", priority="default")

    state["last_check"] = now.isoformat(timespec="seconds")
    save_json(STATE_PATH, state)
    return 0


if __name__ == "__main__":
    sys.exit(main())
