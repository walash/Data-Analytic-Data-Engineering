"""Ingestion stage of the Africa & USA mental-health pipeline.

Fetches raw observations from two public APIs and writes them as flat CSV
files to ``data/raw/``:

* WHO Global Health Observatory (GHO) OData API
  (https://ghoapi.azureedge.net/api/) - mental-health workforce, facility,
  bed and suicide-rate indicators.
* World Bank Open Data API (https://api.worldbank.org/v2/) - domestic
  general government health expenditure as a share of GDP.

Each HTTP call is wrapped in retry logic with exponential backoff, and every
step is logged. Run ``python src/ingestion/ingest.py --dry-run`` to validate
the configuration and print the request plan without touching the network.
"""

import argparse
import csv
import logging
import os
import sys
from pathlib import Path
from typing import Dict, List, Optional

import requests
import yaml
from retry.api import retry_call

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG = PROJECT_ROOT / "config" / "config.yaml"

WHO_COLUMNS = [
    "country_code", "country_name", "region", "indicator_code",
    "indicator_name", "year", "value", "raw_value", "low", "high", "source",
]
WB_COLUMNS = [
    "country_code", "country_name", "indicator_code", "indicator_name",
    "year", "value", "source",
]

logger = logging.getLogger("ingest")


class IngestionError(RuntimeError):
    """Raised when a data source cannot be fetched after all retries."""


class NonRetryableHTTPError(IngestionError):
    """Raised for client errors (4xx except 408/429) that retrying cannot fix."""


RETRYABLE_STATUS = {408, 429}


def load_config(path: Optional[str] = None) -> dict:
    """Load the YAML configuration file.

    Args:
        path: Optional explicit path; falls back to ``CONFIG_PATH`` env var and
            then to ``config/config.yaml``.

    Returns:
        Parsed configuration dictionary.
    """
    cfg_path = Path(path or os.environ.get("CONFIG_PATH", DEFAULT_CONFIG))
    if not cfg_path.is_absolute():
        cfg_path = PROJECT_ROOT / cfg_path
    with open(cfg_path, "r", encoding="utf-8") as handle:
        return yaml.safe_load(handle)


def setup_logging(level: str = "INFO") -> None:
    """Configure root logging once with a consistent format."""
    logging.basicConfig(
        level=getattr(logging, os.environ.get("LOG_LEVEL", level).upper(), logging.INFO),
        format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
    )


def _get_json(session: requests.Session, url: str, params: Optional[dict],
              timeout: int) -> object:
    """Perform a single GET request and return decoded JSON.

    Raises ``NonRetryableHTTPError`` for permanent client errors and
    ``requests.HTTPError`` for transient ones (5xx, 408, 429) so the retry
    wrapper only repeats requests that can plausibly succeed.
    """
    logger.debug("GET %s params=%s", url, params)
    response = session.get(url, params=params, timeout=timeout)
    if 400 <= response.status_code < 500 and response.status_code not in RETRYABLE_STATUS:
        raise NonRetryableHTTPError(
            f"HTTP {response.status_code} for {response.url}: {response.text[:200]}")
    response.raise_for_status()
    return response.json()


def fetch_json(session: requests.Session, url: str, params: Optional[dict],
               pipeline_cfg: dict) -> object:
    """GET ``url`` with retries and exponential backoff.

    Args:
        session: Shared ``requests`` session.
        url: Fully qualified endpoint.
        params: Query string parameters.
        pipeline_cfg: ``pipeline`` section of the config (timeouts/retries).

    Returns:
        Decoded JSON payload.

    Raises:
        IngestionError: if every attempt fails.
    """
    try:
        return retry_call(
            _get_json,
            fargs=[session, url, params, pipeline_cfg.get("request_timeout_seconds", 30)],
            exceptions=(requests.RequestException, ValueError),
            tries=pipeline_cfg.get("max_retries", 4),
            delay=pipeline_cfg.get("backoff_seconds", 2),
            backoff=2,
            logger=logger,
        )
    except (requests.RequestException, ValueError) as exc:
        raise IngestionError(f"Failed to fetch {url}: {exc}") from exc


