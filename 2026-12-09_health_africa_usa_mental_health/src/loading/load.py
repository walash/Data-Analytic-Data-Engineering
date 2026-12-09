"""Loading stage of the Africa & USA mental-health pipeline.

Creates a star-style schema in a SQLite database (default
``data/mental_health.db``) and loads the processed CSVs written by
``src/transformation/transform.py``:

* ``dim_country``             - country dimension (PK ``country_code``)
* ``dim_indicator``           - indicator dimension (PK ``indicator_code``)
* ``fact_mh_indicator``       - WHO observations, one row per country/indicator/year
* ``fact_health_expenditure`` - World Bank spending, one row per country/year
* ``mart_country_profile``    - wide latest-value profile per country

The load is idempotent: tables are dropped and recreated on each run inside
a single transaction, so a failed load never leaves a half-written database.
The database path can be overridden with the ``MH_DB_PATH`` environment
variable (used by Docker to write to a named volume).
"""

import logging
import os
import sqlite3
import sys
from pathlib import Path
from typing import Dict, Optional

import pandas as pd
import yaml

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG = PROJECT_ROOT / "config" / "config.yaml"

logger = logging.getLogger("load")

INDICATOR_UNITS = {
    "MH_10": ("Mental health outpatient facilities", "facilities per 100,000 population",
              "infrastructure"),
    "MH_6": ("Psychiatrists working in the mental health sector",
             "psychiatrists per 100,000 population", "workforce"),
    "MH_16": ("Beds in mental hospitals", "beds per 100,000 population", "infrastructure"),
    "MH_12": ("Age-standardized suicide rate", "deaths per 100,000 population", "outcome"),
    "SDGSUICIDE": ("Crude suicide rate (SDG 3.4.2)", "deaths per 100,000 population",
                   "outcome"),
    "SH.XPD.GHED.GD.ZS": ("Domestic general government health expenditure",
                          "% of GDP", "financing"),
}

SCHEMA = {
    "dim_country": """
        CREATE TABLE dim_country (
            country_code TEXT PRIMARY KEY,
            country_name TEXT NOT NULL,
            region       TEXT NOT NULL,
            sub_region   TEXT NOT NULL,
            is_usa       INTEGER NOT NULL CHECK (is_usa IN (0, 1))
        )""",
    "dim_indicator": """
        CREATE TABLE dim_indicator (
            indicator_code TEXT PRIMARY KEY,
            indicator_name TEXT NOT NULL,
            description    TEXT NOT NULL,
            unit           TEXT NOT NULL,
            category       TEXT NOT NULL,
            source         TEXT NOT NULL
        )""",
    "fact_mh_indicator": """
        CREATE TABLE fact_mh_indicator (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            country_code   TEXT NOT NULL REFERENCES dim_country(country_code),
            indicator_code TEXT NOT NULL REFERENCES dim_indicator(indicator_code),
            year           INTEGER NOT NULL,
            value          REAL NOT NULL,
            low            REAL,
            high           REAL,
            interval_width REAL,
            has_interval   INTEGER NOT NULL DEFAULT 0,
            UNIQUE (country_code, indicator_code, year)
        )""",
    "fact_health_expenditure": """
        CREATE TABLE fact_health_expenditure (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            country_code   TEXT NOT NULL REFERENCES dim_country(country_code),
            indicator_code TEXT NOT NULL REFERENCES dim_indicator(indicator_code),
            year           INTEGER NOT NULL,
            value          REAL NOT NULL,
            yoy_change_pp  REAL,
            rolling_3y_avg REAL,
            UNIQUE (country_code, indicator_code, year)
        )""",
}

INDEXES = [
    "CREATE INDEX idx_mh_indicator_year ON fact_mh_indicator (indicator_code, year)",
    "CREATE INDEX idx_mh_country ON fact_mh_indicator (country_code)",
    "CREATE INDEX idx_exp_country_year ON fact_health_expenditure (country_code, year)",
]

DROP_ORDER = ["mart_country_profile", "fact_health_expenditure", "fact_mh_indicator",
              "dim_indicator", "dim_country"]


def load_config(path: Optional[str] = None) -> dict:
    """Load YAML configuration (explicit path > ``CONFIG_PATH`` > default)."""
    cfg_path = Path(path or os.environ.get("CONFIG_PATH", DEFAULT_CONFIG))
    if not cfg_path.is_absolute():
        cfg_path = PROJECT_ROOT / cfg_path
    with open(cfg_path, "r", encoding="utf-8") as handle:
        return yaml.safe_load(handle)


