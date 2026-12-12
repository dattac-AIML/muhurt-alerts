import json
import os
import re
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

# Matches "Shubha - Good", "Amrita - Best", "Labha - Gain", "Char/Chara/Chala - Neutral/Movable"
GOOD_CHOG_PATTERN = re.compile(
    r"\b(shubha|amrita|labha|chara|char|chala)\s*[-–]\s*(good|best|gain|neutral|movable)\b",
    re.IGNORECASE,
)

# Panchaka Rahita rows on Drik Panchang appear as "Shubha - Good" or "Good Muhurta"
GOOD_PANCHAKA_PATTERN = re.compile(
    r"\b(shubha\s*[-–]\s*good|good\s*muhurta)\b",
    re.IGNORECASE,
)

TIME_RANGE_RE = re.compile(
    r"(\d{1,2}:\d{2}\s*(?:AM|PM))\s*(?:to|-|–)\s*(\d{1,2}:\d{2}\s*(?:AM|PM))",
    re.IGNORECASE,
)

BAD_ROW_TERMS = (
    "udvega",
    "roga",
    "kala",
    "bad",
    "evil",
    "loss",
    "vaar vela",
    "kaal vela",
    "kaal ratri",
)

FORBIDDEN_PANCHAKA_TERMS = (
    "mrityu",
    "agni",
    "raja",
    "chora",
    "roga",
    "bad",
    "evil",
    "danger",
    "risk",
    "disease",
)


def normalize_text(text: str) -> str:
    # Insert spaces where HTML/CSS glues words or digits together (e.g., "PMVaar Vela" -> "PM Vaar Vela")
    spaced = re.sub(r"(?<=[a-z])(?=[A-Z0-9])|(?<=[0-9])(?=[a-zA-Z])", " ", text)
    return " ".join(spaced.replace("–", "-").lower().split())


def is_clean_choghadiya_row(row_text: str) -> bool:
    norm = normalize_text(row_text)
    if any(bad in norm for bad in BAD_ROW_TERMS):
        return False
    return bool(GOOD_CHOG_PATTERN.search(norm))


def is_clean_good_muhurta_row(row_text: str) -> bool:
    norm = normalize_text(row_text)
    if any(bad in norm for bad in FORBIDDEN_PANCHAKA_TERMS):
        return False
    return bool(GOOD_PANCHAKA_PATTERN.search(norm))


