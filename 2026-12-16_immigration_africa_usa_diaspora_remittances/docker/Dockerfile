# Africa-USA Diaspora Remittances pipeline image
# Build from the project root:
#   docker build -f docker/Dockerfile -t remittances-pipeline .
FROM python:3.11-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

ENV PYTHONPATH=/app

CMD ["python", "src/ingestion/ingest.py"]
