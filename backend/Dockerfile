FROM python:3.12-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt \
    REQUESTS_CA_BUNDLE=/etc/ssl/certs/ca-certificates.crt

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY certs/*.crt /usr/local/share/ca-certificates/
RUN update-ca-certificates

WORKDIR /app

COPY pyproject.toml ./
RUN pip install --upgrade pip \
    && pip install "setuptools>=68" \
    && pip install .

# Development/test stage (includes pytest and sanitized test suite; NOT published to GHCR)
FROM base AS dev
RUN pip install ".[dev]"
COPY app ./app
COPY blocks ./blocks
RUN pip install --no-deps --no-build-isolation -e .
COPY tests ./tests

EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--timeout-graceful-shutdown", "5"]

# Production runtime stage (default target): strictly app + blocks, no tests/ or pytest
FROM base AS runtime
COPY app ./app
COPY blocks ./blocks
RUN pip install --no-deps --no-build-isolation -e .

EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--timeout-graceful-shutdown", "5"]
