"""Airflow DAG orchestrating the Africa-USA aviation connectivity pipeline.

Task flow (weekly)::

    ingest_data -> transform_data -> load_data -> generate_report

Each task imports and runs the corresponding project module, so the DAG
contains no business logic of its own. Place the project directory (or a
symlink to it) under the Airflow ``dags/`` folder, or set the
``AVIATION_PROJECT_ROOT`` environment variable to its absolute path.

Apache Airflow is intentionally not listed in ``requirements.txt``; install
it separately following the official constraints-file instructions.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path

from airflow import DAG
from airflow.operators.python import PythonOperator

PROJECT_ROOT = Path(
    os.getenv("AVIATION_PROJECT_ROOT", Path(__file__).resolve().parents[1])
)
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

logger = logging.getLogger("aviation_analytics_pipeline")

default_args = {
    "owner": "data-engineering",
    "depends_on_past": False,
    "email_on_failure": False,
    "email_on_retry": False,
    "retries": 2,
    "retry_delay": timedelta(minutes=5),
}


def run_ingestion(**_context) -> None:
    """Download OurAirports and World Bank data into data/raw/."""
    from src.ingestion import ingest

    config = ingest.load_config()
    ingest.ingest(config)


def run_transformation(**_context) -> None:
    """Clean and enrich raw data into data/processed/."""
    from src.transformation import transform

    transform.transform(transform.load_config())


def run_loading(**context) -> None:
    """Load processed CSVs into SQLite and push row counts to XCom."""
    from src.loading import load

    counts = load.load(load.load_config())
    context["ti"].xcom_push(key="row_counts", value=counts)


def generate_report(**context) -> str:
    """Write a plain-text summary of the freshly loaded database.

    The report lists table row counts, the latest-year passenger volumes
    and the USA-to-Africa passenger ratio, and is saved to the path set in
    ``paths.report_path``.
    """
    from src.loading import load

    config = load.load_config()
    db_path = PROJECT_ROOT / config["paths"]["database_path"]
    report_path = PROJECT_ROOT / config["paths"]["report_path"]
    lines = [
        "Aviation Analytics Pipeline Report",
        f"Run date: {context.get('ds', datetime.utcnow().date().isoformat())}",
        "",
        "Table row counts:",
    ]
    with sqlite3.connect(db_path) as conn:
        for table in load.SCHEMA:
            count = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            lines.append(f"  {table:<22} {count:>6}")
        latest_year = conn.execute(
            "SELECT MAX(year) FROM passenger_traffic").fetchone()[0]
        lines += ["", f"Passengers carried in {latest_year}:"]
        rows = conn.execute(
            "SELECT country_name, passengers_carried, index_vs_2019 "
            "FROM passenger_traffic WHERE year = ? "
            "ORDER BY passengers_carried DESC", (latest_year,)).fetchall()
        for name, pax, idx in rows:
            idx_txt = f"{idx * 100:.0f}% of 2019" if idx is not None else "n/a"
            lines.append(f"  {name:<20} {pax:>14,}  ({idx_txt})")
        usa, africa = conn.execute(
            "SELECT SUM(CASE WHEN region='USA' THEN passengers_carried END), "
            "SUM(CASE WHEN region='Africa' THEN passengers_carried END) "
            "FROM passenger_traffic WHERE year = ?", (latest_year,)).fetchone()
    if africa:
        lines += ["", f"USA-to-Africa passenger ratio: {usa / africa:.1f}x"]
    report = "\n".join(lines)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(report, encoding="utf-8")
    logger.info("Report written to %s\n%s", report_path, report)
    return str(report_path)


with DAG(
    dag_id="aviation_analytics_pipeline",
    description="Africa-USA airport passenger traffic & connectivity ETL",
    default_args=default_args,
    start_date=datetime(2026, 1, 1),
    schedule_interval="@weekly",
    catchup=False,
    max_active_runs=1,
    tags=["transportation", "aviation", "africa", "usa"],
) as dag:
    ingest_data = PythonOperator(
        task_id="ingest_data", python_callable=run_ingestion)
    transform_data = PythonOperator(
        task_id="transform_data", python_callable=run_transformation)
    load_data = PythonOperator(
        task_id="load_data", python_callable=run_loading)
    report_task = PythonOperator(
        task_id="generate_report", python_callable=generate_report)

    ingest_data >> transform_data >> load_data >> report_task