def resolve_db_path(cfg: dict) -> Path:
    """Return the database path, honouring the ``MH_DB_PATH`` override."""
    override = os.environ.get("MH_DB_PATH")
    path = Path(override) if override else PROJECT_ROOT / cfg["paths"]["database"]
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def read_processed(processed_dir: Path, name: str) -> pd.DataFrame:
    """Read a processed CSV, failing loudly if the transform stage did not run."""
    path = processed_dir / name
    if not path.exists():
        raise FileNotFoundError(f"Processed file missing: {path}. Run transform first.")
    return pd.read_csv(path)


def create_schema(conn: sqlite3.Connection) -> None:
    """Drop any existing pipeline tables and create the schema fresh."""
    for table in DROP_ORDER:
        conn.execute(f"DROP TABLE IF EXISTS {table}")
    for table, ddl in SCHEMA.items():
        conn.execute(ddl)
        logger.debug("Created table %s", table)


def build_indicator_dim(cfg: dict) -> pd.DataFrame:
    """Build the indicator dimension from config plus static unit metadata."""
    rows = []
    sources = cfg["data_sources"]
    for key in ("who_gho", "worldbank"):
        for code, name in sources[key]["indicators"].items():
            description, unit, category = INDICATOR_UNITS.get(code, (name, "unknown", "other"))
            rows.append({"indicator_code": code, "indicator_name": name,
                         "description": description, "unit": unit,
                         "category": category, "source": sources[key]["source_label"]})
    return pd.DataFrame(rows)


def insert_frame(conn: sqlite3.Connection, table: str, df: pd.DataFrame) -> int:
    """Insert a dataframe into an existing table using parameterised SQL.

    NaN values are converted to SQL NULL.
    """
    clean = df.astype(object).where(pd.notna(df), None)
    columns = list(clean.columns)
    param_marks = ", ".join("?" for _ in columns)
    sql = f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({param_marks})"
    conn.executemany(sql, clean.itertuples(index=False, name=None))
    return len(clean)


def load(config_path: Optional[str] = None) -> Dict[str, int]:
    """Run the loading stage.

    Returns:
        Mapping of table name to row count after loading.
    """
    cfg = load_config(config_path)
    logging.basicConfig(
        level=getattr(logging, os.environ.get(
            "LOG_LEVEL", cfg["pipeline"].get("log_level", "INFO")).upper(), logging.INFO),
        format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
    )
    processed_dir = PROJECT_ROOT / cfg["paths"]["processed_dir"]
    db_path = resolve_db_path(cfg)

    dim_country = read_processed(processed_dir, "dim_country.csv")
    who = read_processed(processed_dir, "who_indicators_clean.csv")
    spend = read_processed(processed_dir, "health_expenditure_clean.csv")
    profile = read_processed(processed_dir, "country_profile.csv")
    dim_indicator = build_indicator_dim(cfg)

    fact_mh = who[["country_code", "indicator_code", "year", "value", "low", "high",
                   "interval_width", "has_interval"]]
    fact_exp = spend[["country_code", "indicator_code", "year", "value",
                      "yoy_change_pp", "rolling_3y_avg"]]

    counts: Dict[str, int] = {}
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        with conn:
            create_schema(conn)
            counts["dim_country"] = insert_frame(conn, "dim_country", dim_country)
            counts["dim_indicator"] = insert_frame(conn, "dim_indicator", dim_indicator)
            counts["fact_mh_indicator"] = insert_frame(conn, "fact_mh_indicator", fact_mh)
            counts["fact_health_expenditure"] = insert_frame(
                conn, "fact_health_expenditure", fact_exp)
            profile.to_sql("mart_country_profile", conn, index=False, if_exists="replace")
            counts["mart_country_profile"] = len(profile)
            for ddl in INDEXES:
                conn.execute(ddl)
        violations = conn.execute("PRAGMA foreign_key_check").fetchall()
        if violations:
            raise sqlite3.IntegrityError(f"Foreign key violations: {violations[:5]}")
    finally:
        conn.close()

    for table, rows in counts.items():
        logger.info("Loaded %-25s %5d rows", table, rows)
    logger.info("Database ready at %s", db_path)
    return counts


def main() -> int:
    """CLI entry point."""
    try:
        counts = load()
    except (FileNotFoundError, sqlite3.Error) as exc:
        logger.error("Load failed: %s", exc)
        return 1
    logger.info("Load complete: %s", counts)
    return 0


if __name__ == "__main__":
    sys.exit(main())
