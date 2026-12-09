"""Build real pipeline outputs at a non-hourly start; never contact providers/bot."""
from contextlib import redirect_stderr
from datetime import datetime, timedelta, timezone
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from forecast_service import pipeline as p
from forecast_service.sealevel import demonstration_sealevel
from forecast_service import telegram_daily as t

NOW=datetime(2026,12,9,8,39,22,399234,tzinfo=timezone.utc)
START=NOW.replace(minute=0,second=0,microsecond=0)


class ProviderPeriodTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.config,_=p.load_configuration()

    def build(self, provider='copernicus', demo=False):
        def meteo(settings,slug,start,hours,minimum_hours):
            rows,meta=p.demonstration_waves(self.config['locations'][slug],start,hours)
            for row in rows:row.update(surge_m=.1,surge_raw_m=.12,surge_filter_support_hours=6.)
            meta['surge']={}
            return rows,meta
        def tides(grid,start,hours,now):
            return {slug:[dict(time=p.iso(start+timedelta(hours=i)),tide_m=.2) for i in range(hours)] for slug in grid['locations']},{}
        with patch.object(p,'compute_runup',return_value={'Stockdon et al. (2006)':.8}), \
             patch('forecast_service.meteocean.fetch_meteocean',side_effect=meteo):
            return p.build_bulletin(provider=provider,demo=demo,now=NOW,
                fetcher=lambda loc,dataset,start,hours:p.demonstration_waves(loc,start,hours),
                sealevel_fetcher=lambda loc,settings,start,hours:demonstration_sealevel(loc,p.demonstration_waves(loc,start,hours)[0]),
                tide_fetcher=tides)

    def test_every_provider_declares_the_same_hour_aligned_96h_period(self):
        for provider,demo in [('copernicus',False),('meteocean',False),('copernicus',True)]:
            with self.subTest(provider=provider,demo=demo):
                bulletin,_=self.build(provider,demo)
                self.assertEqual(bulletin['processing_started_at'],p.iso(NOW))
                self.assertEqual(bulletin['display_from'],p.iso(START))
                self.assertEqual(bulletin['display_to'],p.iso(START+timedelta(hours=96)))
                for parent in bulletin['locations'].values():
                    for unit in (parent.get('sectors') or {'whole':parent}).values():
                        rows=[r for r in unit['hourly'] if bulletin['display_from']<=r['time']<bulletin['display_to']]
                        self.assertEqual(len(rows),96)
                        self.assertEqual(rows[0]['time'],bulletin['display_from'])
                        self.assertEqual(rows[-1]['time'],p.iso(START+timedelta(hours=95)))

    def test_copernicus_pipeline_exports_pngs_accepted_by_telegram_without_sending(self):
        bulletin,csvs=self.build()
        bulletin['provider_fallback']=dict(from_provider='meteocean',to_provider='copernicus')
        with tempfile.TemporaryDirectory() as folder,patch('forecast_service.inundation.write_maps'):
            p.write_bulletin(bulletin,csvs,folder)
            stored=json.loads((Path(folder)/'forecast.json').read_text())
            deliveries=t.prepare_deliveries(stored,folder,now=NOW+timedelta(minutes=8))
            self.assertEqual(len(deliveries),len(stored['locations'][t.LOCATION]['sectors']))
            for unit in stored['locations'][t.LOCATION]['sectors'].values():
                self.assertEqual(unit['social_card']['period_from'],stored['display_from'])
                self.assertEqual(unit['social_card']['period_to'],stored['display_to'])
            self.assertTrue(all('Copernicus Marine' in d['caption'] and len(d['caption'])<=1024 for d in deliveries))

    def test_missing_period_fields_have_actionable_preflight_errors(self):
        from test_telegram_daily import fixture, NOW as CLOCK
        for key in ('display_from','display_to','generated_at','display_hours'):
            with self.subTest(key=key),tempfile.TemporaryDirectory() as folder:
                bulletin,_=fixture(folder);del bulletin[key]
                with self.assertRaisesRegex(ValueError,'Bollettino incompleto: mancano '+key):
                    t.prepare_deliveries(bulletin,folder,now=CLOCK)
        with tempfile.TemporaryDirectory() as folder:
            bulletin,units=fixture(folder);del units['1']['social_card']['period_from']
            with self.assertRaisesRegex(ValueError,'Metadati dell’infografica incompleti'):
                t.prepare_deliveries(bulletin,folder,now=CLOCK)

    def test_cli_reports_missing_period_before_token_checks_or_network(self):
        import importlib.util
        from test_telegram_daily import fixture, NOW as CLOCK
        spec=importlib.util.spec_from_file_location('telegram_period_cli',p.ROOT/'scripts/send_telegram_bulletin.py')
        cli=importlib.util.module_from_spec(spec);spec.loader.exec_module(cli)
        with tempfile.TemporaryDirectory() as folder:
            bulletin,_=fixture(folder);del bulletin['display_from']
            (Path(folder)/'forecast.json').write_text(json.dumps(bulletin))
            with patch('sys.argv',['telegram','--data',folder,'--send']), \
                 patch.object(cli,'TelegramClient',side_effect=AssertionError('No Telegram')), \
                 patch.object(cli,'restore_state',side_effect=AssertionError('No GitHub')),redirect_stderr(StringIO()) as error:
                self.assertEqual(cli.main(),1)
            self.assertIn('display_from',error.getvalue())
            self.assertIn('nuova esecuzione completa',error.getvalue())
            self.assertNotIn('Configurazione o file non validi',error.getvalue())
