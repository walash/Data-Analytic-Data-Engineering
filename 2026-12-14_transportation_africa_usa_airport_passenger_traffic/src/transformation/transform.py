"""Transformation stage of the Africa-USA aviation connectivity pipeline.

Reads raw files from ``data/raw/`` and writes analysis-ready CSVs to
``data/processed/``:

* ``airports_clean.csv``      - deduplicated large/medium airports with a
  ``region`` column (Africa / USA) and typed coordinates.
* ``passenger_traffic.csv``   - World Bank passengers carried per country
  and year with year-over-year growth and a 2019-indexed recovery ratio.
* ``freight_traffic.csv``     - World Bank air freight (million ton-km)
  per country and year with year-over-year growth.
* ``country_connectivity.csv`` - airport counts per country joined to the
  latest passenger volume, giving passengers-per-airport.

Usage::

    python src/transformation/transform.py
"""

from __future__ import annotations

import json
import logging
import os
import sys
from pathlib import Path
from typing import Any, Dict

import pandas as pd
import yaml

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG = PROJECT_ROOT / "config" / "config.yaml"

logger = logging.getLogger("transformation")

AIRPORT_COLUMNS = [
    "id", "ident", "type", "name", "latitude_deg", "longitude_deg",
    "elevation_ft", "continent", "iso_country", "iso_region",
    "municipality", "scheduled_service", "icao_code", "iata_code",
]


def load_config(path: Path | str | None = None) -> Dict[str, Any]:
    """Load the YAML config (``CONFIG_PATH`` env var overrides default)."""
    cfg_path = Path(path or os.getenv("CONFIG_PATH") or DEFAULT_CONFIG)
    if not cfg_path.is_absolute():
        cfg_path = PROJECT_ROOT / cfg_path
    with open(cfg_path, "r", encoding="utf-8") as handle:
        return yaml.safe_load(handle)


def classify_region(iso_country: str, continent: str) -> str:
    """Classify an airport as 'USA', 'Africa' or 'Other'.

    US territories in Oceania/Asia (e.g. Guam) still count as USA because
    the classification is driven by ``iso_country`` first.
    """
    if iso_country == "US":
        return "USA"
    if continent == "AF":
        return "Africa"
    return "Other"


def region_for_country(country_code: str) -> str:
    """Region label for a World Bank ISO-2 country code."""
    return "USA" if country_code == "US" else "Africa"


def clean_airports(raw_dir: Path, countries: pd.DataFrame | None) -> pd.DataFrame:
    """Clean the filtered OurAirports file.

    Steps: select relevant columns, keep ``NA`` continent codes as text,
    drop rows without coordinates, cast numerics, normalise text flags,
    deduplicate on ``ident``, add ``region`` and ``country_name``.
    """
    df = pd.read_csv(raw_dir / "airports_filtered.csv",
                     keep_default_na=False, na_values=[""], low_memory=False)
    df = df[[c for c in AIRPORT_COLUMNS if c in df.columns]].copy()
    before = len(df)
    df = df.drop_duplicates(subset="ident").dropna(
        subset=["latitude_deg", "longitude_deg", "iso_country"])
    df["latitude_deg"] = pd.to_numeric(df["latitude_deg"], errors="coerce")
    df["longitude_deg"] = pd.to_numeric(df["longitude_deg"], errors="coerce")
    df["elevation_ft"] = pd.to_numeric(df["elevation_ft"], errors="coerce")
    df["id"] = pd.to_numeric(df["id"], errors="coerce").astype("Int64")
    df["scheduled_service"] = (
        df["scheduled_service"].fillna("no").str.lower().eq("yes").astype(int)
    )
    for col in ("municipality", "icao_code", "iata_code", "iso_region"):
        df[col] = df[col].fillna("").astype(str).str.strip()
    df["name"] = df["name"].astype(str).str.strip()
    df["region"] = [
        classify_region(c, k) for c, k in zip(df["iso_country"], df["continent"])
    ]
    df = df[df["region"] != "Other"]
    if countries is not None:
        df = df.merge(countries, how="left", left_on="iso_country",
                      right_on="code").drop(columns=["code"])
        df["country_name"] = df["country_name"].fillna(df["iso_country"])
    else:
        df["country_name"] = df["iso_country"]
    logger.info("Airports: %d -> %d rows after cleaning", before, len(df))
    return df.reset_index(drop=True)


def load_countries(raw_dir: Path) -> pd.DataFrame | None:
    """Load the OurAirports country lookup if it is present."""
    path = raw_dir / "countries.csv"
    if not path.exists():
        logger.warning("countries.csv not found; country names will be codes")
        return None
    df = pd.read_csv(path, keep_default_na=False, na_values=[""])
    return df[["code", "name"]].rename(columns={"name": "country_name"})


