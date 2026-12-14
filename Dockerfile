# Garamatic Agentic Service - MCP Server
# Multi-stage build for smaller image size

# Stage 1: Build / Install dependencies
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 AS builder
WORKDIR /app

# Install uv via pip
RUN pip install --no-cache-dir uv

# Copy dependency file and source
COPY pyproject.toml .
COPY README.md .
COPY src/ src/

# Install dependencies into a virtual environment (isolates uv itself from the runtime)
RUN uv venv /opt/venv && \
    VIRTUAL_ENV=/opt/venv uv pip install --no-cache .

# Stage 2: Runtime — minimal image
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

# The slim base shipped 56 HIGH/CRITICAL advisories (util-linux, libsqlite3,
# pam/login) with fixes available upstream. Upgrade at build time; trivy image
# scan, 2026-12-13 — see security-review/sca/.
RUN apt-get update \
 && apt-get upgrade -y --no-install-recommends \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Copy the virtual environment from builder
COPY --from=builder /opt/venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

# Ensure data directory exists for the approvals database
RUN mkdir -p /app/data

# Run as an unprivileged user: no reason for a network service to hold uid 0.
RUN groupadd --gid 10001 app \
 && useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin app \
 && chown -R app:app /app
USER app

# Expose port for SSE transport
EXPOSE 3001

# Default command runs the MCP server for external AI clients
CMD ["garamatic-mcp"]

# Alternative: run the REST API server (includes /agent/chat, CORS, /health)
# CMD ["garamatic-api"]
