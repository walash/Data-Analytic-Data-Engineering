"""Loading stage of the Africa-USA aviation connectivity pipeline.

Creates the SQLite database ``data/aviation_analytics.db`` and loads the
processed CSVs produced by ``src/transformation/transform.py`` into:

* ``airports``             - one row per large/medium airport
* ``passenger_traffic``    - passengers carried per country-year
* ``freight_traffic``      - air freight (million ton-km) per country-year
* ``country_connectivity`` - airport counts and passengers per airport

Tables are dropped and recreated on each run so the load is idempotent.

Usage::

    python src/loading/load.py
"""

from __future__ import annotations

import logging
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any, Dict

import pandas as pd
import yaml

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG = PROJECT_ROOT / "config" / "config.yaml"

logger = logging.getLogger("loading")

SCHEMA: Dict[str, str] = {
    "airports": """
        CREATE TABLE airports (
            id                INTEGER PRIMARY KEY,
            ident             TEXT NOT NULL UNIQUE,
            type              TEXT NOT NULL,
            name              TEXT NOT NULL,
            latitude_deg      REAL NOT NULL,
            longitude_deg     REAL NOT NULL,
            elevation_ft      REAL,
            continent         TEXT,
            iso_country       TEXT NOT NULL,
            iso_region        TEXT,
            municipality      TEXT,
            scheduled_service INTEGER NOT NULL DEFAULT 0,
            icao_code         TEXT,
            iata_code         TEXT,
            region            TEXT NOT NULL CHECK (region IN ('Africa', 'USA')),
            country_name      TEXT
        )""",
    "passenger_traffic": """
        CREATE TABLE passenger_traffic (
            country_code       TEXT NOT NULL,
            country_name       TEXT NOT NULL,
            region             TEXT NOT NULL,
            year               INTEGER NOT NULL,
            passengers_carried INTEGER NOT NULL,
            yoy_change         REAL,
            yoy_growth_pct     REAL,
            index_vs_2019      REAL,
            PRIMARY KEY (country_code, year)
        )""",
    "freight_traffic": """
        CREATE TABLE freight_traffic (
            country_code   TEXT NOT NULL,
            country_name   TEXT NOT NULL,
            region         TEXT NOT NULL,
            year           INTEGER NOT NULL,
            freight_mtkm   REAL NOT NULL,
            yoy_change     REAL,
            yoy_growth_pct REAL,
            index_vs_2019  REAL,
            PRIMARY KEY (country_code, year)
        )""",
    "country_connectivity": """
        CREATE TABLE country_connectivity (
            iso_country                TEXT PRIMARY KEY,
            country_name               TEXT,
            region                     TEXT NOT NULL,
            total_airports             INTEGER NOT NULL,
            large_airports             INTEGER NOT NULL,
            medium_airports            INTEGER NOT NULL,
            scheduled_service_airports INTEGER NOT NULL,
            passengers_carried         REAL,
            passenger_year             REAL,
            passengers_per_airport     REAL
        )""",
}

SOURCE_FILES = {
    "airports": "airports_clean.csv",
    "passenger_traffic": "passenger_traffic.csv",
    "freight_traffic": "freight_traffic.csv",
    "country_connectivity": "country_connectivity.csv",
}

INDEXES = [
    "CREATE INDEX idx_airports_country ON airports (iso_country)",
    "CREATE INDEX idx_airports_region ON airports (region)",
    "CREATE INDEX idx_passenger_year ON passenger_traffic (year)",
    "CREATE INDEX idx_freight_year ON freight_traffic (year)",
]


def load_config(path: Path | str | None = None) -> Dict[str, Any]:
    """Load the YAML config (``CONFIG_PATH`` env var overrides default)."""
    cfg_path = Path(path or os.getenv("CONFIG_PATH") or DEFAULT_CONFIG)
    if not cfg_path.is_absolute():
        cfg_path = PROJECT_ROOT / cfg_path
    with open(cfg_path, "r", encoding="utf-8") as handle:
        return yaml.safe_load(handle)


def create_schema(conn: sqlite3.Connection) -> None:
    """Drop and recreate all tables and indexes."""
    cur = conn.cursor()
    for table, ddl in SCHEMA.items():
        cur.execute(f"DROP TABLE IF EXISTS {table}")
        cur.execute(ddl)
    for ddl in INDEXES:
        cur.execute(ddl)
    conn.commit()
    logger.info("Schema created: %s", ", ".join(SCHEMA))


def load_table(conn: sqlite3.Connection, table: str, csv_path: Path) -> int:
    """Append a processed CSV into an existing table.

    Only columns declared in the schema are inserted, so extra CSV columns
    never break the load.

    Returns:
        Number of rows inserted.
    """
    if not csv_path.exists():
        raise FileNotFoundError(f"Processed file missing: {csv_path}")
    df = pd.read_csv(csv_path, keep_default_na=False,
                     na_values=[""], low_memory=False)
    columns = [row[1] for row in conn.execute(f"PRAGMA table_info({table})")]
    df = df[[c for c in columns if c in df.columns]]
    df = df.astype(object).where(pd.notna(df), None)
    bind_params = ", ".join("?" for _ in df.columns)
    sql = (f"INSERT INTO {table} ({', '.join(df.columns)}) "
           f"VALUES ({bind_params})")
    conn.executemany(sql, df.itertuples(index=False, name=None))
    conn.commit()
    logger.info("Loaded %d rows into %s", len(df), table)
    return len(df)


def load(config: Dict[str, Any]) -> Dict[str, int]:
    """Create the database and load every processed dataset.

    Returns:
        Mapping of table name to row count loaded.
    """
    processed = PROJECT_ROOT / config["paths"]["processed_data_dir"]
    db_path = PROJECT_ROOT / config["paths"]["database_path"]
    db_path.parent.mkdir(parents=True, exist_ok=True)
    counts: Dict[str, int] = {}
    with sqlite3.connect(db_path) as conn:
        create_schema(conn)
        for table, filename in SOURCE_FILES.items():
            counts[table] = load_table(conn, table, processed / filename)
    logger.info("Database ready at %s: %s", db_path, counts)
    return counts


def main() -> int:
    """CLI entry point."""
    config = load_config()
    log_cfg = config.get("logging", {})
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", log_cfg.get("level", "INFO")).upper(),
        format=log_cfg.get("format", "%(asctime)s %(levelname)s %(message)s"),
    )
    try:
        load(config)
    except (FileNotFoundError, sqlite3.Error, KeyError) as exc:
        logger.error("Loading failed: %s", exc)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
