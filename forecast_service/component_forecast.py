"""Choose complete wave/water-level series independently for each location."""
import copy
from datetime import timedelta
import json
import math
from pathlib import Path

from forecast_service.meteocean import download_text, parse_waves, parse_surge, filter_surge
from forecast_service.sealevel import align_sealevel
from forecast_service.time_utils import iso, parse_time


class FeedError(ValueError):
    def __init__(self, reason):
        super().__init__('Serie MeteOcean non utilizzabile: '+reason)
        self.reason=reason


def finite(value):
    return isinstance(value,(int,float)) and not isinstance(value,bool) and math.isfinite(value)


def fetch_component(settings,slug,kind,start,hours,*,downloader=None):
    """Validate the requested period; never use an expired series or fill gaps."""
    url=settings.get('locations',{}).get(slug,{}).get(kind+'_url')
    if not url:raise FeedError('not_configured')
    try:
        text,meta=(downloader or download_text)(url)
    except (OSError,ValueError,TimeoutError) as error:
        raise FeedError('download_failed') from error
    try:
        rows=(parse_waves if kind=='waves' else parse_surge)(text)
    except (ValueError,KeyError,UnicodeError) as error:
        raise FeedError('invalid_data') from error
    expected=[start+timedelta(hours=i) for i in range(hours)]
    index={r['time']:r for r in rows}
    if any(t not in index for t in expected):
        raise FeedError('expired' if rows[-1]['time']<start else 'incomplete')
    coverage=dict(coverage_start=iso(rows[0]['time']),coverage_end=iso(rows[-1]['time']))
    if kind=='waves':
        chosen=[dict(index[t],time=iso(t)) for t in expected]
        return chosen,dict(provider='meteocean',dataset_id='MeteOcean-WW3-point-CSV',
            variables=['Hs','Tp','Dirp'],waves=meta,selected_point=None,point_name=slug,
            direction_kind='peak_from_direction',direction_convention='WW3 nautical, from north clockwise',
            forecast_reference_time_status='not_exposed_by_csv',**coverage)
    filtered,processing=filter_surge(rows,settings.get('surge_smoothing_hours',6))
    index={r['time']:r for r in filtered}
    chosen=[dict(index[t],time=iso(t)) for t in expected]
    native=[dict(r,time=iso(r['time'])) for r in filtered]
    return chosen,dict(surge=meta,surge_processing=processing,surge_native_rows=native,**coverage)


def validate_waves(rows,start,hours):
    if len(rows)!=hours or any(parse_time(r['time'])!=start+timedelta(hours=i) or
        not all(finite(r.get(k)) for k in ('hs_m','tp_s','direction_deg')) or
        not 0<=r['hs_m']<50 or not 0<=r['tp_s']<60 or (r['hs_m']>0 and r['tp_s']<=0)
        for i,r in enumerate(rows)):
        raise ValueError('Onde incomplete o non valide: servono tutte le 96 ore richieste.')


