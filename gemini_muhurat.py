import json
import os
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

import requests
from google import genai
from google.genai import types
from playwright.sync_api import sync_playwright

TZ = ZoneInfo("America/New_York")
NOW = datetime.now(TZ)
TODAY = NOW.date()
TODAY_STR = TODAY.strftime("%Y-%m-%d")
TOMORROW_STR = (TODAY + timedelta(days=1)).strftime("%Y-%m-%d")

# Princeton / Plainsboro NJ Drik Panchang pages
CHOGHADIYA_URL = "https://www.drikpanchang.com/muhurat/choghadiya.html?geoname-id=5102922"
PANCHAKA_URL = "https://www.drikpanchang.com/muhurat/panchaka-rahita-muhurat.html?geoname-id=5102922"

# Free-tier hierarchy starting with gemini-3.8-flash (1 attempt per model; SDK handles transient retries)
FREE_TIER_MODELS = [
    "gemini-3.8-flash",
    "gemini-3.6-flash",
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
]

AUSPICIOUS_CHOGHADIYA = {"char", "chala", "labha", "amrita", "shubha"}
BAD_TAGS = ("vaar vela", "kaal vela", "kaal ratri", "udvega", "roga", "kala")


def fetch_rendered_text(url: str) -> str:
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        page.goto(url, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(3000)
        text = page.inner_text("body")
        browser.close()
    return text[:22000]


def clip_to_clock_day(
    start_dt: datetime, end_dt: datetime, target_date
) -> tuple[datetime, datetime] | None:
    """Enforce strict 12:00 AM to 12:00 AM (America/New_York) boundaries."""
    day_start = datetime.combine(target_date, time(0, 0), tzinfo=TZ)
    day_end = day_start + timedelta(days=1)

    if end_dt <= start_dt:
        end_dt = end_dt + timedelta(days=1)

    clipped_start = max(start_dt, day_start)
    clipped_end = min(end_dt, day_end)

    if clipped_start >= clipped_end:
        return None
    return clipped_start, clipped_end


def call_free_tier_hierarchy(client: genai.Client, prompt: str) -> str:
    last_error = None

    for model_name in FREE_TIER_MODELS:
        try:
            print(f"Trying free-tier model: {model_name}")
            response = client.models.generate_content(
                model=model_name,
                contents=prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    thinking_config=types.ThinkingConfig(thinking_level="LOW"),
                ),
            )
            if response and response.text:
                print(f"Succeeded with: {model_name}")
                return response.text.strip()
        except Exception as exc:
            last_error = exc
            print(f"Model {model_name} failed: {exc}")

    raise RuntimeError(f"All free-tier models failed. Last error: {last_error}")


