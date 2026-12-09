# Mental Health in Africa & the USA: A Data Engineering Pipeline

**Domain:** Global Health · **Focus:** 28 African countries + United States · **Stack:** Python, pandas, SQLite, Airflow, Docker, GitHub Actions

An end-to-end ETL pipeline that pulls mental-health system indicators from the
**WHO Global Health Observatory** and public health financing data from the
**World Bank**, cleans and models them into a SQLite warehouse, and analyses
the gap in mental-health capacity between African countries and the USA.

---

## Problem statement

Mental, neurological and substance-use disorders are a leading cause of
disability worldwide, yet the resources to treat them are distributed very
unevenly. Policymakers, funders and NGOs need a reproducible, regularly
refreshed dataset to answer:

1. How large is the specialist mental-health **workforce gap** (psychiatrists per 100k) between African countries and the USA?
2. How does **infrastructure** (outpatient facilities, mental-hospital beds) differ across African sub-regions?
3. Where are **suicide rates** highest, how are they changing, and how uncertain are the estimates?
4. Is **government health spending** rising, and does it track mental-health capacity?
5. Which countries have **data gaps** that prevent benchmarking?

## Data sources

| Source | Endpoint | Indicators |
|--------|----------|------------|
| WHO Global Health Observatory (OData API) | https://ghoapi.azureedge.net/api/ | `MH_10` outpatient facilities per 100k · `MH_6` psychiatrists per 100k · `MH_16` mental-hospital beds per 100k · `MH_12` age-standardized suicide rate · `SDGSUICIDE` crude suicide rate (SDG 3.4.2) |
| World Bank Open Data API v2 | https://api.worldbank.org/v2/ | `SH.XPD.GHED.GD.ZS` domestic general government health expenditure (% of GDP) |

Example requests:

```
https://ghoapi.azureedge.net/api/MH_6?$filter=SpatialDim in ('NGA','ZAF','USA')
https://api.worldbank.org/v2/country/NGA;ZAF;USA/indicator/SH.XPD.GHED.GD.ZS?format=json&date=2014:2023
```

**Countries:** Nigeria, South Africa, Ethiopia, Kenya, Ghana, Tanzania, Uganda,
Egypt, Algeria, Morocco, Mozambique, Cameroon, Cote d'Ivoire, Madagascar,
Angola, Senegal, Zambia, Zimbabwe, Rwanda, Tunisia, Somalia, Sudan, DR Congo,
Congo, Burkina Faso, Mali, Malawi, Niger and the United States.

The committed raw snapshot (`data/raw/`) has 184 WHO records and 210 World
Bank records. Both APIs are public, so no API keys are required.

## Architecture

```
 +----------------------------+      +-----------------------------+
 |  WHO GHO OData API         |      |  World Bank API v2          |
 |  MH_6, MH_10, MH_16,       |      |  SH.XPD.GHED.GD.ZS          |
 |  MH_12, SDGSUICIDE         |      |  (govt health exp, % GDP)   |
 +-------------+--------------+      +--------------+--------------+
               |   HTTPS + retry/backoff (retry)    |
               +-----------------+------------------+
                                 v
              +-------------------------------------+
              | 1. INGEST   src/ingestion/ingest.py |
              |  - OData $filter by 29 ISO3 codes   |
              |  - keep both-sexes / all-ages rows  |
              |  - paginate World Bank responses    |
              +-----------------+-------------------+
                                v
                         data/raw/*.csv
                                v
              +-------------------------------------+
              | 2. TRANSFORM  src/transformation/   |
              |  - trim, type-cast, drop nulls      |
              |  - parse WHO uncertainty intervals  |
              |  - drop disaggregated suicide rows  |
              |  - dedupe country/indicator/year    |
              |  - harmonise names, add sub-region  |
              |  - YoY change, 3-yr rolling avg     |
              |  - wide country profile mart        |
              +-----------------+-------------------+
                                v
                      data/processed/*.csv
                                v
              +-------------------------------------+
              | 3. LOAD   src/loading/load.py       |
              |  SQLite: data/mental_health.db      |
              |   dim_country     dim_indicator     |
              |   fact_mh_indicator                 |
              |   fact_health_expenditure           |
              |   mart_country_profile              |
              +--------+-------------------+--------+
                       v                   v
        +------------------------+  +-------------------------+
        | sql/queries.sql        |  | notebooks/analysis.ipynb|
        | 8 analytical queries   |  | EDA + 8 visualisations  |
        +------------------------+  +-------------------------+

 Orchestration: Airflow DAG  ingest >> transform >> load >> generate_report
                (06:00 UTC Mon/Wed/Fri)
 Packaging:     Docker image + docker-compose (named SQLite volume)
 CI:            GitHub Actions - flake8 lint, ingest dry-run, offline ETL + SQL smoke test
```

