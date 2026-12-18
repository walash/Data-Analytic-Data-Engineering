# AI-Powered Supply Chain Optimization: Africa-USA Trade Analytics

| | |
|---|---|
| **Domain** | AI / Data Engineering |
| **Geographic focus** | Africa (Egypt, Ethiopia, Ghana, Kenya, Nigeria, South Africa) and the United States |
| **Period** | Trade & GDP 2015-2023; Logistics Performance Index survey editions 2010-2022 |
| **Data** | World Bank Open Data API (real data, no synthetic records) |

---

## Problem Statement

Trade between Africa and the USA (AGOA flows, critical minerals, agriculture, apparel, energy) is held
back less by demand than by **logistics friction**: slow customs, unreliable shipping schedules, weak
tracking and costly inland transport. African economies trade a large share of their GDP, but they
move those goods through supply chains that score roughly one full point lower on the World Bank's
Logistics Performance Index (LPI) than the USA.

This project builds an end-to-end, reproducible data pipeline that:

1. **Ingests** trade, GDP and logistics performance indicators for six African economies and the USA
   from the World Bank API;
2. **Transforms** them into an analysis-ready panel with derived features - trade balance and a
   composite **supply chain efficiency score** (LPI + trade openness);
3. **Applies machine learning** (scikit-learn `LinearRegression`) as a baseline to forecast next-year
   exports from logistics quality and economic size;
4. **Loads** everything into a SQLite warehouse for SQL analytics, and
5. **Visualises** the results in a Jupyter notebook and an automated pipeline report.

The goal is to identify where AI-driven interventions (route optimisation, customs pre-clearance,
demand forecasting, predictive port congestion) would yield the largest efficiency gains in
Africa-USA trade corridors.

---

## Data Sources

All data comes from the **World Bank Open Data API** - <https://api.worldbank.org/v2/> (no API key
required). Countries: `ZA;NG;KE;GH;ET;EG;US`.

| Indicator | Description | Endpoint |
|-----------|-------------|----------|
| `NE.EXP.GNFS.ZS` | Exports of goods and services (% of GDP) | <https://api.worldbank.org/v2/country/ZA;NG;KE;GH;ET;EG;US/indicator/NE.EXP.GNFS.ZS?format=json&date=2015:2023> |
| `NE.IMP.GNFS.ZS` | Imports of goods and services (% of GDP) | <https://api.worldbank.org/v2/country/ZA;NG;KE;GH;ET;EG;US/indicator/NE.IMP.GNFS.ZS?format=json&date=2015:2023> |
| `NY.GDP.MKTP.CD` | GDP (current US$) | <https://api.worldbank.org/v2/country/ZA;NG;KE;GH;ET;EG;US/indicator/NY.GDP.MKTP.CD?format=json&date=2015:2023> |
| `LP.LPI.OVRL.XQ` | Logistics Performance Index, overall (1 = low, 5 = high) | <https://api.worldbank.org/v2/country/ZA;NG;KE;GH;ET;EG;US/indicator/LP.LPI.OVRL.XQ?format=json&date=2010:2023> |

Raw extracts in `data/raw/`:

| File | Rows | Contents |
|------|------|----------|
| `trade_summary.csv` | 63 | exports, imports, trade openness (exports + imports) per country-year |
| `logistics_performance_index.csv` | 98 | LPI per country-year 2010-2023 (39 non-null survey observations) |
| `exports_pct_gdp.csv` | 63 | `NE.EXP.GNFS.ZS` |
| `imports_pct_gdp.csv` | 63 | `NE.IMP.GNFS.ZS` |
| `gdp_usd.csv` | 63 | `NY.GDP.MKTP.CD` |

> **Known data gap:** the World Bank publishes no exports/imports-as-%-of-GDP values for **Nigeria**
> in 2015-2023. Nigeria is kept in the GDP and LPI analysis, and its efficiency score falls back to
> the LPI component only.

---

## Architecture

