# Control plane image: build the React SPA, then serve it from FastAPI.
#
# Runs both listeners (public :8000 and internal :8001) via
# platform_api.serve, which binds DSHP_PUBLIC_BIND / DSHP_INTERNAL_BIND from
# config. The production bind validator rejects 0.0.0.0 outside development,
# so the old single-listener uvicorn --host 0.0.0.0 CMD is gone.
#
# Requires the dsh-runtime image to exist locally (scripts/build_runtime.sh
# builds it first); the runtime stage supplies the generated row-map.json.
FROM dsh-runtime:0.2.3-alpha.2-m6.1 AS runtime

FROM node:24-bookworm-slim AS web-build
WORKDIR /src
RUN corepack enable
# registry.npmjs.org is unreachable from this build network; the mirror serves
# the same packages. Override on a host with direct npm access.
ARG NPM_REGISTRY=https://mirrors.cloud.tencent.com/npm/
# The pnpm store and corepack's pnpm download are cache-mounted, so a rebuild
# after a source change re-resolves from disk instead of re-downloading every
# package. Without these the install layer is invalidated by the COPYs below
# and the whole dependency tree comes down again.
COPY pnpm-workspace.yaml package.json ./
COPY web/package.json web/package.json
COPY plugin/package.json plugin/package.json
RUN --mount=type=cache,target=/root/.cache/node \
    --mount=type=cache,target=/root/.local/share/pnpm/store \
    sh -c 'pnpm config set registry "$NPM_REGISTRY" && pnpm install --frozen-lockfile=false'
COPY web web
RUN pnpm --dir web build

FROM python:3.12-slim
WORKDIR /app
ENV PYTHONUNBUFFERED=1
# Bake the tuned platform settings so they are present without a deploy-time
# mount; load_platform_yaml falls back to defaults when the file is missing.
# A deployment may override by mounting its own file and pointing this env at it.
ENV DSHP_PLATFORM_YAML=/app/platform.yaml
# git is required: workspace.py clones instance templates via git subprocess.
# docker.io is intentionally omitted: the Docker Python SDK talks to the
# mounted /var/run/docker.sock directly; no CLI or in-container daemon needed.
#
# Plain-HTTP Debian sources are intercepted on some build networks (apt
# reports "NOSPLIT"); HTTPS on a reachable mirror avoids that. Build-network
# detail, not a product requirement: override on a host with direct access.
ARG APT_MIRROR=https://mirrors.aliyun.com
RUN sed -i \
      -e "s|http://deb.debian.org/debian-security|${APT_MIRROR}/debian-security|g" \
      -e "s|http://deb.debian.org/debian|${APT_MIRROR}/debian|g" \
      /etc/apt/sources.list.d/debian.sources \
 && apt-get update \
 && apt-get install -y --no-install-recommends git \
 && rm -rf /var/lib/apt/lists/*
COPY pyproject.toml ./
COPY alembic.ini ./
COPY migrations migrations
COPY platform_core platform_core
COPY platform_api platform_api
# The acceptance smoke runs the signing probe inside this container so the
# internal listener stays unpublished.
COPY scripts/ingest_probe.py /app/scripts/ingest_probe.py
# PyPI is slow from this build network; the mirror serves the same packages.
# Override on a host with fast direct PyPI access.
ARG PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple/
# The HTTP cache is a BuildKit cache mount rather than --no-cache-dir: the
# layers below (COPY platform_core/platform_api) invalidate this RUN on every
# backend change, and without a persistent cache each rebuild downloads every
# wheel again.
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install --index-url "$PIP_INDEX_URL" .
COPY --from=web-build /src/web/dist /app/platform_api/static
COPY --from=runtime /opt/dsh-platform/row-map.json /opt/dsh-platform/row-map.json
COPY docker/traefik /app/docker/traefik
COPY platform.yaml /app/platform.yaml
EXPOSE 8000 8001
CMD ["sh", "-c", "alembic upgrade head && python -m platform_api.serve"]
