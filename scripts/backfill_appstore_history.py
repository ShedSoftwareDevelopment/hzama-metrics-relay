#!/usr/bin/env python3
"""Keep a complete day-by-day App Store history in appstore-history.json.

fetch_appstore_metrics.py only looks at one day per run, and when Apple
publishes a day's Sales Report late it falls back to an earlier day and never
returns for the missed one. That left whole weeks (30 Sep to 20 Nov 2026)
with no figures, including paid subscriptions.

This script fills every day from launch to yesterday that is not yet in the
history, and re-fetches the most recent days in case Apple revises them.
A day Apple has not published yet (404) is simply tried again on the next run.
Apple keeps daily Sales Reports for about a year, so older gaps can still be filled.
"""
import datetime
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from fetch_appstore_metrics import AppleClient, fetch_sales  # noqa: E402

LAUNCH = datetime.date(2026, 9, 2)
HISTORY_FILE = "appstore-history.json"
RECHECK_DAYS = 7          # re-fetch the last week each run, in case Apple revises it
MAX_FETCHES_PER_RUN = 120  # keeps one run well inside Apple's rate limits


def load_history():
    try:
        with open(HISTORY_FILE) as f:
            return json.load(f)
    except FileNotFoundError:
        return {"launch": LAUNCH.isoformat(), "days": {}}


def main():
    client = AppleClient(
        os.environ["ASC_KEY_ID"].strip(),
        os.environ["ASC_ISSUER_ID"].strip(),
        os.environ["ASC_PRIVATE_KEY"].strip().replace("\\n", "\n"),
    )
    vendor = os.environ["ASC_VENDOR_NUMBER"].strip()

    history = load_history()
    days = history.setdefault("days", {})
    yesterday = datetime.datetime.now(datetime.timezone.utc).date() - datetime.timedelta(days=1)
    recheck_from = yesterday - datetime.timedelta(days=RECHECK_DAYS - 1)

    todo = []
    d = LAUNCH
    while d <= yesterday:
        key = d.isoformat()
        # Days fetched before re-downloads were split out are fetched again once.
        if key not in days or d >= recheck_from or "redownloads" not in days[key]:
            todo.append(key)
        d += datetime.timedelta(days=1)

    fetched = unpublished = errors = 0
    for key in todo[:MAX_FETCHES_PER_RUN]:
        result = fetch_sales(client, vendor, key)
        if "_note" in result:      # 404: not published yet, try again next run
            unpublished += 1
            continue
        if "error" in result:      # keep any earlier good copy of this day
            errors += 1
            print(f"{key}: {result['error']}")
            continue
        result["fetched_at"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
        days[key] = result
        fetched += 1
        time.sleep(0.5)

    history["days"] = dict(sorted(days.items()))
    rows = history["days"].values()
    history["totals"] = {
        "days_recorded": len(history["days"]),
        "days_missing": (yesterday - LAUNCH).days + 1 - len(history["days"]),
        "downloads": sum(r.get("downloads", 0) for r in rows),
        "redownloads": sum(r.get("redownloads", 0) for r in rows),
        "updates": sum(r.get("updates", 0) for r in rows),
        "paid_subs": sum(r.get("paid_subs", 0) for r in rows),
        "free_subs": sum(r.get("free_subs", 0) for r in rows),
        "proceeds_by_currency": {},
    }
    for r in rows:
        for cur, amt in (r.get("proceeds_by_currency") or {}).items():
            t = history["totals"]["proceeds_by_currency"]
            t[cur] = round(t.get(cur, 0.0) + amt, 2)
    history["updated_at"] = datetime.datetime.now(datetime.timezone.utc).isoformat()

    with open(HISTORY_FILE, "w") as f:
        json.dump(history, f, indent=1)
        f.write("\n")
    print(f"fetched {fetched}, not yet published {unpublished}, errors {errors}, "
          f"{len(todo) - min(len(todo), MAX_FETCHES_PER_RUN)} left for next run")
    print(json.dumps(history["totals"], indent=2))


if __name__ == "__main__":
    main()
