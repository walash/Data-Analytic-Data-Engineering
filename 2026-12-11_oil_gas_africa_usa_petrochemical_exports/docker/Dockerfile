# Africa & USA Petrochemical Exports - ETL pipeline image
# Build from the project root:
#   docker build -f docker/Dockerfile -t africa-usa-petrochemical:latest .
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    CONFIG_PATH=/app/config/config.yaml \
    LOG_LEVEL=INFO

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends sqlite3 ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Install dependencies first to leverage layer caching
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY src/ ./src/
COPY config/ ./config/
COPY sql/ ./sql/
COPY data/raw/ ./data/raw/

RUN mkdir -p data/processed reports \
    && useradd --create-home --uid 1000 pipeline \
    && chown -R pipeline:pipeline /app
USER pipeline

HEALTHCHECK --interval=1m --timeout=10s --retries=3 \
    CMD python -c "import pandas, yaml, requests" || exit 1

# Full ETL run: ingest (falls back to bundled raw data if the API is unreachable)
CMD ["sh", "-c", "python src/ingestion/ingest.py && python src/transformation/transform.py && python src/loading/load.py"]
