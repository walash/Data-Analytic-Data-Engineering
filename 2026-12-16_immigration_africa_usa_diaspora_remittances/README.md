# Africa-USA Diaspora Remittances: A Data Engineering Pipeline

**Domain:** Global Immigration
**Geographic focus:** Africa & USA
**Period covered:** 2010-2023

---

## Problem Statement

Millions of African migrants live in the United States and abroad, and the money they send home is one of the
largest sources of external finance for African economies, often exceeding foreign direct investment and
official development aid. Yet these flows are rarely examined in a single, reproducible dataset.

This project builds an end-to-end data engineering pipeline that ingests official World Bank remittance
statistics, cleans and enriches them, loads them into a dimensional SQLite database and analyzes how remittance
flows from the African diaspora to home countries have evolved between 2010 and 2023. It answers:

- Which African countries receive the most remittances, and how concentrated are the flows?
- How have inflows trended over time, including through the COVID-19 shock?
- Which regions and countries are growing fastest and most consistently?
- How do African inflows compare with the USA as a benchmark?

## Data Sources

| Source | Indicator | URL |
|---|---|---|
| World Bank WDI API | `BX.TRF.PWKR.CD.DT` - Personal remittances, received (current US$) | https://api.worldbank.org/v2/country/{iso}/indicator/BX.TRF.PWKR.CD.DT?format=json |
| World Bank WDI API | `BX.TRF.PWKR.DT.GD.ZS` - Personal remittances, received (% of GDP) | https://api.worldbank.org/v2/country/{iso}/indicator/BX.TRF.PWKR.DT.GD.ZS?format=json |
| KNOMAD (World Bank Migration & Remittances) | Bilateral remittance estimates and methodology | https://www.knomad.org/data/remittances |

**Coverage:** 29 African countries (Nigeria, Ghana, Kenya, Egypt, Ethiopia, South Africa, Senegal, Cote d'Ivoire,
Cameroon, Uganda, Mozambique, Zambia, Zimbabwe, Rwanda, Mali, Burkina Faso, Niger, Chad, Sudan, Madagascar,
Angola, DR Congo, Mauritania, Gambia, Sierra Leone, Liberia, Guinea, Togo, Tunisia) plus the USA as a reference.
The current raw extract has 396 country-year rows; Chad has no reported values and Mauritania (2017-2023) and
Togo (2010-2020) have partial coverage.

## Architecture

```
+---------------------------+      +---------------------------+
|       DATA SOURCES        |      |                           |
|  World Bank WDI API       |      |   KNOMAD remittance data  |
|  (BX.TRF.PWKR.CD.DT,      |      |   (reference/methodology) |
|   BX.TRF.PWKR.DT.GD.ZS)   |      |                           |
+-------------+-------------+      +-------------+-------------+
              |                                  |
              +----------------+-----------------+
                               |
                               v
              +---------------------------------+
              |           INGESTION             |
              |   src/ingestion/ingest.py       |
              |   requests + retry/backoff      |
              +----------------+----------------+
                               |
                               v
              +---------------------------------+
              |          RAW STORAGE            |
              |  data/raw/                      |
              |   wb_remittances_received.csv   |
              |   wb_remittances_pct_gdp.csv    |
              +----------------+----------------+
                               |
                               v
              +---------------------------------+
              |         TRANSFORMATION          |
              | src/transformation/transform.py |
              | clean -> dedupe -> region ->    |
              | billions -> YoY growth          |
              +----------------+----------------+
                               |
                               v
              +---------------------------------+
              |        PROCESSED STORAGE        |
              |  data/processed/                |
              |   remittances_processed.csv     |
              |   remittances_summary.csv       |
              +----------------+----------------+
                               |
                               v
              +---------------------------------+
              |            LOADING              |
              |   src/loading/load.py           |
              +----------------+----------------+
                               |
                               v
              +---------------------------------+
              |      SQLITE DB (star schema)    |
              |  data/remittances.db            |
              |   remittances_fact              |
              |   country_dim                   |
              |   yearly_summary                |
              +----------------+----------------+
                               |
                               v
              +---------------------------------+
              |      ANALYSIS / REPORTING       |
              |  sql/queries.sql (8 queries)    |
              |  notebooks/analysis.ipynb       |
              |  Airflow generate_report task   |
              +---------------------------------+

  Orchestration: Apache Airflow (dags/pipeline_dag.py, Mon/Wed/Fri 06:00)
  Packaging:     Docker (docker/Dockerfile, docker/docker-compose.yml)
  CI:            GitHub Actions (.github/workflows/ci.yml)
```

