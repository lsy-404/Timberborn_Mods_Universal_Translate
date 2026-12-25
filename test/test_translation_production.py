"""Production request, budget, formatting and persistence contracts."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import sys
import subprocess
import tempfile
import threading
import tomllib
import unittest
from unittest.mock import Mock, patch

import tiktoken
import tomli_w

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / '.github/scripts'))
import translate_mods
from translator import TranslatorLLM
from gateway_get_stub import gateway_get_stub
import requests
from translation_prompt import protected_format_issues, restore_source_line_breaks, system_prompt_parts


def response(text='动力输出：{0} hp\n储存 150 hph。', finish='stop', reasoning=0):
    return Mock(status_code=200, json=Mock(return_value={
        'model': 'tier/pearl',
        'choices': [{'message': {'content': text}, 'finish_reason': finish}],
        'usage': {'prompt_tokens': 2000, 'completion_tokens': 100,
                  'prompt_tokens_details': {
                      'cached_tokens': 1200, 'cache_write_tokens': 300,
                      'cache_creation_token_details': {
                          'ephemeral_5m_input_tokens': 300, 'ephemeral_1h_input_tokens': 0,
                      },
                  },
                  'completion_tokens_details': {'reasoning_tokens': reasoning}},
    }))


class ProductionTranslationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.config = tomllib.loads((ROOT / '.github/config/config.toml').read_text(encoding='utf-8'))
        translate_mods.LANGUAGE_NAMES = cls.config['languages']['locale_names']
        (ROOT / 'test/results').mkdir(exist_ok=True)

    def setUp(self):
        def get(url, **kwargs):
            payload = ({'success': True, 'data': {'quota_per_unit': 1000000000}}
                       if url.endswith('/api/status') else
                       {'code': True, 'data': {'object': 'token_usage', 'total_used': 0}})
            response = Mock()
            response.json.return_value = payload
            return response
        patcher = patch('translator.requests.get', side_effect=gateway_get_stub(get, requests.get))
        patcher.start()
        self.addCleanup(patcher.stop)

    def translator(self, **options):
        return TranslatorLLM(api_token='test-token', rate_limit='', **options)

    def prompts(self):
        return translate_mods.build_translation_prompt(
            'Building.Storage.Description', 'Power output: {0} hp\nStores 150 hph.',
            'Pump Mod', 'zhCN', raw='Stores 25 hph.', current_translation='储存 25 hph。',
        )

    def test_production_defaults_and_context_bounds_for_every_language(self):
        self.assertEqual(self.config['llm']['model'], 'tier/pearl')
        self.assertEqual(self.config['llm']['max_output_tokens'], 1024)
        encoding = tiktoken.get_encoding('o200k_base')
        for language in self.config['languages']['supported']:
            parts = system_prompt_parts(language, translate_mods.LANGUAGE_NAMES[language])
            count = sum(len(encoding.encode(part)) for part in parts)
            self.assertGreaterEqual(count, 1024, language)
            self.assertLessEqual(count, 1480, language)
        self.assertEqual(len(system_prompt_parts('plPL', 'Polish')), 2)
        for language, wording in {'plPL': 'Folkogonów', 'ptBR': 'Caudas-do-mato',
                                  'koKR': '나무꼬리', 'trTR': 'Köykuyruklar'}.items():
            self.assertIn(wording, system_prompt_parts(language, translate_mods.LANGUAGE_NAMES[language])[1])

    def test_cold_tokenizer_download_uses_non_gateway_get(self):
        import tiktoken.load
        content = b'tokenizer fixture bytes'
        other_response = Mock(content=content)
        other_get = Mock(return_value=other_response)
        gateway_get = Mock()
        with patch('translator.requests.get', side_effect=gateway_get_stub(gateway_get, other_get)):
            result = tiktoken.load.read_file('https://example.test/tokenizer')
            gateway_url = TranslatorLLM(api_token='test-token')._gateway_origin + '/api/status'
            requests.get(gateway_url)
        self.assertEqual(result, content)
        other_get.assert_called_once_with('https://example.test/tokenizer')
        gateway_get.assert_called_once_with(gateway_url)

    def test_static_prefix_and_structured_source_boundary(self):
        first, user = self.prompts()
        second, other = translate_mods.build_translation_prompt('Other.Key', 'Other source', 'Other Mod', 'zhCN')
        self.assertEqual(first, second)
        self.assertNotEqual(user, other)
        payload = json.loads(user)
        self.assertEqual(payload['source_text'], 'Power output: {0} hp\nStores 150 hph.')
        self.assertNotIn('old_source_text', payload['context'])
        self.assertNotIn('current_translation', payload['context'])
        self.assertEqual(payload['source_format_contract']['placeholders'], {'{0}': 1})
        self.assertEqual(payload['source_format_contract']['line_breaks']['newline'], 1)
        expected = [{'type': 'text', 'text': part} for part in
                    system_prompt_parts('zhCN', translate_mods.LANGUAGE_NAMES['zhCN'])]
        expected[0]['prompt_cache_breakpoint'] = {'mode': 'explicit'}
        expected[-1]['prompt_cache_breakpoint'] = {'mode': 'explicit'}
        self.assertEqual(first, expected)

    @patch('translator.requests.post')
    def test_actual_request_and_disjoint_cache_billing(self, post):
        post.return_value = response()
        translator = self.translator()
        system, user = self.prompts()
        self.assertIsNotNone(translator.translate(json.loads(user)['source_text'], 'zhCN', system, user))
        body = post.call_args.kwargs['json']
        self.assertEqual(body['model'], 'tier/pearl')
        self.assertEqual(body['max_tokens'], 1024)
        self.assertEqual(set(body), {'model', 'max_tokens', 'messages', 'prompt_cache_options'})
        self.assertEqual(body['prompt_cache_options'], {'mode': 'explicit'})
        self.assertEqual(body['messages'], [
            {'role': 'system', 'content': system}, {'role': 'user', 'content': user},
        ])
        self.assertEqual(system[0]['prompt_cache_breakpoint'], {'mode': 'explicit'})
        self.assertTrue(all(set(part) == {'type', 'text'} for part in system[1:-1]))
        self.assertEqual(system[-1]['prompt_cache_breakpoint'], {'mode': 'explicit'})
        self.assertNotIn('reasoning_effort', body)
        self.assertNotIn('service_tier', body)
        report = translator.get_cost_summary_dict()
        self.assertEqual(report['ordinary_input_tokens'], 500)
        self.assertEqual(report['cached_tokens'], 1200)
        self.assertEqual(report['cache_write_tokens'], 300)
        self.assertEqual(report['cache_write_5m_tokens'], 300)
        self.assertEqual(report['cache_write_1h_tokens'], 0)

    @patch('translator.requests.post')
    def test_truncated_generation_is_billed_and_rejected(self, post):
        post.return_value = response(finish='length')
        translator = self.translator()
        system, user = self.prompts()
        with patch('translator.time.sleep'):
            self.assertIsNone(translator.translate(json.loads(user)['source_text'], 'zhCN', system, user))
        report = translator.get_cost_summary_dict()
        self.assertEqual(report['success_count'], 0)
        self.assertEqual(report['fail_count'], 2)

    @patch('translator.requests.post')
    def test_reasoning_output_is_accounted_for(self, post):
        post.return_value = response(reasoning=5)
        translator = self.translator()
        system, user = self.prompts()
        self.assertIsNotNone(translator.translate(json.loads(user)['source_text'], 'zhCN', system, user))
        self.assertEqual(translator.get_cost_summary_dict()['reasoning_tokens'], 5)

    @patch('translator.requests.post')
    def test_unknown_usage_reserves_cost_and_stops_new_requests(self, post):
        payload = response().json()
        del payload['usage']['completion_tokens']
        post.return_value = Mock(status_code=200, json=Mock(return_value=payload))
        translator = self.translator(max_cost=1)
        system, user = self.prompts()
        for _ in range(2):
            self.assertIsNone(translator.translate(json.loads(user)['source_text'], 'zhCN', system, user))
        post.assert_called_once()
        report = translator.get_cost_summary_dict()
        self.assertFalse(report['cost_tracking_complete'])
        self.assertEqual(report['unknown_cost_requests'], 1)

    @patch('translator.requests.post')
    def test_overlong_source_is_not_silently_truncated(self, post):
        translator = self.translator(max_length=2)
        self.assertIsNone(translator.translate('Long text', 'zhCN', [], '{}'))
        post.assert_not_called()
        self.assertEqual(translator.get_cost_summary_dict()['unresolved_translation_count'], 1)

    @patch('translator.requests.post')
    def test_lost_placeholders_are_billed_and_rejected(self, post):
        post.return_value = response('动力输出\n储存 150 hph。')
        translator = self.translator()
        system, user = self.prompts()
        self.assertIsNone(translator.translate(json.loads(user)['source_text'], 'zhCN', system, user))
        self.assertEqual(post.call_count, 2)
        report = translator.get_cost_summary_dict()
        self.assertEqual(report['fail_count'], 2)
        self.assertEqual(report['unresolved_translation_count'], 1)

    @patch('translator.requests.post')
    def test_newline_representation_is_restored_before_validation(self, post):
        post.return_value = response('动力输出：{0} hp\\n储存 150 hph。')
        system, user = self.prompts()
        output = self.translator().translate(json.loads(user)['source_text'], 'zhCN', system, user)
        self.assertIn('\n', output)
        self.assertNotIn('\\n', output)
        self.assertEqual(restore_source_line_breaks('Use \\n literally', '保留 \\n'), '保留 \\n')
        self.assertEqual(restore_source_line_breaks('First\r\nSecond', '第一行\\n第二行'), '第一行\\n第二行')

    def test_local_glossary_stays_in_dynamic_context(self):
        glossary = translate_mods.merge_glossaries(
            {'Resource': {'zhCN': '资源'}}, {'Resource': {'zhCN': '特殊资源'}})
        source, hints = translate_mods.generate_glossary_hints('Resource', 'zhCN', glossary, ['zhCN'])
        system, user = translate_mods.build_translation_prompt(
            'Resource.Title', source, 'Storage Mod', 'zhCN', glossary_hints=hints)
        self.assertEqual(json.loads(user)['source_text'], '特殊资源')
        self.assertNotIn('特殊资源', ''.join(part['text'] for part in system))

    def test_partial_update_preserves_old_source_and_pending_new_text(self):
        translator = Mock()
        translator.translate.side_effect = lambda **kw: '储存 150 hph。' if kw['target_language'] == 'zhCN' else None
        with tempfile.TemporaryDirectory(dir=ROOT / 'test/results') as directory:
            path = Path(directory) / 'partial.toml'
            path.write_text(tomli_w.dumps({'_meta': {'name': 'Storage'}, 'Storage.Description': {
                'raw': 'Stores 25 hph.', 'new': 'Stores 150 hph.', 'zhCN': '储存 25 hph。', 'deDE': '25 hph',
            }}))
            made, _ = translate_mods.process_toml_file(str(path), translator, ['zhCN', 'deDE'], max_lang_threads=1)
            entry = tomllib.loads(path.read_text(encoding='utf-8'))['Storage.Description']
            self.assertEqual(made, 1)
            self.assertEqual(entry['raw'], 'Stores 25 hph.')
            self.assertEqual(entry['new'], 'Stores 150 hph.')
            self.assertEqual(entry['zhCN'], '储存 150 hph。')
            self.assertEqual(entry['deDE'], '25 hph')

    def test_copy_and_empty_updates_do_not_call_the_api(self):
        translator = self.translator()
        with tempfile.TemporaryDirectory(dir=ROOT / 'test/results') as directory:
            path = Path(directory) / 'copy.toml'
            path.write_text(tomli_w.dumps({'_meta': {'name': 'Storage'},
                                      'Id': {'raw': 'Id_{0}', 'copy': True},
                                      'Empty': {'raw': 'Old', 'new': '', 'zhCN': '旧'}}))
            translate_mods.process_toml_file(str(path), translator, ['zhCN', 'deDE'])
            document = tomllib.loads(path.read_text(encoding='utf-8'))
            self.assertEqual(document['Id']['deDE'], 'Id_{0}')
            self.assertEqual(document['Empty']['raw'], '')
            self.assertEqual(document['Empty']['zhCN'], '')
            self.assertNotIn('new', document['Empty'])
            self.assertEqual(translator.get_cost_summary_dict()['request_count'], 0)

    def test_invalid_cache_counts_are_rejected(self):
        payload = response().json()['usage']
        payload['prompt_tokens'] = 10
        with self.assertRaises(ValueError):
            TranslatorLLM.usage_metrics(payload)

    @patch('translator.requests.post')
    def test_concurrent_settlement_leaves_no_budget_reservation(self, post):
        post.return_value = response()
        translator = self.translator()
        system, user = self.prompts()
        source = json.loads(user)['source_text']
        with ThreadPoolExecutor(max_workers=10) as pool:
            outputs = list(pool.map(lambda _: translator.translate(source, 'zhCN', system, user), range(37)))
        self.assertTrue(all(output is not None for output in outputs))
        report = translator.get_cost_summary_dict()
        self.assertEqual(report['request_count'], 37)

    @patch('translator.requests.post')
    def test_boundary_line_breaks_are_preserved(self, post):
        post.return_value = response('\n第一行\n')
        system, user = translate_mods.build_translation_prompt('Warning', '\nFirst\n', 'Pump', 'zhCN')
        self.assertEqual(self.translator().translate('\nFirst\n', 'zhCN', system, user), '\n第一行\n')

    def test_reformat_only_cli_requires_no_api_credential(self):
        with tempfile.TemporaryDirectory(dir=ROOT / 'test/results') as directory:
            path = Path(directory) / 'format.toml'
            path.write_text(tomli_w.dumps({'_meta': {'name': 'Pump'}, 'Label': {'raw': 'Label', 'zhCN': '标签'}}))
            env = dict(os.environ)
            env.pop('LLM_TOKEN', None)
            env.pop('OPENAI_API_KEY', None)
            result = subprocess.run([
                sys.executable, str(ROOT / '.github/scripts/translate_mods.py'),
                '--reformat-only', '--data-dir', directory,
            ], cwd=ROOT, env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(tomllib.loads(path.read_text(encoding='utf-8'))['Label']['zhCN'], '标签')


if __name__ == '__main__':
    unittest.main()
