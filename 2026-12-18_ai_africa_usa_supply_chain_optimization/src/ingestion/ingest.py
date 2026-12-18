"""Ingestion stage for the Africa-USA supply chain optimization pipeline.

Fetches four World Bank Open Data indicators for six African economies
(South Africa, Nigeria, Kenya, Ghana, Ethiopia, Egypt) and the United States:

* ``NE.EXP.GNFS.ZS`` - Exports of goods and services (% of GDP)
* ``NE.IMP.GNFS.ZS`` - Imports of goods and services (% of GDP)
* ``NY.GDP.MKTP.CD`` - GDP (current US$)
* ``LP.LPI.OVRL.XQ`` - Logistics Performance Index, overall score (1-5)

Each indicator is written to ``data/raw/<indicator>.csv`` in a long format
(``country_code, country_name, indicator_id, indicator_name, year, value``).
A convenience ``trade_summary.csv`` combining exports, imports and trade
openness (exports + imports, % of GDP) is also produced.

HTTP calls are retried up to ``pipeline.retry_count`` times with exponential
backoff. Use ``--dry-run`` to validate configuration and print the request
plan without touching the network or the filesystem (used by CI).

Usage::

    python src/ingestion/ingest.py
    python src/ingestion/ingest.py --dry-run
    python src/ingestion/ingest.py --output-dir /tmp/raw
"""

from __future__ import annotations

import argparse
import csv
import logging
import os
import sys
import time
from pathlib import Path
from typing import Any

import requests
import yaml

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG = PROJECT_ROOT / "config" / "config.yaml"

logger = logging.getLogger("ingest")


def load_config(config_path: str | Path | None = None) -> dict[str, Any]:
    """Load the YAML project configuration.

    Args:
        config_path: Optional explicit path. Falls back to the ``CONFIG_PATH``
            environment variable, then to ``config/config.yaml``.

    Returns:
        The parsed configuration dictionary.
    """
    path = Path(config_path or os.environ.get("CONFIG_PATH", DEFAULT_CONFIG))
    if not path.is_absolute():
        path = PROJECT_ROOT / path
    with open(path, "r", encoding="utf-8") as handle:
        return yaml.safe_load(handle)


def configure_logging(level: str = "INFO") -> None:
    """Configure root logging with a consistent format.

    Args:
        level: Logging level name, overridable via ``LOG_LEVEL``.
    """
    logging.basicConfig(
        level=getattr(logging, os.environ.get("LOG_LEVEL", level).upper(), logging.INFO),
        format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
    )


def build_url(base_url: str, countries: list[str], indicator_id: str) -> str:
    """Build the World Bank API URL for a set of countries and one indicator.

    Args:
        base_url: API root, e.g. ``https://api.worldbank.org/v2``.
        countries: ISO-2 country codes.
        indicator_id: World Bank indicator code.

    Returns:
        Fully-qualified endpoint URL (query parameters supplied separately).
    """
    return f"{base_url.rstrip('/')}/country/{';'.join(countries)}/indicator/{indicator_id}"


def fetch_with_retry(
    url: str,
    params: dict[str, Any],
    retries: int = 3,
    base_delay: float = 2.0,
    timeout: int = 30,
) -> Any:
    """GET a JSON payload, retrying with exponential backoff on failure.

    Args:
        url: Endpoint URL.
        params: Query string parameters.
        retries: Maximum number of attempts.
        base_delay: Initial delay in seconds; doubles after each failure.
        timeout: Per-request timeout in seconds.

    Returns:
        The decoded JSON body.

    Raises:
        RuntimeError: If every attempt fails.
    """
    last_error: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            response = requests.get(url, params=params, timeout=timeout)
            response.raise_for_status()
            return response.json()
        except (requests.RequestException, ValueError) as exc:
            last_error = exc
            if attempt < retries:
                delay = base_delay * (2 ** (attempt - 1))
                logger.warning(
                    "Attempt %d/%d failed for %s (%s); retrying in %.1fs",
                    attempt, retries, url, exc, delay,
                )
                time.sleep(delay)
            else:
                logger.error("Attempt %d/%d failed for %s (%s)", attempt, retries, url, exc)
    raise RuntimeError(f"Failed to fetch {url} after {retries} attempts: {last_error}")


