"""Transformation stage of the Africa & USA mental-health pipeline.

Reads the raw CSVs produced by ``src/ingestion/ingest.py`` and writes four
analysis-ready files to ``data/processed/``:

* ``dim_country.csv`` - one row per country with region / sub-region.
* ``who_indicators_clean.csv`` - long table of cleaned WHO observations.
* ``health_expenditure_clean.csv`` - World Bank spending series enriched
  with year-over-year change and a 3-year rolling average.
* ``country_profile.csv`` - wide, one-row-per-country mart holding the most
  recent value of every indicator plus derived comparison metrics.

Cleaning rules applied:

1. Trim strings, cast ``year`` to int and numeric columns to float.
2. Drop rows with a missing value, an unknown country or a year before
   ``pipeline.min_year``.
3. Back-fill missing ``low``/``high`` bounds by parsing the WHO display value
   (for example ``"8.9 [4.9-14.1]"``).
4. For suicide-rate indicators, rows without an uncertainty interval are
   age- or sex-specific disaggregations (verified against the GHO API) and
   are excluded so that only headline "both sexes, all ages" values remain.
5. Deduplicate on (country, indicator, year), preferring rows that carry an
   uncertainty interval.
6. Harmonise country names to the configured display names (for example
   World Bank's ``"Egypt, Arab Rep."`` becomes ``"Egypt"``).
"""

import logging
import os
import re
import sys
from pathlib import Path
from typing import Dict, Optional, Tuple

import numpy as np
import pandas as pd
import yaml

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG = PROJECT_ROOT / "config" / "config.yaml"

# Indicators published by WHO with confidence intervals for headline rows.
INTERVAL_INDICATORS = {"SDGSUICIDE", "MH_12"}
INTERVAL_PATTERN = re.compile(r"\[\s*([-\d.]+)\s*-\s*([-\d.]+)\s*\]")

logger = logging.getLogger("transform")


def load_config(path: Optional[str] = None) -> dict:
    """Load YAML configuration (explicit path > ``CONFIG_PATH`` > default)."""
    cfg_path = Path(path or os.environ.get("CONFIG_PATH", DEFAULT_CONFIG))
    if not cfg_path.is_absolute():
        cfg_path = PROJECT_ROOT / cfg_path
    with open(cfg_path, "r", encoding="utf-8") as handle:
        return yaml.safe_load(handle)


def build_country_dim(cfg: dict) -> pd.DataFrame:
    """Create the country dimension from the ``countries`` config block."""
    rows = [
        {
            "country_code": code,
            "country_name": name,
            "region": region,
            "sub_region": sub_region,
            "is_usa": int(code == "USA"),
        }
        for code, (name, region, sub_region) in cfg["countries"].items()
    ]
    return pd.DataFrame(rows).sort_values("country_code").reset_index(drop=True)


def _strip_strings(df: pd.DataFrame) -> pd.DataFrame:
    """Trim whitespace in every object column."""
    for col in df.select_dtypes(include="object").columns:
        df[col] = df[col].astype("string").str.strip()
    return df


def parse_interval(raw_value: object) -> Tuple[float, float]:
    """Extract (low, high) from a WHO display string such as ``"8.9 [4.9-14.1]"``.

    Returns ``(nan, nan)`` when no interval is present.
    """
    if raw_value is None or (isinstance(raw_value, float) and np.isnan(raw_value)):
        return np.nan, np.nan
    match = INTERVAL_PATTERN.search(str(raw_value))
    if not match:
        return np.nan, np.nan
    return float(match.group(1)), float(match.group(2))