## Project Structure

```
2026-12-16_immigration_africa_usa_diaspora_remittances/
├── README.md
├── requirements.txt
├── config/config.yaml
├── data/
│   ├── raw/wb_remittances_received.csv
│   ├── processed/            # created by transform.py
│   └── remittances.db        # created by load.py
├── src/
│   ├── ingestion/ingest.py
│   ├── transformation/transform.py
│   └── loading/load.py
├── sql/queries.sql
├── notebooks/analysis.ipynb
├── dags/pipeline_dag.py
├── docker/
│   ├── Dockerfile
│   └── docker-compose.yml
└── .github/workflows/ci.yml
```

## How to Run

### 1. Set up the environment

```bash
cd 2026-12-16_immigration_africa_usa_diaspora_remittances
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

> For running only the ETL scripts and notebook, `pandas numpy requests pyyaml matplotlib seaborn plotly jupyter`
> is sufficient; Apache Airflow is only needed for the DAG.

### 2. Run the pipeline stage by stage

```bash
python src/ingestion/ingest.py             # World Bank API -> data/raw/
python src/transformation/transform.py     # data/raw/ -> data/processed/
python src/loading/load.py                 # data/processed/ -> data/remittances.db
```

### 3. Query the database

```bash
sqlite3 data/remittances.db < sql/queries.sql
# or a single query
sqlite3 -header -column data/remittances.db \
  "SELECT * FROM yearly_summary ORDER BY year;"
```

### 4. Explore the notebook

```bash
jupyter notebook notebooks/analysis.ipynb
```

### 5. Run with Docker

```bash
cd docker
docker compose up --build                  # runs ingest -> transform -> load
docker compose exec db sqlite3 /data/remittances.db "SELECT COUNT(*) FROM remittances_fact;"
```

Single image only (runs ingestion, the default CMD):

```bash
docker build -f docker/Dockerfile -t remittances-pipeline .
docker run --rm -v "$(pwd)/data:/app/data" remittances-pipeline
```

### 6. Orchestrate with Airflow

```bash
export AIRFLOW_HOME=~/airflow
airflow db init
cp dags/pipeline_dag.py $AIRFLOW_HOME/dags/   # or point dags_folder at this repo's dags/
airflow dags test remittances_pipeline 2026-12-16
```

The `remittances_pipeline` DAG runs `ingest_data -> transform_data -> load_data -> generate_report` every
Monday, Wednesday and Friday at 06:00 with 2 retries (5-minute delay).

## Key Insights

Based on the World Bank data in `data/raw/wb_remittances_received.csv` (current US$):

1. **Egypt and Nigeria dominate.** Egypt hit the highest value in the dataset at **~$31.5B in 2021**, and
   Nigeria, Africa's most frequent #1 recipient, peaked at **~$24.3B in 2018**. In 2023 both received about
   **$19.5B**, together ~56% of the ~$70.3B received by the 28 reporting African countries.
2. **Ghana** peaked at **~$5.0B in 2015** (2.45B in 2023), up from just $0.14B in 2010, one of the fastest
   long-run increases alongside DR Congo, Guinea and Gambia.
3. **Kenya** is the most consistent grower: positive growth every year from 2014 to 2023, reaching a record
   **~$4.2B in 2023**.
4. **Growth and resilience.** Total inflows grew from ~$44.5B (2010) to ~$78.4B (2022). They dipped only ~4% in
   2020 during COVID-19 and fell ~10% in 2023, mostly due to Egypt's decline.
5. **West Africa** holds the largest regional share (~$31.3B in 2023), followed by North Africa (~$22.4B).
6. **USA benchmark.** The USA itself received ~$8.4B in 2023, less than half of what Nigeria or Egypt received.

> Note: the dataset measures remittances *received* by each country from all sources. The US diaspora is a
> major origin of these flows, but bilateral US-to-country splits are estimates published by KNOMAD.

## Technologies

| Layer | Tools |
|---|---|
| Language | Python 3.11 |
| Ingestion | requests (retry with exponential backoff) |
| Transformation | Pandas, NumPy |
| Storage | CSV (raw/processed), SQLite |
| Orchestration | Apache Airflow 2.8 |
| Containerization | Docker, Docker Compose |
| Analysis | Jupyter, SQL, Plotly, Matplotlib, Seaborn |
| CI | GitHub Actions, flake8 |
