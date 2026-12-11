"""Transformation stage: clean, normalise and enrich raw petrochemical data.

Inputs (data/raw/):
    petrochemical_production_exports.csv  - production / export panel
    worldbank_oil_indicators.csv          - World Bank indicators (long)

Outputs (data/processed/):
    dim_country.csv                       - country dimension
    worldbank_indicators_clean.csv        - validated long-format indicators
    fact_petrochemical_country_year.csv   - enriched country-year fact table
    regional_summary.csv                  - Africa vs USA aggregates per year
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import yaml

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG = PROJECT_ROOT / "config" / "config.yaml"

NUMERIC_PROD_COLS = [
    "crude_oil_production_kbd",
    "petrochemical_export_value_musd",
    "refinery_capacity_kbd",
    "natural_gas_production_bcm",
]
PCT_INDICATORS = ["oil_rents_pct_gdp", "fuel_exports_pct_merchandise", "electricity_from_oil_pct"]
OPEC_MEMBERS = {"Nigeria", "Angola", "Algeria", "Libya"}  # Angola left OPEC Jan 2024

logger = logging.getLogger("transform")


def load_config(path: str | os.PathLike | None = None) -> dict[str, Any]:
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


def clean_production(df: pd.DataFrame, config: dict[str, Any]) -> pd.DataFrame:
    """Standardise text, coerce numerics, drop duplicates and invalid values."""
    df = df.copy()
    df.columns = [c.strip().lower() for c in df.columns]
    df["country"] = df["country"].astype(str).str.strip()
    df["region"] = df["region"].astype(str).str.strip()
    df["year"] = pd.to_numeric(df["year"], errors="coerce").astype("Int64")
    for col in NUMERIC_PROD_COLS:
        df[col] = pd.to_numeric(df[col], errors="coerce")

    start, end = config["project"]["start_year"], config["project"]["end_year"]
    before = len(df)
    df = df.dropna(subset=["country", "year"])
    df = df[(df["year"] >= start) & (df["year"] <= end)]
    df = df.drop_duplicates(subset=["country", "year"], keep="last")

    max_kbd = config["pipeline"]["validation"]["max_crude_production_kbd"]
    invalid = (df[NUMERIC_PROD_COLS] < 0).any(axis=1) | (df["crude_oil_production_kbd"] > max_kbd)
    if invalid.any():
        logger.warning("Dropping %d rows failing range validation", int(invalid.sum()))
        df = df[~invalid]

    # Fill isolated gaps within a country by linear interpolation
    df = df.sort_values(["country", "year"])
    df[NUMERIC_PROD_COLS] = df.groupby("country")[NUMERIC_PROD_COLS].transform(
        lambda s: s.interpolate(limit_direction="both"))
    logger.info("Production panel: %d -> %d rows after cleaning", before, len(df))
    return df.reset_index(drop=True)


def clean_worldbank(df: pd.DataFrame, config: dict[str, Any]) -> pd.DataFrame:
    """Validate the long-format World Bank table."""
    df = df.copy()
    df["country_code"] = df["country_code"].astype(str).str.strip().str.upper()
    df["year"] = pd.to_numeric(df["year"], errors="coerce").astype("Int64")
    df["value"] = pd.to_numeric(df["value"], errors="coerce")
    df = df.dropna(subset=["year", "value"])

    known = config["worldbank"]["countries"]
    df = df[df["country_code"].isin(known.keys())]
    df["country_name"] = df["country_code"].map(lambda c: known[c]["name"])
    df["region"] = df["country_code"].map(lambda c: known[c]["region"])

    max_pct = config["pipeline"]["validation"]["max_pct_value"]
    bad_pct = df["indicator_name"].isin(PCT_INDICATORS) & ((df["value"] < 0) | (df["value"] > max_pct))
    if bad_pct.any():
        logger.warning("Dropping %d out-of-range percentage observations", int(bad_pct.sum()))
        df = df[~bad_pct]

    df = df.drop_duplicates(subset=["country_code", "indicator_code", "year"], keep="last")
    return df.sort_values(["country_code", "indicator_name", "year"]).reset_index(drop=True)


def build_dim_country(config: dict[str, Any]) -> pd.DataFrame:
    rows = [
        {
            "country_code": code,
            "country_name": meta["name"],
            "region": meta["region"],
            "is_opec_member_2023": int(meta["name"] in OPEC_MEMBERS),
        }
        for code, meta in config["worldbank"]["countries"].items()
    ]
    return pd.DataFrame(rows)


def build_fact(prod: pd.DataFrame, wb: pd.DataFrame, dim: pd.DataFrame) -> pd.DataFrame:
    """Join production with pivoted WB indicators and derive KPIs."""
    wide = wb.pivot_table(index=["country_code", "year"], columns="indicator_name",
                          values="value", aggfunc="last").reset_index()
    wide.columns.name = None

    fact = prod.merge(dim[["country_code", "country_name"]], left_on="country",
                      right_on="country_name", how="left").drop(columns="country_name")
    unmatched = fact["country_code"].isna().sum()
    if unmatched:
        logger.warning("%d production rows have no country code mapping", unmatched)
    fact = fact.merge(wide, on=["country_code", "year"], how="left")

    fact["gdp_billion_usd"] = fact["gdp_current_usd"] / 1e9
    fact["refining_coverage_ratio"] = np.where(
        fact["crude_oil_production_kbd"] > 0,
        fact["refinery_capacity_kbd"] / fact["crude_oil_production_kbd"], np.nan)
    fact["export_value_per_kbd_musd"] = np.where(
        fact["crude_oil_production_kbd"] > 0,
        fact["petrochemical_export_value_musd"] / fact["crude_oil_production_kbd"], np.nan)
    fact["petrochem_exports_pct_gdp"] = (
        fact["petrochemical_export_value_musd"] * 1e6 / fact["gdp_current_usd"] * 100)

    fact = fact.sort_values(["country", "year"])
    grp = fact.groupby("country")
    fact["export_value_yoy_pct"] = grp["petrochemical_export_value_musd"].pct_change() * 100
    fact["crude_production_yoy_pct"] = grp["crude_oil_production_kbd"].pct_change() * 100
    fact["gas_production_yoy_pct"] = grp["natural_gas_production_bcm"].pct_change() * 100
    base = grp["petrochemical_export_value_musd"].transform("first")
    fact["export_index_2015_100"] = fact["petrochemical_export_value_musd"] / base * 100

    year_total = fact.groupby("year")["petrochemical_export_value_musd"].transform("sum")
    fact["share_of_year_exports_pct"] = fact["petrochemical_export_value_musd"] / year_total * 100
    fact["region_group"] = np.where(fact["region"].str.lower() == "africa", "Africa", "USA")

    ordered = ["country_code", "country", "region", "region_group", "year"] + NUMERIC_PROD_COLS
    rest = [c for c in fact.columns if c not in ordered]
    fact = fact[ordered + rest]
    float_cols = fact.select_dtypes("float").columns
    fact[float_cols] = fact[float_cols].round(4)
    return fact.reset_index(drop=True)


def build_regional_summary(fact: pd.DataFrame) -> pd.DataFrame:
    summary = (
        fact.groupby(["region_group", "year"])
        .agg(
            countries=("country", "nunique"),
            crude_oil_production_kbd=("crude_oil_production_kbd", "sum"),
            petrochemical_export_value_musd=("petrochemical_export_value_musd", "sum"),
            refinery_capacity_kbd=("refinery_capacity_kbd", "sum"),
            natural_gas_production_bcm=("natural_gas_production_bcm", "sum"),
            avg_oil_rents_pct_gdp=("oil_rents_pct_gdp", "mean"),
            avg_fuel_exports_pct_merchandise=("fuel_exports_pct_merchandise", "mean"),
        )
        .reset_index()
    )
    summary["export_value_yoy_pct"] = (
        summary.groupby("region_group")["petrochemical_export_value_musd"].pct_change() * 100)
    return summary.round(4)


def transform(config_path: str | None = None) -> dict[str, int]:
    config = load_config(config_path)
    setup_logging(config["pipeline"].get("log_level", "INFO"))
    raw = PROJECT_ROOT / config["paths"]["raw_dir"]
    out = PROJECT_ROOT / config["paths"]["processed_dir"]
    out.mkdir(parents=True, exist_ok=True)
    rf, pf = config["raw_files"], config["processed_files"]

    prod = clean_production(pd.read_csv(raw / rf["production_exports"]), config)
    wb = clean_worldbank(pd.read_csv(raw / rf["worldbank_indicators"]), config)
    dim = build_dim_country(config)
    fact = build_fact(prod, wb, dim)
    regional = build_regional_summary(fact)

    outputs = {
        pf["dim_country"]: dim,
        pf["worldbank_long"]: wb,
        pf["fact_country_year"]: fact,
        pf["regional_summary"]: regional,
    }
    counts = {}
    for name, frame in outputs.items():
        frame.to_csv(out / name, index=False)
        counts[name] = len(frame)
        logger.info("Wrote %-40s %5d rows", name, len(frame))
    return counts


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Transform raw petrochemical data")
    parser.add_argument("--config", default=None, help="path to config.yaml")
    args = parser.parse_args(argv)
    try:
        transform(args.config)
    except Exception as exc:  # noqa: BLE001
        logger.exception("Transformation failed: %s", exc)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
