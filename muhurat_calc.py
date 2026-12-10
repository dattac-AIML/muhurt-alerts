import math
import os
import re
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo
import requests

try:
    import swisseph as swe

    HAS_SWISSEPH = True
except ImportError:
    swe = None
    HAS_SWISSEPH = False

NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "").strip()
PLACE_NAME = "Plainsboro, NJ"
LATITUDE = 40.3323
LONGITUDE = -74.5632
TZ = ZoneInfo("America/New_York")

# Standard Choghadiya cycle (7 lords)
CHOG_CYCLE = ["Udveg", "Char", "Labha", "Amrita", "Kaal", "Shubha", "Rog"]
GOOD_CHOGHADIYA = {"Amrita", "Shubha", "Labha"}

# Day Choghadiya starting index by weekday (Monday=0 .. Sunday=6)
DAY_START_INDEX = {
    0: 5,  # Monday -> Shubha
    1: 0,  # Tuesday -> Udveg
    2: 3,  # Wednesday -> Amrita
    3: 1,  # Thursday -> Char
    4: 4,  # Friday -> Kaal
    5: 6,  # Saturday -> Rog
    6: 2,  # Sunday -> Labha
}

# Night Choghadiya starting index by weekday (Monday=0 .. Sunday=6)
NIGHT_START_INDEX = {
    0: 1,  # Monday -> Char
    1: 4,  # Tuesday -> Kaal
    2: 6,  # Wednesday -> Rog
    3: 2,  # Thursday -> Labha
    4: 5,  # Friday -> Shubha
    5: 0,  # Saturday -> Udveg
    6: 3,  # Sunday -> Amrita
}


def make_tz_dt(d: date, t: time, tz: ZoneInfo) -> datetime:
    return datetime.combine(d, t, tzinfo=tz).replace(fold=0)


def _solar_event_utc(d: date, lat: float, lon: float, rising: bool) -> datetime:
    """Fallback NOAA-style sunrise/sunset calculation in UTC when pyswisseph is not installed."""
    n = d.timetuple().tm_yday
    lng_hour = lon / 15.0
    t_approx = n + ((6.0 - lng_hour) / 24.0) if rising else n + ((18.0 - lng_hour) / 24.0)

    m = (0.9856 * t_approx) - 3.289
    l_deg = (m + (1.916 * math.sin(math.radians(m))) + (0.020 * math.sin(math.radians(2 * m))) + 282.634) % 360.0

    ra_hours = (math.degrees(math.atan2(0.91764 * math.tan(math.radians(l_deg)), 1.0)) % 360.0) / 15.0
    l_quadrant = (math.floor(l_deg / 90.0)) * 90.0
    ra_quadrant = (math.floor(ra_hours / 6.0)) * 6.0
    ra_hours = (ra_hours + (l_quadrant - ra_quadrant)) / 24.0

    sin_dec = 0.39782 * math.sin(math.radians(l_deg))
    cos_dec = math.cos(math.asin(sin_dec))
    cos_h = (math.cos(math.radians(90.833)) - (sin_dec * math.sin(math.radians(lat)))) / (
        cos_dec * math.cos(math.radians(lat))
    )
    cos_h = max(-1.0, min(1.0, cos_h))

    h_deg = math.degrees(math.acos(cos_h))
    h_hours = ((360.0 - h_deg) if rising else h_deg) / 15.0

    local_mean_time = h_hours + ra_hours - (0.06571 * t_approx) - 6.622
    ut_hours = (local_mean_time - lng_hour) % 24.0

    midnight_utc = datetime(d.year, d.month, d.day, tzinfo=ZoneInfo("UTC"))
    return midnight_utc + timedelta(hours=ut_hours)


