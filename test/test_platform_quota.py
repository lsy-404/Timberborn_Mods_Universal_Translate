import json
from pathlib import Path
import sys
import tempfile
import tomllib
import unittest
from unittest.mock import Mock, patch

import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / '.github/scripts'))
import translate_mods
from translator import TranslatorLLM
from gateway_get_stub import gateway_get_stub


def response(status, payload):
    result = requests.Response()
    result.status_code = status
    result._content = json.dumps(payload).encode('utf-8') if not isinstance(payload, str) else payload.encode('utf-8')
    result.encoding = 'utf-8'
    return result


class PlatformQuotaTests(unittest.TestCase):
    def setUp(self):
        self.post = patch('translator.requests.post').start()
        patch('translator.requests.get', side_effect=gateway_get_stub(self.gateway_get, requests.get)).start()
        patch('translator.time.sleep').start()
        self.addCleanup(patch.stopall)

    def gateway_get(self, url, **kwargs):
        payload = ({'success': True, 'data': {'quota_per_unit': 1000000}}
                   if url.endswith('/api/status') else
                   {'code': True, 'data': {'object': 'token_usage', 'total_used': 0}})
        return Mock(json=Mock(return_value=payload))

    def client(self):
        return TranslatorLLM(api_token='synthetic-test-token', rate_limit='')

    def error(self, code='insufficient_platform_quota', kind='new_api_error'):
        return {'error': {'message': 'platform quota exhausted (request id: sample)',
                          'type': kind, 'param': '', 'code': code}}

    def test_platform_quota_stops_requests_and_preserves_pending_source(self):
        self.post.return_value = response(403, self.error())
        client = self.client()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'mod.toml'
            path.write_text('[Label]\nraw = "Old"\nnew = "New"\nzhCN = "旧"\n', encoding='utf-8')
            translate_mods.process_toml_file(str(path), client, ['zhCN', 'deDE'], max_lang_threads=1)
            entry = tomllib.loads(path.read_text(encoding='utf-8'))['Label']
        self.assertEqual(entry['raw'], 'Old')
        self.assertEqual(entry['new'], 'New')
        self.assertEqual(entry['zhCN'], '旧')
        self.assertNotIn('deDE', entry)
        self.assertIsNone(client.translate('Another', 'zhCN', [], '{}'))
        self.post.assert_called_once()
        report = client.get_cost_summary_dict()
        self.assertTrue(report['gateway_quota_exhausted'])
        self.assertGreaterEqual(report['quota_deferred_count'], 1)
        self.assertEqual(report['unresolved_translation_count'], 0)
        self.assertEqual(report['unknown_cost_requests'], 0)
        self.assertTrue(report['cost_tracking_complete'])
        self.assertEqual(report['rate_limit_rejections']['insufficient_platform_quota'], 1)

    def test_only_exact_status_and_structured_error_are_quota(self):
        cases = [(403, self.error(code='other')), (403, self.error(kind='other')),
                 (403, {'message': 'insufficient_platform_quota'}), (403, 'not JSON'),
                 (401, self.error())]
        for status, payload in cases:
            with self.subTest(status=status, payload=payload):
                self.post.reset_mock()
                self.post.return_value = response(status, payload)
                client = self.client()
                self.assertIsNone(client.translate('Text', 'zhCN', [], '{}'))
                self.assertIsNone(client.translate('Next', 'zhCN', [], '{}'))
                self.post.assert_called_once()
                report = client.get_cost_summary_dict()
                self.assertFalse(report['gateway_quota_exhausted'])
                self.assertEqual(report['unknown_cost_requests'], 1)
                self.assertFalse(report['cost_tracking_complete'])
                self.assertEqual(report['unresolved_translation_count'], 2)

    def test_storage_busy_and_regular_rate_limit_still_retry(self):
        for status, text in [(403, 'database is locked'), (429, 'rate limited')]:
            with self.subTest(status=status):
                self.post.reset_mock()
                self.post.return_value = response(status, text)
                client = self.client()
                self.assertIsNone(client.translate('Text', 'zhCN', [], '{}'))
                self.assertEqual(self.post.call_count, 2)
                report = client.get_cost_summary_dict()
                self.assertFalse(report['gateway_quota_exhausted'])
                self.assertEqual(report['unknown_cost_requests'], 0)
                self.assertTrue(report['cost_tracking_complete'])

    def test_existing_rate_limit_quota_rejection_still_defers(self):
        self.post.return_value = response(429, 'control request rejected: 429 (budget_exceeded)')
        client = self.client()
        self.assertIsNone(client.translate('Text', 'zhCN', [], '{}'))
        self.post.assert_called_once()
        report = client.get_cost_summary_dict()
        self.assertTrue(report['gateway_quota_exhausted'])
        self.assertEqual(report['quota_deferred_count'], 1)
        self.assertTrue(report['cost_tracking_complete'])


if __name__ == '__main__':
    unittest.main()
