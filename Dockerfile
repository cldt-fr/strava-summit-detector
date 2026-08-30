FROM python:3.12-slim AS base

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /srv

RUN apt-get update \
 && apt-get install -y --no-install-recommends curl ca-certificates \
 && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY app ./app
COPY migrations ./migrations
COPY scripts ./scripts

# The importer pulls heavy deps (libosmium); it lives in its own layer so the
# API and worker images stay small. Installed only in the `importer` stage.
FROM base AS importer
COPY requirements-import.txt .
# libexpat1 / libbz2 are runtime dependencies of the osmium wheels.
RUN apt-get update \
 && apt-get install -y --no-install-recommends libexpat1 libbz2-1.0 zlib1g \
 && pip install -r requirements-import.txt \
 && rm -rf /var/lib/apt/lists/*

FROM base AS app