def fetch_indicator(
    base_url: str,
    countries: list[str],
    indicator_id: str,
    start_year: int,
    end_year: int,
    per_page: int = 1000,
    retries: int = 3,
    base_delay: float = 2.0,
    timeout: int = 30,
) -> list[dict[str, Any]]:
    """Fetch every page of an indicator series from the World Bank API.

    Args:
        base_url: API root URL.
        countries: ISO-2 country codes.
        indicator_id: World Bank indicator code.
        start_year: First year (inclusive).
        end_year: Last year (inclusive).
        per_page: Page size requested from the API.
        retries: Retry attempts per page.
        base_delay: Initial backoff delay in seconds.
        timeout: Request timeout in seconds.

    Returns:
        A list of raw observation dictionaries as returned by the API.

    Raises:
        RuntimeError: If the API returns an error message instead of data.
    """
    url = build_url(base_url, countries, indicator_id)
    page, pages, records = 1, 1, []
    while page <= pages:
        params = {
            "format": "json",
            "date": f"{start_year}:{end_year}",
            "per_page": per_page,
            "page": page,
        }
        payload = fetch_with_retry(url, params, retries, base_delay, timeout)
        if not isinstance(payload, list) or len(payload) < 2:
            raise RuntimeError(f"Unexpected API response for {indicator_id}: {payload}")
        meta, data = payload[0], payload[1] or []
        pages = int(meta.get("pages", 1))
        records.extend(data)
        logger.info("%s page %d/%d -> %d records", indicator_id, page, pages, len(data))
        page += 1
    return records


def records_to_rows(records: list[dict[str, Any]], value_column: str) -> list[dict[str, Any]]:
    """Flatten World Bank observations into tabular rows.

    Args:
        records: Raw API observations.
        value_column: Name for the value column (e.g. ``gdp_usd``).

    Returns:
        Rows sorted by country code then descending year.
    """
    rows = [
        {
            "country_code": rec.get("countryiso3code") or rec["country"]["id"],
            "country_name": rec["country"]["value"],
            "indicator_id": rec["indicator"]["id"],
            "indicator_name": rec["indicator"]["value"],
            "year": int(rec["date"]),
            value_column: rec.get("value"),
        }
        for rec in records
    ]
    rows.sort(key=lambda r: (r["country_code"], -r["year"]))
    return rows


def write_csv(rows: list[dict[str, Any]], path: Path) -> None:
    """Write rows to CSV, rendering ``None`` as an empty cell.

    Args:
        rows: Row dictionaries sharing identical keys.
        path: Destination file path.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    if not rows:
        logger.warning("No rows to write for %s", path.name)
        return
    with open(path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows({k: ("" if v is None else v) for k, v in row.items()} for row in rows)
    logger.info("Wrote %d rows -> %s", len(rows), path)


def build_trade_summary(
    exports: list[dict[str, Any]], imports: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Combine export and import shares into a trade summary table.

    Trade openness is defined as exports + imports (% of GDP) and is left
    empty when either component is missing.

    Args:
        exports: Rows with an ``exports_pct_gdp`` column.
        imports: Rows with an ``imports_pct_gdp`` column.

    Returns:
        Rows sorted by country code and ascending year.
    """
    imp_lookup = {(r["country_code"], r["year"]): r["imports_pct_gdp"] for r in imports}
    summary = []
    for row in exports:
        exp_val = row["exports_pct_gdp"]
        imp_val = imp_lookup.get((row["country_code"], row["year"]))
        openness = exp_val + imp_val if exp_val is not None and imp_val is not None else None
        summary.append(
            {
                "country_code": row["country_code"],
                "country_name": row["country_name"],
                "year": row["year"],
                "exports_pct_gdp": exp_val,
                "imports_pct_gdp": imp_val,
                "trade_openness": openness,
            }
        )
    summary.sort(key=lambda r: (r["country_code"], r["year"]))
    return summary


