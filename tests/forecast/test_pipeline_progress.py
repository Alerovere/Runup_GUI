"""Progress diagnostics must not change scientific outputs or imply early success."""
from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from forecast_service import pipeline as p
from forecast_service.sealevel import demonstration_sealevel


class ProgressTests(unittest.TestCase):
    def build(self, progress=None):
        return p.build_bulletin(provider='copernicus', now=datetime(2026,12,9,7,tzinfo=timezone.utc),
            fetcher=lambda loc,dataset,start,hours:p.demonstration_waves(loc,start,hours),
            sealevel_fetcher=lambda loc,settings,start,hours:demonstration_sealevel(loc,p.demonstration_waves(loc,start,hours)[0]),
            progress=progress)

    def test_progress_preserves_every_json_value_and_csv_byte(self):
        messages = []
        with patch.object(p,'compute_runup',return_value={'Stockdon et al. (2006)':.8}):
            before, csv_before = self.build()
            after, csv_after = self.build(messages.append)
        self.assertEqual(after,before)
        self.assertEqual(csv_after,csv_before)
        for slug in after['locations']:
            waves = next(i for i,m in enumerate(messages) if m==f'{slug}: download onde Copernicus.')
            level = next(i for i,m in enumerate(messages) if m==f'{slug}: download livello marino Copernicus e verifica del riferimento verticale.')
            models = next(i for i,m in enumerate(messages) if m==f'{slug}: calcolo runup e TWL della località.')
            self.assertLess(waves,level)
            self.assertLess(level,models)
        self.assertTrue(any('/' in m and 'settore costiero' in m for m in messages))

    def test_ready_message_occurs_only_after_the_complete_json_exists(self):
        messages = []
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder)
            def progress(message):
                messages.append(message)
                if message.startswith('Bollettino completo'):
                    self.assertEqual(json.loads((output/'forecast.json').read_text()),{'mode':'copernicus'})
            with patch('forecast_service.inundation.write_maps'),patch('forecast_service.infographic.write_cards'):
                p.write_bulletin({'mode':'copernicus'},{'site.csv':'time,twl_m\nnow,1.2\n'},output,progress=progress)
            self.assertTrue(messages[-1].startswith('Bollettino completo'))
            (output/'forecast.json').unlink()
            messages.clear()
            with patch('forecast_service.inundation.write_maps',side_effect=OSError('test write failure')):
                with self.assertRaises(OSError):
                    p.write_bulletin({'mode':'copernicus'},{},output,progress=progress)
            self.assertFalse(any(m.startswith('Bollettino completo') for m in messages))
            self.assertFalse((output/'forecast.json').exists())
