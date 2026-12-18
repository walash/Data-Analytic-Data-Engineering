"""Loading stage for the Africa-USA supply chain optimization pipeline.

Creates (or rebuilds) the SQLite database at ``data/supply_chain.db`` and
loads the processed CSVs produced by ``transform.py`` into five tables:

* ``countries`` - country dimension
* ``trade_metrics`` - exports, imports, openness and GDP per country-year
* ``lpi_scores`` - Logistics Performance Index survey observations
* ``supply_chain_enriched`` - merged panel with derived features
* ``ml_predictions`` - next-year export forecasts from the regression model

Tables are dropped and recreated on every run so the load is idempotent.

Usage::

    python src/loading/load.py
"""

from __future__ import annotations

import logging
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pandas as pd
import yaml

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG = PROJECT_ROOT / "config" / "config.yaml"

logger = logging.getLogger("load")

SCHEMA: dict[str, str] = {
    "countries": """
        CREATE TABLE countries (
            country_code TEXT PRIMARY KEY,
            iso2_code    TEXT NOT NULL,
            country_name TEXT NOT NULL,
            region       TEXT NOT NULL
        )""",
    "trade_metrics": """
        CREATE TABLE trade_metrics (
            country_code    TEXT NOT NULL REFERENCES countries(country_code),
            year            INTEGER NOT NULL,
            exports_pct_gdp REAL,
            imports_pct_gdp REAL,
            trade_openness  REAL,
            gdp_usd         REAL,
            PRIMARY KEY (country_code, year)
        )""",
    "lpi_scores": """
        CREATE TABLE lpi_scores (
            country_code TEXT NOT NULL REFERENCES countries(country_code),
            year         INTEGER NOT NULL,
            lpi_score    REAL NOT NULL,
            PRIMARY KEY (country_code, year)
        )""",
    "supply_chain_enriched": """
        CREATE TABLE supply_chain_enriched (
            country_code                  TEXT NOT NULL REFERENCES countries(country_code),
            country_name                  TEXT,
            region                        TEXT,
            year                          INTEGER NOT NULL,
            exports_pct_gdp               REAL,
            imports_pct_gdp               REAL,
            trade_openness                REAL,
            gdp_usd                       REAL,
            lpi_survey_year               INTEGER,
            lpi_score                     REAL,
            trade_balance                 REAL,
            trade_balance_usd             REAL,
            log_gdp_usd                   REAL,
            lpi_normalized                REAL,
            trade_openness_normalized     REAL,
            supply_chain_efficiency_score REAL,
            efficiency_score_components   TEXT,
            exports_pct_gdp_next_year     REAL,
            exports_yoy_change            REAL,
            iso2_code                     TEXT,
            PRIMARY KEY (country_code, year)
        )""",
    "ml_predictions": """
        CREATE TABLE ml_predictions (
            country_code                        TEXT NOT NULL REFERENCES countries(country_code),
            year                                INTEGER NOT NULL,
            prediction_year                     INTEGER NOT NULL,
            lpi_score                           REAL,
            log_gdp_usd                         REAL,
            exports_pct_gdp_next_year           REAL,
            predicted_exports_pct_gdp_next_year REAL,
            residual                            REAL,
            model_type                          TEXT,
            PRIMARY KEY (country_code, year)
        )""",
}

SOURCE_FILES: dict[str, str] = {
    "countries": "countries.csv",
    "trade_metrics": "trade_metrics.csv",
    "lpi_scores": "lpi_scores.csv",
    "supply_chain_enriched": "supply_chain_enriched.csv",
    "ml_predictions": "ml_predictions.csv",
}

INDEXES: list[str] = [
    "CREATE INDEX idx_trade_year ON trade_metrics(year)",
    "CREATE INDEX idx_lpi_year ON lpi_scores(year)",
    "CREATE INDEX idx_enriched_year ON supply_chain_enriched(year)",
    "CREATE INDEX idx_enriched_region ON supply_chain_enriched(region)",
]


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


def create_schema(conn: sqlite3.Connection) -> None:
    """Drop and recreate every table defined in :data:`SCHEMA`.

    Args:
        conn: Open SQLite connection.
    """
    cur = conn.cursor()
    for table in reversed(list(SCHEMA)):
        cur.execute(f"DROP TABLE IF EXISTS {table}")
    for table, ddl in SCHEMA.items():
        cur.execute(ddl)
        logger.info("Created table %s", table)
    conn.commit()


def load_table(conn: sqlite3.Connection, table: str, csv_path: Path) -> int:
    """Insert a processed CSV into an existing table.

    Only columns that exist in both the CSV and the table are inserted, so
    the DDL remains the single source of truth for the schema.

    Args:
        conn: Open SQLite connection.
        table: Target table name.
        csv_path: Processed CSV file.

    Returns:
        Number of rows inserted.

    Raises:
        FileNotFoundError: If the CSV does not exist.
    """
    if not csv_path.exists():
        raise FileNotFoundError(f"Processed file missing: {csv_path}. Run transform.py first.")
    df = pd.read_csv(csv_path)
    table_cols = [row[1] for row in conn.execute(f"PRAGMA table_info({table})")]
    df = df[[c for c in table_cols if c in df.columns]]
    df = df.astype(object).where(pd.notna(df), None)
    placeholders = ", ".join("?" for _ in df.columns)
    conn.executemany(
        f"INSERT INTO {table} ({', '.join(df.columns)}) VALUES ({placeholders})",
        df.itertuples(index=False, name=None),
    )
    conn.commit()
    logger.info("Loaded %d rows into %s", len(df), table)
    return len(df)


def load(config: dict[str, Any] | None = None) -> dict[str, int]:
    """Run the full loading stage.

    Args:
        config: Parsed configuration; loaded from disk when omitted.

    Returns:
        Mapping of table name to row count loaded.
    """
    config = config or load_config()
    processed_dir = PROJECT_ROOT / config["paths"]["processed_data_dir"]
    db_path = PROJECT_ROOT / config["paths"]["database_path"]
    db_path.parent.mkdir(parents=True, exist_ok=True)

    counts: dict[str, int] = {}
    with sqlite3.connect(db_path) as conn:
        conn.execute("PRAGMA foreign_keys = ON")
        create_schema(conn)
        for table, filename in SOURCE_FILES.items():
            counts[table] = load_table(conn, table, processed_dir / filename)
        for statement in INDEXES:
            conn.execute(statement)
        conn.commit()
    logger.info("Database ready at %s: %s", db_path, counts)
    return counts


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
        load(config)
    except Exception as exc:  # noqa: BLE001 - surface any failure as exit code
        logger.exception("Loading failed: %s", exc)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
