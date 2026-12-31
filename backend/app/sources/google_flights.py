"""Google Flights scraper via Playwright.

Reality-check before reading further:
- Google Flights aggressively rotates anti-bot challenges. This scraper uses
  manual stealth tweaks and real-Chrome user-agent. As of 2026-05 it works
  from a residential IP (your Mac); from datacenter IPs (GitHub Actions) the
  block rate is much higher.
- Each (route, date) takes ~10-15s. We sample a subset of days per route
  rather than scanning all 90.
- Selectors rely on Chinese aria-labels (locale=zh-TW). If Google flips the
  locale or the page structure, parsing falls back to returning [].
- Dedicated to BR/JX prices — Travelpayouts already covers CI well.
"""
from __future__ import annotations

import asyncio
import base64
import logging
import re
from datetime import date, datetime, time, timedelta
from typing import Optional
from zoneinfo import ZoneInfo

from .base import FlightOffer, FlightSource

log = logging.getLogger(__name__)

# Airline name (Google's display) → IATA code. Only carriers we care about.
AIRLINE_NAME_TO_CODE = {
    "中華航空": "CI",
    "長榮航空": "BR",
    "星宇航空": "JX",
    "日本航空": "JL",
    "全日空": "NH",
    "全日本空輸": "NH",
    "國泰航空": "CX",
    "新加坡航空": "SQ",
    "大韓航空": "KE",
    "韓亞航空": "OZ",
    # LCCs (intentionally listed so they get a code; airline whitelist filters them out)
    "台灣虎航": "IT",
    "捷星日本航空": "GK",
    "酷航": "TR",
    "泰國獅航": "SL",
    "樂桃航空": "MM",
    "亞洲航空": "AK",
    "越捷航空": "VZ",
}

# Days-from-today to sample. 7 points evenly across the 180-day window
# (scan time scales linearly with sample count; staying at 7 keeps each
# full scan around ~14min, well under GH Actions' 25min timeout).
SAMPLE_OFFSETS = [7, 30, 60, 90, 120, 150, 180]

# Even the cheapest direct one-way TPE↔JP fare clears NT$5,000 in practice.
# Anything below this may be a savings/miles fragment rather than the fare;
# reject it even if the rest of the card looks valid.
MIN_REALISTIC_TWD = 3000


# Airport identity must come from the rendered search and card, not city names.
AIRPORT_NAMES = {
    "TPE": ("臺灣桃園國際機場", "台灣桃園國際機場"),
    "TSA": ("臺北松山機場", "台北松山機場", "松山機場"),
    "NRT": ("成田國際機場",), "HND": ("羽田機場", "東京國際機場", "東京國際機場(羽田機場)"),
    "KIX": ("關西國際機場",), "FUK": ("福岡機場",), "OKA": ("那霸機場",),
    "CTS": ("新千歲機場",),
}


def _build_search_url(origin: str, destination: str, day: date) -> str:
    """Encode SearchParams: one leg (3), one-way (19=2), adult (8=1), economy (9=1).

    Wire schema: nickvanw/flights proto/flights.proto. Airport IDs use Place field 2;
    flight date is field 2, origin 13 and destination 14. No natural-language q.
    """
    if origin not in AIRPORT_NAMES or destination not in AIRPORT_NAMES:
        raise ValueError("Unsupported airport")
    def field(number: int, value: bytes) -> bytes:
        return bytes([number * 8 + 2, len(value)]) + value
    leg = (field(2, day.isoformat().encode())
           + field(13, field(2, origin.encode()))
           + field(14, field(2, destination.encode())))
    payload = field(3, leg) + bytes([72, 1, 64, 1, 152, 1, 2])
    token = base64.urlsafe_b64encode(payload).decode().rstrip("=")
    return f"https://www.google.com/travel/flights/search?tfs={token}&hl=zh-TW&curr=TWD"


def _valid_search_state(body: str, origin: str, destination: str, day: date, controls: list[str]) -> bool:
    # Full year comes from Google's rendered price-tracking search description.
    # City labels alone cannot distinguish NRT from HND.
    return bool(
        "單程" in body and "經濟艙" in body and "搜尋結果" in body and "幣別TWD" in re.sub(r"\s+", "", body)
        and any(re.fullmatch(rf"從哪裡出發？ .* {origin}", label) for label in controls)
        and any(re.fullmatch(rf"要去哪裡？ .* {destination}", label) for label in controls)
        and re.search(rf"追蹤從[^\n]*{day.isoformat()}出發的票價", body)
    )


