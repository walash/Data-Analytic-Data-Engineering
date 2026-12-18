# AI-Powered Supply Chain Optimization: Africa-USA Trade Analytics
# Build from the project root:  docker build -f docker/Dockerfile -t africa-usa-supply-chain .
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# Install dependencies first to leverage layer caching. Airflow, Jupyter and
# plotting libraries are not needed to run the ETL, so they are filtered out.
COPY requirements.txt .
RUN grep -v -E "^(apache-airflow|jupyter|matplotlib|seaborn|plotly|flake8)" requirements.txt \
        > requirements-runtime.txt \
    && pip install --upgrade pip \
    && pip install -r requirements-runtime.txt

COPY src/ ./src/
COPY config/ ./config/
COPY sql/ ./sql/

RUN mkdir -p data/raw data/processed

CMD ["sh", "-c", "python src/ingestion/ingest.py && python src/transformation/transform.py && python src/loading/load.py"]
