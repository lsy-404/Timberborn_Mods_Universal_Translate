import io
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
        state = {'through': 10, 'pending': ['5', '1']}
        updates = {'1': item('1', 12), '2': item('2', 11), '3': item('3', 17)}
        with patch.object(workshop, 'BATCH_SIZE', 2), patch.object(workshop, 'discover', return_value=updates), \
                patch.object(workshop, 'import_mod', side_effect=[requests.Timeout(), 'changed']) as download:
            updated, failed = workshop.sync(Mock(), 'token', state, '3', Path('data'), set())
        self.assertFalse(failed)
        self.assertEqual(updated, {'through': 17, 'pending': ['5', '1']})
        self.assertEqual([call.args[2]['publishedfileid'] for call in download.call_args_list], ['1', '2'])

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
        binary = io.BytesIO()
        with ZipFile(binary, 'w') as archive:
            archive.writestr('version-1.1/Localizations/enUS.csv', 'ID,Text,Comment\nP.Name,Power,\n')
            archive.writestr('../../unrelated.txt', 'ignored')
        session = Mock()
        download = requests.Response()
        download.status_code = 200
        download.headers['Content-Type'] = 'application/zip'
        download._content = binary.getvalue()
        download._content_consumed = True
        session.post.side_effect = [metadata(item('1', 9)), download]
        with tempfile.TemporaryDirectory(dir=ROOT / 'test') as directory, \
                patch.object(workshop, 'discover', return_value={}):
            dest = Path(directory) / 'data'
            updated, failed = workshop.sync(session, 'token', {'through': 10, 'pending': ['1']}, '3', dest, set())
            self.assertFalse(failed)
            self.assertEqual(updated, {'through': 10, 'pending': []})
            self.assertEqual(tomllib.loads((dest / '1.toml').read_text('utf-8'))['P.Name']['new'], 'Power')
            self.assertNotIn('headers', session.post.call_args_list[0].kwargs)
            self.assertFalse(session.post.call_args_list[1].kwargs['allow_redirects'])
