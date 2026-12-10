import os
import re
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import requests
from playwright.sync_api import sync_playwright

NTFY_TOPIC = os.environ["NTFY_TOPIC"]
TZ = ZoneInfo("America/New_York")
GEONAME_ID = "5102727"

BASE_URLS = {
    "choghadiya": "https://www.drikpanchang.com/muhurat/choghadiya.html",
    "panchaka": "https://www.drikpanchang.com/muhurat/panchaka-rahita-muhurat.html",
}

CHOGHADIYA_GOOD = ("Amrita", "Shubha", "Labha")
PANCHAKA_GOOD = ("Good Muhurta", "Shubha")
BAD_VELA = ("Vaar Vela", "Kaal Vela", "Kaal Ratri")
STOP_MARKERS = (
    "About Vaar Vela",
    "What is Panchaka Rahita Muhurat",
    "Other Links Related to",
    "Rahu Kalam guide",
)

TIME_RANGE_RE = re.compile(
    r"(\d{1,2}:\d{2}\s?[AP]M)\s+to\s+(\d{1,2}:\d{2}\s?[AP]M)(?:,\s*([A-Z][a-z]{2}\s+\d{1,2}))?"
)
PAGE_DATE_RE = re.compile(
    r"\b(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)\s+([A-Z][a-z]{2}\s+\d{1,2},\s+\d{4})\b"
)


def build_url(base_url, target_date):
    date_param = target_date.strftime("%d/%m/%Y")
    return f"{base_url}?geoname-id={GEONAME_ID}&date={date_param}"


def make_tz_dt(d, t):
    return datetime.combine(d, t, tzinfo=TZ).replace(fold=0)


def detect_page_anchor_date(lines, fallback_date):
    for ln in lines[:80]:
        m = PAGE_DATE_RE.search(ln)
        if m:
            return datetime.strptime(m.group(1), "%b %d, %Y").date()
    return fallback_date


def to_dt(time_str, explicit_md, anchor_date):
    t = datetime.strptime(time_str.strip(), "%I:%M %p").time()
    if explicit_md:
        # Parse against leap year 2000 so "Feb 29" never raises ValueError before resolving target year
        md = datetime.strptime(f"{explicit_md.strip()} 2000", "%b %d %Y")
        year = anchor_date.year + 1 if (md.month == 1 and anchor_date.month == 12) else anchor_date.year
        d = datetime(year, md.month, md.day).date()
        return make_tz_dt(d, t)
    return make_tz_dt(anchor_date, t)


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


def parse_page(page, name, base_url, target_date, good_labels, block_vela=False):
    url = build_url(base_url, target_date)
    raw_lines = load_page_lines(page, url)
    anchor_date = detect_page_anchor_date(raw_lines, target_date)

    intervals = []
    seen = set()

    for i, line in enumerate(raw_lines):
        if any(stop in line for stop in STOP_MARKERS):
            break

        m = TIME_RANGE_RE.search(line)
        if not m:
            continue

        start_str, end_str, next_day_md = m.groups()
        prefix = line[: m.start()].strip(" -•|:")
        prev_line = raw_lines[i - 1] if i > 0 and not TIME_RANGE_RE.search(raw_lines[i - 1]) else ""
        next_line = raw_lines[i + 1] if i + 1 < len(raw_lines) and not TIME_RANGE_RE.search(raw_lines[i + 1]) else ""

        label_source = prefix if prefix else prev_line
        vela_check_text = f"{line} {next_line}"

        if not any(g in label_source for g in good_labels):
            continue
        if block_vela and any(v in vela_check_text for v in BAD_VELA):
            continue

        start_dt = to_dt(start_str, None, anchor_date)
        end_dt = to_dt(end_str, next_day_md, anchor_date)

        if next_day_md:
            # Post-midnight AM-to-AM windows share the explicit end date;
            # PM-to-AM windows start on anchor_date and end on end_dt's date.
            if start_dt.hour < 12:
                start_dt = make_tz_dt(end_dt.date(), start_dt.time())
        elif end_dt.timestamp() <= start_dt.timestamp():
            end_dt = make_tz_dt(end_dt.date() + timedelta(days=1), end_dt.time())

        clean_label = label_source.split(" - ")[0].strip()
        key = (int(start_dt.timestamp()), int(end_dt.timestamp()), clean_label)
        if key not in seen:
            seen.add(key)
            intervals.append((start_dt, end_dt, clean_label))

    if not intervals:
        print(f"[{name}] 0 matched intervals (anchor={anchor_date}, url={url}). Sample lines:", flush=True)
        for sample in raw_lines[:25]:
            print(f"  {sample}", flush=True)

    intervals.sort(key=lambda x: x[0].timestamp())
    return anchor_date, intervals


def find_overlaps(chog_list, panch_list):
    now = datetime.now(TZ)
    now_ts = now.timestamp()
    max_ntfy_ts = (now + timedelta(hours=72)).timestamp()
    seen_windows = set()
    overlaps = []

    for c_start, c_end, c_label in chog_list:
        for p_start, p_end, _ in panch_list:
            start = c_start if c_start.timestamp() >= p_start.timestamp() else p_start
            end = c_end if c_end.timestamp() <= p_end.timestamp() else p_end

            if start.timestamp() < end.timestamp() and end.timestamp() > now_ts:
                if start.timestamp() > max_ntfy_ts:
                    continue
                alert_at = start if start.timestamp() > now_ts else now + timedelta(seconds=10)
                win_key = (int(start.timestamp()), int(end.timestamp()))
                if win_key not in seen_windows:
                    seen_windows.add(win_key)
                    overlaps.append((alert_at, start, end, c_label))

    overlaps.sort(key=lambda x: x[1].timestamp())
    return overlaps


def schedule_ntfy(alert_dt, start_dt, end_dt, label):
    window_str = f"{start_dt.strftime('%I:%M %p')} to {end_dt.strftime('%I:%M %p')}"
    safe_label = re.sub(r"[^A-Za-z0-9 _-]", "", label).strip() or "Good Muhurat"
    payload = f"{safe_label} + Panchaka Rahita active ({window_str}) in Plainsboro, NJ.".encode("utf-8")
    headers = {
        "Title": f"Combined Good Muhurat: {safe_label}",
        "At": str(int(alert_dt.timestamp())),
        "Priority": "high",
        "Tags": "sparkles,clock",
    }
    resp = requests.post(
        f"https://ntfy.sh/{NTFY_TOPIC.strip()}",
        data=payload,
        headers=headers,
        timeout=15,
    )
    if not resp.ok:
        raise RuntimeError(f"ntfy.sh HTTP {resp.status_code}: {resp.text}")


def main():
    today_date = datetime.now(TZ).date()

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
            timezone_id="America/New_York",
        )
        page = context.new_page()
        chog_anchor, chog = parse_page(page, "choghadiya", BASE_URLS["choghadiya"], today_date, CHOGHADIYA_GOOD, block_vela=True)
        panch_anchor, panch = parse_page(page, "panchaka", BASE_URLS["panchaka"], today_date, PANCHAKA_GOOD, block_vela=False)
        browser.close()

    print(f"Page dates -> Choghadiya: {chog_anchor} | Panchaka: {panch_anchor}", flush=True)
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
