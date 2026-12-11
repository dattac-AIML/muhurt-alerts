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

# Plainsboro, NJ (Geoname ID: 5102729) Drik Panchang pages
CHOGHADIYA_URL = "https://www.drikpanchang.com/muhurat/choghadiya.html?geoname-id=5102729"
PANCHAKA_URL = "https://www.drikpanchang.com/muhurat/panchaka-rahita-muhurat.html?geoname-id=5102729"

FREE_TIER_MODELS = [
    "gemini-3.8-flash",
    "gemini-3.6-flash",
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
]

FORBIDDEN_WORDS = (
    "excluded",
    "vaar vela",
    "kaal vela",
    "kaal ratri",
    "udvega",
    "roga",
    "kala",
    "panchaka",
    "mrityu",
    "agni",
    "raja",
    "chora",
)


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
                    thinking_config=types.ThinkingConfig(thinking_level="MEDIUM"),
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
Using ONLY the two Drik Panchang page texts below, find ONLY pure auspicious overlapping windows.

STRICT RULES (DO NOT VIOLATE ANY):
1. Auspicious Choghadiya ONLY: Consider ONLY Char (Chala), Labha, Amrita, and Shubha. Completely ignore Udvega, Roga, and Kala.
2. CRITICAL EXCLUSION — Vaar Vela, Kaal Vela, Kaal Ratri:
   - In Drik Panchang text, "Vaar Vela", "Kaal Vela", or "Kaal Ratri" often appears on the line immediately below or beside an auspicious Choghadiya name (for example, "Amrita" followed by "Vaar Vela"), AND/OR in the summary section of the page.
   - Check EVERY candidate Char, Labha, Amrita, or Shubha window against the entire Choghadiya page text. If ANY part of that Choghadiya row or time range has "Vaar Vela", "Kaal Vela", or "Kaal Ratri", DISCARD IT COMPLETELY.
3. Panchaka Rahita ONLY "Good Muhurta":
   - Keep ONLY intervals explicitly labeled "Good Muhurta" on the Panchaka Rahita page.
   - Discard Mrityu Panchaka, Agni Panchaka, Raja Panchaka, Chora Panchaka, and Roga Panchaka.
4. Exact Intersection:
   - Compute the exact minute-by-minute overlap where a clean Auspicious Choghadiya (with NO Vaar Vela / Kaal Vela / Kaal Ratri) overlaps with a Panchaka Rahita "Good Muhurta".
   - Restrict results to the 24-hour clock day {TODAY_STR} 00:00 to {TOMORROW_STR} 00:00.
5. Output ONLY valid JSON as a list of objects (or [] if none qualify):
   - "start": "YYYY-MM-DD HH:MM" (24-hour local America/New_York time)
   - "end": "YYYY-MM-DD HH:MM" (24-hour local America/New_York time)
   - "label": e.g. "Shubha + Good Muhurta" (ONLY include qualifying windows; NEVER output excluded items)

--- CHOGHADIYA PAGE ---
{choghadiya_text}

--- PANCHAKA RAHITA PAGE ---
{panchaka_text}
"""

    raw_json = call_free_tier_hierarchy(client, prompt)
    raw_items = json.loads(raw_json)

    clean_windows = []
    for item in raw_items:
        label = item.get("label", "Pure Good Muhurat").strip()
        if any(bad in label.lower() for bad in FORBIDDEN_WORDS):
            continue

        start_dt = datetime.strptime(item["start"], "%Y-%m-%d %H:%M").replace(tzinfo=TZ)
        end_dt = datetime.strptime(item["end"], "%Y-%m-%d %H:%M").replace(tzinfo=TZ)
        clipped = clip_to_clock_day(start_dt, end_dt, TODAY)
        if clipped and (clipped[1] - clipped[0]) <= timedelta(hours=3):
            clean_windows.append(
                {
                    "start": clipped[0],
                    "end": clipped[1],
                    "label": label,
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
