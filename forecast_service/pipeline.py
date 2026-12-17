"""Build a complete static bulletin before publishing it. No Streamlit imports."""
from __future__ import annotations

import csv
import io
import json
import math
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

from forecast_service.ensemble import sigma_clip, STATISTICS_METHOD, STATISTICS_METADATA
from forecast_service.research_notice import csv_notice

from src.runup_models import MODEL_CITATIONS, MODEL_ORDER, RunupInputs, compute_runup, models

ROOT = Path(__file__).resolve().parents[1]
UTC = timezone.utc


def iso(dt):
    return dt.astimezone(UTC).isoformat().replace('+00:00', 'Z')


def parse_time(value):
    if isinstance(value, datetime):
        result = value
    else:
        result = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    return result.replace(tzinfo=UTC) if result.tzinfo is None else result.astimezone(UTC)


def load_configuration(root=ROOT):
    locations = json.loads((root / 'config/locations.json').read_text())
    impacts = json.loads((root / 'config/impact_thresholds.json').read_text())
    if set(locations['locations']) != set(impacts['locations']):
        raise ValueError('Le località e le soglie devono avere gli stessi identificativi.')
    if not 96 <= locations['forecast_hours'] <= locations['download_hours'] <= 240:
        raise ValueError('Copertura temporale non valida.')
    level = locations['water_level']
    if level['mode'] not in ('constant_msl', 'copernicus_ssh'):
        raise ValueError('Modalità del livello marino non supportata.')
    if level['mode'] == 'constant_msl' and not math.isfinite(level['offset_m']):
        raise ValueError('Offset del livello marino non valido.')
    for slug, loc in locations['locations'].items():
        if not loc.get('name') or not loc.get('area'):
            raise ValueError(f'Nome e tratto di costa sono obbligatori: {slug}')
        for field in ('map_point','wave_point','sealevel_point'):
            if field in loc:
                point=loc[field]
                if not all(math.isfinite(point[key]) for key in ('latitude','longitude')) or not -90<=point['latitude']<=90 or not -180<=point['longitude']<=180:
                    raise ValueError(f'Coordinate non valide in {field}: {slug}')
        if not loc['slopes'] or any(not math.isfinite(s) or not 0 < s < 1 for s in loc['slopes']):
            raise ValueError(f'Pendenze non valide: {slug}')
        if len(set(loc['slopes'])) != len(loc['slopes']):
            raise ValueError(f'Pendenze duplicate: {slug}')
        if loc.get('slope_sampling') is not None:
            from forecast_service.slope_sampling import validate_sampling
            validate_sampling(loc['slopes'],loc['slope_sampling'],[r['slope'] for r in loc.get('transects',[])],unit_id='whole')
        if not math.isfinite(loc['roughness_m']) or loc['roughness_m'] < 0:
            raise ValueError(f'Rugosità non valida: {slug}')
        if not math.isfinite(loc.get('datum_offset_m', 0)):
            raise ValueError(f'Correzione delle quote non valida: {slug}')
        if loc.get('mean_reference_m') is not None and not math.isfinite(loc['mean_reference_m']):
            raise ValueError(f'Riferimento medio non valido: {slug}')
        from forecast_service.sealevel_reference import validate_location_reference
        validate_location_reference(loc,dataset_id=level.get('dataset_id'))
        from forecast_service.exposure import validate_exposure
        validate_exposure(loc.get('wave_exposure'))
        point = loc['wave_point']
        if not 30 <= point['latitude'] <= 46.5 or not -18.2 <= point['longitude'] <= 37:
            raise ValueError(f'Punto fuori dal Mediterraneo: {slug}')
        thresholds = impacts['locations'][slug]['thresholds']
        ids=[t['id'] for t in thresholds]
        if len(set(ids)) != len(ids):
            raise ValueError(f'Identificativi soglia duplicati: {slug}')
        heights = [t['elevation_m'] for t in thresholds]
        if any(not math.isfinite(h) for h in heights) or heights != sorted(heights):
            raise ValueError(f'Soglie non valide: {slug}')
        if any(t['season'] not in ('summer', 'all_year') for t in thresholds):
            raise ValueError(f'Stagionalità non valida: {slug}')
        from forecast_service.sectors import resolve_sectors, validate_mappings
        resolve_sectors(loc, thresholds)
        validate_mappings(loc, slug)
    for loc in locations['locations'].values():
        season = loc.get('summer_season', impacts['summer_season'])
        dates = [season['start_month_day'], season['end_month_day']]
        if any(dates) and not all(dates):
            raise ValueError('Definire sia inizio sia fine della stagione estiva.')
        for date in filter(None, dates):
            datetime.strptime('2000-' + date, '%Y-%m-%d')
    return locations, impacts