## Data model

| Table | Grain | Key columns |
|-------|-------|-------------|
| `dim_country` | country | `country_code` (PK), `country_name`, `region`, `sub_region`, `is_usa` |
| `dim_indicator` | indicator | `indicator_code` (PK), `indicator_name`, `unit`, `category`, `source` |
| `fact_mh_indicator` | country x indicator x year | `value`, `low`, `high`, `interval_width`, `has_interval` |
| `fact_health_expenditure` | country x year | `value`, `yoy_change_pp`, `rolling_3y_avg` |
| `mart_country_profile` | country | latest value and year of each indicator, `psychiatrist_gap_vs_benchmark`, `usa_psychiatrist_multiple`, `indicators_reported` |

### Data-quality rules

* WHO publishes suicide rates broken down by sex and age group. Ingestion
  keeps only `SEX_BTSX` / `AGEGROUP_YEARSALL` rows. In the committed snapshot,
  five age/sex-specific rows had slipped through (for example Angola 2021 = 47.9);
  the transform stage spots them because they have no uncertainty
  interval and drops them (184 -> 179 WHO rows).
* Missing `low`/`high` bounds are parsed from WHO display strings such as `"8.9 [4.9-14.1]"`.
* World Bank names are standardised to the config names (`"Egypt, Arab Rep."` -> `"Egypt"`).
* The load runs in one transaction, checks foreign keys and rebuilds tables from scratch, so it is safe to re-run.

## Key insights (from the committed data snapshot)

* **Workforce gap:** the USA has **10.54 psychiatrists per 100k**. The African
  median is **0.076**, about **139x lower**. 15 of 21 reporting African
  countries have fewer than one psychiatrist per million people. Niger (0.014)
  and Mali (0.029) are the lowest.
* **Capacity is concentrated:** only Egypt (1.60) and South Africa (1.52) come close to the
  ~1.7 per 100k global median. North and Southern Africa hold most of the
  continent's mental-hospital beds. South Africa (16.6 beds per 100k) is close to
  the USA (18.7).
* **Suicide:** South Africa's 2023 crude suicide rate (**15.3 per 100k**) is
  the highest in the sample, above the USA (**14.0**) and Somalia (11.1).
  Egypt (0.7) and Tunisia (2.4) report the lowest. The USA had the largest
  2022->2023 increase (+0.5).
* **Financing:** US government health spending is **9.0% of GDP** vs an
  African median of **1.49%** (2023). Only South Africa, Tunisia and Morocco
  are above 3%. Morocco rose the most since 2014 (+1.33 pp).
* **Money is not enough:** across all countries, spending and log psychiatrist density are strongly
  correlated (r = 0.80), but within Africa the correlation is only moderate
  (r = 0.59). Rwanda, Mozambique and Zambia spend more than 2% of GDP yet have
  about 0.05 psychiatrists per 100k.
* **Data gaps:** every country has suicide estimates, but workforce data is missing for
  Nigeria, DR Congo, Cameroon, Somalia, Malawi and others. World Bank spending is
  missing for several fragile states (Sudan, Somalia, DR Congo, Mali, Niger).

## How to run

### 1. Set up the environment

```bash
cd 2026-12-09_health_africa_usa_mental_health
python3.11 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
```

