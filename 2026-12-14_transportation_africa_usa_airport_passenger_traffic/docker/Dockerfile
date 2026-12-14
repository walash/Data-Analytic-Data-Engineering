# Africa-USA Airport Passenger Traffic & Aviation Connectivity pipeline
# Build from the project root:
#   docker build -f docker/Dockerfile -t aviation-analytics:latest .
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    CONFIG_PATH=/app/config/config.yaml

WORKDIR /app

# Install dependencies first to maximise Docker layer caching
COPY requirements.txt .
RUN pip install --upgrade pip && pip install -r requirements.txt

COPY src/ ./src/
COPY config/ ./config/
COPY sql/ ./sql/

RUN mkdir -p data/raw data/processed

# Default: run the ingestion stage. docker-compose overrides this to run
# the full ingest -> transform -> load chain.
CMD ["python", "src/ingestion/ingest.py"]