def seasonal_activity(threshold, instant, season):
    """None means seasonal applicability is unknown, never silently active/inactive."""
    if threshold['season'] == 'all_year':
        return True
    start, end = season['start_month_day'], season['end_month_day']
    if not start or not end:
        return None
    from zoneinfo import ZoneInfo
    day = parse_time(instant).astimezone(ZoneInfo('Europe/Rome')).strftime('%m-%d')
    return start <= day <= end if start <= end else day >= start or day <= end


def quantile(values, q):
    ordered = sorted(values)
    position = (len(ordered) - 1) * q
    low, high = math.floor(position), math.ceil(position)
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


def summarize_records(waves, location, thresholds, season, eta):
    """Use the existing model wrapper unchanged; preserve every valid model/slope."""
    hourly, detail = [], []
    for wave in waves:
        eta_value = wave.get('water_level_m', eta)
        if not math.isfinite(eta_value):
            raise ValueError('Livello marino mancante: il TWL non può essere calcolato.')
        values = []
        detail_start = len(detail)
        if wave['hs_m'] > 0 and wave['tp_s'] > 0:
            for slope in location['slopes']:
                results = compute_runup(RunupInputs(wave['hs_m'], wave['tp_s'], slope, eta_value, location['roughness_m']))
                for name, runup in results.items():
                    if not math.isfinite(float(runup)):
                        continue
                    twl = float(runup) + eta_value
                    if not math.isfinite(twl):
                        continue
                    values.append(twl)
                    detail.append({'time': wave['time'], 'slope': slope, 'model': name,
                                   'hs_m': wave['hs_m'], 'tp_s': wave['tp_s'], 'direction_deg': wave['direction_deg'],
                                   'water_level_m': eta_value, 'runup_m': float(runup), 'twl_m': twl,
                                   'ssh_m': wave.get('ssh_m'), 'mean_reference_m': wave.get('mean_reference_m'),
                                   'tide_m': wave.get('tide_m'), 'surge_m': wave.get('surge_m'),
                                   'surge_raw_m': wave.get('surge_raw_m'),
                                   'surge_filter_support_hours': wave.get('surge_filter_support_hours'),
                                   'water_level_raw_m': wave.get('water_level_raw_m')})
        included, filter_mean, filter_sigma = sigma_clip(values)
        for record, keep in zip(detail[detail_start:], included):
            record['included_in_summary'] = keep
        raw_count = len(values)
        values = [value for value, keep in zip(values, included) if keep]
        row = dict(wave, water_level_m=eta_value, n_estimates=len(values),
                   n_estimates_raw=raw_count, n_outliers=raw_count-len(values),
                   statistics_method=STATISTICS_METHOD,
                   filter_mean_m=filter_mean, filter_sigma_m=filter_sigma,
                   twl_min_m=None, twl_mean_m=None, twl_max_m=None,
                   twl_p05_m=None, twl_p25_m=None, twl_p75_m=None, twl_p95_m=None, twl_p995_m=None)
        if values:
            row.update(twl_min_m=min(values), twl_mean_m=sum(values)/len(values), twl_max_m=max(values),
                       twl_p995_m=quantile(values, .995),
                       **{f'twl_p{int(q*100):02d}_m': quantile(values, q) for q in [.05, .25, .75, .95]})
        row['thresholds'] = [{
            'id': threshold['id'],
            'active': seasonal_activity(threshold, wave['time'], season),
            'fraction': sum(v > threshold['elevation_m'] for v in values) / len(values) if values else None,
        } for threshold in thresholds]
        hourly.append(row)
    if not detail:
        raise ValueError('Nessun modello ha restituito risultati validi.')
    return hourly, detail


