# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES.
# All rights reserved.
# SPDX-License-Identifier: Apache-2.0

# ---------------------------------------------------------------------------
# Auto Ontology FastAPI backend image
# ---------------------------------------------------------------------------
# Build:
#
#   docker build -t auto-ontology:latest .
#
# Run:
#
#   docker run --rm -p 3001:3001 --env-file .env auto-ontology:latest
#
# ---------------------------------------------------------------------------

# The image ships uv's managed CPython, and each uv release only knows the
# patch releases that existed when it was cut, so bump both together. 3.12.16
# needs uv >= 0.13; the build fails if uv cannot install the pinned version.
ARG PYTHON_VERSION=3.12.16
ARG UV_VERSION=0.13.7
ARG BASE_IMG=nvcr.io/nvidia/base/ubuntu
ARG BASE_IMG_TAG=jammy-20250619

############################
# Stage 1: builder
############################
FROM $BASE_IMG:$BASE_IMG_TAG AS builder

ARG PYTHON_VERSION
ARG UV_VERSION

# UV_PYTHON overrides .python-version ("3.12", for local development), so the
# image gets exactly PYTHON_VERSION rather than whatever 3.12.x uv defaults to.
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1 \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_PYTHON_INSTALL_DIR=/opt/python \
    UV_PYTHON=${PYTHON_VERSION}

