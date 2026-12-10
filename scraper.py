import os
import re
from datetime import datetime
from zoneinfo import ZoneInfo
import requests
from playwright.sync_api import sync_playwright

NTFY_TOPIC = os.environ["NTFY_TOPIC"]
TZ = ZoneInfo("America/New_York")

URLS = {
    "Choghadiya": "https://www.drikpanchang.com/muhurat/choghadiya.html?geoname-id=5102727",
    "Panchak Rahita": "https://www.drikpanchang.com/muhurat/panchaka-rahita.html?geoname-id=5102727",
}

# Auspicious labels shown on Drik Panchang (filters out Kaal/Vaar Vela overlaps)
GOOD_KEYWORDS = ("Amrita", "Amrit", "Shubha", "Shubh", "Labha", "Labh", "Good Muhurat", "Panchaka Rahita")
BAD_OVERLAPS = ("Vaar Vela", "Kaal Vela", "Kaal Ratri")

def parse_windows(page_text, category):
    now = datetime.now(TZ)
    today_str = now.strftime("%Y-%m-%d")
    windows = []

    for line in page_text.splitlines():
        line = line.strip()
        # Check if line has a good label, a time range, and no inauspicious vela overlap
        if not any(k in line for k in GOOD_KEYWORDS):
            continue
        if any(b in line for b in BAD_OVERLAPS):
            continue

        match = re.search(r"(\d{1,2}:\d{2}\s?[AP]M)\s+to\s+(\d{1,2}:\d{2}\s?[AP]M)", line)
        if not match:
            continue

        start_str, end_str = match.group(1), match.group(2)
        # Skip next-day early morning rows (marked with next day's date on Drik Panchang)
        if re.search(r",\s+[A-Z][a-z]{2}\s+\d{1,2}", line):
            continue

        start_dt = datetime.strptime(f"{today_str} {start_str}", "%Y-%m-%d %I:%M %p").replace(tzinfo=TZ)
        
        # Only schedule windows that haven't passed yet
        if start_dt > now:
            label = line.split(start_str)[0].strip(" -•*")
            windows.append((start_dt, f"[{category}] {label}", f"{start_str} to {end_str}"))

    return windows

def schedule_ntfy(start_dt, title, time_range):
    # ntfy accepts Unix timestamps in the 'At' header for exact scheduled delivery
    unix_ts = str(int(start_dt.timestamp()))
    resp = requests.post(
        f"https://ntfy.sh/{NTFY_TOPIC}",
        data=f"Good window starting now ({time_range}) in Plainsboro, NJ.".encode("utf-8"),
        headers={
            "Title": title,
            "At": unix_ts,
            "Priority": "high",
            "Tags": "sparkles,clock"
        },
        timeout=15
    )
    resp.raise_for_status()

def main():
    all_windows = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
            timezone_id="America/New_York"
        )
        page = context.new_page()

        for category, url in URLS.items():
            page.goto(url, wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(3000)  # Let JS tables finish rendering
            body_text = page.inner_text("body")
            all_windows.extend(parse_windows(body_text, category))

        browser.close()

    for start_dt, title, time_range in all_windows:
        schedule_ntfy(start_dt, title, time_range)
        print(f"Scheduled: {title} at {start_dt.strftime('%I:%M %p')}")

if __name__ == "__main__":
    main()