def extract_pure_windows(choghadiya_text: str, panchaka_text: str) -> list[dict]:
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY secret is not set.")

    client = genai.Client(api_key=api_key)

    prompt = f"""
Today is {TODAY_STR} (and overnight after midnight is {TOMORROW_STR}) in Plainsboro, NJ (America/New_York).
Extract the raw schedule rows from the two Drik Panchang page texts below into JSON. Do NOT compute overlaps yourself—just extract each table accurately.

Return a JSON object with two arrays:
1. "choghadiya": every Day and Night Choghadiya row for {TODAY_STR} (including rows ending early morning on {TOMORROW_STR}), each with:
   - "name": e.g. "Char", "Labha", "Amrita", "Shubha", "Udvega", "Roga", "Kala"
   - "start": "YYYY-MM-DD HH:MM" (24-hour local time)
   - "end": "YYYY-MM-DD HH:MM" (24-hour local time)
   - "tag": any warning tag shown next to it such as "Vaar Vela", "Kaal Vela", "Kaal Ratri", or ""
2. "panchaka_rahita": every Panchaka Rahita row for {TODAY_STR} (including rows ending early morning on {TOMORROW_STR}), each with:
   - "category": exact label such as "Good Muhurta", "Mrityu Panchaka", "Agni Panchaka", "Raja Panchaka", "Chora Panchaka", "Roga Panchaka"
   - "start": "YYYY-MM-DD HH:MM" (24-hour local time)
   - "end": "YYYY-MM-DD HH:MM" (24-hour local time)

--- CHOGHADIYA PAGE ---
{choghadiya_text}

--- PANCHAKA RAHITA PAGE ---
{panchaka_text}
"""

    raw_json = call_free_tier_hierarchy(client, prompt)
    parsed = json.loads(raw_json)

    # 1. Keep ONLY pure auspicious Choghadiya windows clipped to [12:00 AM, 12:00 AM)
    valid_chog = []
    for row in parsed.get("choghadiya", []):
        name = row.get("name", "").strip()
        tag = row.get("tag", "").strip()
        combined = f"{name} {tag}".lower()

        if name.lower() not in AUSPICIOUS_CHOGHADIYA:
            continue
        if any(bad in combined for bad in BAD_TAGS):
            continue

        s_dt = datetime.strptime(row["start"], "%Y-%m-%d %H:%M").replace(tzinfo=TZ)
        e_dt = datetime.strptime(row["end"], "%Y-%m-%d %H:%M").replace(tzinfo=TZ)
        clipped = clip_to_clock_day(s_dt, e_dt, TODAY)
        if clipped and (clipped[1] - clipped[0]) <= timedelta(hours=3):
            valid_chog.append((clipped[0], clipped[1], name))

    # 2. Keep ONLY "Good Muhurta" (Panchaka Rahita) windows clipped to [12:00 AM, 12:00 AM)
    valid_panchaka = []
    for row in parsed.get("panchaka_rahita", []):
        cat = row.get("category", "").strip().lower()
        if "good muhurta" not in cat or "panchaka" in cat:
            continue

        s_dt = datetime.strptime(row["start"], "%Y-%m-%d %H:%M").replace(tzinfo=TZ)
        e_dt = datetime.strptime(row["end"], "%Y-%m-%d %H:%M").replace(tzinfo=TZ)
        clipped = clip_to_clock_day(s_dt, e_dt, TODAY)
        if clipped and (clipped[1] - clipped[0]) <= timedelta(hours=4):
            valid_panchaka.append((clipped[0], clipped[1]))

    # 3. Deterministic exact minute-by-minute intersection in Python
    pure_windows = []
    for c_start, c_end, c_name in valid_chog:
        for p_start, p_end in valid_panchaka:
            ov_start = max(c_start, p_start)
            ov_end = min(c_end, p_end)
            if ov_start < ov_end:
                pure_windows.append(
                    {
                        "start": ov_start,
                        "end": ov_end,
                        "label": f"{c_name} + Good Muhurta",
                    }
                )

    pure_windows.sort(key=lambda w: w["start"])
    return pure_windows


def send_ntfy(topic: str, title: str, message: str, deliver_at: datetime | None = None):
    headers = {
        "Title": title,
        "Priority": "default",
    }
    if deliver_at is not None:
        headers["At"] = str(int(deliver_at.timestamp()))

    resp = requests.post(
        f"https://ntfy.sh/{topic}",
        data=message.encode("utf-8"),
        headers=headers,
        timeout=20,
    )
    resp.raise_for_status()


def main():
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    if not topic:
        raise RuntimeError("NTFY_TOPIC secret is not set.")

    choghadiya_text = fetch_rendered_text(CHOGHADIYA_URL)
    panchaka_text = fetch_rendered_text(PANCHAKA_URL)

    try:
        windows = extract_pure_windows(choghadiya_text, panchaka_text)
    except Exception as exc:
        notice = (
            f"Muhurat Gemini check failed for {TODAY_STR}. "
            f"Re-run daily.yml manually from GitHub Actions if needed."
        )
        print(f"ERROR: {exc}")
        send_ntfy(topic, f"Muhurat Alert Notice ({TODAY_STR})", notice)
        raise

    if not windows:
        summary = (
            f"No pure good Choghadiya + Panchaka Rahita overlaps for "
            f"{TODAY_STR} (12:00 AM - 12:00 AM)."
        )
        print(summary)
        send_ntfy(topic, f"Muhurat Summary ({TODAY_STR})", summary)
        return

    lines = []
    for w in windows:
        s_str = w["start"].strftime("%I:%M %p")
        e_str = w["end"].strftime("%I:%M %p")
        lines.append(f"• {s_str} – {e_str} ({w['label']})")

    summary_body = "\n".join(lines)
    print("TODAY'S PURE WINDOWS:\n" + summary_body)

    # 1. Immediate summary for today's 12:00 AM - 12:00 AM clock window
    send_ntfy(topic, f"Pure Good Muhurat ({TODAY_STR})", summary_body)

    # 2. Schedule exact-minute alerts for windows starting in the future
    now_refresh = datetime.now(TZ)
    for w in windows:
        if w["start"] > now_refresh + timedelta(seconds=30):
            s_str = w["start"].strftime("%I:%M %p")
            e_str = w["end"].strftime("%I:%M %p")
            msg = f"Pure Good Muhurat starts now: {s_str} – {e_str} ({w['label']})"
            send_ntfy(topic, "Muhurat Window Starting", msg, deliver_at=w["start"])
            print(f"QUEUED ALERT AT {s_str}: {msg}")


if __name__ == "__main__":
    main()
