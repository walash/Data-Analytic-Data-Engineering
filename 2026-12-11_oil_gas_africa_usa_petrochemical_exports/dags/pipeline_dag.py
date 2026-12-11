"""Apache Airflow DAG for the Africa & USA petrochemical exports pipeline.

Task flow::

    ingest_data >> transform_data >> load_data >> generate_report

Install Airflow separately (it is intentionally NOT in requirements.txt because
its pinned constraints conflict with the analysis stack)::

    pip install "apache-airflow==2.9.3" \
        --constraint "https://raw.githubusercontent.com/apache/airflow/constraints-2.9.3/constraints-3.11.txt"

Then copy or symlink this file into ``$AIRFLOW_HOME/dags`` and set the
``PETROCHEM_PROJECT_ROOT`` environment variable to the project directory.
"""

from __future__ import annotations

import os
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from airflow import DAG
from airflow.operators.python import PythonOperator

PROJECT_ROOT = Path(os.environ.get("PETROCHEM_PROJECT_ROOT", Path(__file__).resolve().parents[1]))
for sub in ("src/ingestion", "src/transformation", "src/loading"):
    path = str(PROJECT_ROOT / sub)
    if path not in sys.path:
        sys.path.insert(0, path)

DB_PATH = PROJECT_ROOT / "data" / "petrochemical_exports.db"
REPORTS_DIR = PROJECT_ROOT / "reports"


def run_ingest(**_context) -> dict:
    from ingest import ingest

    manifest = ingest(dry_run=False)
    return manifest["sources"]


def run_transform(**_context) -> dict:
    from transform import transform

    return transform()


def run_load(**_context) -> dict:
    from load import load

    counts = load()
    if counts.get("fact_petrochemical", 0) == 0:
        raise ValueError("fact_petrochemical loaded 0 rows - aborting downstream report")
    return counts


def generate_report(**context) -> str:
    """Write a Markdown summary of the latest data to reports/."""
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    try:
        latest_year = conn.execute("SELECT MAX(year) FROM fact_petrochemical").fetchone()[0]
        leaders = conn.execute(
            """SELECT country, petrochemical_export_value_musd, ROUND(share_of_year_exports_pct, 2)
               FROM fact_petrochemical WHERE year = ?
               ORDER BY petrochemical_export_value_musd DESC""",
            (latest_year,),
        ).fetchall()
        regional = conn.execute(
            """SELECT region_group, petrochemical_export_value_musd, crude_oil_production_kbd,
                      ROUND(export_value_yoy_pct, 2)
               FROM regional_summary WHERE year = ? ORDER BY region_group""",
            (latest_year,),
        ).fetchall()
        row_counts = {
            table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in ("dim_country", "fact_petrochemical", "worldbank_indicators", "regional_summary")
        }
    finally:
        conn.close()

    lines = [
        "# Africa & USA Petrochemical Exports - Pipeline Report",
        "",
        f"- Generated (UTC): {datetime.now(timezone.utc).isoformat(timespec='seconds')}",
        f"- Airflow run: {context.get('run_id', 'manual')}",
        f"- Latest data year: {latest_year}",
        "",
        "## Table row counts",
        "",
        "| Table | Rows |",
        "|---|---|",
    ]
    lines += [f"| {t} | {n} |" for t, n in row_counts.items()]
    lines += ["", f"## Export leaderboard ({latest_year})", "",
              "| Country | Exports (USD m) | Share (%) |", "|---|---|---|"]
    lines += [f"| {c} | {v:,.0f} | {s} |" for c, v, s in leaders]
    lines += ["", f"## Regional summary ({latest_year})", "",
              "| Region | Exports (USD m) | Crude (kb/d) | Exports YoY (%) |", "|---|---|---|---|"]
    lines += [f"| {r} | {v:,.0f} | {k:,.0f} | {y} |" for r, v, k, y in regional]

    report_path = REPORTS_DIR / f"pipeline_report_{datetime.now(timezone.utc):%Y%m%d}.md"
    report_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return str(report_path)


default_args = {
    "owner": "data-engineering",
    "depends_on_past": False,
    "email_on_failure": False,
    "email_on_retry": False,
    "retries": 2,
    "retry_delay": timedelta(minutes=5),
    "execution_timeout": timedelta(minutes=30),
}

with DAG(
    dag_id="africa_usa_petrochemical_exports_pipeline",
    description="Ingest, transform and load Africa/USA petrochemical export data, then report",
    default_args=default_args,
    start_date=datetime(2026, 12, 1),
    schedule="@monthly",
    catchup=False,
    max_active_runs=1,
    tags=["oil_gas", "petrochemicals", "africa", "usa", "worldbank"],
) as dag:
    ingest_task = PythonOperator(task_id="ingest_data", python_callable=run_ingest)
    transform_task = PythonOperator(task_id="transform_data", python_callable=run_transform)
    load_task = PythonOperator(task_id="load_data", python_callable=run_load)
    report_task = PythonOperator(task_id="generate_report", python_callable=generate_report)

    ingest_task >> transform_task >> load_task >> report_task