RUN apt-get update \
 && apt-get install -y --no-install-recommends \
        build-essential \
        ca-certificates \
        curl \
        git \
        libpq-dev \
        unixodbc-dev \
 && rm -rf /var/lib/apt/lists/*

# Install uv without introducing a non-NVIDIA build stage.
RUN curl -LsSf "https://astral.sh/uv/${UV_VERSION}/install.sh" \
        -o /tmp/install-uv.sh \
 && env UV_UNMANAGED_INSTALL=/usr/local/bin sh /tmp/install-uv.sh \
 && rm /tmp/install-uv.sh

WORKDIR /app

# Copy lock + project metadata first to maximise layer caching.
COPY pyproject.toml uv.lock .python-version ./
COPY vendor/ vendor/

# Resolve and install the dependency closure into /opt/venv.
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --extra kumo --no-dev --no-install-project

############################
# Stage 2: runtime
############################
FROM $BASE_IMG:$BASE_IMG_TAG AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/venv/bin:${PATH}" \
    PORT=3001

# The pinned base image predates later Ubuntu security fixes (libssl3, gpgv,
# ...), so apply them before installing anything on top.
#
# msodbcsql18 (the TSQLDatabase connector's runtime driver -- Azure SQL,
# Synapse serverless, Fabric SQL endpoints) isn't in Ubuntu's own repos, so its
# Microsoft apt repo has to be registered first. curl/gnupg are only needed to
# do that and are removed again once the driver package is installed, so they
# don't linger in the final image as extra attack surface.
#
# Azure Synapse serverless (and some Azure SQL/Fabric) endpoints don't send
# their issuing CA in the TLS handshake, relying on the client already
# trusting it or fetching it via AIA. Windows does that automatically;
# msodbcsql18's OpenSSL-based TLS stack on Linux does not, so without these
# installed a correct connection fails chain validation with "unable to get
# local issuer certificate" even though Encrypt=yes;TrustServerCertificate=no
# is correct. Names and download URLs are Microsoft's own published list:
# https://learn.microsoft.com/en-us/azure/security/fundamentals/azure-certificate-authority-details
RUN apt-get update \
 && apt-get upgrade -y --no-install-recommends \
 && apt-get install -y --no-install-recommends \
        ca-certificates \
        curl \
        gnupg \
        libpq5 \
        tini \
 && curl -sSL https://packages.microsoft.com/keys/microsoft.asc \
        | gpg --dearmor -o /usr/share/keyrings/microsoft-prod.gpg \
 && echo "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/microsoft-prod.gpg] https://packages.microsoft.com/ubuntu/22.04/prod jammy main" \
        > /etc/apt/sources.list.d/mssql-release.list \
 && apt-get update \
 && ACCEPT_EULA=Y apt-get install -y --no-install-recommends msodbcsql18 unixodbc \
 && for cert in \
        "Microsoft Azure RSA TLS Issuing CA 03" \
        "Microsoft Azure RSA TLS Issuing CA 04" \
        "Microsoft Azure RSA TLS Issuing CA 07" \
        "Microsoft Azure RSA TLS Issuing CA 08" \
        "Microsoft Azure RSA TLS Issuing CA 03 - xsign" \
        "Microsoft Azure RSA TLS Issuing CA 04 - xsign" \
        "Microsoft Azure RSA TLS Issuing CA 07 - xsign" \
        "Microsoft Azure RSA TLS Issuing CA 08 - xsign" \
        "Microsoft RSA Root Certificate Authority 2017" \
        "Microsoft TLS RSA Root G2" \
        "Microsoft TLS G2 RSA CA OCSP 01" \
        "Microsoft TLS G2 RSA CA OCSP 02" \
        "Microsoft TLS G2 RSA CA OCSP 03" \
        "Microsoft TLS G2 RSA CA OCSP 04" \
        "Microsoft TLS G2 RSA CA OCSP 05" \
        "Microsoft TLS G2 RSA CA OCSP 06" \
        "Microsoft TLS G2 RSA CA OCSP 07" \
        "Microsoft TLS G2 RSA CA OCSP 08" \
        "Microsoft TLS G2 RSA CA OCSP 09" \
        "Microsoft TLS G2 RSA CA OCSP 10" \
        "Microsoft TLS G2 RSA CA OCSP 11" \
        "Microsoft TLS G2 RSA CA OCSP 12" \
        "Microsoft TLS G2 RSA CA OCSP 13" \
        "Microsoft TLS G2 RSA CA OCSP 14" \
        "Microsoft TLS G2 RSA CA OCSP 15" \
        "Microsoft TLS G2 RSA CA OCSP 16" \
    ; do \
        encoded=$(printf '%s' "$cert" | sed 's/ /%20/g'); \
        filename=$(printf '%s' "$cert" | tr ' ' '_'); \
        raw="/tmp/${filename}.raw"; \
        out="/usr/local/share/ca-certificates/${filename}.crt"; \
        curl -sSL "https://www.microsoft.com/pkiops/certs/${encoded}.crt" -o "$raw"; \
        if [ ! -s "$raw" ]; then \
            curl -sSL "https://www.microsoft.com/pkiops/certs/${encoded}%20-%20xsign.crt" -o "$raw"; \
        fi; \
        if grep -q "BEGIN CERTIFICATE" "$raw"; then \
            tr -d '\r' < "$raw" | openssl x509 -out "$out" 2>/dev/null || rm -f "$out"; \
        else \
            openssl x509 -inform der -in "$raw" -out "$out" 2>/dev/null || rm -f "$out"; \
        fi; \
        rm -f "$raw"; \
    done \
 && update-ca-certificates \
 && apt-get purge -y --auto-remove gnupg \
 && rm -rf /var/lib/apt/lists/* \
 && groupadd --system --gid 1000 auto_ontology \
 && useradd  --system --uid 1000 --gid auto_ontology --home /app --shell /usr/sbin/nologin auto_ontology

WORKDIR /app

COPY --from=builder /opt/python /opt/python
COPY --from=builder /opt/venv /opt/venv
COPY --chown=auto_ontology:auto_ontology auto_ontology/ ./auto_ontology/
COPY --chown=auto_ontology:auto_ontology pyproject.toml ./
# Fail the image build if the generated permission resource is absent or invalid.
RUN python -c "from auto_ontology.server.users.permissions import permissions_for_role; assert 'group:read' in permissions_for_role('admin')"
# Schema migrations for the `public` schema, run by the `migrate` mode below.
COPY --chown=auto_ontology:auto_ontology alembic/ ./alembic/
COPY --chown=auto_ontology:auto_ontology alembic.ini ./

# Dispatcher entrypoint: selects between the FastAPI server, the ingestion
# service, and the one-shot schema migration based on the first arg.
# Defaults to auto_ontology.server.
COPY --chmod=0755 <<'EOF' /usr/local/bin/entrypoint.sh
#!/bin/sh
set -e
mode="${1:-server}"
case "$mode" in
  server)
    exec python -m auto_ontology.server
    ;;
  ingestion_service)
    exec python -m auto_ontology.ingestion_service
    ;;
  kumo_catalog_gateway)
    exec python -m auto_ontology.retrieval.kumo.catalog_gateway
    ;;
  migrate)
    # Owns `public` only. Prisma owns `frontend` and migrates separately;
    # the two are independent and may run in either order.
    exec alembic upgrade head
    ;;
  *)
    echo "Unknown mode: $mode" >&2
    echo "Usage: docker run <image> [server|ingestion_service|kumo_catalog_gateway|migrate]" >&2
    exit 2
    ;;
esac
EOF

# License and attribution files (OSRB): see CONTAINER_THIRD_PARTY_NOTICES.md.
COPY LICENSE THIRD_PARTY_NOTICES.md CONTAINER_THIRD_PARTY_NOTICES.md OPEN_SOURCE_NOTICE /licenses/

USER auto_ontology

EXPOSE 3001

# `/api/health/live`, not `/api/health`. The latter is the *readiness* probe:
# it queries Postgres and returns 503 when the database is unreachable. Docker
# has no notion of readiness -- HEALTHCHECK produces one binary container state
# -- so pointing it there makes a database blip mark this container unhealthy,
# and anything gating on `condition: service_healthy` (the frontend, in
# docker-compose.yml) then refuses to start behind a backend that is running
# perfectly well.
#
# Restarting this process cannot fix an unreachable database, which is the whole
# reason the health router splits the two and the Helm chart points its
# livenessProbe at /api/health/live and only its readinessProbe at /api/health.
# Readiness stays available on /api/health for the things that can act on it.
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen(f'http://127.0.0.1:{__import__(\"os\").environ.get(\"PORT\",\"3001\")}/api/health/live', timeout=3).status == 200 else 1)"

ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/entrypoint.sh"]
CMD ["server"]
