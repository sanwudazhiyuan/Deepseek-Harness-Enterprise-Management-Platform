# dsh runtime image: one container per provisioned instance.
#
# Build via scripts/build_runtime.sh (builds plugin/lib first, then this
# image). The platform-api image consumes the generated row-map.json from
# this image, so build this one first.
#
# Fat runtime (M6): the image bakes LibreOffice (headless), python3-pip and
# common utilities so instances can convert documents and install pinned
# wheels without network access. It is built on a networked host and shipped
# to the offline target via `docker save` / `docker load` (spec §6.9); expect
# a substantially larger image than the lean dsh-only build. The interpreter
# is Debian bookworm Python 3.11 — the offline wheelhouse must match that
# ABI (cp311 / manylinux x86_64).

# Global build arg (must precede the first FROM): selects the dsh source
# stage below. FROM expands build args; COPY --from does not.
ARG DSH_STAGE=dsh-npm

# --- dsh source stages: exactly one is built, selected by DSH_STAGE ---

# Default: install the pinned dsh from the npm registry. registry.npmjs.org
# is unreachable from some build networks; the mirror serves the same
# package, verified by version. Override on a host with direct npm access.
FROM node:24-bookworm-slim AS dsh-npm
ARG NPM_REGISTRY=https://mirrors.cloud.tencent.com/npm/
RUN npm config set registry "$NPM_REGISTRY" \
 && npm config set fetch-retries 5 \
 && npm config set fetch-retry-maxtimeout 120000 \
 && npm install -g @deepseek-ai/dsh@0.2.3-alpha.2

# Offline alternative for build networks that reset large npm downloads
# mid-transfer (ECONNRESET after several minutes on both npmmirror and the
# Tencent mirror): reuse a locally built image that already carries the
# pinned dsh version — the M0 edge-spike image ships node 24, but it carries
# dsh 0.2.2-rc.1 rather than the version pinned above, so a vendored build must
# be re-made before it can be used for this version. Select with
# --build-arg DSH_STAGE=dsh-vendored; BuildKit then skips the npm stage.
FROM dshp-spike-dsh:latest AS dsh-vendored

# Alias the selected source stage; BuildKit builds only the reachable one.
FROM ${DSH_STAGE} AS dsh-selected

FROM node:24-bookworm-slim
COPY --from=dsh-selected /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -sf ../lib/node_modules/@deepseek-ai/dsh/lib/bin.js /usr/local/bin/dsh

# Debian packages over HTTPS on a mirror that is reachable from the build
# network. Two constraints make the stock sources unusable here:
#
#   * plain HTTP is intercepted (apt reports "Clearsigned file isn't valid,
#     got 'NOSPLIT'"), so HTTPS is required; and
#   * node:*-slim ships no CA bundle, so the certificate store is copied from
#     an image that has one before apt runs.
#
# Both are build-network details, not product requirements: on a host with
# direct Debian access, override the mirror or drop these two lines.
ARG APT_MIRROR=https://mirrors.aliyun.com
COPY --from=python:3.12-slim /etc/ssl/certs/ca-certificates.crt /etc/ssl/certs/ca-certificates.crt
# libreoffice-nogui is the bookworm metapackage (core+writer+calc+impress+math,
# no GUI components); fonts-liberation is listed explicitly because
# --no-install-recommends would otherwise drop the fonts conversions need.
RUN sed -i \
      -e "s|http://deb.debian.org/debian-security|${APT_MIRROR}/debian-security|g" \
      -e "s|http://deb.debian.org/debian|${APT_MIRROR}/debian|g" \
      /etc/apt/sources.list.d/debian.sources \
 && apt-get update \
 && apt-get install -y --no-install-recommends \
      git ripgrep jq curl ca-certificates iproute2 python3 python3-yaml xdg-user-dirs \
      libreoffice-nogui python3-pip fonts-liberation \
 && rm -rf /var/lib/apt/lists/*

# The base image already ships a `node` user at uid 1000 / gid 1000, so
# `useradd --uid 1000` would fail. The platform container contract requires
# uid/gid 1000 (docker_runtime.py runs instances as "1000:1000" and
# instances.py chowns workspace/home to 1000:1000), so rename the existing
# node user/group to dsh in place instead of creating a new uid.
RUN groupmod -n dsh node \
 && usermod -l dsh -d /home/dsh -m node

# The whole package layout matters: dsh's client-module loader finds the
# browser bundle through the manifest's dsh.client declaration, so the image
# needs package.json (and the bundle patch) next to lib/, not just the two
# built files.
COPY plugin/package.json plugin/cordis.patch.yml /opt/dsh-platform/plugin/
COPY plugin/lib /opt/dsh-platform/plugin/lib
COPY scripts/row_map.py /opt/dsh-platform/row_map.py
RUN mkdir -p /tmp/dsh-home \
 && DSH_HOME=/tmp/dsh-home python3 /opt/dsh-platform/row_map.py /opt/dsh-platform/row-map.json \
 && rm -rf /tmp/dsh-home

COPY docker/dsh-runtime/entrypoint.sh /usr/local/bin/dsh-entrypoint
RUN chmod 0755 /usr/local/bin/dsh-entrypoint

USER dsh
WORKDIR /workspace
ENTRYPOINT ["/usr/local/bin/dsh-entrypoint"]
