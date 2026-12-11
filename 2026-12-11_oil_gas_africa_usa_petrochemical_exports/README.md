# Africa & USA Petrochemical Exports: A Data Engineering Pipeline

**Domain:** Oil & Gas | **Sub-theme:** Petrochemical Exports | **Geography:** Nigeria, Angola, Algeria, Libya, Egypt and the United States | **Period:** 2015-2023 | **Date:** 2026-12-11

An end-to-end ETL pipeline that ingests World Bank oil indicators, combines them with a curated
production and export panel (compiled from OPEC, IEA and UN Comtrade), builds an analytical SQLite
warehouse, and explores how Africa's main hydrocarbon producers compare with the United States in
petrochemical export performance.

---

## Problem Statement

Africa holds large oil and gas reserves, but most of it leaves the continent as crude or raw gas, while the
United States has become the world's largest petrochemical exporter on the back of shale feedstock.
This project quantifies that gap and asks:

1. How large is the Africa-USA petrochemical export gap, and is it widening?
2. Which African producers are growing exports fastest, and how did they handle the 2020 shock?
3. How much downstream value (refining and petrochemicals) does each country capture per barrel produced?
4. How exposed are these economies to oil price cycles (oil rents, fuel export concentration)?
5. Does natural gas output, the main petrochemical feedstock, track export value?

---

## Data Sources

| Source | URL | Used for |
|---|---|---|
| World Bank Open Data API | https://api.worldbank.org/v2/ | `NY.GDP.PETR.RT.ZS` oil rents (% GDP), `TX.VAL.FUEL.ZS.UN` fuel exports (% merchandise exports), `EG.ELC.PETR.ZS` electricity from oil (%), `NY.GDP.MKTP.CD` GDP (current US$) |
| OPEC Annual Statistical Bulletin | https://www.opec.org/opec_web/en/publications/202.htm | Crude oil production, refinery capacity |
| IEA World Energy Statistics | https://www.iea.org/data-and-statistics | Natural gas production, petrochemical trade |
| UN Comtrade Database | https://comtradeplus.un.org/ | Petrochemical export values (HS chapters 27 and 29) |

Raw files in `data/raw/`:

- `worldbank_oil_indicators.csv`: 225 observations, long format (`country_code, country_name, indicator_code, indicator_name, year, value`). Covers the 6 study countries plus South Africa as a non-producer benchmark. Refreshed live by the ingestion stage.
- `petrochemical_production_exports.csv`: 54 country-year rows (6 countries x 2015-2023) with crude output (kb/d), petrochemical export value (USD m), refinery capacity (kb/d) and natural gas production (bcm).
- `data_sources_metadata.json`: provenance metadata.

---

## Architecture

```
 +----------------------------+     +-------------------------------------------+
 |  World Bank Open Data API  |     | Curated panel: OPEC ASB / IEA / UN Comtrade|
 |  api.worldbank.org/v2      |     | petrochemical_production_exports.csv       |
 +-------------+--------------+     +---------------------+---------------------+
               | HTTPS JSON (paged, retry + backoff)       | schema validation
               v                                           v
 +-----------------------------------------------------------------------------+
 | 1. INGEST   src/ingestion/ingest.py                                          |
 |    requests + tenacity, fallback to existing raw files, ingestion_manifest   |
 +-------------------------------------+---------------------------------------+
                                       v   data/raw/*.csv
 +-----------------------------------------------------------------------------+
 | 2. TRANSFORM   src/transformation/transform.py  (pandas)                     |
 |    clean / type-cast / dedupe / range checks / interpolate gaps              |
 |    pivot WB indicators -> join -> KPIs (YoY, CAGR index, per-kb/d value,     |
 |    refining coverage, exports % GDP, market share) -> regional rollups       |
 +-------------------------------------+---------------------------------------+
                                       v   data/processed/*.csv
 +-----------------------------------------------------------------------------+
 | 3. LOAD   src/loading/load.py  ->  data/petrochemical_exports.db (SQLite)    |
 |    dim_country | fact_petrochemical | worldbank_indicators |                 |
 |    regional_summary | pipeline_runs (audit)  + indexes                       |
 +------------------+----------------------------+-----------------------------+
                    v                            v
 +-------------------------------+  +-------------------------------------------+
 | 4a. sql/queries.sql (8 KPIs)  |  | 4b. notebooks/analysis.ipynb (EDA, 8 charts)|
 +-------------------------------+  +-------------------------------------------+

 Orchestration: dags/pipeline_dag.py (Airflow, @monthly)
     ingest_data >> transform_data >> load_data >> generate_report (reports/*.md)
 Packaging: docker/Dockerfile + docker/docker-compose.yml (pipeline + sqlite-web UI)
 CI: .github/workflows/ci.yml (flake8 + dry-run + transform/load + query smoke test)
```

### Data model

| Table | Grain | Description |
|---|---|---|
| `dim_country` | country | ISO2 code, name, region, OPEC membership (2023) |
| `fact_petrochemical` | country x year | Production, exports, WB indicators, derived KPIs |
| `worldbank_indicators` | country x indicator x year | Clean long-format World Bank data |
| `regional_summary` | region group x year | Africa vs USA aggregates and YoY growth |
| `pipeline_runs` | load event | Audit log of rows loaded per table |

