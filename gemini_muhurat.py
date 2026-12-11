import json
import os
import time as pytime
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

# Free-tier capable models ordered from primary to fallback
MODELS = ["gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.5-flash-lite"]


def fetch_rendered_text(url: str) -> str:
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        page.goto(url, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(3000)
        text = page.inner_text("body")
        browser.close()
    return text[:18000]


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


def extract_pure_windows(choghadiya_text: str, panchaka_text: str) -> list[dict]:
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY secret is not set.")

    client = genai.Client(api_key=api_key)

    prompt = f"""
Today is {TODAY_STR} (and overnight after midnight is {TOMORROW_STR}) in Plainsboro, NJ (America/New_York).
Using ONLY the two Drik Panchang page texts below, find ONLY pure auspicious overlapping windows.

STRICT RULES:
1. Auspicious Choghadiya: Keep ONLY Char, Labha, Amrita, and Shubha.
2. Choghadiya Exclusions: Exclude Udvega, Roga, Kala, AND exclude any window flagged as Vaar Vela, Kaal Vela, or Kaal Ratri.
3. Panchaka Rahita: Keep ONLY intervals labeled "Good Muhurta". Exclude Mrityu, Agni, Raja, Chora, and Roga Panchaka.
4. Overlap: Return ONLY the exact minute-by-minute intersections where a valid Auspicious Choghadiya overlaps with a Panchaka Rahita Good Muhurta.
5. Output ONLY valid JSON as a list of objects with keys:
   - "start": "YYYY-MM-DD HH:MM" (24-hour local America/New_York time)
   - "end": "YYYY-MM-DD HH:MM" (24-hour local America/New_York time)
   - "label": short description like "Shubha + Good Muhurta"
If there are no pure overlapping windows, return [].

--- CHOGHADIYA PAGE ---
{choghadiya_text}

--- PANCHAKA RAHITA PAGE ---
{panchaka_text}
"""

    response = None
    last_err = None

    for model_name in MODELS:
        for attempt in range(2):
            try:
                print(f"Calling {model_name} (attempt {attempt + 1}/2)...")
                response = client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        thinking_config=types.ThinkingConfig(thinking_level="LOW"),
                    ),
                )
                break
            except Exception as exc:
                last_err = exc
                print(f"{model_name} attempt {attempt + 1} failed: {exc}")
                if attempt == 0:
                    pytime.sleep(3)
        if response is not None:
            break

    if response is None or not response.text:
        raise RuntimeError(f"All Gemini models failed: {last_err}")

    raw_items = json.loads(response.text.strip())
    clean_windows = []

    for item in raw_items:
        start_dt = datetime.strptime(item["start"], "%Y-%m-%d %H:%M").replace(tzinfo=TZ)
        end_dt = datetime.strptime(item["end"], "%Y-%m-%d %H:%M").replace(tzinfo=TZ)
        clipped = clip_to_clock_day(start_dt, end_dt, TODAY)
        if clipped:
            clean_windows.append(
                {
                    "start": clipped[0],
                    "end": clipped[1],
                    "label": item.get("label", "Pure Good Muhurat"),
                }
            )

    clean_windows.sort(key=lambda w: w["start"])
    return clean_windows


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
            f"Muhurat Gemini check failed for {TODAY_STR} (likely temporary 503 load). "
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
