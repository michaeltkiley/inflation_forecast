#!/usr/bin/env python3
"""Core PCE versions of the Phillips curve specifications, and their average.

The same six specifications as the core CPI models on the dashboard (four Bayesian prior weights, two survey-expectations curves), with
core PCE (FRED PCEPILFE) as the price index. A forecast starts from the published months, adds the monthly nowcasts (nowcast/, docs/data/
nowcast.json) and lets each specification run from there, with unemployment and expected inflation held at their latest readings.

Writes docs/data/core_pce_pc.json (Q4/Q4 for this year and the next two, and the backtest).
Usage: python scripts/09_core_pce.py"""
import datetime as dt
import importlib.util
import json
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd

from lib_index import build_index, q4q4_growth, recursive_forecast

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / 'docs' / 'data' / 'core_pce_pc.json'


def _load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / 'scripts' / f'{name}.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


estimate, expectations, observables = _load('02_estimate'), _load('04_estimate_expectations'), _load('01_build_observables')
LABELS = {'w_0.5': 'Bayesian, weight on prior 0.5', 'w_0.2': 'Bayesian, weight on prior 0.2', 'w_0.05': 'Bayesian, weight on prior 0.05',
          'w_0': 'Bayesian, uninformative prior', 'pure': 'Expectations (pure)', 'hybrid': 'Expectations (hybrid)'}


def build_observables(wide):
    """Monthly regression data with core PCE inflation as `dp`, built the same way as the core CPI file."""
    price = observables.interpolate_interior_gaps(wide['PCEPILFE'])
    ur = observables.interpolate_interior_gaps(wide['UNRATE'])
    obs = pd.DataFrame(index=wide.index)
    obs['dp'] = 1200 * np.log(price / price.shift(1))
    obs['dp_avg12'] = obs['dp'].rolling(12, min_periods=observables.DP_AVG12_MIN_MONTHS).mean().shift(1)
    obs['ur'], obs['ur_lag1'] = ur, ur.shift(1)
    obs = obs.dropna(how='any')
    obs['infl_exp'], obs['infl_exp_lag1'] = wide['MICH'], wide['MICH'].shift(1)
    return obs


def coefficients(obs):
    """{specification: {regressor: coefficient, 'const': ...}} estimated on `obs`, as in stages 02 and 04."""
    split = pd.Timestamp(estimate.PRE_POST_SPLIT)
    pre = estimate.ols(*estimate.design_matrix(obs[obs.index < split]))
    X, y = estimate.design_matrix(obs[obs.index >= split])
    post = {**estimate.ols(X, y), 'X': X, 'y': y}
    out = {}
    for label, loose in estimate.WEIGHTS:
        beta = estimate.posterior(pre, post, loose)['beta']
        out[label] = dict(zip(['const'] + estimate.REGRESSORS, beta))
    sample = obs.loc[expectations.SAMPLE_START:].dropna(subset=['infl_exp_lag1', 'dp_avg12', 'ur_lag1', 'dp'])
    for label, regressors in expectations.SPECS.items():
        fit = expectations.ols(*expectations.design_matrix(sample, regressors))
        out[label] = dict(zip(['const'] + regressors, fit['beta']))
    return out


def paths(obs, nowcasts, years_ahead=2):
    """Price index per specification: published months, nowcast months, then the specification to December of the last year."""
    hist = obs['dp'].copy()
    for month, mom in sorted(nowcasts.items()):
        m = pd.Timestamp(month + '-01')
        if m == hist.index[-1] + pd.DateOffset(months=1):
            hist.loc[m] = 1200 * np.log1p(mom / 100)
    last = hist.index[-1]
    end = obs.index[-1].year + years_ahead
    horizon = (end - last.year) * 12 + 12 - last.month
    ur, exp = float(obs['ur'].iloc[-1]), float(obs['infl_exp'].dropna().iloc[-1])
    out = {}
    for label, beta in coefficients(obs).items():
        exog = {k: v for k, v in (('ur_lag1', ur), ('infl_exp_lag1', exp)) if k in beta}
        out[label] = build_index(pd.concat([hist, recursive_forecast(hist, beta, exog, horizon)]))
    return out, last


def backtest(obs, first=2005):
    """Forecasts made with data through November of the year before (and, for the current year, through May), using today's revised
    data: pseudo out-of-sample. Benchmark: the latest 12-month rate carries on."""
    rows = []
    for label_h, month, offset in (('next year', 11, 1), ('current year, from May data', 5, 0)):
        for year in range(first, obs.index[-1].year + 1):
            origin = pd.Timestamp(year - offset, month, 1)
            target_end = pd.Timestamp(year, 12, 1)
            if target_end > obs.index[-1]:
                continue
            sample = obs.loc[:origin]
            fc, _ = paths(sample, {}, years_ahead=offset)
            actual = q4q4_growth(build_index(obs['dp']), year)
            values = {k: q4q4_growth(v, year) for k, v in fc.items()}
            values['average'] = float(np.mean(list(values.values())))
            level = build_index(sample['dp'])
            values['latest 12-month rate'] = float(100 * (level.iloc[-1] / level.iloc[-13] - 1))
            rows += [{'horizon': label_h, 'year': year, 'model': k, 'error': v - actual} for k, v in values.items()]
    e = pd.DataFrame(rows)
    out = []
    for (horizon, model), g in e.groupby(['horizon', 'model'], sort=False):
        calm = g[~g['year'].isin([2021, 2022])]
        out.append({'horizon': horizon, 'model': model, 'n': len(g), 'bias': float(g['error'].mean()),
                    'rmse': float(np.sqrt((g['error'] ** 2).mean())), 'rmse_ex_2021_22': float(np.sqrt((calm['error'] ** 2).mean()))})
    return out


def main():
    con = duckdb.connect(str(ROOT / 'data' / 'fred.duckdb'), read_only=True)
    wide = observables.load_wide(con)
    con.close()
    obs = build_observables(wide)
    blob = json.loads((ROOT / 'docs' / 'data' / 'nowcast.json').read_text())
    nowcasts = {k.split('|')[1]: s['ours'][-1][1] for k, s in blob['series'].items()
                if k.startswith('core_pce|') and s['actual'] is None and s['ours']}
    nowcasts = {m: v for m, v in nowcasts.items() if pd.Timestamp(m + '-01') > obs.index[-1]}
    fc, through = paths(obs, nowcasts)
    first = obs.index[-1].year
    years = {}
    for year in range(first, first + 3):
        values = {k: round(q4q4_growth(v, year), 3) for k, v in fc.items()}
        years[str(year)] = {'average': round(float(np.mean(list(values.values()))), 3), 'low': min(values.values()),
                            'high': max(values.values()), 'models': values}
    out = {'as_of': dt.date.today().isoformat(), 'published_through': obs.index[-1].strftime('%Y-%m'),
           'nowcast_through': through.strftime('%Y-%m'), 'unemployment_held': float(obs['ur'].iloc[-1]),
           'expected_inflation_held': float(obs['infl_exp'].dropna().iloc[-1]), 'labels': LABELS, 'years': years, 'backtest': backtest(obs)}
    OUT.write_text(json.dumps(out, indent=1, allow_nan=False) + '\n')
    for y, v in years.items():
        print(y, 'average', v['average'], v['models'])
    print(pd.DataFrame(out['backtest']).round(2).to_string(index=False))


if __name__ == '__main__':
    main()
