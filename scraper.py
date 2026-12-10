import re
from playwright.sync_api import sync_playwright

URLS = {
    "choghadiya": "https://www.drikpanchang.com/muhurat/choghadiya.html?geoname-id=5102727",
    "panchaka": "https://www.drikpanchang.com/muhurat/panchaka-rahita-muhurat.html?geoname-id=5102727",
}

with sync_playwright() as p:
    browser = p.chromium.launch(headless=True)
    page = browser.new_page()
    for name, url in URLS.items():
        page.goto(url, wait_until="domcontentloaded", timeout=35000)
        page.wait_for_timeout(4000)
        print(f"=== RAW {name.upper()} ===", flush=True)
        for idx, line in enumerate(page.inner_text("body").splitlines()):
            clean = re.sub(r"\s+", " ", line).strip()
            if clean and ("AM" in clean or "PM" in clean or "Dec" in clean or any(w in clean for w in ["Amrita", "Shubha", "Labha", "Chara", "Roga", "Kala", "Udvega", "Muhurta", "Panchaka", "Vela", "Ratri"])):
                print(f"{idx:03d}: {clean}", flush=True)
    browser.close()