def clean_who(raw: pd.DataFrame, dim_country: pd.DataFrame, min_year: int) -> pd.DataFrame:
    """Clean, filter, deduplicate and enrich WHO GHO observations.

    Args:
        raw: Raw WHO dataframe as written by the ingestion stage.
        dim_country: Country dimension (provides canonical names/regions).
        min_year: Earliest year to keep.

    Returns:
        Cleaned long-format dataframe.
    """
    df = _strip_strings(raw.copy())
    start = len(df)
    df["year"] = pd.to_numeric(df["year"], errors="coerce")
    for col in ("value", "low", "high"):
        df[col] = pd.to_numeric(df[col], errors="coerce")

    df = df.dropna(subset=["country_code", "indicator_code", "year", "value"])
    df = df[df["country_code"].isin(dim_country["country_code"])]
    df["year"] = df["year"].astype(int)
    df = df[df["year"] >= min_year]

    parsed = df["raw_value"].apply(parse_interval)
    df["low"] = df["low"].fillna(parsed.str[0])
    df["high"] = df["high"].fillna(parsed.str[1])
    df["has_interval"] = df["low"].notna() & df["high"].notna()

    disaggregated = df["indicator_code"].isin(INTERVAL_INDICATORS) & ~df["has_interval"]
    if disaggregated.any():
        logger.info("Excluding %d age/sex-disaggregated suicide rows without intervals",
                    int(disaggregated.sum()))
    df = df[~disaggregated]

    df = (df.sort_values(["country_code", "indicator_code", "year", "has_interval"],
                         ascending=[True, True, True, False])
            .drop_duplicates(subset=["country_code", "indicator_code", "year"], keep="first"))

    df = df.drop(columns=["country_name", "region"]).merge(
        dim_country[["country_code", "country_name", "region", "sub_region"]],
        on="country_code", how="left")
    df["interval_width"] = (df["high"] - df["low"]).round(4)
    df["value"] = df["value"].round(5)
    df["has_interval"] = df["has_interval"].astype(int)

    columns = ["country_code", "country_name", "region", "sub_region", "indicator_code",
               "indicator_name", "year", "value", "low", "high", "interval_width",
               "has_interval", "source"]
    df = df[columns].sort_values(["indicator_code", "country_code", "year"]).reset_index(drop=True)
    logger.info("WHO: %d raw rows -> %d clean rows", start, len(df))
    return df


def clean_expenditure(raw: pd.DataFrame, dim_country: pd.DataFrame,
                      min_year: int) -> pd.DataFrame:
    """Clean the World Bank expenditure series and add trend features.

    Adds ``yoy_change_pp`` (percentage-point change versus the previous
    available year) and ``rolling_3y_avg`` per country.
    """
    df = _strip_strings(raw.copy())
    start = len(df)
    df["year"] = pd.to_numeric(df["year"], errors="coerce")
    df["value"] = pd.to_numeric(df["value"], errors="coerce")
    df = df.dropna(subset=["country_code", "year", "value"])
    df = df[df["country_code"].isin(dim_country["country_code"])]
    df["year"] = df["year"].astype(int)
    df = df[df["year"] >= min_year]
    df = df.drop_duplicates(subset=["country_code", "indicator_code", "year"], keep="last")

    df = df.drop(columns=["country_name"]).merge(
        dim_country[["country_code", "country_name", "region", "sub_region"]],
        on="country_code", how="left")
    df = df.sort_values(["country_code", "year"]).reset_index(drop=True)
    grouped = df.groupby("country_code")["value"]
    df["yoy_change_pp"] = grouped.diff().round(4)
    df["rolling_3y_avg"] = grouped.transform(
        lambda s: s.rolling(3, min_periods=1).mean()).round(4)
    df["value"] = df["value"].round(5)

    columns = ["country_code", "country_name", "region", "sub_region", "indicator_code",
               "indicator_name", "year", "value", "yoy_change_pp", "rolling_3y_avg", "source"]
    logger.info("World Bank: %d raw rows -> %d clean rows", start, len(df))
    return df[columns]