```
┌──────────────────────────┐
│       DATA SOURCES       │   World Bank Open Data API (v2, JSON)
│  NE.EXP.GNFS.ZS          │   7 countries: ZA NG KE GH ET EG US
│  NE.IMP.GNFS.ZS          │
│  NY.GDP.MKTP.CD          │
│  LP.LPI.OVRL.XQ          │
└────────────┬─────────────┘
             │  HTTPS (requests, 3 retries, exponential backoff)
             ▼
┌──────────────────────────┐
│        INGESTION         │   src/ingestion/ingest.py  (--dry-run for CI)
└────────────┬─────────────┘
             ▼
┌──────────────────────────┐
│       RAW STORAGE        │   data/raw/*.csv  (long format, one file per indicator
│                          │                    + trade_summary.csv)
└────────────┬─────────────┘
             ▼
┌──────────────────────────┐
│      TRANSFORMATION      │   src/transformation/transform.py
│  clean nulls · cast ·    │   - as-of join trade panel ⟷ latest LPI survey
│  dedupe · merge          │   - trade_balance, supply_chain_efficiency_score
└────────────┬─────────────┘
             ▼
┌──────────────────────────┐
│    PROCESSED STORAGE     │   data/processed/*.csv  ──►  src/loading/load.py
│                          │   data/supply_chain.db (SQLite, 5 tables)
└────────────┬─────────────┘
             ▼
┌──────────────────────────┐
│      ML / ANALYTICS      │   scikit-learn LinearRegression (next-year exports)
│                          │   sql/queries.sql (8 analytical queries)
└────────────┬─────────────┘
             ▼
┌──────────────────────────┐
│        DASHBOARD         │   notebooks/analysis.ipynb (plotly / matplotlib / seaborn)
│                          │   data/pipeline_report.txt (Airflow generate_report)
└──────────────────────────┘

Orchestration: Apache Airflow DAG `supply_chain_africa_usa_pipeline` (@weekly)
               ingest_data → transform_data → load_data → generate_report
Packaging:     Docker (python:3.11-slim) + docker-compose · CI: GitHub Actions
```

### SQLite schema (`data/supply_chain.db`)

| Table | Grain | Key columns |
|-------|-------|-------------|
| `countries` | country | `country_code`, `iso2_code`, `country_name`, `region` |
| `trade_metrics` | country-year | `exports_pct_gdp`, `imports_pct_gdp`, `trade_openness`, `gdp_usd` |
| `lpi_scores` | country-survey year | `lpi_score` |
| `supply_chain_enriched` | country-year | all of the above + `lpi_survey_year`, `trade_balance`, `trade_balance_usd`, `supply_chain_efficiency_score` |
| `ml_predictions` | country-year | `predicted_exports_pct_gdp_next_year`, `residual`, `prediction_year` |

### Derived features

- **`trade_balance`** = exports (% GDP) − imports (% GDP); `trade_balance_usd` converts it to US$.
- **`supply_chain_efficiency_score`** (0-100) = 60% × LPI normalised on its 1-5 scale + 40% × trade
  openness min-max normalised across the panel. Each trade year uses the latest LPI survey published
  on or before it.
- **ML target** `exports_pct_gdp_next_year`, features `lpi_score` and `log_gdp_usd`.

---

## How to Run

### 1. Local Python

```bash
cd 2026-12-18_ai_africa_usa_supply_chain_optimization
python -m venv .venv && source .venv/bin/activate
grep -v apache-airflow requirements.txt > /tmp/req.txt && pip install -r /tmp/req.txt

python src/ingestion/ingest.py --dry-run          # validate config, no network
python src/ingestion/ingest.py                    # fetch World Bank data → data/raw/
python src/transformation/transform.py            # clean, enrich, train → data/processed/
python src/loading/load.py                        # build data/supply_chain.db
```

### 2. Query the warehouse

```bash
sqlite3 data/supply_chain.db < sql/queries.sql
```

### 3. Explore the notebook

```bash
jupyter notebook notebooks/analysis.ipynb
```

The notebook reads directly from `data/raw/`, so it works right after ingestion.

### 4. Docker

```bash
cd docker
docker compose up --build        # runs ingest → transform → load, data/ is mounted as a volume
```

### 5. Apache Airflow

```bash
pip install "apache-airflow==2.7.3" \
  --constraint "https://raw.githubusercontent.com/apache/airflow/constraints-2.7.3/constraints-3.11.txt"
export AIRFLOW_HOME=~/airflow
cp dags/pipeline_dag.py $AIRFLOW_HOME/dags/    # or symlink the project dags/ folder
airflow standalone
airflow dags trigger supply_chain_africa_usa_pipeline
```

