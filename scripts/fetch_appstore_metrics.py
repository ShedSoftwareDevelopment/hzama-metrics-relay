#!/usr/bin/env python3
"""Fetch yesterday's App Store Connect data and write appstore-metrics.json.

Runs in GitHub Actions, which has normal outbound internet access (unlike the
Claude cloud routine sandbox that consumes this file via the GitHub Contents API).
"""
import datetime
import gzip
import io
import csv
import json
import os
import sys
import time

import jwt
import requests

APP_ID = "6766275602"
APP_SKU = "EX1777909614545"
MONTHLY_PRODUCT_ID = "app.hzama.pro.monthly"
YEARLY_PRODUCT_ID = "app.hzama.pro.annual"
MONTHLY_SUBSCRIPTION_APPLE_ID = "6796822547"
YEARLY_SUBSCRIPTION_APPLE_ID = "6796825338"

BASE = "https://api.appstoreconnect.apple.com"


def build_jwt(key_id: str, issuer_id: str, private_key: str) -> str:
    now = int(datetime.datetime.now(datetime.timezone.utc).timestamp())
    return jwt.encode(
        {"iss": issuer_id, "iat": now, "exp": now + 1200, "aud": "appstoreconnect-v1"},
        private_key,
        algorithm="ES256",
        headers={"kid": key_id, "typ": "JWT"},
    )


class AppleClient:
    """Wraps requests with automatic JWT re-mint on 401 (tokens can be flaky/short-lived
    in practice even within the 20-minute exp window)."""

    def __init__(self, key_id, issuer_id, private_key):
        self.key_id = key_id
        self.issuer_id = issuer_id
        self.private_key = private_key
        self.token = build_jwt(key_id, issuer_id, private_key)

    def _headers(self, accept=None):
        h = {"Authorization": f"Bearer {self.token}"}
        if accept:
            h["Accept"] = accept
        return h

    def get(self, url, params=None, accept=None, retry=True):
        resp = requests.get(url, params=params, headers=self._headers(accept), timeout=30)
        if resp.status_code == 401 and retry:
            self.token = build_jwt(self.key_id, self.issuer_id, self.private_key)
            time.sleep(1)
            return self.get(url, params=params, accept=accept, retry=False)
        return resp


def fetch_sales(client: AppleClient, vendor_number: str, report_date: str):
    resp = client.get(
        f"{BASE}/v1/salesReports",
        params={
            "filter[frequency]": "DAILY",
            "filter[reportDate]": report_date,
            "filter[reportSubType]": "SUMMARY",
            "filter[reportType]": "SALES",
            "filter[vendorNumber]": vendor_number,
            "filter[version]": "1_1",
        },
        accept="application/a-gzip",
    )
    if resp.status_code == 404:
        return {
            "downloads": 0, "updates": 0, "monthly_subs": 0, "yearly_subs": 0,
            "revenue": 0.0, "revenue_currency": None,
            "_note": f"404 from Apple for reportDate={report_date} — treated as zero, but confirm this isn't masking a real failure",
        }
    if resp.status_code != 200:
        return {"error": f"HTTP {resp.status_code}: {resp.text[:300]}"}

    text = gzip.decompress(resp.content).decode("utf-8")
    reader = csv.DictReader(io.StringIO(text), delimiter="\t")
    downloads = updates = redownloads = monthly_subs = yearly_subs = 0
    paid_subs = free_subs = 0
    revenue_by_currency: dict = {}
    for row in reader:
        sku = row.get("SKU", "")
        units = int(row.get("Units", "0") or 0)
        # Product Type Identifier "1" = a real download/install; "7" = an
        # app update being delivered to an existing user. Apple's own Sales
        # Report lumps both under the app SKU's Units column, so without
        # this check "downloads" silently includes update installs too.
        product_type = row.get("Product Type Identifier", "")
        if sku == APP_SKU:
            # Product types come with device suffixes (7, 7F, 7T; 3, 3F, 3T):
            # 7x = update, 3x = re-download of an app the user already had.
            if product_type.startswith("7"):
                updates += units
            elif product_type.startswith("3"):
                redownloads += units
            else:
                downloads += units
        elif sku in (MONTHLY_PRODUCT_ID, YEARLY_PRODUCT_ID):
            proceeds = float(row.get("Developer Proceeds", "0") or 0)
            currency = row.get("Currency of Proceeds", "")
            revenue_by_currency[currency] = revenue_by_currency.get(currency, 0.0) + proceeds * units
            # A unit with proceeds is a real payment; a £0 unit is a free
            # trial, offer code or promo, which should not count as paid.
            if proceeds > 0:
                paid_subs += units
            else:
                free_subs += units
            if sku == MONTHLY_PRODUCT_ID:
                monthly_subs += units
            else:
                yearly_subs += units

    if revenue_by_currency:
        top_currency = max(revenue_by_currency, key=revenue_by_currency.get)
        revenue, revenue_currency = round(revenue_by_currency[top_currency], 2), top_currency
    else:
        revenue, revenue_currency = 0.0, None

    return {
        "downloads": downloads,
        "updates": updates,
        "redownloads": redownloads,
        "monthly_subs": monthly_subs,
        "yearly_subs": yearly_subs,
        "revenue": revenue,
        "revenue_currency": revenue_currency,
        "paid_subs": paid_subs,
        "free_subs": free_subs,
        "proceeds_by_currency": {k: round(v, 2) for k, v in revenue_by_currency.items()},
    }