---

## How to Run

### 1. Set up the environment

```bash
cd 2026-12-11_oil_gas_africa_usa_petrochemical_exports
python3.11 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
```

No API key is needed: the World Bank API is public. Optional keys for extending ingestion
(UN Comtrade, EIA) are listed in `config/config.yaml` and are best supplied as the environment variables
`UN_COMTRADE_API_KEY` and `EIA_API_KEY`.

### 2. Run the pipeline

```bash
python src/ingestion/ingest.py --dry-run   # validate config + raw files, no network
python src/ingestion/ingest.py             # refresh World Bank data (falls back to existing raw if offline)
python src/transformation/transform.py     # -> data/processed/
python src/loading/load.py                 # -> data/petrochemical_exports.db
```

### 3. Query and explore

```bash
sqlite3 -header -column data/petrochemical_exports.db < sql/queries.sql
jupyter notebook notebooks/analysis.ipynb
```

`queries.sql` uses `POWER()` and `SQRT()`, which need SQLite 3.35 or newer built with math functions
(the default for Python 3.11 and recent `sqlite3` CLI builds).

### 4. Docker

```bash
cd docker
docker compose up --build
# pipeline container builds the DB, then sqlite-web serves it at http://localhost:8080
```

### 5. Airflow (optional)

Airflow is **not** in `requirements.txt` because its pinned constraints conflict with the analysis stack.
Install it in a separate environment:

```bash
pip install "apache-airflow==2.9.3" \
  --constraint "https://raw.githubusercontent.com/apache/airflow/constraints-2.9.3/constraints-3.11.txt"
pip install pandas requests tenacity PyYAML
export PETROCHEM_PROJECT_ROOT=$(pwd)
cp dags/pipeline_dag.py $AIRFLOW_HOME/dags/
airflow dags test africa_usa_petrochemical_exports_pipeline 2026-12-11
```

---

## Key Insights

Values come from the pipeline output (`fact_petrochemical`, `regional_summary`, `worldbank_indicators`).

1. **The USA exports 9-12x more than the five African producers combined.** US petrochemical exports doubled
   from USD 52.8 bn (2015) to USD 105.2 bn (2023). Combined African exports were USD 5.8 bn in 2015 and
   USD 9.9 bn in 2023. The ratio peaked at 11.6x in 2020.
2. **Africa's share is stuck below 10%.** The five producers held 7.9-9.9% of combined Africa+USA exports in
   every year, with no clear upward trend.
3. **Egypt is Africa's largest petrochemical exporter despite producing the least crude** among the major
   producers (570 kb/d in 2023), thanks to a 726 kb/d refining base: USD 2.98 bn in exports in 2023.
4. **The 2020 shock hit unevenly.** Libya's exports fell 65.9% (oil terminal blockades), Nigeria's 33.3% and
   Algeria's 30.9%. By 2022 every African producer was above its 2019 level.
5. **Nigeria's refining capacity jumped from 445 to 650 kb/d in 2023** (Dangote refinery coming online), and
   exports reached a record USD 2.35 bn.
6. **Oil dependency remains extreme for Libya, Angola and Algeria.** Oil rents averaged about 25% (Libya) and
   23% (Angola) of GDP, and fuels made up more than 90% of merchandise exports in Libya, Angola and Algeria.
   For the USA, oil rents are below 1% of GDP.
7. **Gas is the feedstock lever.** Natural gas output and export value have a Spearman rank correlation of
   about 0.82 overall (about 0.70 within Africa), which supports gas-based petrochemicals (ammonia, methanol,
   polymers) as a growth path for African producers.

---

## Project Structure

```
2026-12-11_oil_gas_africa_usa_petrochemical_exports/
|-- README.md
|-- requirements.txt
|-- config/config.yaml              # paths, API settings, key placeholders, pipeline params
|-- data/
|   |-- raw/                        # source data + ingestion_manifest.json
|   |-- processed/                  # cleaned & enriched CSVs
|   `-- petrochemical_exports.db    # SQLite warehouse (generated)
|-- src/
|   |-- ingestion/ingest.py
|   |-- transformation/transform.py
|   `-- loading/load.py
|-- sql/queries.sql                 # 8 analytical queries
|-- notebooks/analysis.ipynb        # EDA with matplotlib/seaborn/plotly
|-- dags/pipeline_dag.py            # Airflow DAG
|-- docker/
|   |-- Dockerfile
|   `-- docker-compose.yml
|-- reports/                        # generated by the Airflow report task
`-- .github/workflows/ci.yml        # lint + smoke test
```

## Tech Stack

Python 3.11, pandas, NumPy, requests, tenacity, PyYAML, SQLite, matplotlib, seaborn, Plotly, Jupyter,
Apache Airflow, Docker / Docker Compose, GitHub Actions, flake8.

## Limitations

- The production/export panel is a curated compilation from OPEC, IEA and UN Comtrade publications, not a
  live API feed. Export values are nominal USD.
- World Bank indicators lag by 1-2 years, so recent oil-rent and fuel-export values are `NULL` and are not imputed.
- "Petrochemical exports" follows HS chapters 27 and 29 and so includes refined fuels as well as organic chemicals.
