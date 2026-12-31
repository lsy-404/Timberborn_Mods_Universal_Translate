import io
import json
from pathlib import Path
import sys
import tempfile
import tomllib
import unittest
from unittest.mock import Mock, patch
from zipfile import ZipFile

import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / '.github' / 'scripts'))
import sync_workshop as workshop


def item(key, updated):
    return dict(publishedfileid=key, result=1, consumer_app_id=workshop.APP,
                time_created=updated, time_updated=updated, title='Example', tags=[{'tag': 'Mod'}])


def page(*ids):
    response = Mock()
    response.content = ''.join(f'<a href="/sharedfiles/filedetails/?id={key}"></a>' for key in ids)
    return response


def metadata(*items):
    response = Mock()
    response.json.return_value = {'response': {'publishedfiledetails': items}}
    return response


def job(status, state, job_id='job-1', code=None, mod_id='1'):
    response = requests.Response()
    response.status_code = status
    response.headers['Content-Type'] = 'application/json'
    response._content = json.dumps({
        'code': code if code is not None else status, 'action': 'download', 'publishedfileid': mod_id,
        'data': {'job_id': job_id, 'status': state, 'progress_percent': None},
    }).encode()
    response._content_consumed = True
    return response


def archive_response():
    binary = io.BytesIO()
    with ZipFile(binary, 'w') as archive:
        archive.writestr('version-1.1/Localizations/enUS.csv', 'ID,Text,Comment\nP.Name,Power,\n')
        archive.writestr('../../unrelated.txt', 'ignored')
    response = requests.Response()
    response.status_code = 200
    response.headers['Content-Type'] = 'application/zip'
    response._content = binary.getvalue()
    response._content_consumed = True
    return response