def _validated_card(label: str, origin: str, destination: str, day: date) -> Optional[dict]:
    parsed = _parse_aria_label(label, day)
    if not parsed or parsed["price"] < MIN_REALISTIC_TWD or not parsed["direct"]:
        return None
    # Anchor both dates and airport identities to the departure/arrival sentences.
    pattern = (r"(?P<m>\d+)月\s*(?P<d>\d+)\s*"
               r"(?P<t>(?:凌晨|清晨|早上|上午|中午|下午|晚上)?\s*\d{1,2}:\d{2})")
    dep = re.search(pattern + r"\s*於(?P<a>[^，。]+)出發", label)
    arr = re.search(pattern + r"\s*抵達(?P<a>[^。]+)\。", label)
    if not dep or not arr:
        return None
    if dep['a'] not in AIRPORT_NAMES[origin] or arr['a'] not in AIRPORT_NAMES[destination]:
        return None
    if (int(dep['m']), int(dep['d'])) != (day.month, day.day):
        return None
    # Arrival may cross a month/year, but direct Taiwan/Japan flights cannot take >1 day.
    arrival_day = next((day + timedelta(days=n) for n in (0, 1)
                        if ((day + timedelta(days=n)).month, (day + timedelta(days=n)).day)
                        == (int(arr['m']), int(arr['d']))), None)
    if arrival_day is None:
        return None
    departure = datetime.combine(day, parsed['dep_time'])
    arrival = datetime.combine(arrival_day, parsed['arr_time'])
    dep_zone = ZoneInfo('Asia/Taipei' if origin in ('TPE', 'TSA') else 'Asia/Tokyo')
    arr_zone = ZoneInfo('Asia/Taipei' if destination in ('TPE', 'TSA') else 'Asia/Tokyo')
    elapsed = (arrival.replace(tzinfo=arr_zone).timestamp()
               - departure.replace(tzinfo=dep_zone).timestamp()) / 60
    if not 0 < elapsed <= 600 or elapsed != parsed['duration']:
        return None
    parsed.update(departure_at=departure, arrival_at=arrival)
    return parsed


def _parse_zh_time(s: str) -> Optional[time]:
    """Parse '下午2:25', '上午11:00', '中午12:10', '晚上7:25', '清晨6:35', '凌晨12:45'."""
    s = s.strip()
    m = re.match(r"(凌晨|清晨|早上|上午|中午|下午|晚上)?\s*(\d{1,2}):(\d{2})", s)
    if not m:
        return None
    period, hh, mm = m.group(1), int(m.group(2)), int(m.group(3))
    if period in ("下午", "晚上") and hh < 12:
        hh += 12
    if period == "中午" and hh != 12:
        hh = 12
    if period in ("上午", "早上", "清晨") and hh == 12:
        hh = 0
    if period == "凌晨" and hh == 12:
        hh = 0  # 凌晨12:45 means 00:45
    if hh > 23 or mm > 59:
        return None
    return time(hh, mm)


def _parse_duration_minutes(label: str) -> int:
    """Find '3 小時 10 分鐘' anywhere in label → 190."""
    h = re.search(r"(\d+)\s*小時", label)
    m = re.search(r"(\d+)\s*分鐘", label)
    return int(h.group(1) if h else 0) * 60 + int(m.group(1) if m else 0)


def _parse_aria_label(label: str, dep_date: date) -> Optional[dict]:
    """Parse a flight card's aria-label into structured fields.
    Example label:
      '8099 新台幣起。 搭乘星宇航空的直達航班。 星期三, 7月 1 下午3:00 於臺灣桃園國際機場出發，
       星期三, 7月 1 晚上7:25 抵達成田國際機場。 總交通時間：3 小時 25 分鐘   選擇航班'
    """
    if "新台幣" not in label or "搭乘" not in label:
        return None
    # Anchor on "新台幣起" — the main fare line always has the 起 suffix.
    # Plain "新台幣" can appear in savings/miles fragments that produce
    # absurdly low prices like NT$317.
    price_m = re.match(r"^([\d,]+)\s*新台幣\s*起[。.]", label)
    airline_m = re.search(r"搭乘([^的]+?)的", label)
    direct = "直達" in label
    dep_time_m = re.search(r"(?:^|\s|，)((?:凌晨|清晨|早上|上午|中午|下午|晚上)?\s*\d{1,2}:\d{2})\s*於", label)
    arr_time_m = re.search(r"((?:凌晨|清晨|早上|上午|中午|下午|晚上)?\s*\d{1,2}:\d{2})\s*抵達", label)
    if not (price_m and airline_m and dep_time_m and arr_time_m):
        return None
    price = int(price_m.group(1).replace(",", ""))
    airline_name = airline_m.group(1).strip()
    dep_t = _parse_zh_time(dep_time_m.group(1))
    arr_t = _parse_zh_time(arr_time_m.group(1))
    if not dep_t or not arr_t:
        return None
    duration = _parse_duration_minutes(label)
    return {
        "price": price,
        "airline_name": airline_name,
        "direct": direct,
        "dep_time": dep_t,
        "arr_time": arr_t,
        "duration": duration,
    }