def fetch_structured_schedule(url: str) -> str:
    """Extract ONLY single-slot leaf schedule rows (exactly 1 time range per line)."""
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        page.goto(url, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(3000)

        rows = page.evaluate(
            """
            () => {
                const items = [];
                const timeRangeRegex = /\\d{1,2}:\\d{2}\\s*(?:AM|PM)\\s*(?:to|-|–)\\s*\\d{1,2}:\\d{2}\\s*(?:AM|PM)/gi;
                document.querySelectorAll('tr, div, li').forEach(el => {
                    const txt = el.innerText.replace(/\\s+/g, ' ').trim();
                    const matches = txt.match(timeRangeRegex);
                    if (txt && matches && matches.length === 1 && txt.length <= 95) {
                        items.push(txt);
                    }
                });
                return [...new Set(items)];
            }
            """
        )
        browser.close()

    return "\n".join(rows)[:22000]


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


def merge_intervals(
    intervals: list[tuple[datetime, datetime]]
) -> list[tuple[datetime, datetime]]:
    """Sort and merge overlapping or back-to-back touching time ranges."""
    if not intervals:
        return []
    sorted_iv = sorted(intervals, key=lambda x: x[0])
    merged = [sorted_iv[0]]
    for start, end in sorted_iv[1:]:
        prev_start, prev_end = merged[-1]
        if start <= prev_end:
            merged[-1] = (prev_start, max(prev_end, end))
        else:
            merged.append((start, end))
    return merged


def extract_blocked_vela_times(choghadiya_text: str) -> set[tuple[time, time]]:
    """Capture any time range paired with Vaar Vela, Kaal Vela, or Kaal Ratri."""
    blocked = set()
    for line in choghadiya_text.splitlines():
        norm = normalize_text(line)
        if any(tag in norm for tag in ("vaar vela", "kaal vela", "kaal ratri")):
            m = TIME_RANGE_RE.search(line)
            if m:
                t1 = datetime.strptime(m.group(1).upper().replace(" ", ""), "%I:%M%p").time()
                t2 = datetime.strptime(m.group(2).upper().replace(" ", ""), "%I:%M%p").time()
                blocked.add((t1, t2))
    return blocked


def parse_exact_times_from_raw_line(
    raw_line: str, json_start: str, json_end: str
) -> tuple[datetime, datetime] | None:
    """Parse start/end directly from raw_line and confirm clock times match."""
    m = TIME_RANGE_RE.search(raw_line)
    if not m:
        return None

    t1 = datetime.strptime(m.group(1).upper().replace(" ", ""), "%I:%M%p").time()
    t2 = datetime.strptime(m.group(2).upper().replace(" ", ""), "%I:%M%p").time()

    j_start_dt = datetime.strptime(json_start, "%Y-%m-%d %H:%M").replace(tzinfo=TZ)
    j_end_dt = datetime.strptime(json_end, "%Y-%m-%d %H:%M").replace(tzinfo=TZ)

    if j_start_dt.time() != t1 or j_end_dt.time() != t2:
        return None

    return j_start_dt, j_end_dt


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
Today is {TODAY_STR} (overnight after midnight is {TOMORROW_STR}) in Plainsboro, NJ (America/New_York).
Below are single-slot schedule rows scraped from Drik Panchang. Each line has ONE time range.
Note: Drik Panchang lists a Hindu day from sunrise on {TODAY_STR} through early morning on {TOMORROW_STR} (rows marked "{TOMORROW_STR}" or after midnight belong to {TOMORROW_STR}).

Extract the rows into JSON:
{{
  "choghadiya": [
    {{
      "start": "YYYY-MM-DD HH:MM",
      "end": "YYYY-MM-DD HH:MM",
      "raw_line": "copy exact line verbatim from CHOGHADIYA ROWS"
    }}
  ],
  "panchaka_rahita": [
    {{
      "start": "YYYY-MM-DD HH:MM",
      "end": "YYYY-MM-DD HH:MM",
      "raw_line": "copy exact line verbatim from PANCHAKA RAHITA ROWS"
    }}
  ]
}}

--- CHOGHADIYA ROWS ---
{choghadiya_text}

--- PANCHAKA RAHITA ROWS ---
{panchaka_text}
"""

    raw_json = call_free_tier_hierarchy(client, prompt)
    parsed = json.loads(raw_json)

    norm_chog_lines = {normalize_text(line) for line in choghadiya_text.splitlines() if line.strip()}
    norm_panch_lines = {normalize_text(line) for line in panchaka_text.splitlines() if line.strip()}
    blocked_velas = extract_blocked_vela_times(choghadiya_text)

    # 1. Validate Choghadiya rows against exact line set, hyphen pattern, bad terms, and Vela times
    valid_chog = []
    for row in parsed.get("choghadiya", []):
        raw_line = row.get("raw_line", "").strip()
        norm_line = normalize_text(raw_line)

        if norm_line not in norm_chog_lines:
            continue
        if not is_clean_choghadiya_row(norm_line):
            continue

        times = parse_exact_times_from_raw_line(raw_line, row["start"], row["end"])
        if not times:
            continue
        if (times[0].time(), times[1].time()) in blocked_velas:
            continue

        match = GOOD_CHOG_PATTERN.search(norm_line)
        chog_name = match.group(1).title()
        if chog_name in ("Chara", "Chala"):
            chog_name = "Char"

        clipped = clip_to_clock_day(times[0], times[1], TODAY)
        if clipped and (clipped[1] - clipped[0]) <= timedelta(hours=3):
            valid_chog.append((clipped[0], clipped[1], chog_name))

    # 2. Validate and merge back-to-back / duplicate Panchaka Rahita Good Muhurta intervals
    raw_panchaka = []
    for row in parsed.get("panchaka_rahita", []):
        raw_line = row.get("raw_line", "").strip()
        norm_line = normalize_text(raw_line)

        if norm_line not in norm_panch_lines:
            continue
        if not is_clean_good_muhurta_row(norm_line):
            continue

        times = parse_exact_times_from_raw_line(raw_line, row["start"], row["end"])
        if not times:
            continue

        clipped = clip_to_clock_day(times[0], times[1], TODAY)
        if clipped and (clipped[1] - clipped[0]) <= timedelta(hours=4):
            raw_panchaka.append(clipped)

    valid_panchaka = merge_intervals(raw_panchaka)

    # 3. Deterministic exact minute-by-minute intersection + deduplication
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

    seen = set()
    unique_windows = []
    for w in sorted(pure_windows, key=lambda x: x["start"]):
        key = (w["start"], w["end"], w["label"])
        if key not in seen:
            seen.add(key)
            unique_windows.append(w)

    return unique_windows


def send_ntfy(topic: str, title: str, message: str, deliver_at: datetime | None = None):
    headers = {
        "Title": title,
        "Priority": "default",
    }
    if deliver_at is not None:
        headers["At"] = str(int(deliver_at.timestamp()))

    resp = requests.post(
        f"https://ntfy.sh/{topic}",
