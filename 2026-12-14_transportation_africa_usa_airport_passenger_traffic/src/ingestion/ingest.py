"""Ingestion stage of the Africa-USA aviation connectivity pipeline.

Downloads public source data and writes it, unmodified or lightly filtered,
to ``data/raw/``:

* OurAirports ``airports.csv`` (full global file) -> ``airports_raw.csv``
  plus a filtered copy of large/medium airports in Africa and the USA
  -> ``airports_filtered.csv``.
* World Bank indicator ``IS.AIR.PSGR`` (air passengers carried) for the
  configured countries -> ``wb_air_passengers2.json`` (raw API payload) and
  ``wb_air_passengers.csv`` (flattened).
* World Bank indicator ``IS.AIR.GOOD.MT.K1`` (air freight, million ton-km)
  -> ``wb_air_freight.json``.

Network calls use ``tenacity`` exponential back-off so transient HTTP
failures (timeouts, 429, 5xx) do not break scheduled runs.

Usage::

    python src/ingestion/ingest.py              # download everything
    python src/ingestion/ingest.py --dry-run    # print planned requests only
"""

from __future__ import annotations

import argparse
import io
import json
import logging
import os
import sys
from pathlib import Path
from typing import Any, Dict, List

import pandas as pd
import requests
import yaml
from tenacity import (
    before_sleep_log,
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG = PROJECT_ROOT / "config" / "config.yaml"

logger = logging.getLogger("ingestion")


class RetryableHTTPError(Exception):
    """Raised for HTTP status codes that are worth retrying (429 / 5xx)."""


def load_config(path: Path | str | None = None) -> Dict[str, Any]:
    """Load the YAML configuration file.

    Args:
        path: Optional path to the config file. Falls back to the
            ``CONFIG_PATH`` environment variable and then to
            ``config/config.yaml`` in the project root.

    Returns:
        Parsed configuration dictionary.
    """
    cfg_path = Path(path or os.getenv("CONFIG_PATH") or DEFAULT_CONFIG)
    if not cfg_path.is_absolute():
        cfg_path = PROJECT_ROOT / cfg_path
    with open(cfg_path, "r", encoding="utf-8") as handle:
        return yaml.safe_load(handle)


def setup_logging(config: Dict[str, Any]) -> None:
    """Configure root logging from the ``logging`` config section.

    The ``LOG_LEVEL`` environment variable overrides the configured level.
    """
    log_cfg = config.get("logging", {})
    level = os.getenv("LOG_LEVEL", log_cfg.get("level", "INFO")).upper()
    logging.basicConfig(
        level=getattr(logging, level, logging.INFO),
        format=log_cfg.get("format", "%(asctime)s %(levelname)s %(message)s"),
    )


def raw_dir(config: Dict[str, Any]) -> Path:
    """Return (and create) the absolute raw-data directory."""
    path = PROJECT_ROOT / config["paths"]["raw_data_dir"]
    path.mkdir(parents=True, exist_ok=True)
    return path


@retry(
    retry=retry_if_exception_type(
        (requests.ConnectionError, requests.Timeout, RetryableHTTPError)
    ),
    wait=wait_exponential(multiplier=2, min=2, max=60),
    stop=stop_after_attempt(5),
    before_sleep=before_sleep_log(logger, logging.WARNING),
    reraise=True,
)
def http_get(url: str, params: Dict[str, Any] | None = None,
             timeout: int = 60) -> requests.Response:
    """Perform a GET request with retry on transient failures.

    Args:
        url: Target URL.
        params: Optional query-string parameters.
        timeout: Request timeout in seconds.

    Returns:
        The successful ``requests.Response``.

    Raises:
        RetryableHTTPError: After retries are exhausted for 429/5xx codes.
        requests.HTTPError: For non-retryable 4xx responses.
    """
    logger.debug("GET %s params=%s", url, params)
    response = requests.get(
        url,
        params=params,
        timeout=timeout,
        headers={"User-Agent": "aviation-analytics-pipeline/1.0"},
    )
    if response.status_code == 429 or response.status_code >= 500:
        raise RetryableHTTPError(f"{response.status_code} for {url}")
    response.raise_for_status()
    return response


def fetch_ourairports(config: Dict[str, Any], out_dir: Path) -> pd.DataFrame:
    """Download the OurAirports master file and save raw + filtered copies.

    The filtered copy keeps only the configured airport types located in
    Africa (``continent == 'AF'``) or the United States (``iso_country ==
    'US'``).

    Returns:
        The filtered airports DataFrame.
    """
    api = config["api"]
    url = f"{api['ourairports_base_url']}/{api['ourairports_airports_file']}"
    logger.info("Downloading OurAirports data from %s", url)
    response = http_get(url, timeout=api.get("request_timeout_seconds", 60))
    (out_dir / "airports_raw.csv").write_bytes(response.content)

    # keep_default_na=False stops the continent code "NA" (North America)
    # from being parsed as a missing value.
    airports = pd.read_csv(io.BytesIO(response.content),
                           keep_default_na=False, na_values=[""],
                           low_memory=False)
    types = config["pipeline"]["airport_types"]
    mask = airports["type"].isin(types) & (
        (airports["continent"] == "AF") | (airports["iso_country"] == "US")
    )
    filtered = airports.loc[mask].copy()
    filtered.to_csv(out_dir / "airports_filtered.csv", index=False)
    logger.info("Saved %d raw and %d filtered airports",
                len(airports), len(filtered))
    return filtered


def fetch_worldbank_indicator(config: Dict[str, Any],
                              indicator: str) -> List[Any]:
    """Fetch a World Bank indicator for the configured countries and years.

    Handles API pagination and returns a payload shaped like the native
    API response: ``[metadata, records]``.
    """
    api = config["api"]
    pipe = config["pipeline"]
    countries = ";".join(pipe["countries"])
    url = f"{api['worldbank_base_url']}/country/{countries}/indicator/{indicator}"
    params = {
        "format": "json",
        "date": f"{pipe['years']['start']}:{pipe['years']['end']}",
        "per_page": api.get("per_page", 200),
        "page": 1,
    }
    records: List[Dict[str, Any]] = []
    metadata: Dict[str, Any] = {}
    while True:
        logger.info("World Bank %s page %d", indicator, params["page"])
        payload = http_get(url, params=params,
                           timeout=api.get("request_timeout_seconds", 60)).json()
        if not isinstance(payload, list) or len(payload) < 2:
            raise ValueError(f"Unexpected World Bank response: {payload}")
        metadata = payload[0]
        records.extend(payload[1] or [])
        if params["page"] >= int(metadata.get("pages", 1)):
            break
        params["page"] += 1
    logger.info("Fetched %d records for %s", len(records), indicator)
    return [metadata, records]


def flatten_passengers(payload: List[Any]) -> pd.DataFrame:
    """Flatten a World Bank passenger payload into a tidy DataFrame.

    Output columns: country_code, country_name, year, passengers_carried,
    indicator. Rows with null values are dropped.
    """
    rows = [
        {
            "country_code": rec["country"]["id"],
            "country_name": rec["country"]["value"],
            "year": int(rec["date"]),
            "passengers_carried": int(round(rec["value"])),
            "indicator": rec["indicator"]["id"],
        }
        for rec in payload[1]
        if rec.get("value") is not None
    ]
    return pd.DataFrame(rows)


def save_json(payload: Any, path: Path) -> None:
    """Write a JSON payload to disk with UTF-8 encoding."""
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2)
    logger.info("Wrote %s", path)


