import importlib.util
import base64
import json
import sys
import unittest
from datetime import date
from pathlib import Path

SCRIPT=Path(__file__).resolve().parents[2]/'scripts/probe_google_requests.py'
spec=importlib.util.spec_from_file_location('google_request_probe',SCRIPT)
probe=importlib.util.module_from_spec(spec)
sys.modules[spec.name]=probe
spec.loader.exec_module(probe)


class GoogleRequestProbeIntegrityTests(unittest.TestCase):
    def test_complete_exact_case_registry_succeeds_without_network(self):
        cases=probe.build_cases(date(2027,1,30))
        self.assertEqual(len(cases),8)
        self.assertEqual({case.case_id for case in cases},set(probe.CASE_IDS))
        probe.validate_case_results([probe.describe_case(case) for case in cases])
        # Wire examples are independently observed source inputs, not case counts alone.
        self.assertEqual(cases[2].sent_tfs,'GhoSCjIwMjctMDEtMzBqBRIDVFBFcgUSA05SVEgBQAGYAQI=')
        self.assertEqual(cases[3].sent_tfs,'GhoSCjIwMjctMDEtMzBqBRIDVFBFcgUSA05SVEIBAUgBmAEC')
        self.assertEqual(cases[4].params['gl'],'tw')
        self.assertEqual(cases[5].params['gl'],'tw')
        self.assertEqual(base64.b64decode(cases[6].sent_tfs)[:4],bytes([8,28,16,1]))
        self.assertEqual(base64.b64decode(cases[7].sent_tfs)[:4],bytes([8,28,16,2]))
        from types import SimpleNamespace
        from unittest.mock import Mock
        client=Mock()
        client.get.return_value=SimpleNamespace(
            status_code=503,url='https://www.google.com/travel/flights?tfs=PRIVATE_QUERY',
            text='<html><head><title>Public error</title></head><body>Error</body></html>',
            headers={'Set-Cookie':'PRIVATE_COOKIE','Authorization':'PRIVATE_HEADER'})
        results=[probe.run_case(client,case,date(2027,1,30)) for case in cases]
        probe.validate_case_results(results)
        self.assertEqual(client.get.call_count,8)
        encoded=json.dumps(results)
        for secret in ('PRIVATE_QUERY','PRIVATE_COOKIE','PRIVATE_HEADER'):
            self.assertNotIn(secret,encoded)

    def test_missing_required_case_fails(self):
        results=[{'case_id':case_id} for case_id in probe.CASE_IDS[:-1]]
        with self.assertRaisesRegex(RuntimeError,'google_probe_case_integrity_failed') as error:
            probe.validate_case_results(results)
        self.assertIn(probe.CASE_IDS[-1],str(error.exception))

    def test_duplicate_cannot_fill_missing_case_even_when_total_count_is_eight(self):
        results=[{'case_id':case_id} for case_id in probe.CASE_IDS[:-1]]
        results.append({'case_id':probe.CASE_IDS[0]})
        self.assertEqual(len(results),8)
        with self.assertRaisesRegex(RuntimeError,'google_probe_case_integrity_failed') as error:
            probe.validate_case_results(results)
        self.assertIn(probe.CASE_IDS[-1],str(error.exception))
        self.assertIn('duplicates',str(error.exception))

    def test_both_fixed_endpoints_have_exact_eight_cases_and_preserve_all_query_representations(self):
        from urllib.parse import urlsplit,parse_qs
        batches={endpoint:probe.build_cases(date(2027,1,30),endpoint=endpoint)
                 for endpoint in ('base','search')}
        for endpoint,cases in batches.items():
            probe.validate_case_results([probe.describe_case(case) for case in cases])
            self.assertEqual(len(cases),8)
            self.assertEqual({case.case_id for case in cases},set(probe.CASE_IDS))
            for case in cases:
                parsed=urlsplit(case.url)
                self.assertEqual(parsed.scheme,'https')
                self.assertEqual(parsed.netloc,'www.google.com')
                self.assertEqual(parsed.path,'/travel/flights'+('/search' if endpoint=='search' else ''))
                self.assertEqual(probe.describe_case(case)['endpoint'],endpoint)
            self.assertEqual(parse_qs(urlsplit(cases[0].url).query),
                             {'tfs':[cases[0].sent_tfs],'hl':['zh-TW'],'curr':['TWD']})
        for base,search in zip(batches['base'],batches['search']):
            self.assertEqual(base.case_id,search.case_id)
            self.assertEqual(base.sent_tfs,search.sent_tfs)
            self.assertEqual(base.params,search.params)
            self.assertEqual(urlsplit(base.url).query,urlsplit(search.url).query)

    def test_endpoint_cannot_be_an_arbitrary_url_or_path(self):
        for endpoint in ('https://example.com','https://www.google.com/travel/flights','/search','SEARCH',''):
            with self.assertRaisesRegex(ValueError,'Unsupported diagnostic endpoint'):
                probe.build_cases(date(2027,1,30),endpoint=endpoint)

    def test_runtime_metadata_contains_only_public_platform_and_python_version(self):
        from unittest.mock import patch
        with patch.object(probe.platform,'system',return_value='Darwin'), \
             patch.object(probe.platform,'machine',return_value='arm64'), \
             patch.object(probe.platform,'python_version',return_value='3.11.15'):
            self.assertEqual(probe.runtime_metadata(),{
                'system':'Darwin','machine':'arm64','python_version':'3.11.15'})