> `requirements.txt` pins `sqlalchemy==1.4.50` because `apache-airflow==2.8.0`
> requires SQLAlchemy < 2.0. If you only need the pipeline and notebook, you can skip
> Airflow: `pip install pandas==2.1.4 numpy==1.24.4 pyyaml==6.0.1 requests==2.31.0 retry==0.9.2 matplotlib==3.8.2 seaborn==0.13.1 plotly==5.18.0 jupyter==1.0.0`.

### 2. Run the pipeline stage by stage

```bash
python src/ingestion/ingest.py --dry-run          # validate config, no network
python src/ingestion/ingest.py                    # refresh data/raw/ from the APIs
python src/transformation/transform.py            # -> data/processed/
python src/loading/load.py                        # -> data/mental_health.db
```

`ingest.py` also accepts `--output-dir <dir>` to write a fresh pull somewhere
else without overwriting the committed snapshot, and `--config <path>`.

### 3. Explore the results

```bash
sqlite3 -header -column data/mental_health.db < sql/queries.sql
jupyter notebook notebooks/analysis.ipynb
```

### 4. Run with Docker

```bash
cd docker
docker compose up --build pipeline
# The warehouse is kept on the named volume africa_usa_mental_health_sqlite
docker compose run --rm pipeline sqlite3 -header -column /app/db/mental_health.db "SELECT * FROM mart_country_profile LIMIT 5;"
```

### 5. Orchestrate with Airflow

```bash
export AIRFLOW_HOME=~/airflow
export MH_PROJECT_ROOT=$(pwd)
airflow db migrate
cp dags/pipeline_dag.py $AIRFLOW_HOME/dags/
airflow dags test africa_usa_mental_health_pipeline 2026-12-09
```

The DAG `africa_usa_mental_health_pipeline` runs at **06:00 UTC on Monday,
Wednesday and Friday** (`0 6 * * 1,3,5`). Each task retries 3 times with
exponential backoff. `generate_report` writes `data/pipeline_report.md` and
fails the run if any core table is empty.

### 6. Continuous integration

`.github/workflows/ci.yml` runs on every push and pull request:

1. **lint**: `flake8 src dags`
2. **smoke-test**: ingestion `--dry-run`, a non-blocking live pull into `/tmp`,
   then transform and load of the committed raw data, and a check that all
   8 SQL queries return rows.

## Analytical queries (`sql/queries.sql`)

| # | Query | Techniques |
|---|-------|-----------|
| Q1 | Psychiatrist density vs USA multiple | CTE, `ROW_NUMBER()`, `CROSS JOIN` |
| Q2 | Sub-regional capacity summary | latest-value window, `GROUP BY` aggregates |
| Q3 | Suicide-rate ranking with intervals | `RANK()`, whole-table window `AVG()` |
| Q4 | 2022 -> 2023 suicide-rate change | self-join on year |
| Q5 | Health spending change 2014 -> latest | `FIRST_VALUE` / `LAST_VALUE`, named window |
| Q6 | Spending vs psychiatrist density | fact-to-fact join, `CASE` banding |
| Q7 | Age-standardized suicide trend | moving average `AVG() OVER`, `LAG()` |
| Q8 | Coverage scorecard & capacity index | wide mart, capped ratios to USA |

## Project structure

```
2026-12-09_health_africa_usa_mental_health/
├── README.md
├── requirements.txt
├── config/config.yaml              # endpoints, countries, paths, parameters
├── data/
│   ├── raw/                        # API snapshots (committed)
│   ├── processed/                  # transform outputs (generated)
│   └── mental_health.db            # SQLite warehouse (generated)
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

## Limitations

* WHO workforce and facility indicators come from the Mental Health Atlas
  2016-2017 reporting round. They are the latest comparable figures in the GHO
  API but they are not current.
* Suicide estimates for many African countries are model-based. Their
  uncertainty intervals are wide, so read small differences with caution.
* The age-standardized series (`MH_12`) in the snapshot covers only Angola and
  Burkina Faso. A fresh ingestion run pulls it for all 29 countries.

## License & attribution

Data © World Health Organization (GHO) and © The World Bank (CC BY 4.0).
Code is provided for educational and analytical purposes.
