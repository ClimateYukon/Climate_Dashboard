#!/usr/bin/env python3
"""Recover daily ensemble snapshots from Git and maintain a compact point archive."""

# 1. Imports and paths
import argparse
import csv
from collections import defaultdict
from datetime import date, datetime, timezone
import json
import math
from pathlib import Path
import subprocess
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
SOURCE = Path('data/interactive/ahccd_ensemble_forecasts')
OUTPUT = Path('data/interactive/ahccd_forecast_benchmark')
MODELS = (
    'ecmwf', 'gefs', 'geps', 'aifs',
    'icon', 'ukmo', 'google', 'eccc_official', 'gdps', 'rdps', 'hrdps', 'ifs_det', 'aifs_det', 'gfs_det'
)

ECCC_ARCHIVE = Path(
    '/FOME/jupyter/Apps/Forecast_Benchmark/'
    'Data/interim/ECCC_official'
)

ECCC_REGIONS = {
    'WHITEHORSE_A': 'w70',
    'DAWSON': 'w41',
    'MAYO_A': 'w30',
    'OLD_CROW_RCS': 'w10',
    'FARO_AUT': 'w51',
    'HAINES_JUNCTION': 'w61',
    'CARMACKS_CS': 'w50',
    'TESLIN_AUT': 'w71',
    'WATSON_LAKE_AUT': 'w92',
}
LOCAL_TZ = ZoneInfo('America/Whitehorse')


def git(*args):
    return subprocess.check_output(['git', '-C', str(ROOT), *args], text=True)


def finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


# 2. Read the expanded archive and snapshots, keeping the earliest valid download
# for each station, model, local issue date and valid date. Retries may fill gaps.
archive = defaultdict(dict)


def store(station, valid, issue, model, value, stamp, p10=None, p90=None, metadata=None):
    lead = (date.fromisoformat(valid) - date.fromisoformat(issue)).days
    if lead < 1 or model not in MODELS or not finite(value):
        return
    timestamp = datetime.fromisoformat(stamp.replace('Z', '+00:00'))
    if timestamp.tzinfo is None or timestamp.astimezone(LOCAL_TZ).date().isoformat() != issue:
        return
    key = (valid, issue, model)
    existing = archive[station].get(key)
    if existing and datetime.fromisoformat(existing['downloaded_utc'].replace('Z', '+00:00')) <= timestamp:
        return
    archive[station][key] = {
        'mean': value, 'downloaded_utc': timestamp.astimezone(timezone.utc).isoformat(),
        'p10': p10 if finite(p10) else None, 'p90': p90 if finite(p90) else None,
        **({'source_metadata': metadata} if metadata is not None else {}),
    }


def ingest_snapshot(payload):
    station = payload['station_id']
    issue = payload['issue_date_local']
    stamp = payload['updated_utc']
    for model, series in payload['models'].items():
        if model not in MODELS:
            continue
        for i, (valid, value) in enumerate(zip(series['time'], series['mean'])):
            p10 = series.get('p10', [])
            p90 = series.get('p90', [])
            store(station, valid, issue, model, value, stamp,
                  p10[i] if i < len(p10) else None, p90[i] if i < len(p90) else None)


def ingest_existing():
    for path in sorted((ROOT / OUTPUT).glob('*.json')):
        payload = json.loads(path.read_text())
        for row in payload['rows']:
            for model, value in row['models'].items():
                if model == 'eccc_official':
                    continue
                store(payload['station_id'], row['date'], row['issue_date_local'], model, value,
                      row['downloaded_utc'][model], row.get('p10', {}).get(model), row.get('p90', {}).get(model), row.get('source_metadata', {}).get(model))


