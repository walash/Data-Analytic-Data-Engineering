"""Apache Airflow DAG for the Africa-USA supply chain optimization pipeline.

Orchestrates the weekly end-to-end workflow:

    ingest_data -> transform_data -> load_data -> generate_report

* ``ingest_data`` pulls four World Bank indicators (exports, imports, GDP, LPI)
  for Egypt, Ethiopia, Ghana, Kenya, Nigeria, South Africa and the USA.
* ``transform_data`` cleans the extracts, computes trade balance and the
  supply chain efficiency score, and trains the export forecasting model.
* ``load_data`` rebuilds the SQLite warehouse at ``data/supply_chain.db``.
* ``generate_report`` writes a plain-text summary to ``data/pipeline_report.txt``.

The project ``src`` directory is added to ``sys.path`` so the stage modules
resolve regardless of the Airflow worker's working directory.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path

from airflow import DAG
from airflow.operators.python import PythonOperator

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = PROJECT_ROOT / "src"
for _path in (str(PROJECT_ROOT), str(SRC_ROOT)):
    if _path not in sys.path:
        sys.path.insert(0, _path)


def _run_ingest(**_context) -> dict:
    """Run the ingestion stage.

    Returns:
        Mapping of raw file name to rows written.
    """
    from ingestion.ingest import ingest

    return ingest()


def _run_transform(**_context) -> dict:
    """Run the transformation and ML stage.

    Returns:
        Mapping of processed file name to rows written.
    """
    from transformation.transform import transform

    return transform()


def _run_load(**_context) -> dict:
    """Run the SQLite loading stage.

    Returns:
        Mapping of table name to rows loaded.
    """
    from loading.load import load

    return load()


def _generate_report(**_context) -> str:
    """Summarise the warehouse contents into ``data/pipeline_report.txt``.

    The report lists table row counts, the latest supply chain efficiency
    ranking and the regression model's hold-out metrics.

    Returns:
        Path of the written report as a string.
    """
    from loading.load import load_config

    config = load_config()
    db_path = PROJECT_ROOT / config["paths"]["database_path"]
    report_path = PROJECT_ROOT / config["paths"]["report_path"]
    metrics_path = PROJECT_ROOT / config["paths"]["processed_data_dir"] / "model_metrics.json"

    lines = [
        "Africa-USA Supply Chain Optimization - Pipeline Report",
        f"Generated: {datetime.utcnow().isoformat(timespec='seconds')}Z",
        "",
        "Table row counts:",
    ]
    with sqlite3.connect(db_path) as conn:
        tables = [
            "countries", "trade_metrics", "lpi_scores", "supply_chain_enriched", "ml_predictions",
        ]
        for table in tables:
            count = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            lines.append(f"  {table:<24} {count:>6}")
        lines += ["", "Supply chain efficiency ranking (latest year):"]
        rows = conn.execute(
            """
            SELECT country_name, year, supply_chain_efficiency_score, lpi_score, trade_openness
            FROM supply_chain_enriched
            WHERE year = (SELECT MAX(year) FROM supply_chain_enriched)
            ORDER BY supply_chain_efficiency_score DESC
            """
        ).fetchall()
        for rank, (name, year, score, lpi, openness) in enumerate(rows, start=1):
            openness_txt = f"{openness:.1f}%" if openness is not None else "n/a"
            lines.append(
                f"  {rank}. {name:<15} {year}  score={score:6.2f}  "
                f"LPI={lpi:.2f}  openness={openness_txt}"
            )

    if metrics_path.exists():
        metrics = json.loads(metrics_path.read_text(encoding="utf-8"))
        lines += [
            "",
            f"Model: {metrics['model_type']} -> {metrics['target']}",
            f"  test R2={metrics['test_r2']}  test MAE={metrics['test_mae']}  "
            f"n_labelled={metrics['n_labelled_rows']}",
        ]

    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return str(report_path)


default_args = {
    "owner": "data-engineering",
    "depends_on_past": False,
    "email_on_failure": False,
    "email_on_retry": False,
    "retries": 2,
    "retry_delay": timedelta(minutes=5),
}

with DAG(
    dag_id="supply_chain_africa_usa_pipeline",
    description="Weekly World Bank trade + LPI pipeline for Africa-USA supply chain analytics",
    default_args=default_args,
    start_date=datetime(2026, 12, 1),
    schedule_interval="@weekly",
    catchup=False,
    tags=["ai", "supply-chain", "africa", "usa", "world-bank"],
) as dag:
    ingest_data = PythonOperator(task_id="ingest_data", python_callable=_run_ingest)
    transform_data = PythonOperator(task_id="transform_data", python_callable=_run_transform)
    load_data = PythonOperator(task_id="load_data", python_callable=_run_load)
    generate_report = PythonOperator(task_id="generate_report", python_callable=_generate_report)

    ingest_data >> transform_data >> load_data >> generate_report