def build_country_profile(who: pd.DataFrame, spend: pd.DataFrame, dim_country: pd.DataFrame,
                          indicator_names: Dict[str, str], benchmark: float) -> pd.DataFrame:
    """Build a wide one-row-per-country mart with the latest indicator values.

    Derived columns:
        * ``psychiatrist_gap_vs_benchmark`` - benchmark minus psychiatrists per
          100k (positive means a shortfall).
        * ``usa_psychiatrist_multiple`` - how many times more psychiatrists per
          100k the USA has than the country.
        * ``indicators_reported`` - count of WHO indicators with any data.
    """
    latest = (who.sort_values("year")
                 .groupby(["country_code", "indicator_code"], as_index=False)
                 .last())
    values = latest.pivot(index="country_code", columns="indicator_code", values="value")
    years = latest.pivot(index="country_code", columns="indicator_code", values="year")
    values = values.rename(columns=indicator_names)
    years = years.rename(columns={c: f"{indicator_names.get(c, c)}_year" for c in years.columns})

    spend_latest = (spend.sort_values("year").groupby("country_code", as_index=False).last()
                    [["country_code", "value", "year", "rolling_3y_avg"]]
                    .rename(columns={"value": "govt_health_exp_pct_gdp",
                                     "year": "govt_health_exp_year",
                                     "rolling_3y_avg": "govt_health_exp_3y_avg"}))

    profile = (dim_country.merge(values.reset_index(), on="country_code", how="left")
                          .merge(years.reset_index(), on="country_code", how="left")
                          .merge(spend_latest, on="country_code", how="left"))

    for name in indicator_names.values():
        if name not in profile.columns:
            profile[name] = np.nan

    psych = profile["psychiatrists_per_100k"]
    profile["psychiatrist_gap_vs_benchmark"] = (benchmark - psych).round(4)
    usa_psych = profile.loc[profile["country_code"] == "USA", "psychiatrists_per_100k"]
    if not usa_psych.empty and pd.notna(usa_psych.iloc[0]):
        profile["usa_psychiatrist_multiple"] = (
            usa_psych.iloc[0] / psych.where(psych > 0)).round(1)
    else:
        profile["usa_psychiatrist_multiple"] = np.nan
    profile["indicators_reported"] = profile[list(indicator_names.values())].notna().sum(axis=1)
    for col in profile.columns:
        if col.endswith("_year"):
            profile[col] = profile[col].astype("Int64")
    return profile.sort_values(["region", "country_name"]).reset_index(drop=True)


def transform(config_path: Optional[str] = None) -> Dict[str, int]:
    """Run the transformation stage end to end.

    Returns:
        Mapping of processed file name to row count.
    """
    cfg = load_config(config_path)
    logging.basicConfig(
        level=getattr(logging, os.environ.get(
            "LOG_LEVEL", cfg["pipeline"].get("log_level", "INFO")).upper(), logging.INFO),
        format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
    )
    paths = cfg["paths"]
    raw_dir = PROJECT_ROOT / paths["raw_dir"]
    out_dir = PROJECT_ROOT / paths["processed_dir"]
    out_dir.mkdir(parents=True, exist_ok=True)

    who_path = raw_dir / paths["who_raw_file"]
    wb_path = raw_dir / paths["worldbank_raw_file"]
    for path in (who_path, wb_path):
        if not path.exists():
            raise FileNotFoundError(f"Raw file missing: {path}. Run the ingestion stage first.")

    min_year = int(cfg["pipeline"].get("min_year", 2000))
    dim_country = build_country_dim(cfg)
    who = clean_who(pd.read_csv(who_path), dim_country, min_year)
    spend = clean_expenditure(pd.read_csv(wb_path), dim_country, min_year)
    profile = build_country_profile(
        who, spend, dim_country,
        cfg["data_sources"]["who_gho"]["indicators"],
        float(cfg["pipeline"].get("psychiatrist_benchmark_per_100k", 1.7)),
    )

    outputs = {
        "dim_country.csv": dim_country,
        "who_indicators_clean.csv": who,
        "health_expenditure_clean.csv": spend,
        "country_profile.csv": profile,
    }
    counts = {}
    for name, frame in outputs.items():
        frame.to_csv(out_dir / name, index=False)
        counts[name] = len(frame)
        logger.info("Wrote %-30s %5d rows", name, len(frame))
    return counts


def main() -> int:
    """CLI entry point."""
    try:
        counts = transform()
    except (FileNotFoundError, KeyError, ValueError) as exc:
        logger.error("Transformation failed: %s", exc)
        return 1
    logger.info("Transformation complete: %s", counts)
    return 0


if __name__ == "__main__":
    sys.exit(main())
