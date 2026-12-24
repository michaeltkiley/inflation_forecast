#!/usr/bin/env python3
"""Pull raw FRED series for the Bayesian Phillips curve into data/fred.duckdb.

Uses FRED's keyed API when FRED_API_KEY is set, else (or if the API fails)
the public fredgraph.csv endpoint; latest revised vintage only -- matching
../output_gap's choice.

CPILFESL: CPI for All Urban Consumers, Less Food and Energy (core CPI),
  SA, monthly index -- the same measure the original paper's own code
  computed dp from (dp = 1200 * log-difference of the core CPI index).
UNRATE: Civilian Unemployment Rate, SA, monthly -- the same measure the
  original paper's own code used.
MICH: University of Michigan Survey of Consumers, median expected price
  change over the next 12 months. Monthly, 1978-present. Used by the
  expectations-augmented Phillips curve (04_estimate_expectations.py),
  not the Bayesian persistence model above.
JCXFEMD: FOMC Summary of Economic Projections, median core PCE inflation
  projection by target year (Q4/Q4) -- one row per upcoming calendar
  year, refreshed after each of the 4 annual SEP releases. Dashboard-only
  (08_build_dashboard.py); note this is *core PCE*, not core CPI like
  every other series/model in this pipeline -- shown with its own label,
  never silently overlaid as if directly comparable.
"""
import argparse
import csv
import io
import os
import sys
from pathlib import Path

import duckdb
import requests

REPO_ROOT = Path(__file__).resolve().parent.parent
DB_PATH = REPO_ROOT / "data" / "fred.duckdb"

FRED_SERIES = {
    "CPILFESL": "core_cpi_index",
    "PCEPILFE": "core_pce_index",
    "UNRATE": "unemployment_rate",
    "MICH": "mich_infl_exp_1yr",
    "JCXFEMD": "sep_median_core_pce",
}

FRED_CSV_URL = "https://fred.stlouisfed.org/graph/fredgraph.csv?id={series_id}"
FRED_API_URL = "https://api.stlouisfed.org/fred/series/observations"


def fetch_series_api(series_id: str, key: str) -> list[tuple[str, float]]:
    resp = requests.get(FRED_API_URL, timeout=60, params=dict(
        series_id=series_id, api_key=key, file_type="json"))
    resp.raise_for_status()
    return [(o["date"], float(o["value"])) for o in resp.json()["observations"]
            if o["value"] not in (".", "")]


def fetch_series(series_id: str) -> list[tuple[str, float]]:
    key = os.environ.get("FRED_API_KEY", "").strip()
    if key:
        try:
            return fetch_series_api(series_id, key)
        except Exception as e:  # message without the URL, which holds the key
            code = getattr(getattr(e, "response", None), "status_code", None)
            print(f"FRED API failed for {series_id} ({code or type(e).__name__}); "
                  "trying fredgraph.csv", file=sys.stderr)
    resp = requests.get(FRED_CSV_URL.format(series_id=series_id), timeout=30,
                        headers={"User-Agent": "Mozilla/5.0"})
    resp.raise_for_status()
    reader = csv.reader(io.StringIO(resp.text))
    header = next(reader)
    if len(header) != 2 or header[1] != series_id:
        raise ValueError(f"unexpected response for {series_id}: {resp.text[:200]!r}")
    rows = []
    for row in reader:
        if len(row) != 2:
            continue
        date, value = row
        if value in (".", ""):
            continue
        rows.append((date, float(value)))
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--force", action="store_true", help="refetch even if already updated today"
    )
    args = parser.parse_args()

    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect(str(DB_PATH))
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS fred_raw (
            series_id VARCHAR,
            obs_date DATE,
            value DOUBLE,
            fetched_at TIMESTAMP DEFAULT current_timestamp,
            PRIMARY KEY (series_id, obs_date)
        )
        """
    )

    already_today = {
        r[0]
        for r in con.execute(
            "SELECT DISTINCT series_id FROM fred_raw WHERE fetched_at::DATE = current_date"
        ).fetchall()
    }

    for series_id, name in FRED_SERIES.items():
        if series_id in already_today and not args.force:
            print(f"skip  {series_id:12s} ({name}) -- already fetched today")
            continue
        try:
            rows = fetch_series(series_id)
        except Exception as e:
            print(f"FAIL  {series_id:12s} ({name}): {e}", file=sys.stderr)
            continue
        con.executemany(
            """
            INSERT INTO fred_raw (series_id, obs_date, value)
            VALUES (?, ?, ?)
            ON CONFLICT (series_id, obs_date) DO UPDATE SET
                value = excluded.value, fetched_at = now()
            """,
            [(series_id, d, v) for d, v in rows],
        )
        print(f"OK    {series_id:12s} ({name}): {len(rows)} obs, "
              f"{rows[0][0]}..{rows[-1][0]}")

    con.close()


if __name__ == "__main__":
    main()
