import io
from pathlib import Path
import sys
import tempfile
import tomllib
import unittest
from zipfile import ZipFile

import tomli_w

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / '.github' / 'scripts'))
from util.workshop_sources import update_source


def archive(files):
    data = io.BytesIO()
    with ZipFile(data, 'w') as z:
        for name, contents in files.items():
            z.writestr(name, contents)
    data.seek(0)
    return ZipFile(data)


class WorkshopSourcesTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.addCleanup(self.temp.cleanup)
        self.destination = Path(self.temp.name) / 'data' / '1.toml'

    def apply(self, files, protected=frozenset()):
        with archive(files) as z:
            return update_source(z, self.destination, 'Example', set(protected))

    def write(self, data):
        self.destination.parent.mkdir(parents=True, exist_ok=True)
        self.destination.write_text(tomli_w.dumps(data), encoding='utf-8')

    def read(self):
        with self.destination.open('rb') as f:
            return tomllib.load(f)

    def test_versions_multiple_files_and_existing_translation(self):
        self.write({'_meta': {'name': 'Existing', 'field_prompt': 'Context'},
                    'Changed': {'raw': 'Before', 'status': 'normal', 'zhCN': '旧译'},
                    'Reverted': {'raw': 'Back', 'new': 'Pending', 'status': 'abandoned', 'zhCN': '原译'},
                    'Removed': {'raw': 'Gone', 'status': 'normal', 'zhTW': '舊譯'},
                    'Older': {'raw': 'Old', 'status': 'old', 'zhCN': '旧'},
                    'Unchanged': {'raw': 'Same', 'status': 'normal', 'zhCN': '相同'}})
        files = {'version-1.2/Localizations/enUS.csv': 'ID,Text\nChanged,Wrong\n',
                 'version-1.10/Localizations/enUS.csv': '\ufeffID,Text,Comment\r\nChanged,After,\r\nReverted,Back,\r\nUnchanged,Same,\r\n',
                 'version-1.10/Localizations/enUS_extra.txt': 'ID,Text\nAdded,New\n'}
        self.assertEqual(self.apply(files), 'changed')
        data = self.read()
        self.assertEqual(data['_meta'], {'name': 'Existing', 'field_prompt': 'Context'})
        self.assertEqual(data['Changed'], {'raw': 'Before', 'new': 'After', 'status': 'normal', 'zhCN': '旧译'})
        self.assertNotIn('new', data['Reverted'])
        self.assertEqual(data['Reverted']['status'], 'normal')
        self.assertEqual(data['Removed']['status'], 'abandoned')
        self.assertEqual(data['Removed']['zhTW'], '舊譯')
        self.assertEqual(data['Older']['status'], 'old')
        self.assertEqual(data['Unchanged']['zhCN'], '相同')
        self.assertEqual(data['Added'], {'new': 'New', 'status': 'normal'})
        first = self.destination.read_bytes()
        self.assertEqual(self.apply(files), 'unchanged')
        self.assertEqual(self.destination.read_bytes(), first)

    def test_new_source_is_queued_for_translation(self):
        self.assertEqual(self.apply({'Localizations/enUS.csv': 'ID,Text\nThing,Hello\n'}), 'changed')
        self.assertEqual(self.read(), {'_meta': {'name': 'Example'}, 'Thing': {'new': 'Hello', 'status': 'normal'}})

    def test_reserved_and_invalid_keys_cannot_override_metadata(self):
        self.write({'_meta': {'name': 'Existing', 'field_prompt': 'Context'}})
        files = {'Localizations/enUS.csv': 'ID,Text\n_meta,wrong\nname,wrong\nfield_prompt,wrong\nprompt,wrong\nBad-Key,wrong\nValid_1.Name,Right\n'}
        self.assertEqual(self.apply(files), 'changed')
        data = self.read()
        self.assertEqual(data['_meta'], {'name': 'Existing', 'field_prompt': 'Context'})
        self.assertEqual(set(data), {'_meta', 'Valid_1.Name'})

    def test_empty_and_translation_packs_do_not_touch_existing_file(self):
        self.write({'_meta': {'name': 'Old'}, 'Old': {'raw': 'Keep', 'zhCN': '保留'}})
        original = self.destination.read_bytes()
        cases = [({'Localizations/enUS.csv': 'ID,Text\n'}, set()),
                 ({'Localizations/enUS.csv': 'ID,Text\nA,One\nB,Two\n'}, {'A'}),
                 ({'Localizations/enUS.csv': 'ID,Text\nA,One\n',
                   'Localizations/zhCN.csv': 'ID,Text\n' + ''.join(f'Z{i},字\n' for i in range(5))}, set())]
        for files, protected in cases:
            with self.subTest(files=list(files)):
                self.assertEqual(self.apply(files, protected), 'skipped')
                self.assertEqual(self.destination.read_bytes(), original)

    def test_conflicting_source_and_oversized_file_leave_data_untouched(self):
        self.write({'_meta': {'name': 'Existing'}})
        original = self.destination.read_bytes()
        cases = [{'Localizations/enUS_a.csv': 'ID,Text\nA,one\n',
                  'Localizations/enUS_b.csv': 'ID,Text\nA,two\n'},
                 {'Localizations/enUS.csv': 'x' * (8 * 1024 * 1024 + 1)}]
        for files in cases:
            with self.subTest(files=list(files)), self.assertRaises(ValueError):
                self.apply(files)
            self.assertEqual(self.destination.read_bytes(), original)


if __name__ == '__main__':
    unittest.main()
