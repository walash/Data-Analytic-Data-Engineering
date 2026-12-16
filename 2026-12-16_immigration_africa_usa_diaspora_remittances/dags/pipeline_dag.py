"""Apache Airflow DAG for the Africa-USA Diaspora Remittances pipeline.

Runs Monday, Wednesday and Friday at 06:00:

    ingest_data -> transform_data -> load_data -> generate_report

Each task is a PythonOperator calling the corresponding project module.
generate_report queries data/remittances.db and writes a plain-text
summary to data/processed/pipeline_report.txt.
"""

import logging
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path

from airflow import DAG
from airflow.operators.python import PythonOperator

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.ingestion.ingest import ingest  # noqa: E402
from src.loading.load import DB_PATH, load  # noqa: E402
from src.transformation.transform import transform  # noqa: E402

logger = logging.getLogger("remittances_pipeline")
REPORT_PATH = PROJECT_ROOT / "data" / "processed" / "pipeline_report.txt"


def run_ingestion(**context):
    """Fetch World Bank remittance indicators into data/raw/."""
    result = ingest()
    context["ti"].xcom_push(key="ingest_counts", value=result)
    return result


def run_transformation(**context):
    """Clean and enrich raw data into data/processed/."""
    result = transform()
    context["ti"].xcom_push(key="transform_result", value=result)
    return result


def run_loading(**context):
    """Load processed data into the SQLite database."""
    result = load()
    context["ti"].xcom_push(key="load_counts", value=result)
    return result


def generate_report(db_path=DB_PATH, report_path=REPORT_PATH, **context):
    """Write a text report with table counts and 2023 top recipients."""
    with sqlite3.connect(db_path) as conn:
        counts = {
            table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in ("country_dim", "remittances_fact", "yearly_summary")
        }
        latest_year = conn.execute(
            "SELECT MAX(year) FROM remittances_fact").fetchone()[0]
        top = conn.execute(
            """SELECT country_name, remittances_billion_usd
               FROM remittances_fact
               WHERE year = ? AND region <> 'USA'
               ORDER BY remittances_usd DESC LIMIT 5""",
            (latest_year,)).fetchall()
        total = conn.execute(
            """SELECT total_africa_remittances_usd FROM yearly_summary
               WHERE year = ?""", (latest_year,)).fetchone()

    lines = [
        "Africa-USA Diaspora Remittances - Pipeline Report",
        f"Generated: {datetime.utcnow().isoformat(timespec='seconds')}Z",
        "",
        "Table row counts:",
    ]
    lines += [f"  {name}: {count}" for name, count in counts.items()]
    lines += ["", f"Top 5 African recipients in {latest_year}:"]
    lines += [f"  {i}. {name}: ${bn:,.2f}B"
              for i, (name, bn) in enumerate(top, start=1)]
    if total:
        lines += ["", f"Total African remittances {latest_year}: "
                      f"${total[0] / 1e9:,.2f}B"]

    report_path = Path(report_path)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    logger.info("Report written to %s", report_path)
    return str(report_path)


default_args = {
    "owner": "data_engineering",
    "depends_on_past": False,
    "start_date": datetime(2026, 12, 1),
    "retries": 2,
    "retry_delay": timedelta(minutes=5),
    "email_on_failure": False,
    "email_on_retry": False,
}

with DAG(
    dag_id="remittances_pipeline",
    description="Africa-USA diaspora remittances ETL (World Bank WDI)",
    default_args=default_args,
    schedule_interval="0 6 * * 1,3,5",
    catchup=False,
    max_active_runs=1,
    tags=["immigration", "remittances", "africa", "usa"],
) as dag:
    ingest_task = PythonOperator(
        task_id="ingest_data", python_callable=run_ingestion)
    transform_task = PythonOperator(
        task_id="transform_data", python_callable=run_transformation)
    load_task = PythonOperator(
        task_id="load_data", python_callable=run_loading)
    report_task = PythonOperator(
        task_id="generate_report", python_callable=generate_report)

    ingest_task >> transform_task >> load_task >> report_task
