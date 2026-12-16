"""Loading module for the Africa-USA Diaspora Remittances pipeline.

Loads data/processed/remittances_processed.csv into a SQLite star schema
at data/remittances.db:

* country_dim       (country_code, country_name, region, continent)
* remittances_fact  (country_code, country_name, region, year,
                     remittances_usd, remittances_billion_usd,
                     yoy_growth_pct)
* yearly_summary    (year, total_africa_remittances_usd, top_recipient,
                     avg_growth_pct)  -- African countries only

The load is idempotent: tables are dropped and recreated on every run.

Usage:
    python src/loading/load.py
"""

import logging
import os
import sqlite3
from pathlib import Path

import pandas as pd

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("load")

PROJECT_ROOT = Path(__file__).resolve().parents[2]
PROCESSED_DIR = PROJECT_ROOT / "data" / "processed"
DB_PATH = Path(os.getenv("DB_PATH", PROJECT_ROOT / "data" / "remittances.db"))

SCHEMA = {
    "country_dim": """
        CREATE TABLE country_dim (
            country_code TEXT PRIMARY KEY,
            country_name TEXT NOT NULL,
            region       TEXT NOT NULL,
            continent    TEXT NOT NULL
        )""",
    "remittances_fact": """
        CREATE TABLE remittances_fact (
            country_code            TEXT    NOT NULL,
            country_name            TEXT    NOT NULL,
            region                  TEXT    NOT NULL,
            year                    INTEGER NOT NULL,
            remittances_usd         REAL    NOT NULL,
            remittances_billion_usd REAL    NOT NULL,
            yoy_growth_pct          REAL,
            PRIMARY KEY (country_code, year),
            FOREIGN KEY (country_code) REFERENCES country_dim(country_code)
        )""",
    "yearly_summary": """
        CREATE TABLE yearly_summary (
            year                          INTEGER PRIMARY KEY,
            total_africa_remittances_usd  REAL NOT NULL,
            top_recipient                 TEXT NOT NULL,
            avg_growth_pct                REAL
        )""",
}

INDEXES = [
    "CREATE INDEX idx_fact_year ON remittances_fact(year)",
    "CREATE INDEX idx_fact_region ON remittances_fact(region)",
]


def read_processed(processed_dir=PROCESSED_DIR):
    """Read the processed country-year CSV produced by transform.py."""
    path = Path(processed_dir) / "remittances_processed.csv"
    if not path.exists():
        raise FileNotFoundError(
            f"{path} not found - run src/transformation/transform.py first")
    df = pd.read_csv(path)
    logger.info("Read %d processed rows from %s", len(df), path)
    return df


def create_schema(conn):
    """Drop and recreate all tables and indexes."""
    cur = conn.cursor()
    for table in ("remittances_fact", "yearly_summary", "country_dim"):
        cur.execute(f"DROP TABLE IF EXISTS {table}")
    for ddl in SCHEMA.values():
        cur.execute(ddl)
    for ddl in INDEXES:
        cur.execute(ddl)
    conn.commit()
    logger.info("Schema created: %s", ", ".join(SCHEMA))


def build_country_dim(df):
    """Derive the country dimension from the fact data."""
    dim = (df[["country_code", "country_name", "region"]]
           .drop_duplicates("country_code")
           .sort_values("country_code")
           .copy())
    dim["continent"] = dim["region"].apply(
        lambda r: "North America" if r == "USA" else "Africa")
    return dim.reset_index(drop=True)


def build_yearly_summary(df):
    """Aggregate African (non-USA) remittances per year.

    avg_growth_pct is the median of country-level YoY growth rates; the
    median is used because small bases (e.g. Ghana 2010-2012) produce
    growth outliers of several hundred percent that distort a mean.
    """
    africa = df[df["region"] != "USA"]
    totals = africa.groupby("year", as_index=False).agg(
        total_africa_remittances_usd=("remittances_usd", "sum"),
        avg_growth_pct=("yoy_growth_pct", "median"))
    top = (africa.sort_values("remittances_usd", ascending=False)
                 .groupby("year", as_index=False).first()
                 .loc[:, ["year", "country_name"]]
                 .rename(columns={"country_name": "top_recipient"}))
    summary = totals.merge(top, on="year")
    summary["avg_growth_pct"] = summary["avg_growth_pct"].round(2)
    return summary[["year", "total_africa_remittances_usd",
                    "top_recipient", "avg_growth_pct"]]


def insert_dataframe(conn, table, df):
    """Insert a DataFrame into an existing table; NaN becomes NULL."""
    clean = df.astype(object).where(pd.notna(df), None)
    cols = list(clean.columns)
    sql = (f"INSERT INTO {table} ({', '.join(cols)}) "
           f"VALUES ({', '.join('?' for _ in cols)})")
    conn.executemany(sql, clean.itertuples(index=False, name=None))
    conn.commit()
    logger.info("Inserted %d rows into %s", len(clean), table)
    return len(clean)


def load(processed_dir=PROCESSED_DIR, db_path=DB_PATH):
    """Create the database and load all three tables.

    Returns {table_name: row_count}.
    """
    df = read_processed(processed_dir)
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    fact_cols = ["country_code", "country_name", "region", "year",
                 "remittances_usd", "remittances_billion_usd",
                 "yoy_growth_pct"]
    with sqlite3.connect(db_path) as conn:
        conn.execute("PRAGMA foreign_keys = ON")
        create_schema(conn)
        counts = {
            "country_dim": insert_dataframe(
                conn, "country_dim", build_country_dim(df)),
            "remittances_fact": insert_dataframe(
                conn, "remittances_fact", df[fact_cols]),
            "yearly_summary": insert_dataframe(
                conn, "yearly_summary", build_yearly_summary(df)),
        }
    logger.info("Load complete into %s: %s", db_path, counts)
    return counts


def main():
    """CLI entry point."""
    load()


if __name__ == "__main__":
    main()
