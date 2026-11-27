#!/bin/sh
set -eu

BIND_IP="$(hostname -i 2>/dev/null | tr ' ' '\n' | grep -E '^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$' | grep -vE '^(127\.|169\.254\.)' | head -n1 || true)"
if [ -z "${BIND_IP}" ]; then
  echo "entrypoint: no IPv4 bridge address" >&2
  exit 1
fi

OVERLAY="/data/dsh/overlays/${DSH_PLATFORM_PUBLIC_ID:?missing public id}.yml"
test -r "${OVERLAY}" || { echo "entrypoint: overlay not readable: ${OVERLAY}" >&2; exit 1; }

# dsh creates its default workspace through xdg-user-dir DOCUMENTS. Point
# DOCUMENTS at the persistent /workspace mount so a first-time user lands in
# a real (backed-up, writable) directory instead of the ephemeral HOME.
XDG_DIR="${XDG_CONFIG_HOME:-/home/dsh/.dsh/.config}"
mkdir -p "${XDG_DIR}"
printf 'XDG_DOCUMENTS_DIR="/workspace"\n' > "${XDG_DIR}/user-dirs.dirs"

# M6: install the project's pinned Python packages from the offline
# wheelhouse before dsh boots. pip --user writes under $HOME/.local; the
# image's /home/dsh/.local is on the read-only layer, so HOME must point at
# the persistent writable bind (the platform also sets HOME in the container
# env; export it here defensively for manual runs). The skip marker lives
# next to the packages so it survives container recreation on restart.
#
# Skip-key assumption: the hash covers the requirements TEXT only, not the
# wheelhouse contents or the interpreter ABI. That is safe because pins are
# strict (validator-enforced ==) and the wheelhouse/ABI are pinned per image
# tag: replacing a same-version wheel or changing the ABI requires an
# image/tag bump (the wheelhouse ships with the image).
export HOME=/home/dsh/.dsh
REQ="/data/dsh/requirements/${DSH_PLATFORM_PUBLIC_ID}.txt"
if [ -r "${REQ}" ] && [ -s "${REQ}" ]; then
  HASH_FILE="${HOME}/.requirements-hash"
  REQ_HASH="$(sha256sum "${REQ}" | cut -d' ' -f1)"
  # POSIX sh has no pipefail: a failed sha256sum would leave REQ_HASH empty
  # and could alias a truncated marker. Refuse to proceed without a hash.
  [ -n "${REQ_HASH}" ] || { echo "entrypoint: cannot hash requirements file" >&2; exit 1; }
  if [ -r "${HASH_FILE}" ] && [ "$(cat "${HASH_FILE}")" = "${REQ_HASH}" ]; then
    echo "entrypoint: requirements unchanged, skipping pip install" >&2
  else
    # Offline only: no index, no network fallback. Any failure aborts the
    # start so the platform marks the instance error instead of booting a
    # partial environment. The message names the file, never its contents.
    # --break-system-packages is required by Debian bookworm's PEP 668 marker
    # even for --user installs; with --user the target is $HOME/.local on the
    # writable bind, so the read-only system site-packages is never touched.
    if ! python3 -m pip install --user --break-system-packages \
        --no-index --no-cache-dir \
        --disable-pip-version-check --no-input \
        --find-links /data/wheelhouse -r "${REQ}"; then
      echo "entrypoint: pip install failed for ${REQ}; aborting start" >&2
      exit 1
    fi
    # Record the hash only after a successful install, atomically. A marker
    # write failure here is intentional fail-fast (set -e): a broken home
    # must abort the start, not silently skip every future install.
    printf '%s\n' "${REQ_HASH}" > "${HASH_FILE}.tmp"
    mv "${HASH_FILE}.tmp" "${HASH_FILE}"
  fi
fi

# --patch is a launcher flag: it must precede the web app's own flags,
# otherwise the app parser rejects it as an unknown option (start_failed).
exec dsh web --patch "${OVERLAY}" \
  --no-open --host "${BIND_IP}" --port 3080 \
  --public-url "${DSH_PUBLIC_URL:?missing public url}" \
  --trusted-host "${DSH_TRUSTED_HOST:?missing trusted host}"