def build_who_filter(country_codes: List[str]) -> str:
    """Build an OData ``$filter`` expression restricting GHO rows to countries.

    The compact ``in`` operator is used because the GHO gateway rejects long
    chains of ``or`` clauses with HTTP 400.
    """
    codes = ",".join(f"'{code}'" for code in country_codes)
    return f"SpatialDim in ({codes})"


def parse_who_rows(payload: dict, indicator_code: str, indicator_name: str,
                   countries: Dict[str, list], who_cfg: dict) -> List[dict]:
    """Convert a GHO OData payload into flat records.

    Only headline observations are kept: rows disaggregated by sex or age
    group other than the configured "both sexes"/"all ages" values are
    dropped so that each country-year has a single comparable value.
    """
    keep_sex = set(who_cfg.get("keep_sex_dims", []))
    keep_age = set(who_cfg.get("keep_age_dims", []))
    records = []
    for row in payload.get("value", []):
        code = row.get("SpatialDim")
        if code not in countries or row.get("NumericValue") is None:
            continue
        sex, age = row.get("Dim1"), row.get("Dim2")
        if sex and sex.startswith("SEX_") and sex not in keep_sex:
            continue
        if age and age.startswith("AGEGROUP_") and age not in keep_age:
            continue
        name, region, _sub_region = countries[code]
        records.append({
            "country_code": code,
            "country_name": name,
            "region": region,
            "indicator_code": indicator_code,
            "indicator_name": indicator_name,
            "year": row.get("TimeDim"),
            "value": row.get("NumericValue"),
            "raw_value": row.get("Value"),
            "low": row.get("Low"),
            "high": row.get("High"),
            "source": who_cfg.get("source_label", "WHO Global Health Observatory"),
        })
    return records


def fetch_who(session: requests.Session, cfg: dict) -> List[dict]:
    """Fetch every configured WHO GHO indicator for the configured countries."""
    who_cfg = cfg["data_sources"]["who_gho"]
    countries = cfg["countries"]
    odata_filter = build_who_filter(list(countries))
    records: List[dict] = []
    for code, name in who_cfg["indicators"].items():
        url = who_cfg["base_url"].rstrip("/") + "/" + code
        payload = fetch_json(session, url, {"$filter": odata_filter}, cfg["pipeline"])
        rows = parse_who_rows(payload, code, name, countries, who_cfg)
        logger.info("WHO %-11s -> %4d rows", code, len(rows))
        records.extend(rows)
    return records


def parse_worldbank_rows(payload: list, indicator_code: str, indicator_name: str,
                         source_label: str) -> List[dict]:
    """Convert a World Bank v2 JSON payload (``[meta, data]``) to records."""
    if not isinstance(payload, list) or len(payload) < 2 or payload[1] is None:
        message = payload[0] if isinstance(payload, list) and payload else payload
        logger.warning("World Bank returned no data for %s: %s", indicator_code, message)
        return []
    records = []
    for row in payload[1]:
        if row.get("value") is None:
            continue
        records.append({
            "country_code": row.get("countryiso3code"),
            "country_name": (row.get("country") or {}).get("value"),
            "indicator_code": indicator_code,
            "indicator_name": indicator_name,
            "year": int(row["date"]),
            "value": row["value"],
            "source": source_label,
        })
    return records


