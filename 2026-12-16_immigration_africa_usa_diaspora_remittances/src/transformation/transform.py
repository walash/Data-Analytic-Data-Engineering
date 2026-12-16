"""Transformation module for the Africa-USA Diaspora Remittances pipeline.

Reads data/raw/wb_remittances_received.csv, then:

1. Cleans   - drops rows missing keys/values, casts year to int and
              remittances to float, removes negative values and
              duplicate (country_code, year) rows.
2. Enriches - adds region, remittances_billion_usd and year-over-year
              growth (yoy_growth_pct) per country.
3. Writes   - data/processed/remittances_processed.csv (country-year)
              data/processed/remittances_summary.csv (region-year)

Usage:
    python src/transformation/transform.py
"""

import logging
import os
from pathlib import Path

import numpy as np
import pandas as pd

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("transform")

PROJECT_ROOT = Path(__file__).resolve().parents[2]
RAW_FILE = PROJECT_ROOT / "data" / "raw" / "wb_remittances_received.csv"
PROCESSED_DIR = PROJECT_ROOT / "data" / "processed"

# ISO3 (as returned by the World Bank API) and ISO2 codes -> region.
REGION_MAP = {
    "West Africa": ["NGA", "GHA", "SEN", "CIV", "MLI", "BFA", "NER",
                    "MRT", "GMB", "SLE", "LBR", "GIN", "TGO"],
    "East Africa": ["KEN", "ETH", "UGA", "RWA", "SDN", "MDG"],
    "North Africa": ["EGY", "TUN"],
    "Southern Africa": ["ZAF", "MOZ", "ZMB", "ZWE", "AGO"],
    "Central Africa": ["CMR", "TCD", "COD"],
    "USA": ["USA"],
}
ISO2_TO_ISO3 = {
    "NG": "NGA", "GH": "GHA", "KE": "KEN", "EG": "EGY", "ET": "ETH",
    "ZA": "ZAF", "SN": "SEN", "CI": "CIV", "CM": "CMR", "UG": "UGA",
    "MZ": "MOZ", "ZM": "ZMB", "ZW": "ZWE", "RW": "RWA", "ML": "MLI",
    "BF": "BFA", "NE": "NER", "TD": "TCD", "SD": "SDN", "MG": "MDG",
    "AO": "AGO", "CD": "COD", "MR": "MRT", "GM": "GMB", "SL": "SLE",
    "LR": "LBR", "GN": "GIN", "TG": "TGO", "US": "USA", "TN": "TUN",
}
CODE_TO_REGION = {code: region for region, codes in REGION_MAP.items()
                  for code in codes}


def load_raw(path=RAW_FILE):
    """Read the raw World Bank remittances CSV into a DataFrame."""
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(f"Raw file not found: {path}")
    df = pd.read_csv(path)
    logger.info("Loaded %d raw rows from %s", len(df), path)
    return df


def clean(df):
    """Handle nulls, cast types and deduplicate country-year rows."""
    required = ["country_code", "country_name", "year",
                "remittances_received_usd"]
    missing = [c for c in required if c not in df.columns]
    if missing:
        raise ValueError(f"Missing required columns: {missing}")

    out = df[required].copy()
    out["country_code"] = out["country_code"].astype(str).str.strip()
    out["country_code"] = out["country_code"].replace(ISO2_TO_ISO3)
    out["country_name"] = out["country_name"].astype(str).str.strip()
    out["year"] = pd.to_numeric(out["year"], errors="coerce")
    out["remittances_received_usd"] = pd.to_numeric(
        out["remittances_received_usd"], errors="coerce")

    before = len(out)
    out = out.dropna(subset=required)
    out = out[out["remittances_received_usd"] >= 0]
    out["year"] = out["year"].astype(int)
    out["remittances_received_usd"] = out[
        "remittances_received_usd"].astype(float)
    out = (out.sort_values(["country_code", "year"])
              .drop_duplicates(subset=["country_code", "year"], keep="last")
              .reset_index(drop=True))
    logger.info("Cleaning removed %d rows (%d remain)",
                before - len(out), len(out))
    return out


def enrich(df):
    """Add region, remittances_billion_usd and yoy_growth_pct columns.

    YoY growth is computed only between consecutive calendar years so a
    gap in a country's series does not produce a misleading growth rate.
    """
    out = df.copy()
    out["region"] = out["country_code"].map(CODE_TO_REGION).fillna("Other")
    out["remittances_usd"] = out["remittances_received_usd"]
    out["remittances_billion_usd"] = (out["remittances_usd"] / 1e9).round(4)
    out = out.sort_values(["country_code", "year"])
    prev_val = out.groupby("country_code")["remittances_usd"].shift(1)
    prev_year = out.groupby("country_code")["year"].shift(1)
    growth = (out["remittances_usd"] - prev_val) / prev_val * 100
    valid = (prev_year == out["year"] - 1) & (prev_val > 0)
    out["yoy_growth_pct"] = np.where(valid, growth, np.nan)
    out["yoy_growth_pct"] = out["yoy_growth_pct"].round(2)
    columns = ["country_code", "country_name", "region", "year",
               "remittances_usd", "remittances_billion_usd",
               "yoy_growth_pct"]
    return out[columns].reset_index(drop=True)


def summarize(df):
    """Aggregate remittances by region and year.

    Returns columns: region, year, total_remittances_usd,
    total_remittances_billion_usd, country_count, avg_yoy_growth_pct,
    top_country.
    """
    top = (df.sort_values("remittances_usd", ascending=False)
             .groupby(["region", "year"], as_index=False)
             .first()[["region", "year", "country_name"]]
             .rename(columns={"country_name": "top_country"}))
    agg = (df.groupby(["region", "year"], as_index=False)
             .agg(total_remittances_usd=("remittances_usd", "sum"),
                  country_count=("country_code", "nunique"),
                  avg_yoy_growth_pct=("yoy_growth_pct", "mean")))
    agg["total_remittances_billion_usd"] = (
        agg["total_remittances_usd"] / 1e9).round(4)
    agg["avg_yoy_growth_pct"] = agg["avg_yoy_growth_pct"].round(2)
    summary = agg.merge(top, on=["region", "year"], how="left")
    return summary[["region", "year", "total_remittances_usd",
                    "total_remittances_billion_usd", "country_count",
                    "avg_yoy_growth_pct", "top_country"]].sort_values(
                        ["region", "year"]).reset_index(drop=True)


def transform(raw_path=RAW_FILE, processed_dir=PROCESSED_DIR):
    """Run clean -> enrich -> summarize and write both processed CSVs.

    Returns a dict with the output paths and row counts.
    """
    processed_dir = Path(processed_dir)
    processed_dir.mkdir(parents=True, exist_ok=True)
    processed = enrich(clean(load_raw(raw_path)))
    summary = summarize(processed)

    processed_path = processed_dir / "remittances_processed.csv"
    summary_path = processed_dir / "remittances_summary.csv"
    processed.to_csv(processed_path, index=False)
    summary.to_csv(summary_path, index=False)
    logger.info("Wrote %d rows to %s", len(processed), processed_path)
    logger.info("Wrote %d rows to %s", len(summary), summary_path)
    return {"processed_path": str(processed_path),
            "processed_rows": len(processed),
            "summary_path": str(summary_path),
            "summary_rows": len(summary)}


def main():
    """CLI entry point."""
    result = transform()
    logger.info("Transformation complete: %s", result)


if __name__ == "__main__":
    main()
