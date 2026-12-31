"""Manual, eight-request Google serialization diagnostic; never a coverage scan.

No config, database, notifications, account keys, or third-party fetch service.
Use --dry-run to inspect the case registry without making network requests.
"""
from __future__ import annotations

import argparse
import base64
import json
import platform
import sys
from collections import Counter
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from app.sources.google_flights import (
    GoogleFlightsFetchError, _build_search_url, _parse_ssr_offers,
)

BASE_URL = "https://www.google.com/travel/flights"
ENDPOINTS = {"base": BASE_URL, "search": BASE_URL + "/search"}
CASE_IDS = (
    "raw-url", "params-unpadded", "params-standard-padded", "params-packed-padded",
    "params-standard-padded-tw", "params-packed-padded-tw",
    "params-ui-page1-padded", "params-ui-page2-padded",
)


@dataclass(frozen=True)
class ProbeCase:
    case_id: str
    url: str
    params: dict[str, str] | None
    sent_tfs: str


def _field(number: int, value: bytes) -> bytes:
    # Only the small, fixed airport/date fields used by this diagnostic.
    return bytes([number * 8 + 2, len(value)]) + value


def _ui_payload(day: date, page_type: int) -> bytes:
    def airport(iata: str) -> bytes:
        return b"\x08\x01" + _field(2, iata.encode())
    leg = (_field(2, day.isoformat().encode())
           + _field(13, airport("TPE")) + _field(14, airport("NRT")))
    # Match the UI-captured envelope, varying only root field 2 (page type).
    sentinel = b"\x82\x01\x0b\x08" + b"\xff" * 9 + b"\x01"
    return (bytes([8, 28, 16, page_type]) + _field(3, leg)
            + bytes([64, 1, 72, 1, 112, 1]) + sentinel + bytes([152, 1, 2]))


def build_cases(day: date, endpoint: str = "base") -> list[ProbeCase]:
    if endpoint not in ENDPOINTS:
        raise ValueError("Unsupported diagnostic endpoint; choose base or search")
    base_url = ENDPOINTS[endpoint]
    original_query = urlsplit(_build_search_url("TPE", "NRT", day)).query
    original_url = base_url + "?" + original_query
    token = parse_qs(urlsplit(original_url).query)["tfs"][0]
    original = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
    # fast-flights 3.1.0 Query.params emits packed repeated Passenger field 8.
    leg = original[:2 + original[1]]
    packed = leg + bytes([66, 1, 1, 72, 1, 152, 1, 2])
    padded = base64.b64encode(original).decode()
    packed_padded = base64.b64encode(packed).decode()
    def params(value: str, *, taiwan: bool = False) -> dict[str, str]:
        result = {"tfs": value, "hl": "zh-TW", "curr": "TWD"}
        if taiwan:
            result["gl"] = "tw"
        return result
    return [
        ProbeCase(CASE_IDS[0], original_url, None, token),
        ProbeCase(CASE_IDS[1], base_url, params(token), token),
        ProbeCase(CASE_IDS[2], base_url, params(padded), padded),
        ProbeCase(CASE_IDS[3], base_url, params(packed_padded), packed_padded),
        ProbeCase(CASE_IDS[4], base_url, params(padded, taiwan=True), padded),
        ProbeCase(CASE_IDS[5], base_url, params(packed_padded, taiwan=True), packed_padded),
        *[ProbeCase(CASE_IDS[5 + page], base_url,
                    params(base64.b64encode(_ui_payload(day, page)).decode()),
                    base64.b64encode(_ui_payload(day, page)).decode()) for page in (1, 2)],
    ]


def validate_case_results(results: list[dict]) -> None:
    counts = Counter(result["case_id"] for result in results)
    missing = sorted(set(CASE_IDS) - counts.keys())
    unexpected = sorted(counts.keys() - set(CASE_IDS))
    duplicates = sorted(case_id for case_id, count in counts.items() if count != 1)
    if len(results) != len(CASE_IDS) or missing or unexpected or duplicates:
        raise RuntimeError("google_probe_case_integrity_failed: " + json.dumps({
            "missing": missing, "unexpected": unexpected, "duplicates": duplicates,
            "expected_count": len(CASE_IDS), "actual_count": len(results),
        }, sort_keys=True))


def describe_case(case: ProbeCase) -> dict:
    return {
        "case_id": case.case_id,
        "endpoint": "search" if urlsplit(case.url).path.endswith("/search") else "base",
        "send_method": "params" if case.params is not None else "raw-url",
        "sent_tfs_length": len(case.sent_tfs),
        "query_keys": sorted(case.params or parse_qs(urlsplit(case.url).query)),
    }


def run_case(client, case: ProbeCase, day: date) -> dict:
    from selectolax.lexbor import LexborHTMLParser

    result = describe_case(case)
    try:
        # Exactly one client GET call per case. No retry or browser fallback.
        response = client.get(case.url, params=case.params) if case.params is not None else client.get(case.url)
        actual = urlsplit(str(response.url))
        actual_query = parse_qs(actual.query, keep_blank_values=True)
        actual_tfs = actual_query.get("tfs", [""])[0]
        result.update({
            "status": response.status_code,
            "actual_response": {"host": actual.hostname, "path": actual.path,
                                "query_keys": sorted(actual_query), "tfs_length": len(actual_tfs),
                                "tfs_equal_sent": actual_tfs == case.sent_tfs},
        })
        document = LexborHTMLParser(response.text)
        title = document.css_first("title")
        result["title"] = title.text()[:200] if title else ""
        result["strict_cards"] = len(document.css('[aria-label*="新台幣"][aria-label*="搭乘"]'))
        result["strict_offers"] = 0
        if response.status_code != 200:
            result["error"] = "http_status_" + str(response.status_code)
        else:
            try:
                result["strict_offers"] = len(_parse_ssr_offers(response.text, "TPE", "NRT", day, urlsplit(case.url)._replace(query="").geturl()))
            except GoogleFlightsFetchError as error:
                result["error"] = str(error)
                if error.details is not None:
                    result["details"] = error.details
    except Exception as error:
        # Exception strings may contain request URLs/headers; emit only the type.
        result["error_type"] = type(error).__name__
    return result


def runtime_metadata() -> dict[str, str]:
    return {"system": platform.system(), "machine": platform.machine(),
            "python_version": platform.python_version()}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--endpoint", choices=tuple(ENDPOINTS), default="base")
    args = parser.parse_args()
    day = date.today() + timedelta(days=30)
    cases = build_cases(day, endpoint=args.endpoint)
    validate_case_results([describe_case(case) for case in cases])
    if args.dry_run:
        results = [describe_case(case) for case in cases]
    else:
        from primp import Client
        client = Client(impersonate="chrome_145", impersonate_os="macos", referer=True,
                        cookie_store=True, proxy=None, timeout=30, connect_timeout=15,
                        headers={"Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8"})
        results = [run_case(client, case, day) for case in cases]
    validate_case_results(results)
    print(json.dumps({"diagnostic_only": True, "dry_run": args.dry_run, "endpoint": args.endpoint, "runtime": runtime_metadata(),
                      "route": "TPE-NRT", "date": day.isoformat(), "case_integrity": True,
                      "results": results}, ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    main()