### 6. CI

`.github/workflows/ci.yml` runs `flake8` on `src/` and `dags/` and a smoke test
(`ingest.py --dry-run`) on pushes and pull requests to `main` and `linkedin-posts`.

### Configuration

All settings live in `config/config.yaml` (API base URL, indicators, countries, year ranges, paths,
retry policy, ML features). Override the file location with `CONFIG_PATH` and the log level with
`LOG_LEVEL`.

---

## Key Insights (from the real World Bank data)

1. **The USA sets the logistics benchmark.** It ranks first in every LPI edition, scoring 3.86-3.99
   (≈3.9 on average; 3.8 in the 2022 survey).
2. **South Africa is Africa's only logistics near-peer.** Its LPI reached 3.7 in 2022, just 0.1 below the
   USA, and it posts the highest supply chain efficiency score in 2023 (70.4 / 100).
3. **Egypt improved the most:** LPI rose from 2.61 (2010) to 3.10 (2022), +0.49.
4. **Ghana, Nigeria and Ethiopia are stuck in the 2.2-2.8 LPI band**, more than 1.2 points behind the USA.
5. **High openness, weak logistics.** The six African economies trade ≈45% of GDP on average versus
   ≈26% for the USA, yet average LPI is ≈2.8 vs ≈3.9. Ghana (≈69% average openness) is the most
   trade-integrated economy in the panel.
6. **Nigeria faces trade-openness and data challenges.** Despite being one of Africa's largest economies
   (GDP ≈US$487 bn in 2023), the World Bank has no exports/imports % of GDP figures for it in
   2015-2023, and its LPI has been flat (2.59 → 2.60) since 2010.
7. **Trade deficits are narrowing.** Every African country with data improved its trade balance from 2015
   to 2023 - Ethiopia from −20.9% to −7.4% of GDP; South Africa turned to a +1.0% surplus.
8. **Ethiopia's openness collapsed** to 20.6% of GDP in 2023, giving it the lowest efficiency score (20.7).
9. **Logistics and exports are linked, but the baseline model is weak.** The regression associates +1 LPI
   point with ≈+13.5 pp of next-year exports/GDP (holding GDP fixed), but its hold-out R² is negative
   (−0.70, MAE 9.5 pp on 10 test rows). With only 48 labelled country-years, it is a baseline that
   needs country effects, lagged trade and commodity prices before it can support decisions.

---

## Technologies

| Layer | Tools |
|-------|-------|
| Language | Python 3.11 |
| Ingestion | `requests` (retry with exponential backoff), `pyyaml` |
| Transformation | `pandas`, `numpy` |
| Machine learning | `scikit-learn` (`LinearRegression`, train/test split, R², MAE) |
| Storage | CSV (raw / processed), SQLite |
| Analytics & visualisation | SQL (window functions), Jupyter, `plotly`, `matplotlib`, `seaborn` |
| Orchestration | Apache Airflow 2.7 |
| Packaging | Docker, docker-compose |
| CI | GitHub Actions, `flake8` |

---

## Project Structure

```
2026-12-18_ai_africa_usa_supply_chain_optimization/
├── .github/workflows/ci.yml        # lint + ingest dry-run smoke test
├── config/config.yaml              # API, paths, pipeline and ML settings
├── dags/pipeline_dag.py            # Airflow DAG (@weekly)
├── data/
│   ├── raw/                        # World Bank extracts (committed)
│   ├── processed/                  # generated by transform.py
│   └── supply_chain.db             # generated by load.py
├── docker/
│   ├── Dockerfile
│   └── docker-compose.yml
├── notebooks/analysis.ipynb        # visual analysis
├── sql/queries.sql                 # 8 analytical queries
├── src/
│   ├── ingestion/ingest.py
│   ├── transformation/transform.py
│   └── loading/load.py
├── requirements.txt
└── README.md
```

---

*Data: World Bank Open Data (CC BY 4.0). LPI scores are survey-based and published irregularly; the
2022 values correspond to the LPI 2023 report.*
