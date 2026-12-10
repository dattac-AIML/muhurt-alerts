import os
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import requests
from playwright.sync_api import sync_playwright

NTFY_TOPIC = os.environ["NTFY_TOPIC"]
TZ = ZoneInfo("America/New_York")

URLS = {
    "choghadiya": "https://www.drikpanchang.com/muhurat/choghadiya.html?geoname-id=5102727",
    "panchaka": "https://www.drikpanchang.com/muhurat/panchaka-rahita-muhurat.html?geoname-id=5102727",
}

CHOGHADIYA_GOOD = ("Amrita", "Shubha", "Labha")
PANCHAKA_GOOD = ("Good Muhurta",)
BAD_VELA = ("Vaar Vela", "Kaal Vela", "Kaal Ratri")

TIME_RANGE_RE = re.compile(
    r"(\d{1,2}:\d{2}\s?[AP]M)\s+to\s+(\d{1,2}:\d{2}\s?[AP]M)(?:,\s+([A-Z][a-z]{2}\s+\d{1,2}))?"
)


def parse_row_date(time_str, explicit_month_day, base_date):
    t = datetime.strptime(time_str, "%I:%M %p").time()
    if explicit_month_day:
        parsed = datetime.strptime(f"{explicit_month_day} {base_date.year}", "%b %d %Y").date()
        # Handle Dec 31 -> Jan 1 year rollover
        if parsed < base_date - timedelta(days=180):
            parsed = parsed.replace(year=base_date.year + 1)
        return datetime.combine(parsed, t, tzinfo=TZ)
    return datetime.combine(base_date, t, tzinfo=TZ)


def scrape_table_rows(page, url, good_labels, block_vela=False):
    now = datetime.now(TZ)
    base_date = now.date()
    page.goto(url, wait_until="domcontentloaded", timeout=30000)
    page.wait_for_selector("table tr", timeout=15000)

    # Extract each table row as clean text from the DOM
    rows = page.eval_on_selector_all(
        "table tr",
        "els => els.map(e => e.innerText.replace(/\\s+/g, ' ').trim())"
    )

    intervals = []
    seen = set()
    for row in rows:
        m = TIME_RANGE_RE.search(row)
        if not m:
            continue
        if not any(g in row for g in good_labels):
            continue
        if block_vela and any(v in row for v in BAD_VELA):
            continue

        start_str, end_str, next_day_str = m.groups()
        start_dt = parse_row_date(start_str, None, base_date)
        end_dt = parse_row_date(end_str, next_day_str, base_date)

        # If start_dt is after midnight (e.g. 12:15 AM to 01:42 AM, Dec 11), shift start_dt to end_dt's date
        if end_dt <= start_dt:
            if next_day_str:
                start_dt = datetime.combine(end_dt.date(), start_dt.time(), tzinfo=TZ)
            else:
                end_dt += timedelta(days=1)

        label = row.split(start_str)[0].strip(" -•|")
        key = (start_dt, end_dt, label)
        if key not in seen:
            seen.add(key)
            intervals.append((start_dt, end_dt, label))

    intervals.sort(key=lambda x: x[0])
    return intervals


def find_overlaps(chog_list, panch_list):
    now = datetime.now(TZ)
    overlaps = []
    for c_start, c_end, c_label in chog_list:
        for p_start, p_end, _ in panch_list:
            start = max(c_start, p_start)
            end = min(c_end, p_end)
            if start < end and end > now:
                alert_at = start if start > now else now + timedelta(seconds=10)
                overlaps.append((alert_at, start, end, c_label))
    overlaps.sort(key=lambda x: x[1])
    return overlaps


def schedule_ntfy(alert_dt, start_dt, end_dt, label):
    window_str = f"{start_dt.strftime('%I:%M %p')} to {end_dt.strftime('%I:%M %p')}"
    resp = requests.post(
        f"https://ntfy.sh/{NTFY_TOPIC}",
        data=f"{label} + Panchaka Rahita active ({window_str}) in Plainsboro, NJ.".encode("utf-8"),
        headers={
            "Title": f"Combined Good Muhurat: {label}",
            "At": str(int(alert_dt.timestamp())),
            "Priority": "high",
            "Tags": "sparkles,clock"
        },
        timeout=15
    )
    resp.raise_for_status()


def main():
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
            timezone_id="America/New_York"
        )
        page = context.new_page()

        chog = scrape_table_rows(page, URLS["choghadiya"], CHOGHADIYA_GOOD, block_vela=True)
        panch = scrape_table_rows(page, URLS["panchaka"], PANCHAKA_GOOD, block_vela=False)
        browser.close()

    print("=== CHOGHADIYA (GOOD) ===", flush=True)
    for s, e, lbl in chog:
        print(f"  {lbl}: {s.strftime('%b %d %I:%M %p')} -> {e.strftime('%b %d %I:%M %p')}", flush=True)

    print("=== PANCHAKA RAHITA (GOOD) ===", flush=True)
    for s, e, lbl in panch:
        print(f"  {lbl}: {s.strftime('%b %d %I:%M %p')} -> {e.strftime('%b %d %I:%M %p')}", flush=True)

    combined = find_overlaps(chog, panch)
    print("=== COMBINED OVERLAPS (UPCOMING) ===", flush=True)
    if not combined:
        print("  None remaining today.", flush=True)
        return

    for alert_dt, s, e, lbl in combined:
        schedule_ntfy(alert_dt, s, e, lbl)
        print(f"  QUEUED: {lbl} | {s.strftime('%b %d %I:%M %p')} -> {e.strftime('%b %d %I:%M %p')} (alert at {alert_dt.strftime('%I:%M %p')})", flush=True)


if __name__ == "__main__":
    main()
