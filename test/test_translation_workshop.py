"""Workshop keys must have one unambiguous value in the exported language table."""

import csv
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class WorkshopLocalizationTests(unittest.TestCase):
    def test_both_wells_share_one_description_without_losing_either_mechanic(self):
        with tempfile.TemporaryDirectory(dir=ROOT / 'test') as directory:
            work = Path(directory)
            sources = work / 'data'
            sources.mkdir()
            for name in ('3829081035.toml', '3847044310.toml'):
                shutil.copyfile(ROOT / 'data' / name, sources / name)
            config = work / 'config.toml'
            config.write_text('[languages]\nsupported = ["zhCN"]\n', encoding='utf-8')
            subprocess.run([sys.executable, str(ROOT / '.github/scripts/convert_toml_to_csv.py'),
                            'data', 'mod', str(config)], cwd=work, check=True, capture_output=True)
            rows = []
            for file in (work / 'mod/Localizations').glob('zhCN_*.csv'):
                with file.open(encoding='utf-8', newline='') as stream:
                    rows.extend(csv.DictReader(stream))
            for suffix in ('DisplayName', 'Description', 'FlavorDescription'):
                self.assertEqual(sum(r['ID'] == 'Building.DeepWell.' + suffix for r in rows), 1)
            texts = {r['ID']: r['Text'] for r in rows}
            description = texts['Building.DeepWell.Description']
            self.assertIn('Groundwater Well', description)
            self.assertIn('地下水', description)
            self.assertIn('Deep Frontier', description)
            self.assertIn('钢', description)
            self.assertEqual(texts['Building.DeepWell.DisplayName'], '深井')
            self.assertIn('{0}', texts['Well.Panel.ShaftStopsAboveBottom'])
