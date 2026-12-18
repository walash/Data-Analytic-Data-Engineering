"""Transformation stage for the Africa-USA supply chain optimization pipeline.

Reads the raw World Bank CSV extracts from ``data/raw/``, cleans them and
produces analysis-ready tables in ``data/processed/``:

* ``countries.csv`` - country dimension (ISO codes, display name, region)
* ``trade_metrics.csv`` - cleaned exports / imports / openness / GDP panel
* ``lpi_scores.csv`` - non-null Logistics Performance Index observations
* ``supply_chain_enriched.csv`` - trade panel merged with the most recent LPI
  survey score, plus derived features ``trade_balance``,
  ``trade_balance_usd`` and ``supply_chain_efficiency_score`` (0-100)
* ``ml_predictions.csv`` - LinearRegression forecasts of next-year exports
  (% of GDP) from LPI score and log GDP
* ``model_metrics.json`` - hold-out evaluation metrics and coefficients

The LPI is a biennial-ish survey (2010, 2012, 2014, 2016, 2018, 2022), so each
country-year in the trade panel is matched with the latest survey published
on or before that year (an "as-of" join), recorded in ``lpi_survey_year``.

Usage::

    python src/transformation/transform.py
"""

from __future__ import annotations

import json
import logging
import os
import sys
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import yaml
from sklearn.linear_model import LinearRegression
from sklearn.metrics import mean_absolute_error, r2_score
from sklearn.model_selection import train_test_split

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG = PROJECT_ROOT / "config" / "config.yaml"

logger = logging.getLogger("transform")

LPI_MIN, LPI_MAX = 1.0, 5.0


def load_config(config_path: str | Path | None = None) -> dict[str, Any]:
    """Load the YAML project configuration.

    Args:
        config_path: Optional explicit path; falls back to ``CONFIG_PATH`` env
            var and then ``config/config.yaml``.

    Returns:
        Parsed configuration dictionary.
    """
    path = Path(config_path or os.environ.get("CONFIG_PATH", DEFAULT_CONFIG))
    if not path.is_absolute():
        path = PROJECT_ROOT / path
    with open(path, "r", encoding="utf-8") as handle:
        return yaml.safe_load(handle)


def read_raw(raw_dir: Path, filename: str) -> pd.DataFrame:
    """Read a raw CSV file, failing loudly when it is missing.

    Args:
        raw_dir: Raw data directory.
        filename: CSV file name.

    Returns:
        The loaded DataFrame.

    Raises:
        FileNotFoundError: If the file does not exist.
    """
    path = raw_dir / filename
    if not path.exists():
        raise FileNotFoundError(f"Raw file not found: {path}. Run ingest.py first.")
    df = pd.read_csv(path)
    logger.info("Read %s (%d rows)", filename, len(df))
    return df


def clean_indicator(df: pd.DataFrame, value_column: str, drop_nulls: bool = False) -> pd.DataFrame:
    """Standardise a long-format indicator extract.

    Casts types, trims strings, removes duplicate country-year rows and
    optionally drops rows without a value.

    Args:
        df: Raw indicator DataFrame.
        value_column: Name of the numeric value column.
        drop_nulls: Drop rows where the value is missing.

    Returns:
        Cleaned DataFrame with ``country_code, year, <value_column>``.
    """
    out = df[["country_code", "year", value_column]].copy()
    out["country_code"] = out["country_code"].astype(str).str.strip().str.upper()
    out["year"] = pd.to_numeric(out["year"], errors="coerce").astype("Int64")
    out[value_column] = pd.to_numeric(out[value_column], errors="coerce")
    out = out.dropna(subset=["country_code", "year"])
    if drop_nulls:
        out = out.dropna(subset=[value_column])
    out = out.drop_duplicates(subset=["country_code", "year"], keep="first")
    out["year"] = out["year"].astype(int)
    return out.sort_values(["country_code", "year"]).reset_index(drop=True)


def build_countries(config: dict[str, Any]) -> pd.DataFrame:
    """Build the country dimension table from configuration.

    Args:
        config: Parsed configuration.

    Returns:
        DataFrame with ``country_code, iso2_code, country_name, region``.
    """
    return pd.DataFrame(
        [
            {
                "country_code": c["iso3"],
                "iso2_code": c["iso2"],
                "country_name": c["name"],
                "region": c["region"],
            }
            for c in config["api"]["countries"]
        ]
    )


