"""Airflow DAG orchestrating the Africa & USA mental-health pipeline.

Task graph::

    ingest_data >> transform_data >> load_data >> generate_report

* ``ingest_data``     - pulls WHO GHO and World Bank data into ``data/raw/``
* ``transform_data``  - cleans and enriches into ``data/processed/``
* ``load_data``       - rebuilds the SQLite warehouse ``data/mental_health.db``
* ``generate_report`` - writes a Markdown summary (``data/pipeline_report.md``)
  with row counts and headline Africa-vs-USA metrics, and fails the run if
  any core table is empty.

Schedule: 06:00 UTC every Monday, Wednesday and Friday.

Deploy by copying (or symlinking) the whole project into the Airflow
``dags_folder`` or by setting ``MH_PROJECT_ROOT`` to the project location.
"""

import os
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path

from airflow import DAG
from airflow.operators.python import PythonOperator

PROJECT_ROOT = Path(os.environ.get("MH_PROJECT_ROOT", Path(__file__).resolve().parents[1]))
for sub in ("src/ingestion", "src/transformation", "src/loading"):
    path = str(PROJECT_ROOT / sub)
    if path not in sys.path:
        sys.path.insert(0, path)

CORE_TABLES = ["dim_country", "dim_indicator", "fact_mh_indicator",
               "fact_health_expenditure", "mart_country_profile"]

default_args = {
    "owner": "data-engineering",
    "depends_on_past": False,
    "email_on_failure": False,
    "email_on_retry": False,
    "retries": 3,
    "retry_delay": timedelta(minutes=5),
    "retry_exponential_backoff": True,
    "max_retry_delay": timedelta(minutes=30),
    "execution_timeout": timedelta(minutes=30),
}


def run_ingest(**_context) -> dict:
    """Run the ingestion stage; raise so Airflow retries on failure."""
    import ingest

    return ingest.ingest()


def run_transform(**_context) -> dict:
    """Run the transformation stage."""
    import transform

    return transform.transform()


def run_load(**_context) -> dict:
    """Run the loading stage."""
    import load

    return load.load()


def _db_path() -> Path:
    """Resolve the warehouse path, honouring ``MH_DB_PATH``."""
    override = os.environ.get("MH_DB_PATH")
    return Path(override) if override else PROJECT_ROOT / "data" / "mental_health.db"


def generate_report(**context) -> str:
    """Write a Markdown run report and validate that core tables are populated.

    Returns:
        Path of the written report (pushed to XCom).
    """
    db_path = _db_path()
    if not db_path.exists():
        raise FileNotFoundError(f"Warehouse not found: {db_path}")

    with sqlite3.connect(db_path) as conn:
        counts = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                  for t in CORE_TABLES}
        empty = [t for t, n in counts.items() if n == 0]
        if empty:
            raise ValueError(f"Data quality check failed - empty tables: {empty}")

        psych = conn.execute(
            """SELECT
                   MAX(CASE WHEN country_code = 'USA' THEN psychiatrists_per_100k END),
                   AVG(CASE WHEN region = 'Africa' THEN psychiatrists_per_100k END)
               FROM mart_country_profile""").fetchone()
        top_suicide = conn.execute(
            """SELECT country_name, crude_suicide_rate_per_100k
               FROM mart_country_profile
               WHERE crude_suicide_rate_per_100k IS NOT NULL
               ORDER BY crude_suicide_rate_per_100k DESC LIMIT 3""").fetchall()
        spend = conn.execute(
            """SELECT
                   MAX(CASE WHEN country_code = 'USA' THEN govt_health_exp_pct_gdp END),
                   AVG(CASE WHEN region = 'Africa' THEN govt_health_exp_pct_gdp END)
               FROM mart_country_profile""").fetchone()

    run_id = context.get("run_id", "manual")
    lines = [
        "# Mental Health Africa & USA - Pipeline Report",
        "",
        f"* Run ID: `{run_id}`",
        f"* Generated (UTC): {datetime.utcnow():%Y-%m-%d %H:%M}",
        f"* Database: `{db_path.name}`",
        "",
        "## Table row counts",
        "",
        "| Table | Rows |",
        "|-------|------|",
    ]
    lines += [f"| {t} | {n} |" for t, n in counts.items()]
    lines += [
        "",
        "## Headline metrics",
        "",
        f"* Psychiatrists per 100k - USA: {psych[0]:.2f}, Africa average: {psych[1]:.3f}",
        f"* Govt health expenditure (% GDP) - USA: {spend[0]:.2f}, Africa average: {spend[1]:.2f}",
        "* Highest crude suicide rates: "
        + ", ".join(f"{name} ({rate:.1f})" for name, rate in top_suicide),
        "",
    ]
    report_path = db_path.parent / "pipeline_report.md"
    report_path.write_text("\n".join(lines), encoding="utf-8")
    return str(report_path)


with DAG(
    dag_id="africa_usa_mental_health_pipeline",
    description="WHO + World Bank mental-health ETL for Africa and the USA",
    default_args=default_args,
    start_date=datetime(2026, 12, 1),
    schedule_interval="0 6 * * 1,3,5",
    catchup=False,
    max_active_runs=1,
    tags=["health", "mental-health", "africa", "usa", "who", "worldbank"],
) as dag:
    ingest_task = PythonOperator(task_id="ingest_data", python_callable=run_ingest)
    transform_task = PythonOperator(task_id="transform_data", python_callable=run_transform)
    load_task = PythonOperator(task_id="load_data", python_callable=run_load)
    report_task = PythonOperator(task_id="generate_report", python_callable=generate_report)

    ingest_task >> transform_task >> load_task >> report_task
