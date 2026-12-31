"""Google Flights quotes from Google's server-rendered search HTML.

The direct HTTP client keeps one normal cookie session per source instance.
Airport/date/currency state and every fare card are validated before offers are
returned. Direct SSR parsing avoids dependence on browser hydration, which was
unreliable in our live probes.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
from datetime import date, datetime, time, timedelta
from typing import Optional
from itertools import islice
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
# (scan request count scales linearly with sample count; keep the configured
# sparse schedule when changing the transport).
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
    return f"https://www.google.com/travel/flights?tfs={token}&hl=zh-TW&curr=TWD"


def _search_state_checks(body: str, origin: str, destination: str, day: date, controls: list[str]) -> dict[str, bool]:
    return {
        "one_way": "單程" in body,
        "economy": "經濟艙" in body,
        "search_results": "搜尋結果" in body,
        "currency_twd": "幣別TWD" in re.sub(r"\s+", "", body),
        "origin": any(re.fullmatch(rf"從哪裡出發？ .* {origin}", label) is not None for label in controls),
        "destination": any(re.fullmatch(rf"要去哪裡？ .* {destination}", label) is not None for label in controls),
        "departure_date": re.search(rf"追蹤從[^\n]*{day.isoformat()}出發的票價", body) is not None,
    }


def _valid_search_state(body: str, origin: str, destination: str, day: date, controls: list[str]) -> bool:
    # Full year comes from Google's rendered price-tracking search description.
    # City labels alone cannot distinguish NRT from HND.
    return all(_search_state_checks(body, origin, destination, day, controls).values())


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


class GoogleFlightsFetchError(RuntimeError):
    """A Google response could not establish trustworthy quote coverage."""

    def __init__(self, message: str, *, retryable: bool = False, details: dict | None = None) -> None:
        super().__init__(message)
        self.retryable = retryable
        self.details = details


def _parse_ssr_offers(html: str, origin: str, destination: str, day: date, url: str) -> list[FlightOffer]:
    from selectolax.lexbor import LexborHTMLParser

    document = LexborHTMLParser(html)
    for node in document.css("script,style"):
        node.decompose()
    body = document.body.text(separator="\n") if document.body else ""
    title = document.css_first("title")
    title_text = title.text().strip() if title else ""
    verifying = any(re.fullmatch(r"verifying\s*(?:\.{3}|…)", text.strip(), re.IGNORECASE)
                    for text in (title_text, *body.splitlines()))
    if verifying or any(marker in body.lower() for marker in ("unusual traffic", "不是機器人", "驗證您是人類")):
        raise GoogleFlightsFetchError("verification_page")
    controls = [node.attributes.get("aria-label", "") for node in document.css("input[aria-label]")]
    cards = document.css('[aria-label*="新台幣"][aria-label*="搭乘"]')
    if not _valid_search_state(body, origin, destination, day, controls):
        details = {
            "title": title.text()[:200] if title else "",
            "controls": [label[:200] for label in controls[:8]],
            "body_excerpt": body[:1500],
            "currency_context": [body[max(0, match.start() - 60):match.end() + 100]
                                 for match in islice(re.finditer(r"TWD|幣別", body), 3)],
            "date_lines": list(islice((line[:240] for line in body.splitlines()
                                       if day.isoformat() in line), 3)),
            "card_count": len(cards),
            "checks": _search_state_checks(body, origin, destination, day, controls),
        }
        raise GoogleFlightsFetchError(
            "search_state_mismatch", retryable=not controls or "系統發生錯誤" in body, details=details,
        )
    if not cards:
        raise GoogleFlightsFetchError("quote_cards_missing", retryable=True)
    offers = []
    seen = set()
    for card in cards[:200]:
        label = card.attributes.get("aria-label", "")
        # A hidden aria div often has no text. Cabin alternatives live beside it
        # inside the flight's own list item; never inspect the entire list/page.
        item = card
        while item is not None and item.tag not in ("li", "ul", "body"):
            if item.attributes.get("role") == "listitem":
                break
            item = item.parent
        if item is None or (item.tag != "li" and item.attributes.get("role") != "listitem"):
            continue
        card_text = item.text(separator=" ")
        if any(cabin in label or cabin in card_text for cabin in ("商務艙", "頭等艙")):
            continue
        parsed = _validated_card(label, origin, destination, day)
        if not parsed:
            continue
        code = AIRLINE_NAME_TO_CODE.get(parsed["airline_name"])
        if not code:
            continue
        fingerprint = (code, parsed["departure_at"], parsed["price"])
        if fingerprint in seen:
            continue
        seen.add(fingerprint)
        offers.append(FlightOffer(
            source="google_flights", airline=code, flight_number=code,
            origin=origin, destination=destination,
            departure_at=parsed["departure_at"], arrival_at=parsed["arrival_at"],
            duration_minutes=parsed["duration"], stops=0, price_twd=float(parsed["price"]),
            currency="TWD", baggage_included=False, fare_class="economy", deep_link=url,
        ))
    return offers


class GoogleFlightsSource(FlightSource):
    name = "google_flights"

    def __init__(self) -> None:
        self._cache: dict[tuple[str, str, str], list[FlightOffer]] = {}
        self._client = None
        self._state_diagnostic_logged = False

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

    def _get_client(self):
        if self._client is None:
            from primp import Client

            self._client = Client(
                impersonate="chrome_145", impersonate_os="macos", referer=True,
                cookie_store=True, proxy=None, timeout=30, connect_timeout=15,
                headers={"Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8"},
            )
        return self._client

    async def _scrape_async(
        self, origin: str, destination: str, dep_date: date,
    ) -> list[FlightOffer]:
        # Retain the async entry point used by sparse/exact-date searches. HTTP
        # itself is synchronous; no browser or event-loop-dependent client exists.
        url = _build_search_url(origin, destination, dep_date)
        for attempt in range(2):
            try:
                try:
                    response = self._get_client().get(url)
                except Exception as error:
                    raise GoogleFlightsFetchError("transport_error", retryable=True) from error
                status = response.status_code
                if status != 200:
                    raise GoogleFlightsFetchError(
                        f"http_status_{status}", retryable=status in (500, 502, 503, 504),
                    )
                if any(path in str(response.url) for path in ("/sorry/", "/sgsync")):
                    raise GoogleFlightsFetchError("verification_page")
                offers = _parse_ssr_offers(response.text, origin, destination, dep_date, url)
                log.info("Google Flights SSR %s→%s %s: %d offers",
                         origin, destination, dep_date, len(offers))
                return offers
            except GoogleFlightsFetchError as error:
                if error.details is not None and not self._state_diagnostic_logged:
                    self._state_diagnostic_logged = True
                    log.warning("Google Flights SSR state_diagnostic %s→%s %s: %s",
                                origin, destination, dep_date,
                                json.dumps(error.details, ensure_ascii=False, sort_keys=True))
                log.warning("Google Flights SSR %s→%s %s attempt=%d/2: %s",
                            origin, destination, dep_date, attempt + 1, error)
                if not error.retryable or attempt == 1:
                    raise
                # One ordinary retry for transient transport/server/empty SSR.
                # No cookie reset, proxy, verification bypass, or unlimited retry.
                await asyncio.sleep(1)
        raise GoogleFlightsFetchError("retry_limit_reached")