class IntakeTests(unittest.TestCase):
    def test_discovery_recovers_items_absent_from_updated_sort(self):
        session = Mock()
        session.get.side_effect = [page('1', '2', '3'), page('2', '4'), page('2', '5', '4')]
        session.post.side_effect = [
            metadata(item('1', 40), item('2', 25), dict(item('3', 35), tags=[{'tag': 'Map'}])),
            metadata(item('2', 25), item('4', 10)),
            metadata(item('2', 25), item('5', 18), item('4', 10)),
        ]
        found = workshop.discover(session, 10)
        self.assertEqual(set(found), {'1', '2', '5'})
        self.assertEqual([call.kwargs['params']['browsesort'] for call in session.get.call_args_list],
                         ['lastupdated', 'lastupdated', 'mostrecent'])

    def test_incomplete_metadata_does_not_advance_the_cursor(self):
        session = Mock()
        session.get.return_value = page('1', '2')
        session.post.return_value = metadata(item('1', 20))
        with self.assertRaises(ValueError):
            workshop.discover(session, 10)

    def test_timeout_retries_after_other_items_and_never_imports_self(self):
        state = {'through': 10, 'pending': ['5', '6', '1']}
        updates = {'1': item('1', 12), '2': item('2', 11), '3': item('3', 17)}
        session = Mock()
        session.post.return_value = metadata(item('6', 8))
        with patch.object(workshop, 'BATCH_SIZE', 2), patch.object(workshop, 'BACKLOG_SIZE', 1), \
                patch.object(workshop, 'discover', return_value=updates), \
                patch.object(workshop, 'import_mod', side_effect=[requests.Timeout(), 'changed', 'changed']) as download:
            updated, failed = workshop.sync(session, 'token', state, '3', Path('data'), set())
        self.assertFalse(failed)
        self.assertEqual(updated, {'through': 17, 'pending': ['5', '1']})
        self.assertEqual([call.args[2]['publishedfileid'] for call in download.call_args_list], ['1', '2', '6'])

    def test_access_denial_preserves_batch_and_stops_further_requests(self):
        session = Mock()
        session.post.return_value = metadata(item('1', 9), item('2', 8))
        state = {'through': 10, 'pending': ['1', '2']}
        error = requests.HTTPError(response=Mock(status_code=401))
        with patch.object(workshop, 'discover', return_value={}), \
                patch.object(workshop, 'import_mod', side_effect=error) as download:
            updated, failed = workshop.sync(session, 'token', state, '3', Path('data'), set())
        self.assertTrue(failed)
        self.assertEqual(updated['pending'], ['2', '1'])
        download.assert_called_once()

    def test_retry_imports_english_only_and_retires_item(self):
        session = Mock()
        session.post.side_effect = [metadata(item('1', 9)), job(202, 'queued'), job(200, 'running'),
                                    job(200, 'packaging'), job(200, 'completed'), archive_response()]
        with tempfile.TemporaryDirectory(dir=ROOT / 'test') as directory, \
                patch.object(workshop, 'discover', return_value={}), patch.object(workshop.time, 'sleep') as sleep:
            dest = Path(directory) / 'data'
            updated, failed = workshop.sync(session, 'token', {'through': 10, 'pending': ['1']}, '3', dest, set())
            self.assertFalse(failed)
            self.assertEqual(updated, {'through': 10, 'pending': []})
            self.assertEqual(tomllib.loads((dest / '1.toml').read_text('utf-8'))['P.Name']['new'], 'Power')
            self.assertNotIn('headers', session.post.call_args_list[0].kwargs)
            calls = session.post.call_args_list[1:]
            self.assertEqual([call.kwargs['data']['action'] for call in calls],
                             ['download', 'download_status', 'download_status', 'download_status', 'download_result'])
            self.assertEqual([call.args[0] for call in sleep.call_args_list], [3, 5, 5])
            self.assertTrue(all(not call.kwargs['allow_redirects'] for call in calls))
            self.assertTrue(all(call.kwargs['headers']['Authorization'] == 'Bearer token' for call in calls))
            self.assertTrue(all(call.kwargs['data'].get('job_id') == 'job-1' for call in calls[1:]))

    def test_immediately_completed_job_fetches_result_without_polling(self):
        session = Mock()
        session.post.side_effect = [job(202, 'completed'), archive_response()]
        with tempfile.TemporaryDirectory(dir=ROOT / 'test') as directory, patch.object(workshop.time, 'sleep') as sleep:
            result = workshop.import_mod(session, 'token', item('1', 9), Path(directory), set())
        self.assertEqual(result, 'changed')
        self.assertEqual([call.kwargs['data']['action'] for call in session.post.call_args_list],
                         ['download', 'download_result'])
        sleep.assert_not_called()

    def test_failed_job_and_timeout_return_item_to_pending(self):
        for replies, duration in [([job(202, 'queued'), job(200, 'failed')], 1800),
                                  ([job(202, 'running')], 1)]:
            with self.subTest(duration=duration):
                session = Mock()
                session.post.side_effect = replies
                with patch.object(workshop, 'discover', return_value={'1': item('1', 11)}), \
                     patch.object(workshop, 'DOWNLOAD_TIMEOUT', duration), patch.object(workshop.time, 'sleep'):
                    updated, failed = workshop.sync(session, 'token', {'through': 10, 'pending': []},
                                                    '3', Path('data'), set())
                self.assertTrue(failed)
                self.assertEqual(updated['pending'], ['1'])
                self.assertEqual(sum(call.kwargs['data']['action'] == 'download' for call in session.post.call_args_list), 1)

    def test_http_denial_at_each_stage_stops_the_batch(self):
        for stage in ('submit', 'status', 'result'):
            for status in (401, 403, 429):
                with self.subTest(stage=stage, status=status):
                    denial = requests.Response()
                    denial.status_code = status
                    denial._content = b''
                    denial._content_consumed = True
                    replies = {'submit': [denial], 'status': [job(202, 'queued'), denial],
                               'result': [job(202, 'completed'), denial]}[stage]
                    session = Mock()
                    session.post.side_effect = replies
                    with patch.object(workshop, 'discover', return_value={'1': item('1', 12), '2': item('2', 11)}), \
                         patch.object(workshop.time, 'sleep'):
                        updated, failed = workshop.sync(session, 'token', {'through': 10, 'pending': []},
                                                        '3', Path('data'), set())
                    self.assertTrue(failed)
                    self.assertEqual(updated['pending'], ['2', '1'])
                    self.assertEqual(sum(call.kwargs['data']['action'] == 'download' for call in session.post.call_args_list), 1)

    def test_polling_uses_one_total_deadline(self):
        session = Mock()
        session.post.side_effect = [job(202, 'queued'), job(200, 'running'), job(200, 'packaging')]
        now = [0.0]
        def sleep(seconds):
            now[0] += seconds
        with patch.object(workshop, 'DOWNLOAD_TIMEOUT', 9), \
             patch.object(workshop.time, 'monotonic', side_effect=lambda: now[0]), \
             patch.object(workshop.time, 'sleep', side_effect=sleep):
            with self.assertRaises(TimeoutError):
                workshop.import_mod(session, 'token', item('1', 9), Path('data'), set())
        self.assertEqual(now[0], 8)
        self.assertEqual([call.kwargs['data']['action'] for call in session.post.call_args_list],
                         ['download', 'download_status', 'download_status'])

    def test_status_must_belong_to_submitted_job(self):
        session = Mock()
        session.post.side_effect = [job(202, 'queued'), job(200, 'completed', job_id='other')]
        with patch.object(workshop.time, 'sleep'), self.assertRaises(ValueError):
            workshop.import_mod(session, 'token', item('1', 9), Path('data'), set())
        self.assertEqual(session.post.call_count, 2)

    def test_legacy_zip_and_invalid_job_are_rejected(self):
        for initial in (archive_response(), job(202, 'queued', job_id=''), job(202, 'queued', mod_id='2')):
            with self.subTest(initial=initial):
                session = Mock()
                session.post.return_value = initial
                with self.assertRaises(ValueError):
                    workshop.import_mod(session, 'token', item('1', 9), Path('data'), set())
                session.post.assert_called_once()