def build_trade_metrics(raw_dir: Path, config: dict[str, Any]) -> pd.DataFrame:
    """Assemble the cleaned trade panel (exports, imports, openness, GDP).

    Args:
        raw_dir: Raw data directory.
        config: Parsed configuration.

    Returns:
        One row per country-year within the configured year window.
    """
    summary = read_raw(raw_dir, config["paths"]["trade_summary_file"])
    for col in ("exports_pct_gdp", "imports_pct_gdp", "trade_openness"):
        summary[col] = pd.to_numeric(summary[col], errors="coerce")
    summary["country_code"] = summary["country_code"].astype(str).str.strip().str.upper()
    summary["year"] = pd.to_numeric(summary["year"], errors="coerce")
    summary = summary.dropna(subset=["year"]).astype({"year": int})
    summary = summary.drop_duplicates(subset=["country_code", "year"])

    # Backfill openness where both components exist but the derived value is missing.
    missing = summary["trade_openness"].isna()
    summary.loc[missing, "trade_openness"] = (
        summary.loc[missing, "exports_pct_gdp"] + summary.loc[missing, "imports_pct_gdp"]
    )

    gdp = clean_indicator(read_raw(raw_dir, "gdp_usd.csv"), "gdp_usd")
    trade = summary.drop(columns=["country_name"]).merge(
        gdp, on=["country_code", "year"], how="left"
    )
    years = config["api"]["years"]
    trade = trade[trade["year"].between(years["start"], years["end"])]
    return trade.sort_values(["country_code", "year"]).reset_index(drop=True)


def attach_latest_lpi(trade: pd.DataFrame, lpi: pd.DataFrame) -> pd.DataFrame:
    """As-of join: attach the latest LPI survey score available for each year.

    Args:
        trade: Trade panel with ``country_code`` and ``year``.
        lpi: Non-null LPI observations (``country_code, year, lpi_score``).

    Returns:
        Trade panel with ``lpi_score`` and ``lpi_survey_year`` columns.
    """
    lpi_ref = lpi.rename(columns={"year": "lpi_survey_year"}).sort_values("lpi_survey_year")
    merged = pd.merge_asof(
        trade.sort_values("year"),
        lpi_ref,
        left_on="year",
        right_on="lpi_survey_year",
        by="country_code",
        direction="backward",
    )
    merged["lpi_survey_year"] = merged["lpi_survey_year"].astype("Int64")
    return merged.sort_values(["country_code", "year"]).reset_index(drop=True)


def compute_features(df: pd.DataFrame, weights: dict[str, float]) -> pd.DataFrame:
    """Derive trade balance and the composite supply chain efficiency score.

    ``supply_chain_efficiency_score`` (0-100) is a weighted average of the LPI
    normalised on its fixed 1-5 scale and trade openness min-max normalised
    across the panel. When openness is unavailable (e.g. Nigeria, whose
    national-accounts trade shares are not published by the World Bank for
    2015-2023) the score falls back to the LPI component alone, and the
    ``efficiency_score_components`` column records which inputs were used.

    Args:
        df: Enriched panel with LPI, trade and GDP columns.
        weights: Mapping with ``lpi`` and ``trade_openness`` weights.

    Returns:
        Panel with derived feature columns added.
    """
    out = df.copy()
    out["trade_balance"] = out["exports_pct_gdp"] - out["imports_pct_gdp"]
    out["trade_balance_usd"] = out["trade_balance"] / 100.0 * out["gdp_usd"]
    out["log_gdp_usd"] = np.log(out["gdp_usd"])

    out["lpi_normalized"] = (out["lpi_score"] - LPI_MIN) / (LPI_MAX - LPI_MIN)
    open_min, open_max = out["trade_openness"].min(), out["trade_openness"].max()
    span = (open_max - open_min) or 1.0
    out["trade_openness_normalized"] = (out["trade_openness"] - open_min) / span

    w_lpi, w_open = weights.get("lpi", 0.6), weights.get("trade_openness", 0.4)
    has_lpi = out["lpi_normalized"].notna()
    has_open = out["trade_openness_normalized"].notna()
    numerator = (
        out["lpi_normalized"].fillna(0) * w_lpi * has_lpi
        + out["trade_openness_normalized"].fillna(0) * w_open * has_open
    )
    denominator = w_lpi * has_lpi + w_open * has_open
    out["supply_chain_efficiency_score"] = (
        (numerator / denominator.replace(0, np.nan)) * 100
    ).round(2)
    out["efficiency_score_components"] = np.select(
        [has_lpi & has_open, has_lpi, has_open], ["lpi+openness", "lpi_only", "openness_only"],
        default="none",
    )

    out = out.sort_values(["country_code", "year"])
    out["exports_pct_gdp_next_year"] = out.groupby("country_code")["exports_pct_gdp"].shift(-1)
    out["exports_yoy_change"] = out.groupby("country_code")["exports_pct_gdp"].diff()
    return out.reset_index(drop=True)


