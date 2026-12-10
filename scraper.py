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
PANCHAKA_GOOD = ("Good Muhurta", "Shubha")
BAD_OVERLAPS = ("Vaar Vela", "Kaal Vela", "Kaal Ratri")


def extract_intervals(page_text, good_labels):
    now = datetime.now(TZ)
    base_date = now.date()
    intervals = []
    past_midnight = False
    prev_minutes = -1

    clean_text = re.sub(r"\s+", " ", page_text)
    pattern = re.compile(
        r"(Amrita - Best|Shubha - Good|Labha - Gain|Chara - Neutral|Roga - Evil|Udvega - Bad|Kala - Loss|"
        r"Good Muhurta|Mrityu Panchaka|Agni Panchaka|Raja Panchaka|Chora Panchaka|Roga Panchaka)"
        r"(?:\s*-\s*|\s+)"
        r"(\d{1,2}:\d{2}\s?[AP]M)\s+to\s+(\d{1,2}:\d{2}\s?[AP]M)(?:,\s+([A-Z][a-z]{2}\s+\d{1,2}))?"
        r"(?:\s+(Vaar Vela|Kaal Vela|Kaal Ratri))?"
    )

    for m in pattern.finditer(clean_text):
        label, start_str, end_str, next_day_marker, vela = m.groups()
        if not any(g in label for g in good_labels):
            continue
        if vela in BAD_OVERLAPS:
            continue

        start_t = datetime.strptime(start_str, "%I:%M %p").time()
        end_t = datetime.strptime(end_str, "%I:%M %p").time()
        start_mins = start_t.hour * 60 + start_t.minute

        if next_day_marker or (prev_minutes > 18 * 60 and start_mins < 6 * 60):
            past_midnight = True
        prev_minutes = start_mins

        start_date = base_date + timedelta(days=1) if past_midnight else base_date
        end_date = start_date + timedelta(days=1) if (end_t.hour * 60 + end_t.minute) < start_mins else start_date

        start_dt = datetime.combine(start_date, start_t, tzinfo=TZ)
        end_dt = datetime.combine(end_date, end_t, tzinfo=TZ)
        intervals.append((start_dt, end_dt, label.split(" - ")[0]))

    return intervals


def find_overlaps(chog_list, panch_list):
    now = datetime.now(TZ)
    seen = set()
    overlaps = []

    for c_start, c_end, c_name in chog_list:
        for p_start, p_end, _ in panch_list:
            overlap_start = max(c_start, p_start)
            overlap_end = min(c_end, p_end)
            if overlap_start < overlap_end and overlap_end > now:
                alert_dt = overlap_start if overlap_start > now else now
                key = (alert_dt, overlap_end, c_name)
                if key not in seen:
                    seen.add(key)
                    overlaps.append((alert_dt, overlap_start, overlap_end, c_name))

    overlaps.sort(key=lambda x: x[1])
    return overlaps


def schedule_ntfy(alert_dt, start_dt, end_dt, chog_name):
    time_range = f"{start_dt.strftime('%I:%M %p')} to {end_dt.strftime('%I:%M %p')}"
    resp = requests.post(
        f"https://ntfy.sh/{NTFY_TOPIC}",
        data=f"Both {chog_name} Choghadiya and Panchaka Rahita are active ({time_range}) in Plainsboro, NJ.".encode("utf-8"),
        headers={
            "Title": f"Combined Good Muhurat: {chog_name}",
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

        page.goto(URLS["choghadiya"], wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(3000)
        chog_intervals = extract_intervals(page.inner_text("body"), CHOGHADIYA_GOOD)

        page.goto(URLS["panchaka"], wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(3000)
        panch_intervals = extract_intervals(page.inner_text("body"), PANCHAKA_GOOD)

        browser.close()

    print(f"Found {len(chog_intervals)} good Choghadiya windows and {len(panch_intervals)} good Panchaka Rahita windows.", flush=True)

    combined = find_overlaps(chog_intervals, panch_intervals)
    if not combined:
        print("No remaining overlapping windows today.", flush=True)
        return

    for alert_dt, start_dt, end_dt, chog_name in combined:
        schedule_ntfy(alert_dt, start_dt, end_dt, chog_name)
        print(
            f"Scheduled overlap: {chog_name} | {start_dt.strftime('%b %d %I:%M %p')} - {end_dt.strftime('%b %d %I:%M %p')} (alert at {alert_dt.strftime('%I:%M %p')})",
            flush=True
        )


if __name__ == "__main__":
    main()
