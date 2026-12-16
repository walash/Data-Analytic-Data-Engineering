"""Ingestion module for the Africa-USA Diaspora Remittances pipeline.

Fetches two World Bank World Development Indicators for 29 African
countries plus the United States (2010-2023):

* BX.TRF.PWKR.CD.DT    - Personal remittances, received (current US$)
* BX.TRF.PWKR.DT.GD.ZS - Personal remittances, received (% of GDP)

Endpoint pattern:
    https://api.worldbank.org/v2/country/{countries}/indicator/{indicator}
        ?format=json&date=2010:2023&per_page=500

Outputs:
    data/raw/wb_remittances_received.csv
    data/raw/wb_remittances_pct_gdp.csv

Usage:
    python src/ingestion/ingest.py
"""

import csv
import logging
import os
import time
from pathlib import Path

import requests

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("ingest")

PROJECT_ROOT = Path(__file__).resolve().parents[2]
RAW_DIR = PROJECT_ROOT / "data" / "raw"

BASE_URL = "https://api.worldbank.org/v2"
COUNTRIES = [
    "NG", "GH", "KE", "EG", "ET", "ZA", "SN", "CI", "CM", "UG",
    "MZ", "ZM", "ZW", "RW", "ML", "BF", "NE", "TD", "SD", "MG",
    "AO", "CD", "MR", "GM", "SL", "LR", "GN", "TG", "US", "TN",
]
DATE_RANGE = "2010:2023"
PER_PAGE = 500
TIMEOUT_SECONDS = 60
MAX_RETRIES = 3
BACKOFF_FACTOR = 2

INDICATORS = {
    "BX.TRF.PWKR.CD.DT": ("wb_remittances_received.csv",
                          "remittances_received_usd"),
    "BX.TRF.PWKR.DT.GD.ZS": ("wb_remittances_pct_gdp.csv",
                             "remittances_pct_gdp"),
}


def build_url(indicator, countries=None, date_range=DATE_RANGE):
    """Build the World Bank API URL for an indicator and country list."""
    codes = ";".join(countries or COUNTRIES)
    return (f"{BASE_URL}/country/{codes}/indicator/{indicator}"
            f"?format=json&date={date_range}&per_page={PER_PAGE}")


def fetch_with_retry(url, max_retries=MAX_RETRIES, backoff=BACKOFF_FACTOR,
                     timeout=TIMEOUT_SECONDS):
    """GET a URL and return parsed JSON, retrying with exponential backoff.

    Retries on network errors, HTTP 5xx/429 and malformed JSON. Waits
    backoff ** attempt seconds between attempts (2s, 4s, 8s by default).
    Raises RuntimeError after the final failed attempt.
    """
    last_error = None
    for attempt in range(1, max_retries + 1):
        try:
            logger.info("GET %s (attempt %d/%d)", url, attempt, max_retries)
            response = requests.get(url, timeout=timeout)
            if response.status_code == 429 or response.status_code >= 500:
                raise requests.HTTPError(
                    f"Retryable HTTP status {response.status_code}")
            response.raise_for_status()
            return response.json()
        except (requests.RequestException, ValueError) as exc:
            last_error = exc
            logger.warning("Attempt %d failed: %s", attempt, exc)
            if attempt < max_retries:
                wait = backoff ** attempt
                logger.info("Retrying in %d seconds", wait)
                time.sleep(wait)
    raise RuntimeError(
        f"Failed to fetch {url} after {max_retries} attempts: {last_error}")


def fetch_indicator(indicator, countries=None):
    """Fetch every page of an indicator and return a list of record dicts.

    The World Bank API returns [metadata, records]. Records with a null
    value are dropped. Country codes are stored as ISO3 codes.
    """
    records = []
    page, pages = 1, 1
    while page <= pages:
        url = build_url(indicator, countries) + f"&page={page}"
        payload = fetch_with_retry(url)
        if not isinstance(payload, list) or len(payload) < 2:
            message = payload[0].get("message") if isinstance(
                payload, list) and payload else payload
            raise RuntimeError(f"Unexpected API response: {message}")
        meta, rows = payload[0], payload[1] or []
        pages = int(meta.get("pages", 1))
        for row in rows:
            if row.get("value") is None:
                continue
            records.append({
                "country_code": row.get("countryiso3code")
                or row["country"]["id"],
                "country_name": row["country"]["value"],
                "year": int(row["date"]),
                "value": float(row["value"]),
            })
        page += 1
    logger.info("Indicator %s: %d non-null records", indicator, len(records))
    return records


def save_csv(records, path, value_column):
    """Write records to CSV with columns country_code, country_name, year,
    <value_column>. Returns the number of rows written."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["country_code", "country_name", "year",
                         value_column])
        for rec in records:
            writer.writerow([rec["country_code"], rec["country_name"],
                             rec["year"], rec["value"]])
    logger.info("Saved %d rows to %s", len(records), path)
    return len(records)


def ingest(raw_dir=RAW_DIR):
    """Run ingestion for all indicators. Returns {filename: row_count}.

    If the remittances-received fetch fails but a previous CSV exists,
    the existing file is kept so downstream stages can still run.
    """
    raw_dir = Path(raw_dir)
    results = {}
    for indicator, (filename, value_column) in INDICATORS.items():
        target = raw_dir / filename
        try:
            records = fetch_indicator(indicator)
            if not records:
                raise RuntimeError(f"No data returned for {indicator}")
            results[filename] = save_csv(records, target, value_column)
        except RuntimeError as exc:
            if target.exists():
                logger.error("%s - keeping existing file %s", exc, target)
                with open(target, encoding="utf-8") as handle:
                    results[filename] = sum(1 for _ in handle) - 1
            else:
                logger.error("%s - no fallback file available", exc)
                raise
    return results


def main():
    """CLI entry point."""
    summary = ingest()
    for name, count in summary.items():
        logger.info("%s: %d rows", name, count)


if __name__ == "__main__":
    main()