def train_export_model(
    df: pd.DataFrame, ml_cfg: dict[str, Any]
) -> tuple[pd.DataFrame, dict[str, Any]]:
    """Fit a LinearRegression predicting next-year exports (% of GDP).

    Rows with all features and a known target are split into train/test sets.
    The final model is refit on all labelled rows and used to score every row
    with complete features, including the latest year (a forward forecast).

    Args:
        df: Feature panel from :func:`compute_features`.
        ml_cfg: ``ml`` section of the configuration.

    Returns:
        Tuple of (predictions DataFrame, metrics dictionary).
    """
    features, target = ml_cfg["features"], ml_cfg["target"]
    scored = df.dropna(subset=features).copy()
    labelled = scored.dropna(subset=[target])
    if len(labelled) < 5:
        raise ValueError(f"Not enough labelled rows to train model ({len(labelled)}).")

    x_train, x_test, y_train, y_test = train_test_split(
        labelled[features], labelled[target],
        test_size=ml_cfg.get("test_size", 0.2), random_state=ml_cfg.get("random_state", 42),
    )
    eval_model = LinearRegression().fit(x_train, y_train)
    y_pred = eval_model.predict(x_test)

    model = LinearRegression().fit(labelled[features], labelled[target])
    scored["predicted_exports_pct_gdp_next_year"] = model.predict(scored[features]).round(4)
    scored["prediction_year"] = scored["year"] + 1
    scored["residual"] = (
        scored[target] - scored["predicted_exports_pct_gdp_next_year"]
    ).round(4)
    scored["model_type"] = ml_cfg.get("model_type", "LinearRegression")

    metrics = {
        "model_type": ml_cfg.get("model_type", "LinearRegression"),
        "features": features,
        "target": target,
        "n_labelled_rows": int(len(labelled)),
        "n_train": int(len(x_train)),
        "n_test": int(len(x_test)),
        "test_r2": round(float(r2_score(y_test, y_pred)), 4),
        "test_mae": round(float(mean_absolute_error(y_test, y_pred)), 4),
        "coefficients": {f: round(float(c), 4) for f, c in zip(features, model.coef_)},
        "intercept": round(float(model.intercept_), 4),
    }
    cols = [
        "country_code", "year", "prediction_year", *features, target,
        "predicted_exports_pct_gdp_next_year", "residual", "model_type",
    ]
    return scored[cols].reset_index(drop=True), metrics


def transform(config: dict[str, Any] | None = None) -> dict[str, int]:
    """Run the full transformation stage.

    Args:
        config: Parsed configuration; loaded from disk when omitted.

    Returns:
        Mapping of output file name to row count.
    """
    config = config or load_config()
    raw_dir = PROJECT_ROOT / config["paths"]["raw_data_dir"]
    out_dir = PROJECT_ROOT / config["paths"]["processed_data_dir"]
    out_dir.mkdir(parents=True, exist_ok=True)

    countries = build_countries(config)
    trade = build_trade_metrics(raw_dir, config)
    lpi = clean_indicator(
        read_raw(raw_dir, "logistics_performance_index.csv"), "lpi_score", drop_nulls=True
    )

    enriched = attach_latest_lpi(trade, lpi)
    enriched = compute_features(enriched, config["ml"].get("efficiency_weights", {}))
    enriched = enriched.merge(countries, on="country_code", how="left")
    predictions, metrics = train_export_model(enriched, config["ml"])

    lead = ["country_code", "country_name", "region", "year"]
    enriched = enriched[lead + [c for c in enriched.columns if c not in lead]]

    outputs = {
        "countries.csv": countries,
        "trade_metrics.csv": trade,
        "lpi_scores.csv": lpi,
        config["paths"]["enriched_file"]: enriched,
        "ml_predictions.csv": predictions,
    }
    for name, frame in outputs.items():
        frame.to_csv(out_dir / name, index=False)
        logger.info("Wrote %s (%d rows)", name, len(frame))
    with open(out_dir / "model_metrics.json", "w", encoding="utf-8") as handle:
        json.dump(metrics, handle, indent=2)
    logger.info("Model metrics: R2=%.3f MAE=%.3f", metrics["test_r2"], metrics["test_mae"])
    return {name: len(frame) for name, frame in outputs.items()}


def main() -> int:
    """CLI entry point.

    Returns:
        Process exit code (0 on success, 1 on failure).
    """
    config = load_config()
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", config["pipeline"].get("log_level", "INFO")).upper(),
        format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
    )
    try:
        transform(config)
    except Exception as exc:  # noqa: BLE001 - surface any failure as exit code
        logger.exception("Transformation failed: %s", exc)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
