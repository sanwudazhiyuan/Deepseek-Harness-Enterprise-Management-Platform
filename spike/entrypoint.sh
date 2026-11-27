#!/bin/sh
# Resolve the container's own bridge IPv4 and start `dsh web` bound to it.
# `hostname -i` is preferred; fall back to `ip` because some network setups
# return a hostname or nothing here.
set -eu

BIND_IP="$(hostname -i 2>/dev/null | tr ' \t' '\n' | grep -E '^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$' | head -n1 || true)"

if [ -z "${BIND_IP}" ]; then
  echo "entrypoint: no IPv4 bridge address from hostname -i (iproute2 is not installed in this image)" >&2
  exit 1
fi

echo "entrypoint: binding dsh web to ${BIND_IP}:3080" >&2

# --patch is a launcher flag: it must come before the web app's own flags,
# otherwise the app parser rejects it as an unknown option.
exec dsh web --patch /data/dsh/overlays/overlay.yml \
  --no-open --host "${BIND_IP}" --port 3080 \
  --public-url "${DSH_PUBLIC_URL:?DSH_PUBLIC_URL is required}" \
  --trusted-host "${DSH_TRUSTED_HOST:?DSH_TRUSTED_HOST is required}"