def wave_cycle_reference(dataset, start):
    """Only explicit, plausible cycle metadata; never infer from download time."""
    import numpy as np
    import pandas as pd
    candidates=[]
    if 'forecast_reference_time' in dataset.coords:
        values=np.unique(np.asarray(dataset.coords['forecast_reference_time'].values).reshape(-1))
        if len(values)==1:
            candidates.append((values[0],'coordinate:forecast_reference_time'))
    for key in ('forecast_reference_time','forecast_reference_datetime'):
        value=dataset.attrs.get(key)
        if isinstance(value,str) and ('T' in value or ' ' in value):
            candidates.append((value,'attribute:'+key))
    for value,source in candidates:
        try:
            reference=parse_time(pd.Timestamp(value).isoformat())
            if start-timedelta(days=10)<=reference<=start:
                return {'forecast_reference_time':iso(reference),'forecast_reference_time_source':source}
        except (ValueError,TypeError,OverflowError):
            continue
    # bulletin_date on the rolling archive can describe its first file (2023),
    # rather than the current forecast cycle, and is intentionally not used.
    return {}


def fetch_copernicus(location, dataset_id, start, hours):
    import copernicusmarine
    import numpy as np
    import pandas as pd

    username = os.environ.get('COPERNICUSMARINE_USERNAME')
    password = os.environ.get('COPERNICUSMARINE_PASSWORD')
    if not username or not password:
        raise ValueError('Configurare i due secrets COPERNICUSMARINE_USERNAME e COPERNICUSMARINE_PASSWORD.')
    point = location['wave_point']
    ds = copernicusmarine.open_dataset(
        dataset_id=dataset_id, variables=['VHM0', 'VTPK', 'VMDR'],
        minimum_longitude=point['longitude'], maximum_longitude=point['longitude'],
        minimum_latitude=point['latitude'], maximum_latitude=point['latitude'],
        start_datetime=iso(start), end_datetime=iso(start + timedelta(hours=hours)),
        coordinates_selection_method='nearest',
        username=username, password=password,
    )
    try:
        columns = {}
        for key, variable in [('hs_m', 'VHM0'), ('tp_s', 'VTPK'), ('direction_deg', 'VMDR')]:
            array = ds[variable]
            for dim in list(array.dims):
                if dim != 'time':
                    if array.sizes[dim] != 1:
                        raise ValueError('La selezione Copernicus non è un punto singolo.')
                    array = array.isel({dim: 0})
            columns[key] = np.asarray(array.values, dtype=float).reshape(-1)
        times = [parse_time(t.isoformat()) for t in pd.to_datetime(ds['time'].values, utc=True)]
        records = [dict(time=iso(time), **{k: float(v[i]) for k, v in columns.items()})
                   for i, time in enumerate(times) if start <= time < start + timedelta(hours=hours)]
        expected = {iso(start + timedelta(hours=i)) for i in range(hours)}
        if len(records) != hours or {r['time'] for r in records} != expected:
            raise ValueError(f'Copertura Copernicus incompleta: richieste {hours} ore contigue.')
        if any(not all(math.isfinite(r[k]) for k in columns) for r in records):
            raise ValueError('Valori mancanti al punto offshore: controllare la cella marina.')
        for row in records:
            row['direction_deg'] %= 360
        metadata = {'dataset_id': dataset_id, 'variables': ['VHM0', 'VTPK', 'VMDR'],
                    'downloaded_at': iso(datetime.now(UTC)), 'requested_point': point,
                    'selected_point': {key: float(ds[key].values.reshape(-1)[0])
                                       for key in ('latitude', 'longitude') if key in ds.coords}}
        metadata.update(wave_cycle_reference(ds,start))
        if 'forecast_reference_time' not in metadata:
            from forecast_service.wave_cycle import verified_native_cycle
            metadata.update(verified_native_cycle(dataset_id, records, metadata['selected_point']))
        return sorted(records, key=lambda r: r['time']), metadata
    finally:
        ds.close()