def ingest_eccc_official():

    count = 0

    for path in sorted(ECCC_ARCHIVE.glob('daily_*.csv')):

        with path.open() as f:

            for record in csv.DictReader(f):

                cutoff = datetime.fromisoformat(
                    record['cutoff_time']
                )

                issue = cutoff.astimezone(
                    LOCAL_TZ
                ).date().isoformat()

                valid = record['date']

                lead = (
                    date.fromisoformat(valid)
                    - date.fromisoformat(issue)
                ).days

                value = float(record['tas_24h'])

                if lead < 1 or not finite(value):
                    continue

                for station, region in ECCC_REGIONS.items():

                    if record['region_code'] != region:
                        continue

                    key = (valid, issue, 'eccc_official')

                    archive[station][key] = {
                        'mean': value,
                        'p10': None,
                        'p90': None,
                        'downloaded_utc': record['source_cached_utc'],
                        'source_metadata': {
                            'region_code': region,
                            'region_name': record['region_name'],
                            'cutoff_utc': record['cutoff_time'],
                            'source_file_time_min_utc': record['issue_time_min'],
                            'source_file_time_max_utc': record['issue_time_max'],
                            'retrieval_time_basis': 'Raw cache file modification time',
                            'aggregation': '24-hour local daily mean',
                        },
                    }

                    count += 1

    print(f'ECCC official daily forecasts: {count}')


def ingest_deterministic():

    folder = Path(
        '/FOME/jupyter/Apps/Forecast_Benchmark/'
        'Data/interim/deterministic'
    )

    count = 0

    for path in sorted(folder.glob('*.json')):

        payload = json.loads(path.read_text())

        for record in payload['records']:

            store(
                record['station_id'],
                record['date'],
                payload['issue_date_local'],
                payload['model'],
                record['mean'],
                record['downloaded_utc'],
                metadata={
                    'source': 'Open-Meteo Forecast API',
                    'api_model': payload['api_model'],
                    'aggregation': '24-hour local daily mean',
                },
            )

            count += 1

    print(f'Deterministic daily forecasts: {count}')


def ingest_history():
    # Only mainline history of the checked-out branch. Deleted paths are excluded.
    # This recovers committed snapshots, not uncommitted or overwritten downloads.
    history = git('log', '--format=COMMIT:%H', '--name-only', '--diff-filter=AM', '--', SOURCE.as_posix())
    commit = None
    count = 0
    for line in history.splitlines():
        if line.startswith('COMMIT:'):
            commit = line.split(':', 1)[1]
        elif line.startswith(SOURCE.as_posix() + '/') and line.endswith('.json'):
            payload = json.loads(git('show', f'{commit}:{line}'))
            ingest_snapshot(payload)
            count += 1
    print(f'Git snapshots read: {count}')


# 3. Publish one compact JSON file per station, grouped by valid date and lead.
def publish():
    out = ROOT / OUTPUT
    out.mkdir(parents=True, exist_ok=True)
    for station, records in sorted(archive.items()):
        rows = {}
        for (valid, issue, model), record in sorted(records.items()):
            key = (valid, issue)
            row = rows.setdefault(key, {'date': valid, 'issue_date_local': issue,
                                        'lead': (date.fromisoformat(valid) - date.fromisoformat(issue)).days,
                                        'models': {}, 'p10': {}, 'p90': {}, 'downloaded_utc': {}})
            row['models'][model] = record['mean']
            row['p10'][model] = record['p10']
            row['p90'][model] = record['p90']
            row['downloaded_utc'][model] = record['downloaded_utc']

            if 'source_metadata' in record:
                row.setdefault('source_metadata', {})[model] = (
                    record['source_metadata']
                )
        ordered = sorted(rows.values(), key=lambda r: (r['date'], r['lead']))
        payload = {'station_id': station, 'schema_version': 1,
                   'meaning': (
                       'Ensemble forecasts: earliest saved valid download '
                       'by local issue date. ECCC official: latest eligible '
                       'forecast file before the 03:00 Yukon cutoff. '
                       'Deterministic forecasts: archived Open-Meteo snapshots. Lead is measured in local calendar days.'
                   ),
                   'rows': ordered}
        path = out / f'{station}.json'
        content = json.dumps(payload, separators=(',', ':'), allow_nan=False) + '\n'
        if not path.exists() or path.read_text() != content:
            tmp = path.with_suffix('.tmp')
            tmp.write_text(content)
            tmp.replace(path)
        print(f'{station}: {len(ordered)} date/lead rows, {len(records)} model forecasts')


# 4. Run once with --history, then daily after forecast snapshot download.
def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--history', action='store_true', help='Recover all committed snapshots on current branch')
    args = parser.parse_args()
    ingest_existing()
    if args.history:
        ingest_history()
    for path in sorted((ROOT / SOURCE).glob('*.json')):
        ingest_snapshot(json.loads(path.read_text()))
    ingest_eccc_official()
    ingest_deterministic()
    publish()


if __name__ == '__main__':
    main()