def get_sunrise_sunset(d: date, lat: float, lon: float, tz: ZoneInfo) -> tuple[datetime, datetime]:
    """Return timezone-aware (sunrise, sunset) for calendar date d."""
    if HAS_SWISSEPH:
        local_midnight = make_tz_dt(d, time(0, 0), tz)
        utc_midnight = local_midnight.astimezone(ZoneInfo("UTC"))
        ut_hour = (
            utc_midnight.hour
            + utc_midnight.minute / 60.0
            + utc_midnight.second / 3600.0
        )
        jd_start = swe.julday(utc_midnight.year, utc_midnight.month, utc_midnight.day, ut_hour)
        geopos = (lon, lat, 0.0)
        flags = swe.CALC_RISE | swe.BIT_DISC_CENTER

        rise_res = swe.rise_trans(jd_start, swe.SUN, flags, geopos)
        set_res = swe.rise_trans(jd_start, swe.SUN, swe.CALC_SET | swe.BIT_DISC_CENTER, geopos)

        rise_jd = rise_res[1][0]
        set_jd = set_res[1][0]

        ry, rm, rd, rh = swe.revjul(rise_jd)
        r_hr = int(rh)
        r_min = int((rh - r_hr) * 60)
        r_sec = int(round(((rh - r_hr) * 60 - r_min) * 60))
        rise_utc = datetime(ry, rm, rd, r_hr % 24, r_min, min(r_sec, 59), tzinfo=ZoneInfo("UTC")) + timedelta(
            days=r_hr // 24
        )

        sy, sm, sd, sh = swe.revjul(set_jd)
        s_hr = int(sh)
        s_min = int((sh - s_hr) * 60)
        s_sec = int(round(((sh - s_hr) * 60 - s_min) * 60))
        set_utc = datetime(sy, sm, sd, s_hr % 24, s_min, min(s_sec, 59), tzinfo=ZoneInfo("UTC")) + timedelta(
            days=s_hr // 24
        )

        return rise_utc.astimezone(tz), set_utc.astimezone(tz)

    rise_dt = _solar_event_utc(d, lat, lon, rising=True).astimezone(tz)
    set_dt = _solar_event_utc(d, lat, lon, rising=False).astimezone(tz)
    return rise_dt, set_dt


def compute_choghadiya_good(d: date, lat: float, lon: float, tz: ZoneInfo) -> list[tuple[datetime, datetime, str]]:
    """Compute good Choghadiya intervals (Amrita, Shubha, Labha) for day and night."""
    sunrise_today, sunset_today = get_sunrise_sunset(d, lat, lon, tz)
    sunrise_tomorrow, _ = get_sunrise_sunset(d + timedelta(days=1), lat, lon, tz)

    weekday = d.weekday()
    day_step = (sunset_today - sunrise_today) / 8.0
    night_step = (sunrise_tomorrow - sunset_today) / 8.0

    good_windows: list[tuple[datetime, datetime, str]] = []

    day_idx = DAY_START_INDEX[weekday]
    for slot in range(8):
        lord = CHOG_CYCLE[(day_idx + slot) % len(CHOG_CYCLE)]
        if lord in GOOD_CHOGHADIYA:
            start = sunrise_today + (day_step * slot)
            end = sunrise_today + (day_step * (slot + 1))
            good_windows.append((start, end, lord))

    night_idx = NIGHT_START_INDEX[weekday]
    for slot in range(8):
        lord = CHOG_CYCLE[(night_idx + slot) % len(CHOG_CYCLE)]
        if lord in GOOD_CHOGHADIYA:
            start = sunset_today + (night_step * slot)
            end = sunset_today + (night_step * (slot + 1))
            good_windows.append((start, end, lord))

    good_windows.sort(key=lambda item: item[0].timestamp())
    return good_windows


