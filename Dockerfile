FROM python:3.12-slim

# Named TZ is ignored without this. /etc/localtime is also mounted at run time.
RUN apt-get update && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml ./
COPY src ./src
# Pin below FastAPI 0.165. Unpinned latest enables native telemetry that
# calls opentelemetry get_logger with a signature the installed API rejects,
# and every request returns 500.
RUN pip install --no-cache-dir \
    "fastapi==0.115.12" \
    "uvicorn==0.32.1" \
    "httpx==0.28.1" \
    "pyyaml==6.0.2"

ENV PYTHONPATH=src
CMD ["python", "-m", "fleet_gateway.server"]
