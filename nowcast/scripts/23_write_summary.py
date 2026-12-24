#!/usr/bin/env python3
"""Write docs/data/summary.json, the small machine-readable record of the day's headline nowcasts that the website collects across trackers.

Reads docs/data/nowcast.json (built by stage 21) and, for the input fingerprint, the working database; estimates nothing. Past values are kept by git history of the file.

Per measure: value is the month-over-month percent change; reference_period the last month the statistic itself is published for; target_period the month nowcast;
data_through the information date (New York date of the run, or the previous business day for a run before the 08:30 releases; same convention as the GDP tracker);
inputs_id a fingerprint of every input observation except the Cleveland Fed benchmark, so "no new data" can be told apart from new data that left the estimate unchanged.
Both PCE months are written, so a target month can be followed after it becomes the current one.
Usage: python scripts/23_write_summary.py"""
import datetime as dt
import hashlib
import json
from zoneinfo import ZoneInfo

import duckdb
import pandas as pd
from pandas.tseries.holiday import USFederalHolidayCalendar

from lib_common import DB, SITE_JSON

ET = ZoneInfo('America/New_York')
OUT = SITE_JSON.parent / 'summary.json'
LABELS = {'core_pce': 'Core PCE', 'pce': 'Headline PCE', 'core_cpi': 'Core CPI', 'cpi': 'Headline CPI'}


def data_date(now):
    t = now.astimezone(ET)
    d = t.date() if t.time() >= dt.time(8, 30) else t.date() - dt.timedelta(days=1)
    holidays = {x.date() for x in USFederalHolidayCalendar().holidays(f'{d.year - 1}-12-01', f'{d.year}-12-31')}
    while d.weekday() >= 5 or d in holidays:
        d -= dt.timedelta(days=1)
    return d


def inputs_fingerprint(con):
    """Hash of the current value of every input observation (the set stage 19 archives, without the Cleveland benchmark)."""
    rows = con.execute("""
        SELECT source, series, CAST(date AS DATE) AS date, round(value, 9) AS value FROM (
            SELECT DISTINCT 'bea:' || table_id AS source, series_code AS series, date, value FROM bea_pce
            UNION ALL SELECT 'bls_cpi', series_id, date, value FROM cpi_data
            UNION ALL SELECT 'bls_ppi', series_id, date, value FROM ppi_data
            UNION ALL SELECT 'fred', series_id, date, value FROM market_data)
        ORDER BY 1, 2, 3, 4""").df()
    return hashlib.sha256(pd.util.hash_pandas_object(rows, index=False).values.tobytes()).hexdigest()[:16]


def build(blob, inputs_id, now):
    through = data_date(now).isoformat()
    measures = []
    for key, s in blob['series'].items():
        meas, month = key.split('|')
        if s['actual'] is not None or not s['ours']:          # already published, or never nowcast
            continue
        m = {'id': f'{meas}_nowcast', 'label': f'{LABELS[meas]} inflation, nowcast', 'value': s['ours'][-1][1], 'unit': 'percent_mom',
             'reference_period': blob['fresh']['pce' if meas.endswith('pce') else 'cpi'], 'target_period': month, 'data_through': through,
             'inputs_id': inputs_id, 'source': 'model', 'provenance': 'as_published'}
        groups = blob['components'].get(month, {}).get('groups')
        if meas == 'pce' and groups:
            m['components'] = {g['group']: g['bp_headline'] for g in groups}          # basis points of the headline monthly change
        measures.append(m)
    measures.sort(key=lambda m: (m['id'], m['target_period']))
    return {'schema': 1, 'tracker': 'inflation_forecast', 'run_time': now.isoformat(timespec='seconds'), 'status': 'ok',
            'code_version': None, 'measures': measures}


def main():
    blob = json.loads(SITE_JSON.read_text())
    now = dt.datetime.now(dt.timezone.utc)
    if dt.datetime.now() - dt.datetime.strptime(blob['built'], '%Y-%m-%d %H:%M') > dt.timedelta(hours=2):          # stage 21 failed: do not restamp an old file
        raise SystemExit(f'nowcast.json was built {blob["built"]}, not in this run: summary not written')
    con = duckdb.connect(str(DB), read_only=True)
    s = build(blob, inputs_fingerprint(con), now)
    if not s['measures']:
        raise SystemExit('no current nowcasts: summary not written')
    OUT.write_text(json.dumps(s, indent=1, allow_nan=False) + '\n')
    print(f'wrote {OUT}: {len(s["measures"])} measures, data through {s["measures"][0]["data_through"]}')


if __name__ == '__main__':
    main()
