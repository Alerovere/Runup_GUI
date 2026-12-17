#!/usr/bin/env python3
"""Run from any working directory; credentials are read only from the environment."""
import argparse
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from forecast_service.pipeline import build_bulletin, write_bulletin


def report_progress(message):
    stamp = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    print(f'{stamp} - {message}', flush=True)


def main():
    parser = argparse.ArgumentParser(description='Genera il bollettino del portale locale.')
    parser.add_argument('--demo', action='store_true', help='Usa onde sintetiche, sempre etichettate come dimostrative.')
    parser.add_argument('--provider', choices=['meteocean','copernicus'], help='Fornitore reale; Copernicus rimane riattivabile.')
    parser.add_argument('--component-fallback', action='store_true', help='Privilegia MeteOcean e sostituisce solo le serie non valide con Copernicus, per località.')
    parser.add_argument('--fallback-from', choices=['meteocean'], help='Registra il passaggio automatico da MeteOcean a Copernicus.')
    parser.add_argument('--output', type=Path, default=ROOT / 'forecast_site/data')
    args = parser.parse_args()
    if args.fallback_from and (args.demo or args.provider != 'copernicus'):
        parser.error('--fallback-from richiede --provider copernicus e dati reali.')
    if args.component_fallback and (args.demo or args.provider != 'meteocean'):
        parser.error('--component-fallback richiede --provider meteocean e dati reali.')
    bulletin, csvs = build_bulletin(demo=args.demo, provider=args.provider, progress=report_progress, component_fallback=args.component_fallback)
    if args.fallback_from:
        bulletin['provider_fallback'] = dict(from_provider=args.fallback_from, to_provider='copernicus',
            reason_code='primary_acquisition_failed', applied_at=bulletin['generated_at'])
    write_bulletin(bulletin, csvs, args.output, progress=report_progress)
    print(f"Bollettino {bulletin['mode']}: {len(bulletin['locations'])} località, generato {bulletin['generated_at']}")


if __name__ == '__main__':
    main()