def prepare_components(locations,start,*,root,wave_fetcher,level_fetcher,tide_fetcher,report,downloader=None):
    """Copernicus SSH replaces the *whole* water-level contribution, never tide only."""
    settings=json.loads((Path(root)/'config/meteocean.json').read_text())
    grid=json.loads((Path(root)/'config/noaa_tide_points.json').read_text())
    hours=locations['forecast_hours'];prepared={};fallbacks=[]
    if locations['water_level']['mode']!='copernicus_ssh':
        raise ValueError('Il fallback per componente richiede il livello marino Copernicus configurato.')
    for slug,location in locations['locations'].items():
        local_fallbacks=[]
        def fallback(component,reason):
            record=dict(slug=slug,component=component,from_provider='meteocean' if component=='waves' else 'meteocean_noaa',
                        to_provider='copernicus',reason_code=reason)
            local_fallbacks.append(record);fallbacks.append(record)
            report(f'{slug}: {component} non disponibile ({reason}); uso Copernicus per questa serie.')
        report(f'{slug}: verifica delle onde MeteOcean.')
        try:
            waves,metadata=fetch_component(settings,slug,'waves',start,hours,downloader=downloader)
            wave_provider='meteocean'
        except FeedError as error:
            fallback('waves',error.reason)
            waves,metadata=wave_fetcher(location,locations['dataset_id'],start,hours)
            wave_provider='copernicus';metadata=dict(metadata,provider='copernicus')
        validate_waves(waves,start,hours)
        metadata=copy.deepcopy(metadata)
        report(f'{slug}: verifica di surge MeteOcean e marea NOAA.')
        reason=None;surge_meta=None
        try:
            surge,surge_meta=fetch_component(settings,slug,'surge',start,hours,downloader=downloader)
        except FeedError as error:
            reason=error.reason
        if reason is None:
            point=grid.get('locations',{}).get(slug)
            if not point or any(abs(location['wave_point'][key]-point['requested_'+key])>1e-8 for key in ('latitude','longitude')):
                reason='noaa_point_not_configured'
            else:
                subset=dict(grid,locations={slug:point})
                try:
                    tides,tide_meta=tide_fetcher(subset,start,hours,now=start)
                    tides=tides[slug]
                    if len(tides)!=hours or any(parse_time(t['time'])!=start+timedelta(hours=i) or
                        not finite(t.get('tide_m')) or abs(t['tide_m'])>10 for i,t in enumerate(tides)):
                        raise ValueError('Copertura della marea insufficiente.')
                except (OSError,ValueError,KeyError,TimeoutError):
                    reason='noaa_tide_unavailable'
        if reason is None:
            rows=[dict(w,tide_m=t['tide_m'],surge_m=s['surge_m'],surge_raw_m=s['surge_raw_m'],
                       surge_filter_support_hours=s['surge_filter_support_hours'],
                       water_level_m=t['tide_m']+s['surge_m'],water_level_raw_m=t['tide_m']+s['surge_raw_m'])
                  for w,t,s in zip(waves,tides,surge)]
            metadata.update(surge=surge_meta['surge'],surge_processing=surge_meta['surge_processing'],
                            surge_native_rows=surge_meta['surge_native_rows'])
            level_meta=dict(tide_meta,mode='noaa_tide_meteocean_surge',selected_point=point,
                reference_source='model_mean_sea_level_provisional',surge_source=surge_meta['surge'],
                surge_processing=surge_meta['surge_processing'],formula='NOAA HTP tide + MeteOcean meteorological surge',
                tide_included=True,reference_status='local_datum_not_validated')
            level_provider='meteocean_noaa'
        else:
            fallback('water_level',reason)
            if (location.get('sea_level_reference') or {}).get('data_mode')=='demo':
                raise ValueError('Riferimento SSH dimostrativo: pubblicazione reale interrotta.')
            levels,reference,level_meta=level_fetcher(location,locations['water_level'],start,hours)
            # Start from wave-only fields: NOAA tide / MeteOcean surge must never
            # accompany the complete SSH contribution from Copernicus.
            rows=align_sealevel(waves,levels,reference,location.get('datum_offset_m',0))
            level_meta=dict(level_meta,mode='copernicus_ssh',tide_included=True)
            level_provider='copernicus'
        if any(not finite(r.get('water_level_m')) for r in rows):
            raise ValueError('Livello marino non valido: pubblicazione interrotta.')
        sources=dict(waves=dict(provider=wave_provider),water_level=dict(provider=level_provider,mode=level_meta['mode']))
        prepared[slug]=dict(rows=rows,source=metadata,sea_level_source=level_meta,
                            component_sources=sources,component_fallbacks=local_fallbacks)
    return prepared,fallbacks,settings


def source_label(bulletin,unit=None):
    sources=(unit or {}).get('component_sources')
    if sources:
        wave='MeteOcean' if sources['waves']['provider']=='meteocean' else 'Copernicus'
        level='surge MeteOcean + marea NOAA' if sources['water_level']['provider']=='meteocean_noaa' else 'Copernicus'
        return f'Onde {wave} · livello marino {level}'
    if bulletin['mode']=='demo':return 'dimostrativi'
    if bulletin['mode']=='hybrid':return 'fonti dichiarate per località e componente'
    if bulletin['mode']=='meteocean':return 'MeteOcean – UniGE (onde e surge) · NOAA (marea)'
    return 'Copernicus Marine'
