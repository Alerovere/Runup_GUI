"""Independent per-location fallbacks, using synthetic feeds and no live secrets."""
import csv
from datetime import datetime,timedelta,timezone
from io import BytesIO,StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image

from forecast_service import pipeline as p
from forecast_service import component_forecast as c
from forecast_service.telegram_daily import prepare_deliveries

DAY=datetime(2026,12,17,tzinfo=timezone.utc)
NOW=DAY+timedelta(hours=8,minutes=32)
START=NOW.replace(minute=0,second=0,microsecond=0)
BSS='borghetto-santo-spirito'


class ComponentForecastTests(unittest.TestCase):
    def build(self, broken=None, tide_bad=False, level_bad=False):
        broken=broken or {};calls={'waves':[],'levels':[],'tides':[],'feeds':[]}
        config,_=p.load_configuration()
        def downloader(url):
            slug=BSS if 'borghetto' in url else 'venezia'
            kind='waves' if 'ww3' in url else 'surge'
            calls['feeds'].append((slug,kind));state=broken.get((slug,kind))
            if state=='offline':raise OSError('synthetic offline')
            day=DAY-timedelta(days=8) if state=='expired' else DAY
            if kind=='waves':
                lines=['time,Hs,Tp,Dirp']+[f'{day+timedelta(hours=i):%Y-%m-%d %H:%M:%S},{1+i*.01},8,180' for i in range(120)]
            else:
                lines=[f'{day+timedelta(minutes=30*i):%Y-%m-%d %H:%M:%S},0.1' for i in range(239)]
            if state=='missing':lines.pop(20)
            if state=='nan':lines[20]=lines[20].replace(',0.1',',nan')
            return '\n'.join(lines),{'url':url,'downloaded_at':p.iso(NOW)}
        def waves(loc,dataset,start,hours):
            calls['waves'].append(loc['name'])
            return [dict(time=p.iso(start+timedelta(hours=i)),hs_m=9.,tp_s=11.,direction_deg=180.) for i in range(hours)],{'dataset_id':dataset}
        def levels(loc,settings,start,hours):
            calls['levels'].append(loc['name'])
            if level_bad:raise ValueError('synthetic incomplete SSH')
            mean=loc.get('mean_reference_m',.15)
            return [dict(time=p.iso(start+timedelta(hours=i)),ssh_m=mean+.5) for i in range(hours)],mean,dict(
                dataset_id=settings['dataset_id'],mean_reference_m=mean,historical_reference=loc.get('sea_level_reference'),
                reference_source='copernicus_historical_mean' if loc.get('sea_level_reference') else 'fixed_local_reference')
        def tides(grid,start,hours,now):
            calls['tides'].extend(grid['locations'])
            if tide_bad:raise ValueError('synthetic tide unavailable')
            return {slug:[dict(time=p.iso(start+timedelta(hours=i)),tide_m=.2) for i in range(hours)] for slug in grid['locations']},{'provider':'NOAA STOFS-2D-Global'}
        with patch.object(c,'download_text',side_effect=downloader),patch.object(p,'compute_runup',return_value={'Stockdon et al. (2006)':.8}):
            b,files=p.build_bulletin(provider='meteocean',now=NOW,component_fallback=True,
                fetcher=waves,sealevel_fetcher=levels,tide_fetcher=tides)
        return b,files,calls

    def test_expired_surge_keeps_meteocean_waves_and_uses_complete_copernicus_level(self):
        b,files,calls=self.build({(slug,'surge'):'expired' for slug in ('venezia',BSS)})
        self.assertEqual(b['mode'],'hybrid');self.assertFalse(calls['waves']);self.assertFalse(calls['tides'])
        self.assertEqual(len(calls['levels']),2)
        for loc in b['locations'].values():
            r=loc['hourly'][0]
            self.assertEqual(r['hs_m'],1.08);self.assertEqual(r['tp_s'],8.)
            self.assertAlmostEqual(r['water_level_m'],.5+loc.get('datum_offset_m',0))
            self.assertAlmostEqual(r['twl_mean_m'],1.3+loc.get('datum_offset_m',0))
            self.assertNotIn('tide_m',r);self.assertNotIn('surge_m',r)
            self.assertEqual(loc['component_sources']['waves']['provider'],'meteocean')
            self.assertEqual(loc['sea_level_source']['mode'],'copernicus_ssh')
            self.assertNotIn('surge_native_csv',loc['source'])
        self.assertFalse(any('surge-native' in name for name in files))
        rows=list(csv.DictReader(StringIO(files[BSS+'--1.csv'])))
        self.assertEqual(rows[0]['data_mode'],'hybrid')
        self.assertEqual(rows[0]['wave_provider'],'meteocean')
        self.assertEqual(rows[0]['water_level_provider'],'copernicus')
        self.assertEqual(rows[0]['vertical_reference'],'copernicus_mean_2025_provisional')
        self.assertEqual(rows[0]['tide_m'],'');self.assertEqual(rows[0]['surge_m'],'')
        self.assertTrue(all(f['component']=='water_level' and f['reason_code']=='expired' for f in b['component_fallbacks']))

    def test_only_bad_wave_series_is_replaced_and_valid_surge_is_retained(self):
        b,_,calls=self.build({('venezia','waves'):'expired'})
        self.assertEqual(calls['waves'],['Venezia']);self.assertFalse(calls['levels'])
        self.assertEqual(sorted(calls['tides']),sorted(['venezia',BSS]))
        self.assertEqual(b['locations']['venezia']['hourly'][0]['hs_m'],9.)
        self.assertEqual(b['locations'][BSS]['hourly'][0]['hs_m'],1.08)
        self.assertAlmostEqual(b['locations']['venezia']['hourly'][0]['water_level_m'],.3)
        self.assertEqual(b['component_fallbacks'][0]['component'],'waves')
        self.assertEqual(len(b['component_fallbacks']),1)

    def test_fallback_is_independent_between_locations(self):
        b,_,calls=self.build({('venezia','waves'):'offline',('venezia','surge'):'offline'})
        self.assertEqual(calls['waves'],['Venezia']);self.assertEqual(calls['levels'],['Venezia'])
        self.assertEqual(calls['tides'],[BSS])
        self.assertEqual(b['locations'][BSS]['component_fallbacks'],[])
        self.assertEqual(b['locations'][BSS]['component_sources']['water_level']['provider'],'meteocean_noaa')

    def test_fresh_meteocean_is_preferred_and_original_surge_filter_is_retained(self):
        b,files,calls=self.build()
        self.assertEqual(b['mode'],'meteocean');self.assertFalse(calls['waves']);self.assertFalse(calls['levels'])
        self.assertEqual(b['component_fallbacks'],[])
        r=b['locations'][BSS]['hourly'][0]
        self.assertAlmostEqual(r['water_level_m'],.3);self.assertAlmostEqual(r['twl_mean_m'],1.1)
        self.assertAlmostEqual(r['surge_raw_m'],.1);self.assertEqual(r['surge_filter_support_hours'],6.)
        self.assertIn(BSS+'-surge-native.csv',files)
        self.assertEqual(b['display_from'],p.iso(START));self.assertEqual(b['display_to'],p.iso(START+timedelta(hours=96)))

    def test_noaa_failure_replaces_complete_level_and_never_adds_tide_twice(self):
        b,_,calls=self.build(tide_bad=True)
        self.assertFalse(calls['waves']);self.assertEqual(len(calls['levels']),2)
        for loc in b['locations'].values():
            self.assertAlmostEqual(loc['hourly'][0]['water_level_m'],.5+loc.get('datum_offset_m',0))
            self.assertNotIn('tide_m',loc['hourly'][0]);self.assertNotIn('surge_m',loc['hourly'][0])
        self.assertTrue(all(f['reason_code']=='noaa_tide_unavailable' for f in b['component_fallbacks']))

    def test_gaps_and_nan_use_fallback_instead_of_splicing_hours(self):
        for state in ('missing','nan'):
            with self.subTest(state=state):
                b,_,calls=self.build({(BSS,'surge'):state})
                self.assertEqual(len(calls['levels']),1)
                rows=b['locations'][BSS]['hourly'];self.assertEqual(len(rows),96)
                self.assertTrue(all('ssh_m' in row and 'surge_m' not in row for row in rows))

    def test_unavailable_copernicus_level_does_not_publish_a_zero_or_stale_level(self):
        with self.assertRaisesRegex(ValueError,'incomplete SSH'):
            self.build({(BSS,'surge'):'expired'},level_bad=True)

    def test_hybrid_json_png_and_telegram_agree_on_sources_and_period(self):
        b,files,_=self.build({(slug,'surge'):'expired' for slug in ('venezia',BSS)})
        with tempfile.TemporaryDirectory() as folder,patch('forecast_service.inundation.write_maps'):
            p.write_bulletin(b,files,folder)
            saved=json.loads((Path(folder)/'forecast.json').read_text())
            deliveries=prepare_deliveries(saved,folder,now=NOW)
            self.assertEqual(len(deliveries),3)
            for delivery in deliveries:
                self.assertIn('Onde MeteOcean',delivery['caption']);self.assertIn('livello marino Copernicus',delivery['caption'])
                self.assertNotIn('marea NOAA',delivery['caption']);self.assertLessEqual(len(delivery['caption']),1024)
                with Image.open(delivery['image']) as image:meta=json.loads(image.info['Onde-a-riva'])
                self.assertEqual(meta['data_provider'],'hybrid')
                self.assertEqual(meta['component_sources']['waves']['provider'],'meteocean')
                self.assertEqual(meta['component_sources']['water_level']['provider'],'copernicus')
                self.assertEqual(meta['period_from'],saved['display_from']);self.assertEqual(meta['period_to'],saved['display_to'])
