import base64
import json
import unittest
from datetime import date
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from app.sources.google_flights import _build_search_url, _valid_search_state, _validated_card, _parse_zh_time

DAY = date(2027, 1, 30)
FIXTURE = json.loads((Path(__file__).parent / 'fixtures/google_flights_labels.json').read_text())
LABEL = FIXTURE['labels'][0]
CONTROLS = ['從哪裡出發？ 臺北市 TPE', '要去哪裡？ 東京都 NRT']
BODY = '單程\n經濟艙\n搜尋結果\n追蹤從臺北市飛往東京都，2027-01-30出發的票價\n幣別TWD'

class GoogleFlightsTests(unittest.TestCase):
    def test_known_wire_query(self):
        query = parse_qs(urlparse(_build_search_url('TPE', 'NRT', DAY)).query)
        raw = base64.urlsafe_b64decode(query['tfs'][0] + '==')
        # Known protobuf wire fixture: dates and IDs reside in the Flight leg.
        self.assertEqual(raw.hex(), '1a1a120a323032372d30312d33306a051203545045720512034e525448014001980102')
        self.assertEqual(query['curr'], ['TWD'])

    def test_rendered_state_requires_exact_selected_airports_year_and_currency(self):
        self.assertTrue(_valid_search_state(BODY,'TPE','NRT',DAY,CONTROLS))
        for body, controls in [(BODY, []), (BODY, [CONTROLS[0],CONTROLS[1].replace('NRT','HND')]), (BODY.replace('2027','2026'),CONTROLS), (BODY.replace('TWD','USD'),CONTROLS), (BODY.replace('單程','來回'),CONTROLS), (BODY.replace('經濟艙','商務艙'),CONTROLS), ('Google航班 TPE NRT',CONTROLS)]:
            self.assertFalse(_valid_search_state(body,'TPE','NRT',DAY,controls))

    def test_public_quote_fixture_and_route_mismatches(self):
        for label in FIXTURE['labels']:
            parsed=_validated_card(label,'TPE','NRT',DAY)
            self.assertIsNotNone(parsed)
            self.assertEqual(parsed['departure_at'].date(), DAY)
            self.assertGreaterEqual(parsed['price'],3000)
            self.assertIsNone(_validated_card(label,'TPE','HND',DAY))
            self.assertIsNone(_validated_card(label,'TPE','NRT',date(2027,1,31)))

    def test_savings_currency_bad_time_duration_and_nonstop_false_positives(self):
        for label in [LABEL.replace('新台幣','美元'), '節省 317 新台幣起。 '+LABEL, LABEL.replace('直達','轉機'), LABEL.replace('1月 30','1月 31'), LABEL.replace('小時','天'), LABEL.replace('於臺灣桃園國際機場','於松山機場')]:
            self.assertIsNone(_validated_card(label,'TPE','NRT',DAY))
        self.assertIsNone(_parse_zh_time('下午25:99'))

    def test_tsa_and_tpe_are_distinct_airports(self):
        label=LABEL.replace('臺灣桃園國際機場','臺北松山機場')
        self.assertIsNone(_validated_card(label,'TPE','NRT',DAY))
        self.assertIsNotNone(_validated_card(label,'TSA','NRT',DAY))

    def test_cross_year_arrival_and_japan_offset(self):
        label='8000 新台幣起。 搭乘中華航空的直達航班。 星期四, 12月 31 晚上10:00 於臺灣桃園國際機場出發，星期五, 1月 1 凌晨2:00 抵達成田國際機場。 總交通時間：3 小時 選擇航班'
        parsed=_validated_card(label,'TPE','NRT',date(2026,12,31))
        self.assertEqual(parsed['arrival_at'].date(),date(2027,1,1))
        self.assertIsNone(_validated_card(label.replace('3 小時','4 小時'),'TPE','NRT',date(2026,12,31)))

class GoogleSourcePageTests(unittest.IsolatedAsyncioTestCase):
    async def test_source_rejects_homepage_even_with_quote_labels(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, MagicMock, patch
        from app.sources.google_flights import GoogleFlightsSource
        cards = MagicMock()
        cards.first.wait_for = AsyncMock()
        body = SimpleNamespace(inner_text=AsyncMock(return_value='Google 航班 TPE NRT'))
        inputs = SimpleNamespace(evaluate_all=AsyncMock(return_value=CONTROLS))
        page = SimpleNamespace(goto=AsyncMock(), locator=MagicMock(side_effect=[cards,body,inputs]))
        context = SimpleNamespace(add_init_script=AsyncMock(),new_page=AsyncMock(return_value=page))
        browser = SimpleNamespace(new_context=AsyncMock(return_value=context),close=AsyncMock())
        playwright = SimpleNamespace(chromium=SimpleNamespace(launch=AsyncMock(return_value=browser)))
        manager=MagicMock()
        manager.__aenter__=AsyncMock(return_value=playwright)
        manager.__aexit__=AsyncMock(return_value=False)
        with patch('playwright.async_api.async_playwright',return_value=manager):
            self.assertEqual(await GoogleFlightsSource()._scrape_async('TPE','NRT',DAY),[])
        browser.close.assert_awaited_once()