class GoogleFlightsSource(FlightSource):
    name = "google_flights"

    def __init__(self) -> None:
        self._cache: dict[tuple[str, str, str], list[FlightOffer]] = {}

    def search(
        self,
        origin: str,
        destination: str,
        departure_date: date,
    ) -> list[FlightOffer]:
        return self._search(origin, destination, departure_date, exact_date=False)

    def search_exact(
        self,
        origin: str,
        destination: str,
        departure_date: date,
    ) -> list[FlightOffer]:
        """Search an explicitly configured date, bypassing broad-scan sampling."""
        return self._search(origin, destination, departure_date, exact_date=True)

    def _search(
        self,
        origin: str,
        destination: str,
        departure_date: date,
        *,
        exact_date: bool,
    ) -> list[FlightOffer]:
        offset = (departure_date - date.today()).days
        if offset < 0 or (not exact_date and offset not in SAMPLE_OFFSETS):
            return []
        key = (origin, destination, departure_date.isoformat())
        if key in self._cache:
            return self._cache[key]
        try:
            offers = asyncio.run(self._scrape_async(origin, destination, departure_date))
        except RuntimeError as e:
            # Already-running loop (e.g. when triggered from FastAPI) — skip cleanly.
            if "asyncio.run() cannot be called" in str(e) or "running event loop" in str(e):
                log.warning("Google Flights skipped: cannot run inside async loop. "
                            "Trigger via scripts/scan.py instead of API.")
                self._cache[key] = []
                return []
            log.warning("Google Flights scrape error %s→%s %s: %s",
                        origin, destination, departure_date, e)
            self._cache[key] = []
            return []
        except Exception as e:
            log.warning("Google Flights scrape failed %s→%s %s: %s",
                        origin, destination, departure_date, e)
            self._cache[key] = []
            return []
        self._cache[key] = offers
        return offers

    async def _scrape_async(
        self,
        origin: str,
        destination: str,
        dep_date: date,
    ) -> list[FlightOffer]:
        from playwright.async_api import async_playwright

        url = _build_search_url(origin, destination, dep_date)
        offers: list[FlightOffer] = []
        async with async_playwright() as p:
            browser = await p.chromium.launch(
                headless=True,
                args=["--disable-blink-features=AutomationControlled"],
            )
            ctx = await browser.new_context(
                user_agent="Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                           "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/132.0.0.0 Safari/537.36",
                locale="zh-TW",
                timezone_id="Asia/Taipei",
                viewport={"width": 1440, "height": 900},
                extra_http_headers={"Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8"},
            )
            await ctx.add_init_script(
                "Object.defineProperty(navigator,'webdriver',{get:()=>undefined});"
                "Object.defineProperty(navigator,'languages',{get:()=>['zh-TW','zh','en']});"
            )
            page = await ctx.new_page()
            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=30000)
                cards = page.locator('[aria-label*="新台幣"][aria-label*="搭乘"]')
                # Bounded result readiness. A homepage, challenge or empty response fails closed.
                await cards.first.wait_for(state="attached", timeout=20000)
                body = await page.locator('body').inner_text()
                controls = await page.locator('input[aria-label]').evaluate_all(
                    '(els)=>els.map(e=>e.getAttribute("aria-label"))')
                if not _valid_search_state(body, origin, destination, dep_date, controls):
                    log.warning("Google Flights search state mismatch %s→%s %s", origin, destination, dep_date)
                    return []
                n = await cards.count()
                seen_keys: set[tuple] = set()
                for i in range(min(n, 100)):
                    label = await cards.nth(i).get_attribute("aria-label") or ""
                    card_text = await cards.nth(i).inner_text()
                    if "商務艙" in card_text or "頭等艙" in card_text:
                        continue
                    parsed = _validated_card(label, origin, destination, dep_date)
                    if not parsed:
                        continue
                    code = AIRLINE_NAME_TO_CODE.get(parsed["airline_name"])
                    if not code:
                        continue
                    dep_dt = parsed["departure_at"]
                    arr_dt = parsed["arrival_at"]
                    # Dedupe within page (each card duplicates aria text in detail row)
                    fp = (code, dep_dt, parsed["price"])
                    if fp in seen_keys:
                        continue
                    seen_keys.add(fp)
                    offers.append(FlightOffer(
                        source=self.name,
                        airline=code,
                        flight_number=code,  # Google Flights aria doesn't expose flight #
                        origin=origin,
                        destination=destination,
                        departure_at=dep_dt,
                        arrival_at=arr_dt,
                        duration_minutes=parsed["duration"],
                        stops=0,
                        price_twd=float(parsed["price"]),
                        currency="TWD",
                        baggage_included=False,
                        fare_class="economy",
                        deep_link=url,
                    ))
            finally:
                await browser.close()
        log.info("Google Flights %s→%s %s: %d offers", origin, destination, dep_date, len(offers))
        return offers
