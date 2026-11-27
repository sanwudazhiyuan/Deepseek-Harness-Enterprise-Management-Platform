# Fallback base: deb.debian.org is unreachable from the build sandbox, so
# `apt-get install iproute2` fails against the plain node:24-bookworm-slim base.
# dsh-probe:tmp is a local node:24-bookworm-slim derivative that already has
# @deepseek-ai/dsh@0.2.2-rc.1 installed globally (verified: `dsh --version`
# prints 0.2.2-rc.1). The entrypoint prefers `hostname -i`, so the missing
# iproute2 package does not block bridge-IP detection.
ARG BASE_IMAGE=dsh-probe:tmp
FROM ${BASE_IMAGE}

# UID 1000 is already taken by the image's `node` user; use 1001 for `dsh`.
RUN useradd --create-home --uid 1001 dsh
COPY entrypoint.sh /usr/local/bin/dsh-entrypoint
RUN chmod 0755 /usr/local/bin/dsh-entrypoint

USER dsh
WORKDIR /workspace
ENTRYPOINT ["/usr/local/bin/dsh-entrypoint"]
