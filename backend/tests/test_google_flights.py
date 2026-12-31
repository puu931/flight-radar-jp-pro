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

class GoogleSourceSSRTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from app.sources.google_flights import GoogleFlightsSource
        from unittest.mock import Mock
        self.source=GoogleFlightsSource()
        self.client=Mock()
        self.source._client=self.client
        self.fixture=(Path(__file__).parent/'fixtures/google_ssr_tpe-nrt.html').read_text()

    def response(self,html=None,status=200,url='https://www.google.com/travel/flights'):
        from types import SimpleNamespace
        return SimpleNamespace(text=self.fixture if html is None else html,status_code=status,url=url)

    async def test_public_ssr_validates_positive_deduplicates_and_rejects_business_alternatives(self):
        self.client.get.return_value=self.response()
        offers=await self.source._scrape_async('TPE','NRT',DAY)
        self.assertEqual([(o.airline,o.price_twd) for o in offers],[('BR',14834.0)])
        self.assertEqual(offers[0].departure_at.isoformat(),'2027-01-30T15:20:00')
        self.assertEqual(offers[0].arrival_at.isoformat(),'2027-01-30T19:20:00')
        self.assertEqual(offers[0].currency,'TWD')
        self.assertEqual(offers[0].duration_minutes,180)
        self.client.get.assert_called_once()

    async def test_cabin_marker_on_nearest_li_rejects_empty_aria_div_without_tainting_other_cards(self):
        # Keep the real list-item cabin text, remove the redundant aria marker.
        import re
        html=re.sub(r'(aria-label="[^"]*)商務艙',r'\1',self.fixture)
        self.client.get.return_value=self.response(html)
        offers=await self.source._scrape_async('TPE','NRT',DAY)
        self.assertEqual([o.price_twd for o in offers],[14834.0])

    async def test_songshan_fixture_uses_exact_airport_and_taipei_time_zone(self):
        html=(Path(__file__).parent/'fixtures/google_ssr_tsa-hnd.html').read_text()
        self.client.get.return_value=self.response(html)
        offers=await self.source._scrape_async('TSA','HND',DAY)
        self.assertEqual([(o.airline,o.price_twd) for o in offers],[('BR',17081.0),('CI',18679.0)])
        self.assertTrue(all(o.origin=='TSA' and o.destination=='HND' for o in offers))
        self.assertEqual([o.duration_minutes for o in offers],[170,170])

    async def test_date_currency_airport_and_homepage_mismatches_fail_closed(self):
        from app.sources.google_flights import GoogleFlightsFetchError
        for html in [self.fixture.replace('2027-01-30','2026-01-30'),
                     self.fixture.replace('幣別TWD','幣別USD'),
                     self.fixture.replace('東京都 NRT','東京都 HND'),
                     self.fixture.replace('追蹤從臺北市飛往東京都，2027-01-30出發的票價','航班優惠')]:
            self.client.get.reset_mock()
            self.client.get.return_value=self.response(html)
            with self.assertRaisesRegex(GoogleFlightsFetchError,'search_state_mismatch'):
                await self.source._scrape_async('TPE','NRT',DAY)
            self.assertEqual(self.client.get.call_count,1)

    async def test_one_transient_retry_can_recover_and_is_bounded(self):
        from unittest.mock import AsyncMock,patch
        from app.sources.google_flights import GoogleFlightsFetchError
        with patch('app.sources.google_flights.asyncio.sleep',new_callable=AsyncMock) as sleep:
            self.client.get.side_effect=[self.response(status=503),self.response()]
            self.assertEqual(len(await self.source._scrape_async('TPE','NRT',DAY)),1)
            self.assertEqual(self.client.get.call_count,2)
            sleep.assert_awaited_once_with(1)
        self.client.get.reset_mock()
        self.client.get.side_effect=RuntimeError('network failed')
        with patch('app.sources.google_flights.asyncio.sleep',new_callable=AsyncMock):
            with self.assertRaisesRegex(GoogleFlightsFetchError,'transport_error'):
                await self.source._scrape_async('TPE','NRT',DAY)
        self.assertEqual(self.client.get.call_count,2)

    async def test_http_failures_and_verification_do_not_trigger_bypass_or_retry(self):
        from app.sources.google_flights import GoogleFlightsFetchError
        for response in [self.response(status=403),self.response(status=429),
                         self.response(url='https://www.google.com/sorry/index'),
                         self.response(html='<body>unusual traffic</body>')]:
            self.client.get.reset_mock()
            self.client.get.return_value=response
            with self.assertRaises(GoogleFlightsFetchError):
                await self.source._scrape_async('TPE','NRT',DAY)
            self.client.get.assert_called_once()

    async def test_empty_ssr_retries_once_then_surfaces_failure(self):
        from unittest.mock import AsyncMock,patch
        from app.sources.google_flights import GoogleFlightsFetchError
        self.client.get.return_value=self.response('<html><body>Google 航班</body></html>')
        with patch('app.sources.google_flights.asyncio.sleep',new_callable=AsyncMock):
            with self.assertRaisesRegex(GoogleFlightsFetchError,'search_state_mismatch'):
                await self.source._scrape_async('TPE','NRT',DAY)
        self.assertEqual(self.client.get.call_count,2)

    async def test_unexpected_parser_runtime_error_is_not_reported_as_empty_success(self):
        from unittest.mock import patch
        self.client.get.return_value=self.response()
        with patch('app.sources.google_flights._parse_ssr_offers',side_effect=RuntimeError('parser changed')):
            with self.assertRaisesRegex(RuntimeError,'parser changed'):
                await self.source._scrape_async('TPE','NRT',DAY)
        self.client.get.assert_called_once()

    async def test_state_error_details_are_bounded_public_text_without_script_or_http_secrets(self):
        from app.sources.google_flights import GoogleFlightsFetchError
        html=self.fixture.replace('幣別TWD','幣別USD')
        html=html.replace('<title>Google 航班/機票</title>','<title>'+('標題'*300)+'</title>')
        html=html.replace('<body>','<body><script>SECRET_SCRIPT_COOKIE_QUERY</script><style>SECRET_STYLE</style>')
        html=html.replace('</body>',('<input aria-label="'+('額外城市'*150)+'">')*20+('測試正文'*2000)+'</body>')
        response=self.response(html,url='https://www.google.com/travel/flights?q=SECRET_QUERY')
        response.headers={'Set-Cookie':'SECRET_COOKIE','Authorization':'SECRET_HEADER'}
        self.client.get.return_value=response
        with self.assertRaises(GoogleFlightsFetchError) as caught:
            await self.source._scrape_async('TPE','NRT',DAY)
        error=caught.exception
        self.assertEqual(str(error),'search_state_mismatch')
        details=error.details
        self.assertLessEqual(len(details['title']),200)
        self.assertLessEqual(len(details['controls']),8)
        self.assertTrue(all(len(label)<=200 for label in details['controls']))
        self.assertLessEqual(len(details['body_excerpt']),1500)
        self.assertLessEqual(len(details['date_lines']),3)
        self.assertLessEqual(len(details['currency_context']),3)
        self.assertEqual(details['card_count'],4)
        self.assertFalse(details['checks']['currency_twd'])
        self.assertTrue(details['checks']['origin'])
        self.assertTrue(details['checks']['destination'])
        self.assertTrue(details['checks']['departure_date'])
        encoded=json.dumps(details,ensure_ascii=False)
        self.assertLess(len(encoded),7000)
        for forbidden in ('SECRET_SCRIPT','SECRET_STYLE','SECRET_COOKIE','SECRET_HEADER','SECRET_QUERY','<script','Set-Cookie','Authorization'):
            self.assertNotIn(forbidden,encoded)

    async def test_first_state_diagnostic_only_is_logged_once_per_source_instance(self):
        from unittest.mock import patch
        from app.sources.google_flights import GoogleFlightsFetchError
        self.client.get.return_value=self.response(self.fixture.replace('幣別TWD','幣別USD'))
        with patch('app.sources.google_flights.log.warning') as warning:
            for _ in range(2):
                with self.assertRaises(GoogleFlightsFetchError):
                    await self.source._scrape_async('TPE','NRT',DAY)
        diagnostics=[call for call in warning.call_args_list if 'state_diagnostic' in call.args[0]]
        summaries=[call for call in warning.call_args_list if 'attempt=' in call.args[0]]
        self.assertEqual(len(diagnostics),1)
        self.assertEqual(len(summaries),2)
        self.assertFalse(json.loads(diagnostics[0].args[-1])['checks']['currency_twd'])

    async def test_verifying_title_or_body_stops_after_one_get_even_when_next_response_is_valid(self):
        from unittest.mock import AsyncMock,patch
        from app.sources.google_flights import GoogleFlightsFetchError
        fixture=(Path(__file__).parent/'fixtures/google_verification.html').read_text()
        variants=[fixture,fixture.replace('Verifying...','  vErIfYiNg…  '),
                  fixture.replace('<title>Verifying...</title>','<title>Google 航班/機票</title>'),
                  fixture.replace('<title>Verifying...</title>','<title>Google 航班/機票</title>').replace('Verifying...','Verifying…')]
        for html in variants:
            with self.subTest(html=html):
                self.client.get.reset_mock()
                self.client.get.side_effect=[self.response(html),self.response()]
                with patch('app.sources.google_flights.asyncio.sleep',new_callable=AsyncMock) as sleep:
                    with self.assertRaisesRegex(GoogleFlightsFetchError,'verification_page') as caught:
                        await self.source._scrape_async('TPE','NRT',DAY)
                self.assertFalse(caught.exception.retryable)
                self.client.get.assert_called_once()
                sleep.assert_not_awaited()

    async def test_normal_flight_page_with_captcha_script_text_is_not_classified_as_verification(self):
        html=self.fixture.replace('</head>','<script>const captcha="Verifying...";</script></head>')
        self.client.get.return_value=self.response(html)
        offers=await self.source._scrape_async('TPE','NRT',DAY)
        self.assertEqual([o.price_twd for o in offers],[14834.0])
        self.client.get.assert_called_once()