def fetch_sales_recent(client: AppleClient, vendor_number: str, start_date: str, max_back: int = 6):
    """Apple's daily Sales Report isn't reliably published within 24h for this
    vendor — a 404 means 'not published yet', not 'zero sales that day'. Walk
    backward from start_date until we find a day Apple actually has a report
    for. Returns (data, actual_date_used)."""
    day = datetime.datetime.strptime(start_date, "%Y-%m-%d")
    last_result = None
    for _ in range(max_back):
        date_str = day.strftime("%Y-%m-%d")
        result = fetch_sales(client, vendor_number, date_str)
        last_result = (result, date_str)
        if "error" not in result and "_note" not in result:
            return result, date_str
        day -= datetime.timedelta(days=1)
    return last_result


def fetch_active_subscribers(client: AppleClient, vendor_number: str, report_date: str):
    """SUBSCRIPTION report: a snapshot of currently-active subscriptions per plan,
    broken into many state/offer-type columns. Summing all the numeric
    active/offer/billing columns per row gives the active count for that row's
    plan+state combination."""
    resp = client.get(
        f"{BASE}/v1/salesReports",
        params={
            "filter[frequency]": "DAILY",
            "filter[reportDate]": report_date,
            "filter[reportSubType]": "SUMMARY",
            "filter[reportType]": "SUBSCRIPTION",
            "filter[vendorNumber]": vendor_number,
            "filter[version]": "1_4",
        },
        accept="application/a-gzip",
    )
    if resp.status_code == 404:
        return {
            "monthly": 0, "yearly": 0,
            "_note": f"404 from Apple for reportDate={report_date} — treated as zero, but confirm this isn't masking a real failure",
        }
    if resp.status_code != 200:
        return {"error": f"HTTP {resp.status_code}: {resp.text[:300]}"}

    text = gzip.decompress(resp.content).decode("utf-8")
    reader = csv.DictReader(io.StringIO(text), delimiter="\t")
    non_count_columns = {
        "App Name", "App Apple ID", "Subscription Name", "Subscription Apple ID",
        "Subscription Group ID", "Standard Subscription Duration", "Subscription Offer Name",
        "Promotional Offer ID", "Customer Price", "Customer Currency", "Developer Proceeds",
        "Proceeds Currency", "Preserved Pricing", "Proceeds Reason", "Client", "Device",
        "State", "Country", "Contingent App Name",
    }
    totals = {"monthly": 0, "yearly": 0}
    for row in reader:
        sub_apple_id = row.get("Subscription Apple ID", "")
        row_total = 0
        for col, val in row.items():
            if col in non_count_columns or col is None:
                continue
            try:
                row_total += int(val or 0)
            except ValueError:
                continue
        if sub_apple_id == MONTHLY_SUBSCRIPTION_APPLE_ID:
            totals["monthly"] += row_total
        elif sub_apple_id == YEARLY_SUBSCRIPTION_APPLE_ID:
            totals["yearly"] += row_total
    return totals


