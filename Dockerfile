# ─────────────────────────────────────────────────────────────
# Canopex Application Image
#
# Extends treesight-base (our custom slim Functions runtime)
# with application dependencies and code only.
#
# Base image: ghcr.io/<owner>/treesight-base:latest
# Built by CI on every push to main.
# ─────────────────────────────────────────────────────────────
ARG UV_VERSION=0.12.15
ARG BASE_IMAGE=treesight-base:latest
FROM ghcr.io/astral-sh/uv:${UV_VERSION} AS uv

FROM ${BASE_IMAGE} AS rust-build
COPY --from=uv /uv /usr/local/bin/uv
ENV HOME=/home/vscode \
    UV_PYTHON=3.12 \
    UV_PYTHON_PREFERENCE=only-system \
    RUSTUP_HOME=/opt/rustup \
    CARGO_HOME=/opt/cargo \
    PATH=/opt/cargo/bin:$PATH
RUN set -eux; \
    apt-get update; \
    apt-get install -y --no-install-recommends build-essential curl ca-certificates; \
    rm -rf /var/lib/apt/lists/*; \
    curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs \
        | sh -s -- -y --profile minimal --default-toolchain stable
COPY rust/ /build/rust/
RUN uv build --wheel --out-dir /wheels /build/rust

FROM ${BASE_IMAGE}

ARG APP_VERSION=0.0.0-dev
ARG GIT_SHA=unknown

LABEL org.opencontainers.image.source="https://github.com/Hardcoreprawn/azure-workflow-for-kml-satellite" \
      org.opencontainers.image.description="Canopex – satellite vegetation-analysis API" \
      org.opencontainers.image.version="${APP_VERSION}" \
      org.opencontainers.image.revision="${GIT_SHA}"

ENV APP_VERSION=${APP_VERSION} \
    GIT_SHA=${GIT_SHA}

# Install uv for fast, deterministic dependency resolution
COPY --from=uv /uv /usr/local/bin/uv

# Install Python packages (production only, from lockfile)
COPY pyproject.toml uv.lock ./
RUN uv export --no-dev --no-hashes > .build-requirements.txt && \
    uv pip install --system -r .build-requirements.txt && \
    rm -f .build-requirements.txt

COPY --from=rust-build /wheels/ /tmp/wheels/
RUN uv pip install --system /tmp/wheels/*.whl && \
    python -c "import treesight_rs" && \
    rm -rf /tmp/wheels /usr/local/bin/uv

# Copy application code only (no scripts/, typings/, tests/, docs/)
COPY host.json function_app.py function_registration.py ./
COPY treesight/ treesight/
COPY blueprints/ blueprints/
