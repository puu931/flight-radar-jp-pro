from __future__ import annotations

import os
import tempfile
from pathlib import Path
import unittest
from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import patch

TEST_DB_PATH = Path(tempfile.gettempdir()) / f"flight-radar-tests-{os.getpid()}.db"
os.environ["DATABASE_URL"] = f"sqlite:///{TEST_DB_PATH.as_posix()}"
os.environ['FLIGHT_SOURCES'] = 'mock'

from app.config import AppConfig, CONFIG_PATH
from app.scanner import ScanHealthError, google_quote_coverage_missing, scan_all
from app.sources.base import FlightOffer


def route_counts(route, out=0, inbound=0, active=True):
    return {'route':route,'active':active,
            'out_offers_by_source':{'google_flights':out,'travelpayouts':20},
            'in_offers_by_source':{'google_flights':inbound,'travelpayouts':20}}


class GoogleCoverageTests(unittest.TestCase):
    def test_missing_legs_preserve_exact_identity_despite_other_google_surplus(self):
        routes=[route_counts('TPE-NRT',out=100),route_counts('TSA-HND',inbound=100),
                route_counts('TPE-KIX'),route_counts('TPE-FUK',out=1,inbound=1)]
        self.assertEqual(google_quote_coverage_missing(
            routes,round_trip=True,configured_sources=['travelpayouts','google_flights'],
            expected_active_routes=['TPE-NRT','TSA-HND','TPE-KIX','TPE-FUK']),[
                {'route':'TPE-NRT','leg':'in','count':0},
                {'route':'TSA-HND','leg':'out','count':0},
                {'route':'TPE-KIX','leg':'out','count':0},
                {'route':'TPE-KIX','leg':'in','count':0},
            ])

    def test_full_coverage_succeeds(self):
        self.assertEqual(google_quote_coverage_missing(
            [route_counts('TPE-NRT',out=1,inbound=1),route_counts('TSA-HND',out=2,inbound=3)],
            round_trip=True,configured_sources=['google_flights'],
            expected_active_routes=['TPE-NRT','TSA-HND']),[])

    def test_travelpayouts_only_does_not_require_google(self):
        self.assertEqual(google_quote_coverage_missing(
            [route_counts('TPE-NRT')],round_trip=True,configured_sources=['travelpayouts'],
            expected_active_routes=['TPE-NRT','TSA-HND']),[])

    def test_one_way_requires_only_outbound_and_expired_routes_are_skipped(self):
        routes=[route_counts('TPE-NRT',out=1),route_counts('TPE-CTS',active=False)]
        self.assertEqual(google_quote_coverage_missing(
            routes,round_trip=False,configured_sources=['google_flights'],expected_active_routes=['TPE-NRT']),[])
        self.assertEqual(google_quote_coverage_missing(
            [routes[1]],round_trip=True,configured_sources=['google_flights'],expected_active_routes=[]),[])
        routes[0]['out_offers_by_source']={}
        self.assertEqual(google_quote_coverage_missing(
            routes,round_trip=False,configured_sources=['google_flights'],expected_active_routes=['TPE-NRT']),[
                {'route':'TPE-NRT','leg':'out','count':0}])

    def test_missing_entire_route_summary_fails(self):
        self.assertEqual(google_quote_coverage_missing(
            [route_counts('TPE-NRT',out=1,inbound=1)],round_trip=True,
            configured_sources=['google_flights'],expected_active_routes=['TPE-NRT','TSA-HND']),[
                {'route':'TSA-HND','count':0,'reason':'missing_active_summary'}])

    def test_duplicate_success_rows_cannot_replace_missing_route_at_same_total_count(self):
        self.assertEqual(google_quote_coverage_missing(
            [route_counts('TPE-NRT',out=100,inbound=100),
             route_counts('TPE-NRT',out=100,inbound=100)],round_trip=True,
            configured_sources=['google_flights'],expected_active_routes=['TPE-NRT','TSA-HND']),[
                {'route':'TPE-NRT','count':2,'reason':'duplicate_active_summary'},
                {'route':'TSA-HND','count':0,'reason':'missing_active_summary'}])

    def test_unexpected_active_route_fails_but_expired_summary_is_ignored(self):
        self.assertEqual(google_quote_coverage_missing(
            [route_counts('TPE-NRT',out=1,inbound=1),
             route_counts('TPE-KIX',out=1,inbound=1),route_counts('TPE-CTS',active=False)],
            round_trip=True,configured_sources=['google_flights'],expected_active_routes=['TPE-NRT']),[
                {'route':'TPE-KIX','count':1,'reason':'unexpected_active_summary'}])

    def test_full_scan_rejects_travelpayouts_masking_missing_google_before_any_notifier(self):
        cfg=AppConfig.load(CONFIG_PATH)
        cfg.routes=cfg.routes[:2]
        cfg.search.future_days=1
        def scan_direction(aggregator,cfg,origin,destination,*args):
            # Both routes have aggregate data; Google covers outbound only.
            sources=['travelpayouts']+(['google_flights'] if destination in ('NRT','HND') else [])
            return [FlightOffer(source,'BR','BR123',origin,destination,
                                datetime(2027,1,30,10),datetime(2027,1,30,14),180,0,8000)
                    for source in sources]
        with (
            patch('app.scanner.get_config',return_value=cfg),
            patch('app.scanner.get_env',return_value=SimpleNamespace(sources=['travelpayouts','google_flights'])),
            patch('app.scanner.Aggregator',return_value=SimpleNamespace(sources=[SimpleNamespace(name='travelpayouts')])),
            patch('app.scanner._scan_route_direction',side_effect=scan_direction),
            patch('app.scanner._persist_offers'),patch('app.scanner._record_price_history'),
            patch('app.scanner.build_round_trips') as pairing,
            patch('app.scanner.send_alert') as one_way,
            patch('app.scanner.send_round_trip_alert') as round_trip,
        ):
            with self.assertRaises(ScanHealthError) as caught:
                scan_all(notify=True,today=date(2026,12,31))
        import json
        prefix,body=str(caught.exception).split(': ',1)
        self.assertEqual(prefix,'google_quote_coverage_incomplete')
        self.assertEqual(json.loads(body),[
            {'route':'TPE-NRT','leg':'in','count':0},
            {'route':'TSA-HND','leg':'in','count':0},
        ])
        pairing.assert_not_called()
        one_way.assert_not_called()
        round_trip.assert_not_called()