def demonstration_waves(location, start, hours):
    phase = 0.8 if location['name'] == 'Venezia' else 0
    waves = []
    for hour in range(hours):
        pulse = math.exp(-((hour - 39) / 15) ** 2)
        hs = .55 + 1.2*pulse + .18*(1 + math.sin(hour/8 + phase))
        waves.append({'time': iso(start + timedelta(hours=hour)), 'hs_m': hs,
                      'tp_s': 5 + 2*pulse + .4*math.sin(hour/11), 'direction_deg': (135 + 30*math.sin(hour/17 + phase)) % 360})
    return waves, {'dataset_id': None, 'description': 'Onde sintetiche per verificare il portale; non sono previsioni.'}


def build_bulletin(*, root=ROOT, demo=False, now=None, fetcher=None, sealevel_fetcher=None, provider=None, tide_fetcher=None, progress=None, component_fallback=False):
    from forecast_service.sealevel import align_sealevel, fetch_sealevel, demonstration_sealevel
    from forecast_service.climate import load_climate, compare_waves
    report = progress or (lambda message: None)
    locations, impacts = load_configuration(root)
    if not demo and models is None:
        raise RuntimeError('py-wave-runup non disponibile: pubblicazione reale interrotta, senza fallback silenzioso.')
    controlled_time = now is not None
    now = parse_time(now) if controlled_time else datetime.now(UTC)
    provider = provider or locations.get('forecast_provider', 'copernicus')
    if provider not in ('copernicus', 'meteocean'):
        raise ValueError('Fornitore della previsione non supportato.')
    start = now.replace(minute=0, second=0, microsecond=0)
    report(f"Avvio elaborazione {provider if not demo else 'demo'}: {len(locations['locations'])} località.")
    bulletin = {'schema_version': 1, 'mode': 'demo' if demo else provider, 'generated_at': iso(now),
                'processing_started_at': iso(now),
                'display_from': iso(start),
                'display_to': iso(start+timedelta(hours=locations['forecast_hours'])),
                'ensemble_statistics': dict(STATISTICS_METADATA),
                'wave_model': {'publication_hours_utc':[6,20],
                               'schedule_status':'nominal_expected',
                               'schedule_source':'https://documentation.marine.copernicus.eu/PUM/CMEMS-MED-PUM-006-017.pdf'},
                'display_hours': locations['forecast_hours'], 'timezone': 'Europe/Rome',
                'water_level': locations['water_level'], 'vertical_reference': impacts['vertical_reference'],
                'thresholds_status': impacts['thresholds_status'], 'summer_season': impacts['summer_season'],
                'model_backend': 'py-wave-runup' if models is not None else 'Stockdon fallback',
                'citations': MODEL_CITATIONS, 'model_order': MODEL_ORDER,
                'source': {'product_id': 'MEDSEA_ANALYSISFORECAST_WAV_006_017', 'doi': '10.48670/mds-00373',
                           'attribution': 'Generated using E.U. Copernicus Marine Service Information.'},
                'locations': {}}
    bulletin['update_schedule'] = locations.get('update_schedule', {'hours_utc':[6], 'minute_utc':40, 'interval_hours':24})
    bulletin['stale_after_hours'] = 30
    prepared = {}
    component_prepared = None
    if component_fallback and (demo or provider != 'meteocean'):
        raise ValueError('Il fallback per componente richiede MeteOcean come fornitore preferito e dati reali.')
    if component_fallback:
        from forecast_service.component_forecast import prepare_components
        from forecast_service.noaa_tide import fetch_tides
        component_prepared, component_fallbacks, component_settings = prepare_components(locations,start,root=root,
            wave_fetcher=fetcher or fetch_copernicus,level_fetcher=sealevel_fetcher or fetch_sealevel,
            tide_fetcher=tide_fetcher or fetch_tides,report=report)
        kinds={(p['component_sources']['waves']['provider'],p['component_sources']['water_level']['provider']) for p in component_prepared.values()}
        bulletin['mode']='meteocean' if kinds=={('meteocean','meteocean_noaa')} else 'copernicus' if kinds=={('copernicus','copernicus')} else 'hybrid'
        bulletin['component_fallbacks']=component_fallbacks
        bulletin['component_sources']={slug:p['component_sources'] for slug,p in component_prepared.items()}
        bulletin['source']={'provider':bulletin['mode'],'name':'Fonti per componente',
            'attribution':'Onde, livello marino e fonti sostitutive dichiarati separatamente per località.'}
        if component_fallbacks:
            bulletin['source']['attribution']+=' Generated using E.U. Copernicus Marine Service Information.'
        wave_kinds={p['component_sources']['waves']['provider'] for p in component_prepared.values()}
        if wave_kinds=={'meteocean'}:
            publication=datetime.strptime(component_settings['publication_time_utc'],'%H:%M')
            bulletin['wave_model']={'publication_hours_utc':[publication.hour],'publication_minute_utc':publication.minute,
                                   'schedule_status':component_settings['publication_schedule_status']}
        elif len(wave_kinds)>1:
            bulletin['wave_model']={'publication_hours_utc':[],'schedule_status':'per_location'}
        bulletin['water_level']={'mode':'per_location','description':'Fonte del livello marino dichiarata per ogni località.'}
    if provider == 'meteocean' and not demo and not component_fallback:
        from forecast_service.meteocean import fetch_meteocean
        from forecast_service.noaa_tide import fetch_tides
        settings = json.loads((root/'config/meteocean.json').read_text())
        publication = datetime.strptime(settings['publication_time_utc'], '%H:%M')
        grid = json.loads((root/'config/noaa_tide_points.json').read_text())
        if not set(locations['locations']).issubset(settings['locations']) or not set(locations['locations']).issubset(grid['locations']):
            raise ValueError('Configurare i flussi MeteOcean e il nodo NOAA per ogni località.')
        for slug, location in locations['locations'].items():
            point = grid['locations'][slug]
            if any(abs(location['wave_point'][key]-point['requested_'+key])>1e-8 for key in ('latitude','longitude')):
                raise ValueError('Punto della località cambiato: ripetere il setup NOAA.')
            report(f'{slug}: download onde e surge MeteOcean.')
            prepared[slug] = fetch_meteocean(settings, slug, start, locations['download_hours'], locations['forecast_hours'])
        if len({meta.get('coverage_start') for _,meta in prepared.values()}) > 1:
            raise ValueError('Flussi MeteOcean di giornate diverse: aggiornamento incompleto fra località.')
        common_hours = min(len(waves) for waves,_ in prepared.values())
        report('Download marea NOAA per tutte le località.')
        tides, tide_meta = (tide_fetcher or fetch_tides)(grid, start, common_hours, now=now)
        bulletin.update(source={'provider':'meteocean', 'name':'MeteOcean – Università di Genova',
                                'url':'https://meteocean.science/', 'attribution':'Dati di onda e storm surge forniti da MeteOcean – DICCA, Università di Genova. Marea astronomica NOAA STOFS-2D-Global.'},
                        wave_model={'publication_hours_utc':[publication.hour], 'publication_minute_utc':publication.minute,
                                    'schedule_status':settings['publication_schedule_status']},
                        water_level={'mode':'noaa_tide_meteocean_surge', 'description':'Marea NOAA + surge MeteOcean; riferimento medio del modello, raccordo locale provvisorio.'})
    csvs = {}
    for slug, location in locations['locations'].items():
        if component_prepared is not None:
            item=component_prepared[slug]
            waves=item['rows'];metadata=dict(item['source']);level_meta=item['sea_level_source']
            native_surge=metadata.pop('surge_native_rows',None)
            if native_surge:
                surge_csv=f'{slug}-surge-native.csv'
                csvs[surge_csv]=public_csv(native_surge)
                metadata['surge_native_csv']=f'data/{surge_csv}'
        elif provider == 'meteocean' and not demo:
            native, metadata = prepared[slug]
            metadata=dict(metadata)
            native_surge=metadata.pop('surge_native_rows',None)
            if native_surge:
                surge_csv=f'{slug}-surge-native.csv'
                csvs[surge_csv]=public_csv(native_surge)
                metadata['surge_native_csv']=f'data/{surge_csv}'
            wave_rows = native[:common_hours]
            tidal_rows = tides[slug]
            if len(tidal_rows) != len(wave_rows) or any(w['time']!=t['time'] for w,t in zip(wave_rows,tidal_rows)):
                raise ValueError('Marea NOAA non allineata alle onde MeteOcean.')
            waves = [dict(w, tide_m=t['tide_m'], water_level_m=t['tide_m']+w['surge_m'],
                          water_level_raw_m=t['tide_m']+w.get('surge_raw_m',w['surge_m']))
                     for w,t in zip(wave_rows,tidal_rows)]
            level_meta = dict(tide_meta, mode='noaa_tide_meteocean_surge', reference_source='model_mean_sea_level_provisional',
                              selected_point=grid['locations'][slug], surge_source=metadata['surge'],
                              formula='NOAA HTP tide + MeteOcean meteorological surge',
                              surge_processing=metadata.get('surge_processing'),
                              tide_included=True, reference_status='local_datum_not_validated')
        elif demo:
            waves, metadata = demonstration_waves(location, start, locations['download_hours'])
        else:
            if (location.get('sea_level_reference') or {}).get('data_mode')=='demo':
                raise ValueError('Riferimento SSH dimostrativo: pubblicazione reale interrotta.')
            report(f'{slug}: download onde Copernicus.')
            waves, metadata = (fetcher or fetch_copernicus)(location, locations['dataset_id'], start, locations['download_hours'])
            report(f'{slug}: onde Copernicus disponibili ({len(waves)} campioni).')
        if component_prepared is not None or (provider == 'meteocean' and not demo):
            pass
        elif locations['water_level']['mode'] == 'copernicus_ssh':
            if demo:
                levels, reference, level_meta = demonstration_sealevel(location, waves)
            else:
                report(f'{slug}: download livello marino Copernicus e verifica del riferimento verticale.')
                levels, reference, level_meta = (sealevel_fetcher or fetch_sealevel)(location, locations['water_level'], start, locations['download_hours'])
            waves = align_sealevel(waves, levels, reference, location.get('datum_offset_m', 0))
            report(f'{slug}: livello marino allineato alle onde.')
        else:
            level_meta = {'mode':'constant_msl', 'offset_m':locations['water_level']['offset_m']}
        climate = load_climate(root, location['climatology_file']) if location.get('climatology_file') else None
        waves, climate_summary = compare_waves(waves, climate)
        thresholds = impacts['locations'][slug]['thresholds']
        season = location.get('summer_season', impacts['summer_season'])
        report(f'{slug}: calcolo runup e TWL della località.')
        hourly, detail = summarize_records(waves, location, thresholds, season, locations['water_level'].get('offset_m', 0))
        valid_models = [name for name in MODEL_ORDER if any(row['model'] == name for row in detail)]
        bulletin['locations'][slug] = dict(location, thresholds=thresholds, hourly=hourly, source=metadata,
                                         sea_level_source=level_meta, climatology=climate_summary, summer_season=season,
                                         valid_from=waves[0]['time'], valid_to=iso(parse_time(waves[-1]['time']) + timedelta(hours=1)),
                                         valid_models=valid_models, missing_models=[m for m in MODEL_ORDER if m not in valid_models],
                                         csv=f'data/{slug}.csv')
        reference_code = ('synthetic_reference' if demo else
            'noaa_htp_plus_meteocean_surge_provisional_msl' if level_meta.get('mode')=='noaa_tide_meteocean_surge' else
            'mean_sea_level_assumed' if locations['water_level']['mode']!='copernicus_ssh' else
            f"copernicus_mean_{location['sea_level_reference']['year']}_provisional" if location.get('sea_level_reference') else
            'fixed_reference_provisional' if location.get('mean_reference_m') is not None else
            'model_mdt_provisional' if locations['water_level']['mode']=='copernicus_ssh' else 'mean_sea_level_assumed')
        source_labels={}
        if component_prepared is not None:
            components=item['component_sources']
            bulletin['locations'][slug].update(component_sources=components,component_fallbacks=item['component_fallbacks'])
            source_labels=dict(wave_provider=components['waves']['provider'],water_level_provider=components['water_level']['provider'],
                               water_level_mode=level_meta['mode'])
        # Each sector reuses these exact offshore and water-level time series.
        from forecast_service.sectors import resolve_sectors
        sectors = resolve_sectors(location, thresholds)
        if sectors:
            bulletin['locations'][slug]['sectors'] = {}
        for sector_id, sector in sectors.items():
            sector_season = sector.get('summer_season', season)
            report(f'{slug}/{sector_id}: calcolo runup e TWL del settore costiero.')
            sector_hourly, sector_detail = summarize_records(waves, sector, sector['thresholds'], sector_season, locations['water_level'].get('offset_m', 0))
            sector_models = [name for name in MODEL_ORDER if any(row['model'] == name for row in sector_detail)]
            sector_csv = f'{slug}--{sector_id}.csv'
            bulletin['locations'][slug]['sectors'][sector_id] = dict(sector, hourly=sector_hourly, source=metadata,
                sea_level_source=level_meta, climatology=climate_summary, summer_season=sector_season,
                valid_from=waves[0]['time'], valid_to=iso(parse_time(waves[-1]['time'])+timedelta(hours=1)),
                valid_models=sector_models, missing_models=[m for m in MODEL_ORDER if m not in sector_models], csv=f'data/{sector_csv}')
            if component_prepared is not None:
                bulletin['locations'][slug]['sectors'][sector_id].update(component_sources=components,component_fallbacks=item['component_fallbacks'])
            csvs[sector_csv] = public_csv(sector_detail, labels=dict(
                data_mode=bulletin['mode'], vertical_reference=reference_code, sector_id=sector_id, **source_labels))
        csvs[f'{slug}.csv'] = public_csv(detail, labels=dict(
            data_mode=bulletin['mode'], vertical_reference=reference_code, **source_labels))
    if not controlled_time:
        bulletin['generated_at'] = iso(datetime.now(UTC))
    # Fail before writing any published data if serialization finds NaN or Infinity.
    json.dumps(bulletin, allow_nan=False)
    return bulletin, csvs