def ingest(
    config: dict[str, Any] | None = None,
    output_dir: str | Path | None = None,
    dry_run: bool = False,
) -> dict[str, int]:
    """Run the full ingestion stage.

    Args:
        config: Parsed configuration; loaded from disk when omitted.
        output_dir: Override for the raw data directory.
        dry_run: When ``True``, log the request plan and exit without I/O.

    Returns:
        Mapping of output file name to number of rows written (0 in dry-run).

    Raises:
        RuntimeError: If any indicator could not be fetched.
    """
    config = config or load_config()
    api = config["api"]
    pipeline = config["pipeline"]
    countries = [c["iso2"] for c in api["countries"]]
    raw_dir = Path(output_dir) if output_dir else PROJECT_ROOT / config["paths"]["raw_data_dir"]
    results: dict[str, int] = {}
    collected: dict[str, list[dict[str, Any]]] = {}
    failures: list[str] = []

    for indicator in api["indicators"]:
        is_lpi = indicator["id"] == "LP.LPI.OVRL.XQ"
        years = api["lpi_years"] if is_lpi else api["years"]
        url = build_url(api["world_bank_base_url"], countries, indicator["id"])
        if dry_run:
            logger.info(
                "[dry-run] GET %s?format=json&date=%s:%s -> %s",
                url, years["start"], years["end"], raw_dir / indicator["output_file"],
            )
            results[indicator["output_file"]] = 0
            continue
        try:
            records = fetch_indicator(
                api["world_bank_base_url"], countries, indicator["id"],
                years["start"], years["end"], api.get("per_page", 1000),
                pipeline["retry_count"], pipeline["retry_delay_seconds"],
                api.get("request_timeout_seconds", 30),
            )
        except RuntimeError as exc:
            logger.error("Indicator %s failed: %s", indicator["id"], exc)
            failures.append(indicator["id"])
            continue
        rows = records_to_rows(records, indicator["name"])
        write_csv(rows, raw_dir / indicator["output_file"])
        collected[indicator["name"]] = rows
        results[indicator["output_file"]] = len(rows)

    summary_file = config["paths"]["trade_summary_file"]
    if dry_run:
        logger.info("[dry-run] would derive %s from exports and imports", raw_dir / summary_file)
        results[summary_file] = 0
    elif "exports_pct_gdp" in collected and "imports_pct_gdp" in collected:
        summary = build_trade_summary(collected["exports_pct_gdp"], collected["imports_pct_gdp"])
        write_csv(summary, raw_dir / summary_file)
        results[summary_file] = len(summary)

    if failures:
        raise RuntimeError(f"Ingestion failed for indicators: {', '.join(failures)}")
    logger.info("Ingestion complete: %s", results)
    return results


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse command-line arguments.

    Args:
        argv: Argument list (defaults to ``sys.argv[1:]``).

    Returns:
        Parsed arguments namespace.
    """
    parser = argparse.ArgumentParser(description="Ingest World Bank supply chain indicators.")
    parser.add_argument("--dry-run", action="store_true", help="Print plan without network I/O.")
    parser.add_argument("--config", default=None, help="Path to config.yaml.")
    parser.add_argument("--output-dir", default=None, help="Override raw data directory.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """CLI entry point.

    Args:
        argv: Optional argument list.

    Returns:
        Process exit code (0 on success, 1 on failure).
    """
    args = parse_args(argv)
    config = load_config(args.config)
    configure_logging(config["pipeline"].get("log_level", "INFO"))
    try:
        ingest(config, output_dir=args.output_dir, dry_run=args.dry_run)
    except Exception as exc:  # noqa: BLE001 - surface any failure as exit code
        logger.exception("Ingestion aborted: %s", exc)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
