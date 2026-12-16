#!/usr/bin/env python3
"""
Daily F&O-stocks turnover tracker: Cash (equity) vs Stock Futures (near-month expiry).

Source : NSE UDiFF bhavcopies (public files on nsearchives.nseindia.com)
Output : data/fo_volumes.csv  (one row per trading day, values in Rs crore)

Logic per trading day
  1. Read the F&O bhavcopy. Stock futures = FinInstrmTp == "STF".
     The F&O stock list for that day = every symbol that has a stock future.
  2. Near-month expiry = earliest STF expiry live that day
     (e.g. 23-Nov-2026 up to and including 23 Nov, then 29-Dec-2026).
  3. Futures turnover = sum of TtlTrfVal of STF contracts of that expiry.
  4. Equity turnover  = sum of TtlTrfVal in the cash bhavcopy (series EQ)
     for the same F&O symbols.
Holidays/weekends (no file on NSE) are skipped and remembered.
"""
import csv
import io
import os
import sys
import time
import zipfile
from datetime import date, datetime, timedelta, timezone

import requests

START_DATE = date.fromisoformat(os.environ.get("START_DATE", "2026-01-20"))
# First futures expiry month to track. Days whose near-month expiry falls
# before this month (i.e. still trading the Jan contract) are skipped, so the
# data starts exactly on the day after the Jan expiry.
FIRST_EXPIRY_MONTH = os.environ.get("FIRST_EXPIRY_MONTH", "2026-02")
DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
OUT_CSV = os.path.join(DATA_DIR, "fo_volumes.csv")
NO_DATA_FILE = os.path.join(DATA_DIR, "no_data_dates.txt")

CM_URL = "https://nsearchives.nseindia.com/content/cm/BhavCopy_NSE_CM_0_0_0_{d}_F_0000.csv.zip"
FO_URL = "https://nsearchives.nseindia.com/content/fo/BhavCopy_NSE_FO_0_0_0_{d}_F_0000.csv.zip"

HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"),
    "Accept": "*/*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.nseindia.com/all-reports",
}

FIELDS = [
    "Date",
    "FnO_Stocks",
    "Equity_Turnover_Cr",
    "Futures_Expiry",
    "Futures_Turnover_Cr",
]

CRORE = 1e7


class NoData(Exception):
    """File not published (holiday / weekend / not yet uploaded)."""


def make_session():
    s = requests.Session()
    s.headers.update(HEADERS)
    try:  # warm-up for cookies; archives usually work without it
        s.get("https://www.nseindia.com", timeout=15)
    except requests.RequestException:
        pass
    return s


def download_rows(session, url):
    last_err = None
    for attempt in range(3):
        try:
            r = session.get(url, timeout=60)
            if r.status_code == 404:
                raise NoData(url)
            r.raise_for_status()
            z = zipfile.ZipFile(io.BytesIO(r.content))
            text = z.read(z.namelist()[0]).decode("utf-8-sig")
            reader = csv.DictReader(io.StringIO(text))
            return [{(k or "").strip(): (v or "").strip() for k, v in row.items()}
                    for row in reader]
        except NoData:
            raise
        except (requests.RequestException, zipfile.BadZipFile) as e:
            last_err = e
            time.sleep(3 * (attempt + 1))
    raise RuntimeError(f"Failed to download {url}: {last_err}")


def parse_date(s):
    s = s.strip()
    for fmt in ("%Y-%m-%d", "%d-%b-%Y", "%d-%m-%Y", "%d/%m/%Y"):
        try:
            return datetime.strptime(s[:11].strip(), fmt).date()
        except ValueError:
            continue
    raise ValueError(f"Unknown date format: {s}")


def num(s):
    try:
        return float(s.replace(",", "")) if s else 0.0
    except ValueError:
        return 0.0


def compute_day(session, d):
    ds = d.strftime("%Y%m%d")
    fo = download_rows(session, FO_URL.format(d=ds))   # NoData -> holiday
    cm = download_rows(session, CM_URL.format(d=ds))

    stf = [r for r in fo if r.get("FinInstrmTp") == "STF"]
    if not stf:
        raise NoData(f"no stock futures in F&O file for {d}")

    symbols = {r["TckrSymb"] for r in stf}
    near_expiry = min(parse_date(r["XpryDt"]) for r in stf)
    if near_expiry.strftime("%Y-%m") < FIRST_EXPIRY_MONTH:
        raise NoData(f"near expiry {near_expiry} is before {FIRST_EXPIRY_MONTH}")

    fut_near = sum(num(r["TtlTrfVal"]) for r in stf
                   if parse_date(r["XpryDt"]) == near_expiry)

    eq = sum(num(r["TtlTrfVal"]) for r in cm
             if r.get("TckrSymb") in symbols and r.get("SctySrs") == "EQ")

    return {
        "Date": d.isoformat(),
        "FnO_Stocks": len(symbols),
        "Equity_Turnover_Cr": round(eq / CRORE, 2),
        "Futures_Expiry": near_expiry.isoformat(),
        "Futures_Turnover_Cr": round(fut_near / CRORE, 2),
    }


def load_existing():
    rows = {}
    if os.path.exists(OUT_CSV):
        with open(OUT_CSV, newline="") as f:
            for r in csv.DictReader(f):
                rows[r["Date"]] = r
    no_data = set()
    if os.path.exists(NO_DATA_FILE):
        with open(NO_DATA_FILE) as f:
            no_data = {line.strip() for line in f if line.strip()}
    return rows, no_data


def save(rows, no_data):
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(OUT_CSV, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        for k in sorted(rows):
            w.writerow({fld: rows[k].get(fld, "") for fld in FIELDS})
    with open(NO_DATA_FILE, "w") as f:
        f.write("\n".join(sorted(no_data)) + ("\n" if no_data else ""))


def main():
    today_ist = datetime.now(timezone(timedelta(hours=5, minutes=30))).date()
    rows, no_data = load_existing()
    session = make_session()
    failed = False

    d = START_DATE
    while d <= today_ist:
        key = d.isoformat()
        if key in rows or key in no_data:
            d += timedelta(days=1)
            continue
        try:
            rows[key] = compute_day(session, d)
            r = rows[key]
            print(f"{key}: EQ {r['Equity_Turnover_Cr']} Cr | "
                  f"FUT({r['Futures_Expiry']}) {r['Futures_Turnover_Cr']} Cr")
        except NoData:
            if d < today_ist:          # today's file may simply not be out yet
                no_data.add(key)
            print(f"{key}: no data (holiday/weekend or not published yet)")
        except Exception as e:          # keep going, report at end
            failed = True
            print(f"{key}: ERROR {e}", file=sys.stderr)
        time.sleep(1)
        d += timedelta(days=1)

    save(rows, no_data)
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