def add_growth(df: pd.DataFrame, value_col: str) -> pd.DataFrame:
    """Add YoY absolute/percent growth and a 2019-indexed ratio per country."""
    df = df.sort_values(["country_code", "year"]).copy()
    grouped = df.groupby("country_code")[value_col]
    df["yoy_change"] = grouped.diff().round(3)
    df["yoy_growth_pct"] = (grouped.pct_change() * 100).round(2)
    base = df[df["year"] == 2019].set_index("country_code")[value_col]
    df["index_vs_2019"] = (df[value_col] / df["country_code"].map(base)).round(4)
    # Zero baselines (e.g. Ghana freight = 0) yield +/-inf; store as missing.
    growth_cols = ["yoy_growth_pct", "index_vs_2019"]
    df[growth_cols] = df[growth_cols].replace([float("inf"), float("-inf")], pd.NA)
    return df


def clean_passengers(raw_dir: Path, years: Dict[str, int]) -> pd.DataFrame:
    """Clean World Bank passengers carried and compute growth metrics."""
    df = pd.read_csv(raw_dir / "wb_air_passengers.csv")
    df = df.dropna(subset=["passengers_carried"]).drop_duplicates(
        subset=["country_code", "year"])
    df["year"] = df["year"].astype(int)
    df["passengers_carried"] = df["passengers_carried"].astype("int64")
    df = df[df["year"].between(years["start"], years["end"])]
    df["region"] = df["country_code"].map(region_for_country)
    df = add_growth(df, "passengers_carried")
    logger.info("Passenger traffic: %d rows", len(df))
    return df[["country_code", "country_name", "region", "year",
               "passengers_carried", "yoy_change", "yoy_growth_pct",
               "index_vs_2019"]].reset_index(drop=True)


def clean_freight(raw_dir: Path, years: Dict[str, int]) -> pd.DataFrame:
    """Parse the World Bank freight JSON payload into a tidy table."""
    with open(raw_dir / "wb_air_freight.json", "r", encoding="utf-8") as fh:
        payload = json.load(fh)
    rows = [
        {
            "country_code": rec["country"]["id"],
            "country_name": rec["country"]["value"],
            "year": int(rec["date"]),
            "freight_mtkm": float(rec["value"]),
        }
        for rec in payload[1]
        if rec.get("value") is not None
    ]
    df = pd.DataFrame(rows).drop_duplicates(subset=["country_code", "year"])
    df = df[df["year"].between(years["start"], years["end"])]
    df["region"] = df["country_code"].map(region_for_country)
    df["freight_mtkm"] = df["freight_mtkm"].round(3)
    df = add_growth(df, "freight_mtkm")
    logger.info("Freight traffic: %d rows", len(df))
    return df[["country_code", "country_name", "region", "year",
               "freight_mtkm", "yoy_change", "yoy_growth_pct",
               "index_vs_2019"]].reset_index(drop=True)


def build_connectivity(airports: pd.DataFrame,
                       passengers: pd.DataFrame) -> pd.DataFrame:
    """Aggregate airport counts per country and join latest passengers."""
    agg = airports.groupby(["iso_country", "country_name", "region"]).agg(
        total_airports=("ident", "count"),
        large_airports=("type", lambda s: int((s == "large_airport").sum())),
        medium_airports=("type", lambda s: int((s == "medium_airport").sum())),
        scheduled_service_airports=("scheduled_service", "sum"),
    ).reset_index()
    latest_year = int(passengers["year"].max())
    latest = passengers[passengers["year"] == latest_year][
        ["country_code", "passengers_carried"]]
    out = agg.merge(latest, how="left", left_on="iso_country",
                    right_on="country_code").drop(columns=["country_code"])
    out["passenger_year"] = out["passengers_carried"].notna().map(
        {True: latest_year, False: None})
    out["passengers_per_airport"] = (
        out["passengers_carried"] / out["total_airports"]).round(0)
    return out.sort_values("total_airports", ascending=False).reset_index(drop=True)


def transform(config: Dict[str, Any]) -> Dict[str, Path]:
    """Run the full transformation stage and return written file paths."""
    raw_dir = PROJECT_ROOT / config["paths"]["raw_data_dir"]
    out_dir = PROJECT_ROOT / config["paths"]["processed_data_dir"]
    out_dir.mkdir(parents=True, exist_ok=True)
    years = config["pipeline"]["years"]

    airports = clean_airports(raw_dir, load_countries(raw_dir))
    passengers = clean_passengers(raw_dir, years)
    freight = clean_freight(raw_dir, years)
    connectivity = build_connectivity(airports, passengers)

    outputs = {
        "airports": out_dir / "airports_clean.csv",
        "passengers": out_dir / "passenger_traffic.csv",
        "freight": out_dir / "freight_traffic.csv",
        "connectivity": out_dir / "country_connectivity.csv",
    }
    airports.to_csv(outputs["airports"], index=False)
    passengers.to_csv(outputs["passengers"], index=False)
    freight.to_csv(outputs["freight"], index=False)
    connectivity.to_csv(outputs["connectivity"], index=False)
    for name, path in outputs.items():
        logger.info("Wrote %s -> %s", name, path)
    return outputs


def main() -> int:
    """CLI entry point."""
    config = load_config()
    log_cfg = config.get("logging", {})
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", log_cfg.get("level", "INFO")).upper(),
        format=log_cfg.get("format", "%(asctime)s %(levelname)s %(message)s"),
    )
    try:
        transform(config)
    except (FileNotFoundError, KeyError, ValueError) as exc:
        logger.error("Transformation failed: %s", exc)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
