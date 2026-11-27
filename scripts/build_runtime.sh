#!/usr/bin/env bash
set -euo pipefail
pnpm --dir plugin build
# DSH_STAGE selects the dsh source stage in the Dockerfile: dsh-npm (default,
# pinned install from the npm mirror) or dsh-vendored (reuse the local spike
# image on build networks that reset large npm downloads).
# NPM_REGISTRY is a build arg so a network that resets one mirror's large
# downloads can switch without editing the Dockerfile (the Tencent mirror
# reset mid-install here; npmmirror served the same package).
docker build --build-arg DSH_STAGE="${DSH_STAGE:-dsh-npm}" \
  --build-arg NPM_REGISTRY="${NPM_REGISTRY:-https://registry.npmmirror.com/}" \
  -f docker/dsh-runtime.Dockerfile -t dsh-runtime:0.2.3-alpha.2-m6.1 .