def fetch_worldbank(session: requests.Session, cfg: dict) -> List[dict]:
    """Fetch every configured World Bank indicator, following pagination."""
    wb_cfg = cfg["data_sources"]["worldbank"]
    country_path = ";".join(cfg["countries"])
    records: List[dict] = []
    for code, name in wb_cfg["indicators"].items():
        url = f"{wb_cfg['base_url'].rstrip('/')}/country/{country_path}/indicator/{code}"
        page, pages = 1, 1
        while page <= pages:
            params = {
                "format": wb_cfg.get("format", "json"),
                "per_page": wb_cfg.get("per_page", 1000),
                "date": wb_cfg.get("date_range", "2014:2023"),
                "page": page,
            }
            payload = fetch_json(session, url, params, cfg["pipeline"])
            if isinstance(payload, list) and payload and isinstance(payload[0], dict):
                pages = int(payload[0].get("pages", 1) or 1)
            records.extend(parse_worldbank_rows(payload, code, name, wb_cfg["source_label"]))
            page += 1
        logger.info("World Bank %s -> %d rows", code, len(records))
    return records


def write_csv(records: List[dict], columns: List[str], path: Path) -> None:
    """Write records to ``path`` atomically (temp file then rename)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    with open(tmp_path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(records)
    tmp_path.replace(path)
    logger.info("Wrote %d rows -> %s", len(records), path)


def ingest(config_path: Optional[str] = None, dry_run: bool = False,
           output_dir: Optional[str] = None) -> Dict[str, int]:
    """Run the full ingestion stage.

    Args:
        config_path: Optional path to the YAML config.
        dry_run: When True, validate config and log the request plan only.
        output_dir: Override for the raw output directory.

    Returns:
        Mapping of output file name to number of rows written (0 on dry run).
    """
    cfg = load_config(config_path)
    setup_logging(cfg["pipeline"].get("log_level", "INFO"))
    paths = cfg["paths"]
    raw_dir = Path(output_dir) if output_dir else PROJECT_ROOT / paths["raw_dir"]
    who_file = raw_dir / paths["who_raw_file"]
    wb_file = raw_dir / paths["worldbank_raw_file"]

    who_cfg = cfg["data_sources"]["who_gho"]
    wb_cfg = cfg["data_sources"]["worldbank"]
    logger.info("Countries configured: %d", len(cfg["countries"]))
    logger.info("WHO indicators: %s", ", ".join(who_cfg["indicators"]))
    logger.info("World Bank indicators: %s", ", ".join(wb_cfg["indicators"]))

    if dry_run:
        for code in who_cfg["indicators"]:
            logger.info("[dry-run] would GET %s%s", who_cfg["base_url"], code)
        for code in wb_cfg["indicators"]:
            logger.info("[dry-run] would GET %scountry/<%d countries>/indicator/%s",
                        wb_cfg["base_url"], len(cfg["countries"]), code)
        logger.info("[dry-run] outputs: %s, %s", who_file, wb_file)
        return {who_file.name: 0, wb_file.name: 0}

    with requests.Session() as session:
        session.headers.update({"User-Agent": "africa-usa-mental-health-pipeline/1.0"})
        who_rows = fetch_who(session, cfg)
        wb_rows = fetch_worldbank(session, cfg)

    if not who_rows:
        raise IngestionError("WHO GHO returned zero rows - refusing to overwrite raw data")
    if not wb_rows:
        raise IngestionError("World Bank returned zero rows - refusing to overwrite raw data")

    write_csv(who_rows, WHO_COLUMNS, who_file)
    write_csv(wb_rows, WB_COLUMNS, wb_file)
    return {who_file.name: len(who_rows), wb_file.name: len(wb_rows)}


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    """Parse command-line arguments."""
    parser = argparse.ArgumentParser(description="Ingest WHO GHO and World Bank data.")
    parser.add_argument("--config", help="Path to config.yaml")
    parser.add_argument("--dry-run", action="store_true",
                        help="Validate config and print the request plan only")
    parser.add_argument("--output-dir", help="Override raw output directory")
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    """CLI entry point; returns a process exit code."""
    args = parse_args(argv)
    try:
        counts = ingest(args.config, dry_run=args.dry_run, output_dir=args.output_dir)
    except IngestionError as exc:
        logger.error("%s", exc)
        return 1
    logger.info("Ingestion complete: %s", counts)
    return 0


if __name__ == "__main__":
    sys.exit(main())
