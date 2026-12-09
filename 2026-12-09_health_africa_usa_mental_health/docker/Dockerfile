# ---------------------------------------------------------------------------
# Mental Health in Africa & USA - pipeline image
# Build from the project root:
#   docker build -f docker/Dockerfile -t africa-usa-mental-health:latest .
# ---------------------------------------------------------------------------
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    MH_PROJECT_ROOT=/app \
    CONFIG_PATH=/app/config/config.yaml

WORKDIR /app

# Build tools are needed by a few Airflow transitive dependencies;
# sqlite3 CLI lets users run sql/queries.sql inside the container.
RUN apt-get update \
    && apt-get install -y --no-install-recommends build-essential sqlite3 \
    && rm -rf /var/lib/apt/lists/*

# Install dependencies first to maximise layer caching
COPY requirements.txt .
RUN pip install --upgrade pip \
    && pip install -r requirements.txt

# Project code, configuration, SQL and the notebook
COPY src/ ./src/
COPY config/ ./config/
COPY sql/ ./sql/
COPY dags/ ./dags/
COPY notebooks/ ./notebooks/
COPY data/raw/ ./data/raw/

RUN mkdir -p data/raw data/processed /app/db \
    && useradd --create-home --uid 1000 pipeline \
    && chown -R pipeline:pipeline /app
USER pipeline

# Full ETL: ingest -> transform -> load
CMD ["sh", "-c", "python src/ingestion/ingest.py && python src/transformation/transform.py && python src/loading/load.py"]
