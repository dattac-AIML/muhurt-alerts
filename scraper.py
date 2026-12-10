import os
import re
import time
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
PANCHAKA_GOOD = ("Good Muhurta", "Shubha")
BAD_VELA = ("Vaar Vela", "Kaal Vela", "Kaal Ratri")

TIME_RANGE_RE = re.compile(
    r"(\d{1,2}:\d{2}\s?[AP]M)\s+to\s+(\d{1,2}:\d{2}\s?[AP]M)(?:,\s+([A-Z][a-z]{2}\s+\d{1,2}))?"
)


def to_dt(time_str, explicit_md, base_date):
    t = datetime.strptime(time_str.strip(), "%I:%M %p").time()
    if explicit_md:
        # Parse against leap year 2000 so "Feb 29" never fails before resolving the target year
        md = datetime.strptime(f"{explicit_md.strip()} 2000", "%b %d %Y")
        year = base_date.year + 1 if (md.month == 1 and base_date.month == 12) else base_date.year
        d = datetime(year, md.month, md.day).date()
        return datetime.combine(d, t, tzinfo=TZ, fold=0)
    return datetime.combine(base_date, t, tzinfo=TZ, fold=0)


def load_page_lines(page, url, retries=2):
    for attempt in range(1, retries + 1):
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=35000)
            page.wait_for_timeout(4000)
            return [
                re.sub(r"\s+", " ", ln).strip()
                for ln in page.inner_text("body").splitlines()
                if ln.strip()
            ]
        except Exception as exc:
            if attempt == retries:
                raise
            print(f"Retrying {url} (attempt {attempt} failed: {exc})...", flush=True)
            time.sleep(3)
    return []


def parse_page(page, name, url, good_labels, block_vela=False):
    base_date = datetime.now(TZ).date()
    raw_lines = load_page_lines(page, url)
    intervals = []
    seen = set()

    for i, line in enumerate(raw_lines):
        m = TIME_RANGE_RE.search(line)
        if not m:
            continue

        prev_line = raw_lines[i - 1] if i > 0 and not TIME_RANGE_RE.search(raw_lines[i - 1]) else ""
        next_line = raw_lines[i + 1] if i + 1 < len(raw_lines) and not TIME_RANGE_RE.search(raw_lines[i + 1]) else ""
        row_text = f"{prev_line} {line} {next_line}".strip()

        if not any(g in row_text for g in good_labels):
            continue
        if block_vela and any(v in row_text for v in BAD_VELA):
            continue

        start_str, end_str, next_day_md = m.groups()
        if not next_day_md:
            md_match = re.search(r",\s*([A-Z][a-z]{2}\s+\d{1,2})", row_text)
            if md_match:
                next_day_md = md_match.group(1)

        start_dt = to_dt(start_str, None, base_date)
        end_dt = to_dt(end_str, next_day_md, base_date)

        # Compare UTC timestamps so DST spring-forward/fall-back transitions never invert order
        if end_dt.timestamp() <= start_dt.timestamp():
            if next_day_md:
                start_dt = datetime.combine(end_dt.date(), start_dt.time(), tzinfo=TZ, fold=0)
            else:
                end_dt = datetime.combine(end_dt.date() + timedelta(days=1), end_dt.time(), tzinfo=TZ, fold=0)

        label = (prev_line or line.split(start_str)[0]).strip(" -•|:")
        key = (int(start_dt.timestamp()), int(end_dt.timestamp()), label)
        if key not in seen:
            seen.add(key)
            intervals.append((start_dt, end_dt, label))

    if not intervals:
        print(f"[{name}] 0 matched intervals. Sample lines:", flush=True)
        for sample in raw_lines[:25]:
            print(f"  {sample}", flush=True)

    intervals.sort(key=lambda x: x[0].timestamp())
    return intervals


def find_overlaps(chog_list, panch_list):
    now_ts = datetime.now(TZ).timestamp()
    seen_windows = set()
    overlaps = []

    for c_start, c_end, c_label in chog_list:
        for p_start, p_end, _ in panch_list:
            start = c_start if c_start.timestamp() >= p_start.timestamp() else p_start
            end = c_end if c_end.timestamp() <= p_end.timestamp() else p_end

            if start.timestamp() < end.timestamp() and end.timestamp() > now_ts:
                alert_at = start if start.timestamp() > now_ts else datetime.now(TZ) + timedelta(seconds=10)
                win_key = (int(start.timestamp()), int(end.timestamp()))
                if win_key not in seen_windows:
                    seen_windows.add(win_key)
                    overlaps.append((alert_at, start, end, c_label))

    overlaps.sort(key=lambda x: x[1].timestamp())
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
            "Tags": "sparkles,clock",
        },
        timeout=15,
    )
    resp.raise_for_status()


def main():
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
            timezone_id="America/New_York",
        )
        page = context.new_page()
        chog = parse_page(page, "choghadiya", URLS["choghadiya"], CHOGHADIYA_GOOD, block_vela=True)
        panch = parse_page(page, "panchaka", URLS["panchaka"], PANCHAKA_GOOD, block_vela=False)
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
        print("  None remaining.", flush=True)
        return

    for alert_dt, s, e, lbl in combined:
        schedule_ntfy(alert_dt, s, e, lbl)
        print(
            f"  QUEUED: {lbl} | {s.strftime('%b %d %I:%M %p')} -> {e.strftime('%b %d %I:%M %p')} (alert at {alert_dt.strftime('%I:%M %p')})",
            flush=True,
        )


if __name__ == "__main__":
    main()