def ingest(config: Dict[str, Any], dry_run: bool = False) -> Dict[str, str]:
    """Run the complete ingestion stage.

    Args:
        config: Parsed configuration.
        dry_run: When True, only log the planned requests.

    Returns:
        Mapping of dataset name to the file path written.
    """
    out_dir = raw_dir(config)
    indicators = config["api"]["worldbank_indicators"]
    if dry_run:
        logger.info("[dry-run] OurAirports: %s/%s",
                    config["api"]["ourairports_base_url"],
                    config["api"]["ourairports_airports_file"])
        for name, code in indicators.items():
            logger.info("[dry-run] World Bank %s indicator %s for %s",
                        name, code, config["pipeline"]["countries"])
        return {}

    outputs: Dict[str, str] = {}
    fetch_ourairports(config, out_dir)
    outputs["airports"] = str(out_dir / "airports_filtered.csv")

    passengers = fetch_worldbank_indicator(config, indicators["passengers"])
    save_json(passengers, out_dir / "wb_air_passengers2.json")
    flat = flatten_passengers(passengers)
    flat.to_csv(out_dir / "wb_air_passengers.csv", index=False)
    outputs["passengers"] = str(out_dir / "wb_air_passengers.csv")

    freight = fetch_worldbank_indicator(config, indicators["freight"])
    save_json(freight, out_dir / "wb_air_freight.json")
    outputs["freight"] = str(out_dir / "wb_air_freight.json")
    logger.info("Ingestion complete: %s", outputs)
    return outputs


def main(argv: List[str] | None = None) -> int:
    """CLI entry point. Returns a process exit code."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config", default=None, help="Path to config.yaml")
    parser.add_argument("--dry-run", action="store_true",
                        help="Log planned requests without downloading")
    args = parser.parse_args(argv)
    config = load_config(args.config)
    setup_logging(config)
    try:
        ingest(config, dry_run=args.dry_run)
    except (requests.RequestException, RetryableHTTPError, ValueError) as exc:
        logger.error("Ingestion failed: %s", exc)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