def fetch_subscription_events(client: AppleClient, vendor_number: str, report_date: str):
    resp = client.get(
        f"{BASE}/v1/salesReports",
        params={
            "filter[frequency]": "DAILY",
            "filter[reportDate]": report_date,
            "filter[reportSubType]": "SUMMARY",
            "filter[reportType]": "SUBSCRIPTION_EVENT",
            "filter[vendorNumber]": vendor_number,
            "filter[version]": "1_4",
        },
        accept="application/a-gzip",
    )
    if resp.status_code == 404:
        return {}
    if resp.status_code != 200:
        return {"error": f"HTTP {resp.status_code}: {resp.text[:300]}"}

    text = gzip.decompress(resp.content).decode("utf-8")
    reader = csv.DictReader(io.StringIO(text), delimiter="\t")
    counts: dict = {}
    for row in reader:
        event = row.get("Event", "Unknown")
        qty = int(row.get("Quantity", "1") or 1)
        counts[event] = counts.get(event, 0) + qty
    return counts


def fetch_reviews(client: AppleClient):
    resp = client.get(
        f"{BASE}/v1/apps/{APP_ID}/customerReviews",
        params={"limit": 200, "sort": "-createdDate"},
    )
    if resp.status_code != 200:
        return {"error": f"HTTP {resp.status_code}: {resp.text[:300]}"}
    data = resp.json()
    total_count = data.get("meta", {}).get("paging", {}).get("total", 0)
    reviews = data.get("data", [])
    if not reviews:
        return {"total_count": total_count, "average_rating_recent": None, "latest": None}
    ratings = [r["attributes"]["rating"] for r in reviews if "rating" in r.get("attributes", {})]
    avg = round(sum(ratings) / len(ratings), 2) if ratings else None
    latest_attrs = reviews[0]["attributes"]
    return {
        "total_count": total_count,
        "average_rating_recent": avg,
        "latest": {
            "rating": latest_attrs.get("rating"),
            "title": latest_attrs.get("title"),
            "body": (latest_attrs.get("body") or "")[:300],
            "created_date": latest_attrs.get("createdDate"),
        },
    }


def main():
    key_id = os.environ["ASC_KEY_ID"].strip()
    issuer_id = os.environ["ASC_ISSUER_ID"].strip()
    private_key = os.environ["ASC_PRIVATE_KEY"].strip().replace("\\n", "\n")
    vendor_number = os.environ["ASC_VENDOR_NUMBER"].strip()

    requested_date = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=1)).strftime("%Y-%m-%d")
    client = AppleClient(key_id, issuer_id, private_key)

    sales, sales_date = fetch_sales_recent(client, vendor_number, requested_date)
    active_subscribers = fetch_active_subscribers(client, vendor_number, requested_date)
    subscription_events = fetch_subscription_events(client, vendor_number, requested_date)
    reviews = fetch_reviews(client)

    any_error = "error" in sales or "error" in active_subscribers or "error" in subscription_events
    result = {
        "report_date": sales_date,
        "requested_report_date": requested_date,
        "fetched_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "status": "error" if any_error else "ok",
    }
    result.update(sales)
    result["active_subscribers"] = active_subscribers
    result["subscription_events"] = subscription_events
    result["reviews"] = reviews

    with open("appstore-metrics.json", "w") as f:
        json.dump(result, f, indent=2)
        f.write("\n")

    print(json.dumps(result, indent=2))

    # Deliberately NOT sys.exit(1) on status == "error": the workflow's next
    # step (commit and push) must always run so today's best-available data
    # (even a partial/errored fetch) actually reaches the repo. A hard exit
    # here previously skipped the commit step entirely on any sub-fetch
    # error, silently freezing the published JSON for days during Apple's
    # Oct 2026 outage. Downstream consumers already read `status` to detect
    # and handle errors gracefully — failing the CI job added no value and
    # actively made things worse.


if __name__ == "__main__":
    main()