def compute_panchaka_rahita_windows(d: date, lat: float, lon: float, tz: ZoneInfo) -> list[tuple[datetime, datetime, str]]:
    """
    Compute Panchaka Rahita (non-Panchaka) intervals across the Panchang day
    from sunrise_today to sunrise_tomorrow.
    """
    sunrise_today, _ = get_sunrise_sunset(d, lat, lon, tz)
    sunrise_tomorrow, _ = get_sunrise_sunset(d + timedelta(days=1), lat, lon, tz)

    if not HAS_SWISSEPH:
        return [(sunrise_today, sunrise_tomorrow, "Panchaka Rahita (Approx)")]

    panchaka_nakshatras = {21, 22, 23, 24, 25}
    step = timedelta(minutes=15)
    cursor = sunrise_today
    rahita_spans: list[tuple[datetime, datetime, str]] = []
    active_start: datetime | None = None

    while cursor < sunrise_tomorrow:
        nxt = min(cursor + step, sunrise_tomorrow)
        utc_dt = cursor.astimezone(ZoneInfo("UTC"))
        ut_h = utc_dt.hour + utc_dt.minute / 60.0 + utc_dt.second / 3600.0
        jd = swe.julday(utc_dt.year, utc_dt.month, utc_dt.day, ut_h)

        swe.set_sid_mode(swe.SIDM_LAHIRI, 0, 0)
        moon_lon = swe.calc_ut(jd, swe.MOON, swe.FLG_SWIEPH | swe.FLG_SIDEREAL)[0][0] % 360.0
        nak_idx = int(moon_lon // (360.0 / 27.0))
        rashi_idx = int(moon_lon // 30.0)

        is_panchaka = (rashi_idx in (10, 11)) or (nak_idx in panchaka_nakshatras)
        if not is_panchaka and active_start is None:
            active_start = cursor
        elif is_panchaka and active_start is not None:
            rahita_spans.append((active_start, cursor, "Panchaka Rahita"))
            active_start = None

        cursor = nxt

    if active_start is not None:
        rahita_spans.append((active_start, sunrise_tomorrow, "Panchaka Rahita"))

    return rahita_spans


def find_overlaps(
    chog_list: list[tuple[datetime, datetime, str]],
    panch_list: list[tuple[datetime, datetime, str]],
    tz: ZoneInfo,
) -> list[tuple[datetime, datetime, datetime, str, str]]:
    now = datetime.now(tz)
    now_ts = now.timestamp()
    max_ts = (now + timedelta(hours=72)).timestamp()
    seen = set()
    overlaps = []

    for c_start, c_end, c_label in chog_list:
        for p_start, p_end, p_label in panch_list:
            start = c_start if c_start.timestamp() >= p_start.timestamp() else p_start
            end = c_end if c_end.timestamp() <= p_end.timestamp() else p_end

            if start.timestamp() < end.timestamp() and end.timestamp() > now_ts:
                if start.timestamp() > max_ts:
                    continue
                alert_at = start if start.timestamp() > now_ts else now + timedelta(seconds=10)
                key = (int(start.timestamp()), int(end.timestamp()), c_label)
                if key not in seen:
                    seen.add(key)
                    overlaps.append((alert_at, start, end, c_label, p_label))

    overlaps.sort(key=lambda x: x[1].timestamp())
    return overlaps


def schedule_ntfy(alert_dt: datetime, start_dt: datetime, end_dt: datetime, chog_label: str, panch_label: str) -> None:
    if not NTFY_TOPIC:
        print("  [SKIP ntfy] NTFY_TOPIC not set.", flush=True)
        return
    window_str = f"{start_dt.strftime('%I:%M %p')} to {end_dt.strftime('%I:%M %p')}"
    safe_label = re.sub(r"[^A-Za-z0-9 _-]", "", chog_label).strip() or "Good Muhurat"
    payload = f"{safe_label} + {panch_label} active ({window_str}) in {PLACE_NAME}.".encode("utf-8")
    headers = {
        "Title": f"Combined Good Muhurat: {safe_label}",
        "At": str(int(alert_dt.timestamp())),
        "Priority": "high",
        "Tags": "sparkles,clock",
    }
    resp = requests.post(
        f"https://ntfy.sh/{NTFY_TOPIC}",
        data=payload,
        headers=headers,
        timeout=15,
    )
    if not resp.ok:
        raise RuntimeError(f"ntfy.sh HTTP {resp.status_code}: {resp.text}")


def main() -> None:
    target_date = datetime.now(TZ).date()
    sunrise, sunset = get_sunrise_sunset(target_date, LATITUDE, LONGITUDE, TZ)

    print(
        f"Engine={'pyswisseph' if HAS_SWISSEPH else 'solar-fallback'} | Place={PLACE_NAME} ({TZ.key}) | Date={target_date}",
        flush=True,
    )
    print(
        f"Sunrise: {sunrise.strftime('%b %d %I:%M %p')} | Sunset: {sunset.strftime('%b %d %I:%M %p')}",
        flush=True,
    )

    chog = compute_choghadiya_good(target_date, LATITUDE, LONGITUDE, TZ)
    panch = compute_panchaka_rahita_windows(target_date, LATITUDE, LONGITUDE, TZ)

    print("=== CHOGHADIYA (GOOD) ===", flush=True)
    for s, e, lbl in chog:
        print(f"  {lbl}: {s.strftime('%b %d %I:%M %p')} -> {e.strftime('%b %d %I:%M %p')}", flush=True)

    print("=== PANCHAKA RAHITA WINDOWS ===", flush=True)
    for s, e, lbl in panch:
        print(f"  {lbl}: {s.strftime('%b %d %I:%M %p')} -> {e.strftime('%b %d %I:%M %p')}", flush=True)

    overlaps = find_overlaps(chog, panch, TZ)
    print("=== OVERLAPPING GOOD MUHURAT WINDOWS ===", flush=True)
    if not overlaps:
        print("  None remaining.", flush=True)
        return

    for alert_dt, s, e, c_lbl, p_lbl in overlaps:
        schedule_ntfy(alert_dt, s, e, c_lbl, p_lbl)
        print(
            f"  QUEUED: {c_lbl} + {p_lbl} | {s.strftime('%b %d %I:%M %p')} -> {e.strftime('%b %d %I:%M %p')} (alert at {alert_dt.strftime('%I:%M %p')})",
            flush=True,
        )


if __name__ == "__main__":
    main()
