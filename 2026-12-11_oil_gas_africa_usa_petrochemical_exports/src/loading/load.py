"""Loading stage: load processed CSVs into a SQLite analytical database.

Creates (or rebuilds) ``data/petrochemical_exports.db`` with tables:
    dim_country, fact_petrochemical, worldbank_indicators,
    regional_summary, pipeline_runs (audit log)
"""

from __future__ import annotations

import argparse
import logging
import os
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pandas as pd
import yaml

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG = PROJECT_ROOT / "config" / "config.yaml"

logger = logging.getLogger("load")

SCHEMA = {
    "dim_country": """
        CREATE TABLE dim_country (
            country_code        TEXT PRIMARY KEY,
            country_name        TEXT NOT NULL UNIQUE,
            region              TEXT NOT NULL,
            is_opec_member_2023 INTEGER NOT NULL DEFAULT 0
        )""",
    "fact_petrochemical": """
        CREATE TABLE fact_petrochemical (
            country_code                    TEXT NOT NULL REFERENCES dim_country(country_code),
            country                         TEXT NOT NULL,
            region                          TEXT NOT NULL,
            region_group                    TEXT NOT NULL,
            year                            INTEGER NOT NULL,
            crude_oil_production_kbd        REAL,
            petrochemical_export_value_musd REAL,
            refinery_capacity_kbd           REAL,
            natural_gas_production_bcm      REAL,
            electricity_from_oil_pct        REAL,
            fuel_exports_pct_merchandise    REAL,
            gdp_current_usd                 REAL,
            oil_rents_pct_gdp               REAL,
            gdp_billion_usd                 REAL,
            refining_coverage_ratio         REAL,
            export_value_per_kbd_musd       REAL,
            petrochem_exports_pct_gdp       REAL,
            export_value_yoy_pct            REAL,
            crude_production_yoy_pct        REAL,
            gas_production_yoy_pct          REAL,
            export_index_2015_100           REAL,
            share_of_year_exports_pct       REAL,
            PRIMARY KEY (country_code, year)
        )""",
    "worldbank_indicators": """
        CREATE TABLE worldbank_indicators (
            country_code   TEXT NOT NULL REFERENCES dim_country(country_code),
            country_name   TEXT NOT NULL,
            region         TEXT NOT NULL,
            indicator_code TEXT NOT NULL,
            indicator_name TEXT NOT NULL,
            year           INTEGER NOT NULL,
            value          REAL NOT NULL,
            PRIMARY KEY (country_code, indicator_code, year)
        )""",
    "regional_summary": """
        CREATE TABLE regional_summary (
            region_group                     TEXT NOT NULL,
            year                             INTEGER NOT NULL,
            countries                        INTEGER,
            crude_oil_production_kbd         REAL,
            petrochemical_export_value_musd  REAL,
            refinery_capacity_kbd            REAL,
            natural_gas_production_bcm       REAL,
            avg_oil_rents_pct_gdp            REAL,
            avg_fuel_exports_pct_merchandise REAL,
            export_value_yoy_pct             REAL,
            PRIMARY KEY (region_group, year)
        )""",
}

AUDIT_DDL = """
    CREATE TABLE IF NOT EXISTS pipeline_runs (
        run_id      INTEGER PRIMARY KEY AUTOINCREMENT,
        run_at_utc  TEXT NOT NULL,
        table_name  TEXT NOT NULL,
        rows_loaded INTEGER NOT NULL
    )"""

INDEXES = [
    "CREATE INDEX IF NOT EXISTS idx_fact_year ON fact_petrochemical(year)",
    "CREATE INDEX IF NOT EXISTS idx_fact_region ON fact_petrochemical(region_group, year)",
    "CREATE INDEX IF NOT EXISTS idx_wb_indicator ON worldbank_indicators(indicator_name, year)",
]

TABLE_SOURCES = {
    "dim_country": "dim_country",
    "fact_petrochemical": "fact_country_year",
    "worldbank_indicators": "worldbank_long",
    "regional_summary": "regional_summary",
}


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


def create_schema(conn: sqlite3.Connection) -> None:
    """Drop and recreate analytical tables (idempotent full refresh)."""
    cur = conn.cursor()
    for table in reversed(list(SCHEMA)):
        cur.execute(f"DROP TABLE IF EXISTS {table}")
    for ddl in SCHEMA.values():
        cur.execute(ddl)
    cur.execute(AUDIT_DDL)
    conn.commit()


def table_columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [row[1] for row in conn.execute(f"PRAGMA table_info({table})")]


def load_table(conn: sqlite3.Connection, table: str, csv_path: Path) -> int:
    if not csv_path.exists():
        raise FileNotFoundError(f"Processed file missing: {csv_path}. Run transform first.")
    df = pd.read_csv(csv_path)
    cols = table_columns(conn, table)
    missing = [c for c in cols if c not in df.columns]
    if missing:
        raise ValueError(f"{csv_path.name} missing columns for {table}: {missing}")
    df = df[cols].astype(object).where(pd.notna(df[cols]), None)
    placeholders = ",".join("?" for _ in cols)
    conn.executemany(
        f"INSERT INTO {table} ({','.join(cols)}) VALUES ({placeholders})",
        df.itertuples(index=False, name=None),
    )
    return len(df)


def load(config_path: str | None = None) -> dict[str, int]:
    config = load_config(config_path)
    setup_logging(config["pipeline"].get("log_level", "INFO"))
    processed = PROJECT_ROOT / config["paths"]["processed_dir"]
    db_path = PROJECT_ROOT / config["paths"]["database"]
    db_path.parent.mkdir(parents=True, exist_ok=True)

    counts: dict[str, int] = {}
    run_at = datetime.now(timezone.utc).isoformat()
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        create_schema(conn)
        for table, key in TABLE_SOURCES.items():
            counts[table] = load_table(conn, table, processed / config["processed_files"][key])
            conn.execute("INSERT INTO pipeline_runs (run_at_utc, table_name, rows_loaded) VALUES (?,?,?)",
                         (run_at, table, counts[table]))
            logger.info("Loaded %-22s %5d rows", table, counts[table])
        for stmt in INDEXES:
            conn.execute(stmt)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    logger.info("Database ready at %s", db_path)
    return counts


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Load processed data into SQLite")
    parser.add_argument("--config", default=None, help="path to config.yaml")
    args = parser.parse_args(argv)
    try:
        load(args.config)
    except Exception as exc:  # noqa: BLE001
        logger.exception("Loading failed: %s", exc)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
