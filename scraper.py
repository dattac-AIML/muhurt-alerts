import os
import re
import time
from datetime import datetime, timedelta
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse
from zoneinfo import ZoneInfo
import requests
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

NTFY_TOPIC = os.environ["NTFY_TOPIC"]
GEONAME_ID = "5102727"
DEFAULT_TZ = ZoneInfo("America/New_York")

GEONAME_TIMEZONES = {
    "5102727": ZoneInfo("America/New_York"),  # Plainsboro, NJ
}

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


def get_location_tz(geoname_id):
    return GEONAME_TIMEZONES.get(str(geoname_id), DEFAULT_TZ)


def build_url(base_url, target_date, geoname_id=GEONAME_ID):
    clean_base = base_url.split("#", 1)[0]
    date_param = target_date.strftime("%d/%m/%Y")
    return f"{clean_base}?geoname-id={geoname_id}&date={date_param}"


def ensure_geoname_in_url(url, geoname_id=GEONAME_ID):
    parsed = urlparse(url)
    params = parse_qs(parsed.query, keep_blank_values=True)
    if "geoname-id" not in params:
        params["geoname-id"] = [str(geoname_id)]
        new_query = urlencode(params, doseq=True)
        return urlunparse(parsed._replace(query=new_query))
    return url


def make_tz_dt(d, t, tz):
    return datetime.combine(d, t, tzinfo=tz).replace(fold=0)


def detect_page_anchor_date(lines, fallback_date):
    for ln in lines[:80]:
        m = PAGE_DATE_RE.search(ln)
        if m:
            return datetime.strptime(m.group(1), "%b %d, %Y").date()
    return fallback_date


def extract_lines_from_page(page):
    return [
        re.sub(r"\s+", " ", ln).strip()
        for ln in page.inner_text("body").splitlines()
        if ln.strip()
    ]


def to_dt(time_str, explicit_md, anchor_date, tz):
    t = datetime.strptime(time_str.strip(), "%I:%M %p").time()
    if explicit_md:
        # Parse against leap year 2000 so "Feb 29" never raises ValueError before resolving target year
        md = datetime.strptime(f"{explicit_md.strip()} 2000", "%b %d %Y")
        year = anchor_date.year + 1 if (md.month == 1 and anchor_date.month == 12) else anchor_date.year
        d = datetime(year, md.month, md.day).date()
        return make_tz_dt(d, t, tz)
    return make_tz_dt(anchor_date, t, tz)


def load_page_lines(page, url, retries=2):
    for attempt in range(1, retries + 1):
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=35000)
            page.wait_for_timeout(4000)
            return extract_lines_from_page(page)
        except Exception as exc:
            if attempt == retries:
                raise
            print(f"Retrying {url} (attempt {attempt} failed: {exc})...", flush=True)
            time.sleep(3)
    return []


def select_date_in_ui(page, name, target_date, current_lines):
    before_text = "\n".join(current_lines[:80])
    date_btn = page.locator("#dpDateButtonId")
    if date_btn.count() == 0:
        print(f"[{name}] UI picker button #dpDateButtonId not found.", flush=True)
        return current_lines

    date_btn.first.click()
    page.wait_for_timeout(800)

    for sel_id, val in (
        ("#gregorianDayId", str(target_date.day)),
        ("#gregorianMonthId", str(target_date.month)),
        ("#gregorianYearId", str(target_date.year)),
    ):
        loc = page.locator(sel_id)
        if loc.count() > 0:
            loc.first.select_option(value=val)
        else:
            print(f"[{name}] Missing selector {sel_id}", flush=True)

    go_btn = page.locator("input.dpSubmitButton.dpButton")
    if go_btn.count() == 0:
        print(f"[{name}] Submit button input.dpSubmitButton.dpButton not found.", flush=True)
        return current_lines

    try:
        with page.expect_navigation(wait_until="domcontentloaded", timeout=12000):
            go_btn.first.click()
    except PlaywrightTimeoutError:
        pass

    page.wait_for_load_state("domcontentloaded", timeout=15000)
    page.wait_for_timeout(3500)

    fixed_url = ensure_geoname_in_url(page.url, GEONAME_ID)
    if fixed_url != page.url:
        page.goto(fixed_url, wait_until="domcontentloaded", timeout=35000)
        page.wait_for_timeout(4000)

    updated_lines = extract_lines_from_page(page)
    after_text = "\n".join(updated_lines[:80])
    new_anchor = detect_page_anchor_date(updated_lines, target_date)
    print(
        f"[{name}] After UI date select -> url={page.url} | anchor={new_anchor} | changed={after_text != before_text}",
        flush=True,
    )
    if new_anchor != target_date:
        print(f"[{name}] First 25 lines after UI select:", flush=True)
        for sample in updated_lines[:25]:
            print(f"  {sample}", flush=True)
    return updated_lines if after_text != before_text else current_lines


def parse_page(page, name, base_url, target_date, tz, good_labels, block_vela=False):
    url = build_url(base_url, target_date, GEONAME_ID)
    raw_lines = load_page_lines(page, url)
    anchor_date = detect_page_anchor_date(raw_lines, target_date)

    if anchor_date != target_date:
        raw_lines = select_date_in_ui(page, name, target_date, raw_lines)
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

        start_dt = to_dt(start_str, None, anchor_date, tz)
        end_dt = to_dt(end_str, next_day_md, anchor_date, tz)

        if next_day_md:
            # Post-midnight AM-to-AM windows share the explicit end date;
            # PM-to-AM windows end on end_dt's date and start the day before end_dt.
            if start_dt.hour < 12:
                start_dt = make_tz_dt(end_dt.date(), start_dt.time(), tz)
            else:
                start_dt = make_tz_dt(end_dt.date() - timedelta(days=1), start_dt.time(), tz)
        elif end_dt.timestamp() <= start_dt.timestamp():
            end_dt = make_tz_dt(end_dt.date() + timedelta(days=1), end_dt.time(), tz)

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


def find_overlaps(chog_list, panch_list, tz):
    now = datetime.now(tz)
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
    loc_tz = get_location_tz(GEONAME_ID)
    target_date = datetime.now(loc_tz).date()

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
            timezone_id=loc_tz.key,
        )
        page = context.new_page()
        chog_anchor, chog = parse_page(page, "choghadiya", BASE_URLS["choghadiya"], target_date, loc_tz, CHOGHADIYA_GOOD, block_vela=True)
        panch_anchor, panch = parse_page(page, "panchaka", BASE_URLS["panchaka"], target_date, loc_tz, PANCHAKA_GOOD, block_vela=False)
        browser.close()

    print(f"Location {GEONAME_ID} ({loc_tz.key}) target={target_date} | Page dates -> Choghadiya: {chog_anchor} | Panchaka: {panch_anchor}", flush=True)
    print("=== CHOGHADIYA (GOOD) ===", flush=True)
    for s, e, lbl in chog:
        print(f"  {lbl}: {s.strftime('%b %d %I:%M %p')} -> {e.strftime('%b %d %I:%M %p')}", flush=True)

    print("=== PANCHAKA RAHITA (GOOD) ===", flush=True)
    for s, e, lbl in panch:
        print(f"  {lbl}: {s.strftime('%b %d %I:%M %p')} -> {e.strftime('%b %d %I:%M %p')}", flush=True)

    combined = find_overlaps(chog, panch, loc_tz)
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
