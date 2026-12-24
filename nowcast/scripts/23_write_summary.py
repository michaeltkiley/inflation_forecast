#!/usr/bin/env python3
"""Write docs/data/summary.json, the small machine-readable record of the day's headline nowcasts that the website collects across trackers.

Reads docs/data/nowcast.json (built by stage 21) and, for the input fingerprint, the working database; estimates nothing. Past values are kept by git history of the file.

Besides the monthly nowcasts, the file carries what readers actually monitor: the 12-month rate (latest published, and implied for each nowcast month) and, for PCE
once the fourth quarter is covered by published months and nowcasts, the Q4/Q4 rate that the SEP projects. These chain the monthly nowcast onto the published index.
PCE rates are on the published basis. The headline 12-month CPI is not seasonally adjusted while the nowcast is, so the CPI 12-month nowcast is the latest official
rate plus the change in the seasonally adjusted 12-month rate (it assumes the small gap between the two stays where it was).

Per measure: value is the month-over-month percent change for the monthly nowcasts (unit percent_mom), otherwise the 12-month or Q4/Q4 percent change; reference_period the last month the statistic itself is published for; target_period the month nowcast;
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


# price index behind each measure: (query, series used to chain nowcasts, series of the official 12-month rate)
PCE_SQL = "SELECT DISTINCT date, value FROM bea_pce WHERE table_id = 'U20404' AND series_code = ? ORDER BY date"
CPI_SQL = 'SELECT DISTINCT date, value FROM cpi_data WHERE series_id = ? ORDER BY date'
INDEXES = {'core_pce': (PCE_SQL, 'DPCCRG', 'DPCCRG'), 'pce': (PCE_SQL, 'DPCERG', 'DPCERG'),
           'core_cpi': (CPI_SQL, 'CUSR0000SA0L1E', 'CUUR0000SA0L1E'), 'cpi': (CPI_SQL, 'CUSR0000SA0', 'CUUR0000SA0')}


def load_index(con, sql, series):
    d = con.execute(sql, [series]).df()
    return pd.Series(d.value.to_numpy(float), index=pd.PeriodIndex(pd.to_datetime(d.date), freq='M'))


def extend(published, nowcasts):
    """Published index followed by the nowcast months {'YYYY-MM': percent m/m}; stops at the first gap."""
    x = published.copy()
    for month, mom in sorted(nowcasts.items()):
        m = pd.Period(month, freq='M')
        if m - 1 not in x.index:
            break
        x[m] = x[m - 1] * (1 + mom / 100)
    return x


def rate12(x, m):
    return float(100 * (x[m] / x[m - 12] - 1)) if m in x.index and m - 12 in x.index else None


def q4q4(x, year):
    now, base = ([pd.Period(f'{y}-{q}', freq='M') for q in (10, 11, 12)] for y in (year, year - 1))
    if not all(m in x.index for m in now + base):
        return None
    return float(100 * (x[now].mean() / x[base].mean() - 1))


def longer_rates(blob, indexes, through, inputs_id):
    """12-month and Q4/Q4 measures. indexes: {measure: (chaining index, official index)}."""
    out = []
    for meas, (chain, official) in indexes.items():
        nowcasts = {k.split('|')[1]: s['ours'][-1][1] for k, s in blob['series'].items()
                    if k.split('|')[0] == meas and s['actual'] is None and s['ours']}
        last = chain.index[-1]
        x = extend(chain, {m: v for m, v in nowcasts.items() if pd.Period(m, freq='M') > last})
        label = LABELS[meas] + ' inflation'

        def add(id, text, value, unit, target, source):
            if value is not None:
                out.append({'id': f'{meas}_{id}', 'label': f'{label}, {text}', 'value': value, 'unit': unit, 'reference_period': str(last),
                            'target_period': target, 'data_through': through, 'inputs_id': inputs_id, 'source': source, 'provenance': 'as_published'})
        add('12m', '12-month, published', rate12(official, official.index[-1]), 'percent_12m', str(official.index[-1]), 'official')
        if meas.endswith('pce'):                       # the last year whose fourth quarter is fully published
            done = official.index[-1].year - (0 if official.index[-1].month == 12 else 1)
            add('q4q4', 'Q4/Q4, published', q4q4(official, done), 'percent_q4q4', f'{done}Q4', 'official')
        prior = rate12(official, official.index[-1] - 1)
        if prior is not None and out and out[-1]['id'] == f'{meas}_12m':
            out[-1]['previous'] = {'value': prior, 'period': str(official.index[-1] - 1)}
        for m in x.index[x.index > last]:
            value = rate12(x, m)
            if value is not None:                  # zero adjustment for PCE, where the chaining and official indexes are the same
                value += rate12(official, official.index[-1]) - rate12(chain, last)
            add('12m_nowcast', '12-month, nowcast', value, 'percent_12m', str(m), 'model')
        if meas.endswith('pce') and x.index[-1] > last:
            for year in {last.year, x.index[-1].year}:
                if pd.Period(f'{year}-12', freq='M') > last:
                    add('q4q4_nowcast', 'Q4/Q4, nowcast', q4q4(x, year), 'percent_q4q4', f'{year}Q4', 'model')
    return out


def build(blob, inputs_id, now, indexes=None):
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
    measures += longer_rates(blob, indexes or {}, through, inputs_id)
    measures.sort(key=lambda m: (m['id'], m['target_period']))
    return {'schema': 1, 'tracker': 'inflation_forecast', 'run_time': now.isoformat(timespec='seconds'), 'status': 'ok',
            'code_version': None, 'measures': measures}


def main():
    blob = json.loads(SITE_JSON.read_text())
    now = dt.datetime.now(dt.timezone.utc)
    if dt.datetime.now() - dt.datetime.strptime(blob['built'], '%Y-%m-%d %H:%M') > dt.timedelta(hours=2):          # stage 21 failed: do not restamp an old file
        raise SystemExit(f'nowcast.json was built {blob["built"]}, not in this run: summary not written')
    con = duckdb.connect(str(DB), read_only=True)
    indexes = {k: (load_index(con, sql, chain), load_index(con, sql, official)) for k, (sql, chain, official) in INDEXES.items()}
    s = build(blob, inputs_fingerprint(con), now, indexes)
    if not s['measures']:
        raise SystemExit('no current nowcasts: summary not written')
    OUT.write_text(json.dumps(s, indent=1, allow_nan=False) + '\n')
    print(f'wrote {OUT}: {len(s["measures"])} measures, data through {s["measures"][0]["data_through"]}')


if __name__ == '__main__':
    main()