def public_csv(rows, *, labels=None):
    """Keep numerical fields/order intact and append standalone research context."""
    rows = list(rows)
    if not rows:
        raise ValueError('Nessun dato da esportare nel CSV.')
    labels = labels or {}
    notice = csv_notice()
    output = io.StringIO(newline='')
    writer = csv.DictWriter(output, fieldnames=[*labels, *rows[0], *notice])
    writer.writeheader()
    for row in rows:
        writer.writerow(dict(row, **labels, **notice))
    return output.getvalue()


def write_bulletin(bulletin, csvs, output, *, root=ROOT, progress=None):
    """Caller builds in an unpublished directory; deployment is one complete artifact."""
    report = progress or (lambda message: None)
    report('Scrittura dei CSV di dettaglio.')
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    for filename, contents in csvs.items():
        (output / filename).write_text(contents, encoding='utf-8')
    from forecast_service.inundation import write_maps
    report('Generazione delle mappe di estensione potenziale.')
    write_maps(bulletin, output, root)
    from forecast_service.infographic import write_cards
    report('Generazione delle infografiche PNG.')
    write_cards(bulletin, output, root)
    temp = output / 'forecast.json.tmp'
    temp.write_text(json.dumps(bulletin, ensure_ascii=False, allow_nan=False, separators=(',', ':')) + '\n', encoding='utf-8')
    temp.replace(output / 'forecast.json')
    report('Bollettino completo e pronto per la pubblicazione.')
