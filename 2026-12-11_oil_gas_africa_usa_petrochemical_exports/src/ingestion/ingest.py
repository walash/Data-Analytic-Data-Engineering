"""Ingestion stage: fetch oil & petrochemical indicators from the World Bank API.

Fetches the configured indicators (oil rents, fuel exports, electricity from
oil, GDP) for the African producers and the United States, and writes them to
``data/raw/worldbank_oil_indicators.csv`` in long format::

    country_code,country_name,indicator_code,indicator_name,year,value

The curated production/export file (OPEC ASB, IEA, UN Comtrade compilation)
``petrochemical_production_exports.csv`` is validated for presence and schema.
A manifest describing the run is written to ``data/raw/ingestion_manifest.json``.

Usage::

    python src/ingestion/ingest.py            # live fetch
    python src/ingestion/ingest.py --dry-run  # validate config/raw files only
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests
import yaml
from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG = PROJECT_ROOT / "config" / "config.yaml"

PRODUCTION_COLUMNS = [
    "country",
    "region",
    "year",
    "crude_oil_production_kbd",
    "petrochemical_export_value_musd",
    "refinery_capacity_kbd",
    "natural_gas_production_bcm",
]
WB_COLUMNS = [
    "country_code",
    "country_name",
    "indicator_code",
    "indicator_name",
    "year",
    "value",
]

logger = logging.getLogger("ingest")


class TransientAPIError(Exception):
    """Raised for retryable API failures (HTTP 429/5xx, timeouts)."""


def load_config(path: str | os.PathLike | None = None) -> dict[str, Any]:
    """Load the YAML configuration (CONFIG_PATH env var overrides default)."""
    config_path = Path(path or os.environ.get("CONFIG_PATH", DEFAULT_CONFIG))
    if not config_path.is_absolute():
        config_path = PROJECT_ROOT / config_path
    with open(config_path, "r", encoding="utf-8") as fh:
        return yaml.safe_load(fh)


def setup_logging(level: str = "INFO") -> None:
    logging.basicConfig(
        level=getattr(logging, os.environ.get("LOG_LEVEL", level).upper(), logging.INFO),
        format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
    )


def raw_dir(config: dict[str, Any]) -> Path:
    path = PROJECT_ROOT / config["paths"]["raw_dir"]
    path.mkdir(parents=True, exist_ok=True)
    return path


def build_retrying_get(config: dict[str, Any]):
    """Return a GET function wrapped with exponential-backoff retries."""
    pipe = config["pipeline"]
    timeout = pipe.get("request_timeout_seconds", 30)

    @retry(
        reraise=True,
        stop=stop_after_attempt(pipe.get("max_retries", 4)),
        wait=wait_exponential(
            multiplier=1,
            min=pipe.get("backoff_min_seconds", 2),
            max=pipe.get("backoff_max_seconds", 30),
        ),
        retry=retry_if_exception_type(
            (TransientAPIError, requests.ConnectionError, requests.Timeout)
        ),
    )
    def _get(url: str, params: dict[str, Any]) -> Any:
        logger.debug("GET %s params=%s", url, params)
        resp = requests.get(url, params=params, timeout=timeout)
        if resp.status_code == 429 or resp.status_code >= 500:
            raise TransientAPIError(f"HTTP {resp.status_code} from {resp.url}")
        resp.raise_for_status()
        return resp.json()

    return _get


def fetch_indicator(get_fn, config: dict[str, Any], indicator_code: str) -> list[dict[str, Any]]:
    """Fetch one indicator for all configured countries, following pagination."""
    wb = config["worldbank"]
    proj = config["project"]
    countries = ";".join(wb["countries"].keys())
    url = f"{wb['base_url'].rstrip('/')}/country/{countries}/indicator/{indicator_code}"
    params = {
        "format": wb.get("format", "json"),
        "per_page": wb.get("per_page", 1000),
        "date": f"{proj['start_year']}:{proj['end_year']}",
        "page": 1,
    }
    records: list[dict[str, Any]] = []
    while True:
        payload = get_fn(url, params)
        if not isinstance(payload, list) or len(payload) < 2:
            message = payload[0].get("message") if isinstance(payload, list) and payload else payload
            raise ValueError(f"Unexpected World Bank response for {indicator_code}: {message}")
        meta, rows = payload[0], payload[1] or []
        records.extend(rows)
        if params["page"] >= int(meta.get("pages", 1)):
            break
        params["page"] += 1
    return records


def normalise_records(
    records: list[dict[str, Any]], config: dict[str, Any], indicator_code: str
) -> list[dict[str, Any]]:
    """Flatten World Bank JSON rows into the long CSV schema, dropping nulls."""
    wb = config["worldbank"]
    indicator_name = wb["indicators"][indicator_code]
    rows = []
    for rec in records:
        if rec.get("value") is None:
            continue
        code = (rec.get("country") or {}).get("id")
        if code not in wb["countries"]:
            continue
        rows.append(
            {
                "country_code": code,
                "country_name": wb["countries"][code]["name"],
                "indicator_code": indicator_code,
                "indicator_name": indicator_name,
                "year": int(rec["date"]),
                "value": float(rec["value"]),
            }
        )
    return rows


def write_csv(path: Path, rows: list[dict[str, Any]], columns: list[str]) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=columns)
        writer.writeheader()
        writer.writerows(rows)
    tmp.replace(path)


def validate_csv(path: Path, expected_columns: list[str]) -> int:
    """Check a raw CSV exists and has the expected header; return row count."""
    if not path.exists():
        raise FileNotFoundError(f"Required raw file missing: {path}")
    with open(path, newline="", encoding="utf-8") as fh:
        reader = csv.reader(fh)
        header = next(reader, [])
        missing = set(expected_columns) - set(header)
        if missing:
            raise ValueError(f"{path.name} missing columns: {sorted(missing)}")
        return sum(1 for _ in reader)


def ingest_worldbank(config: dict[str, Any], out_dir: Path) -> dict[str, Any]:
    out_path = out_dir / config["raw_files"]["worldbank_indicators"]
    get_fn = build_retrying_get(config)
    all_rows: list[dict[str, Any]] = []
    per_indicator: dict[str, int] = {}
    for code in config["worldbank"]["indicators"]:
        logger.info("Fetching World Bank indicator %s", code)
        rows = normalise_records(fetch_indicator(get_fn, config, code), config, code)
        per_indicator[code] = len(rows)
        logger.info("  -> %d non-null observations", len(rows))
        all_rows.extend(rows)
    if not all_rows:
        raise ValueError("World Bank API returned no observations")
    all_rows.sort(key=lambda r: (r["country_code"], r["indicator_code"], -r["year"]))
    write_csv(out_path, all_rows, WB_COLUMNS)
    logger.info("Wrote %d rows to %s", len(all_rows), out_path)
    return {"file": out_path.name, "rows": len(all_rows), "per_indicator": per_indicator, "status": "fetched"}


def ingest(dry_run: bool = False, config_path: str | None = None) -> dict[str, Any]:
    """Run the ingestion stage and return a manifest dictionary."""
    config = load_config(config_path)
    setup_logging(config["pipeline"].get("log_level", "INFO"))
    out_dir = raw_dir(config)
    files = config["raw_files"]
    manifest: dict[str, Any] = {
        "run_at_utc": datetime.now(timezone.utc).isoformat(),
        "dry_run": dry_run,
        "sources": {},
    }

    wb_path = out_dir / files["worldbank_indicators"]
    if dry_run:
        logger.info("Dry run: validating configuration and existing raw files only")
        logger.info("Would fetch %d indicators for %d countries",
                    len(config["worldbank"]["indicators"]), len(config["worldbank"]["countries"]))
        if wb_path.exists():
            manifest["sources"]["worldbank"] = {
                "file": wb_path.name, "rows": validate_csv(wb_path, WB_COLUMNS), "status": "validated"}
    else:
        try:
            manifest["sources"]["worldbank"] = ingest_worldbank(config, out_dir)
        except (requests.RequestException, TransientAPIError, ValueError) as exc:
            if config["pipeline"].get("fallback_to_existing_raw", True) and wb_path.exists():
                logger.warning("World Bank fetch failed (%s); keeping existing %s", exc, wb_path.name)
                manifest["sources"]["worldbank"] = {
                    "file": wb_path.name, "rows": validate_csv(wb_path, WB_COLUMNS),
                    "status": "fallback_existing", "error": str(exc)}
            else:
                logger.error("World Bank fetch failed and no fallback file exists: %s", exc)
                raise

    prod_path = out_dir / files["production_exports"]
    if prod_path.exists():
        manifest["sources"]["production_exports"] = {
            "file": prod_path.name,
            "rows": validate_csv(prod_path, PRODUCTION_COLUMNS),
            "status": "validated",
            "origin": "Compiled from OPEC ASB, IEA World Energy Statistics, UN Comtrade (HS 27, 29)",
        }
    elif not dry_run:
        raise FileNotFoundError(f"Curated production/export file missing: {prod_path}")
    else:
        logger.warning("Production/export file not found (dry run, continuing): %s", prod_path)

    if not dry_run:
        with open(out_dir / files["ingestion_manifest"], "w", encoding="utf-8") as fh:
            json.dump(manifest, fh, indent=2)
    logger.info("Ingestion complete: %s", json.dumps(manifest["sources"]))
    return manifest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true", help="validate without network calls")
    parser.add_argument("--config", default=None, help="path to config.yaml")
    args = parser.parse_args(argv)
    try:
        ingest(dry_run=args.dry_run, config_path=args.config)
    except Exception as exc:  # noqa: BLE001 - top-level guard for CLI exit code
        logger.exception("Ingestion failed: %s", exc)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
