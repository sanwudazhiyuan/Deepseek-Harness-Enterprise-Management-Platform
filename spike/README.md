# DSH Platform M0 Edge Spike

Throwaway harness proving that one real `@deepseek-ai/dsh` container boots,
binds a concrete bridge IP, and prints its launch URL. M0.1 starts only `dsh`;
M0.2 adds `traefik`; M0.3 adds `auth-stub` and `sse` behind the `stubs`
profile. Start those two explicitly (`--profile stubs` or by service name);
a bare `up -d` does not create them. `/internal/forward-auth` deliberately has
no Traefik router: it must stay reachable only from inside the `spike`
network, so a host request is a 404.

## Host constraint: Docker Desktop for Windows

Docker bridge IPs are unreachable **from this Windows host**, so the M0.2
cookie mint cannot run on the host. The harness therefore mints the
`dsh-auth-*` cookie from a sibling container on the `spike` network (the
in-network helper added in M0.2). The helper path is used on every host in
this spike; a Linux host could issue the request directly, but the
implementation intentionally keeps one code path.

This is the deviation the whole spike rests on; do not "fix" it by trying to
reach the bridge IP from Windows.

## Base image provenance

The build uses a local image, `dsh-probe:tmp`, selected with
`ARG BASE_IMAGE=dsh-probe:tmp` (override with `--build-arg`).

Why not `node:24-bookworm-slim` directly: this environment cannot reach
`deb.debian.org`, so `apt-get install iproute2 ca-certificates` fails with
`Clearsigned file isn't valid, got 'NOSPLIT'`. `dsh-probe:tmp` is the same
base with the pinned `dsh` already installed, so the image needs no `apt` and
no `npm` step at build time. There is no `iproute2` in it; the entrypoint
relies solely on `hostname -i` and says so if that fails.

Provenance layer of `dsh-probe:tmp`, derived from `node:24-bookworm-slim`:

```sh
npm config set registry https://registry.npmmirror.com
npm install -g @deepseek-ai/dsh@0.2.2-rc.1
```

Current image ID:

```
sha256:1218084f7392229f5c3f837773e160650b0d7a32e1b3107fc84b223db8831821
```

It has no `RepoDigests` and cannot be pulled or rebuilt against a registry;
do not attempt to digest-pin it. Before `docker compose build`, the image
must exist locally:

```sh
docker image inspect dsh-probe:tmp >/dev/null
```

Rebuild it on a clean machine (Docker Hub is unreachable here, so pull through
a mirror first; `deb.debian.org` is not needed for this layer):

```sh
docker pull docker.1ms.run/library/node:24-bookworm-slim
docker tag docker.1ms.run/library/node:24-bookworm-slim node:24-bookworm-slim
docker build -t dsh-probe:tmp - <<'EOF'
FROM node:24-bookworm-slim
RUN npm config set registry https://registry.npmmirror.com \
 && npm install -g @deepseek-ai/dsh@0.2.2-rc.1
EOF
```

To build the spike image against a different local base:

```sh
docker compose -p dshp-spike -f spike/docker-compose.yml build \
  --build-arg BASE_IMAGE=<local-image> dsh
```

## `/tmp` is mounted `exec`

`dsh`'s native loader (`node-addon-native-custom-loader`) copies its `.node`
binding into a cache under `/tmp` and `dlopen`s it. Docker Desktop mounts
Compose `tmpfs` entries `noexec` by default, which makes that load fail with
`failed to map segment from shared object`. The service therefore declares
`/tmp:exec,size=256m`: it keeps dsh on its default loader path instead of
depending on the undocumented `NARB_DISABLE_NATIVE_CACHE` switch, and the size
cap bounds RAM use during the 100 MiB upload test.

`exec` on a writable tmpfs weakens the read-only container hardening. This is
an accepted spike trade-off only; revisit it in M2 when containers carry real
data and processes are no longer disposable.

## User and bind-mount ownership

The image's `dsh` user is **uid/gid 1001**; uid 1000 is already taken by the
`node` user inherited from the base image. On a Linux host, prepare the data
directories with that ID:

```sh
mkdir -p spike/data/dsh-home spike/data/workspace
sudo chown -R 1001:1001 spike/data
```

On Windows, bind mounts ignore POSIX ownership from the host and the
directories are writable as-is. Leave `USER dsh` as the single source of
truth; do not add a Compose `user:` override.

## Readiness

The `dsh` service has a healthcheck that probes the bound port with Node's
built-in `fetch`: without a token the server answers `401`, which proves the
listener is up. `docker compose up -d --wait dsh` is therefore usable. The
M0.2 mint helper must still loop until the `dsh web: <url>` line appears,
because the URL (and token) is printed after the listener starts and the
healthcheck deliberately does not parse logs.

## Cookie minting (M0.2)

`spike/mint_cookie.py` runs on the host but does not make the HTTP request
itself (the host cannot reach the bridge IP). It polls
`docker compose logs --no-log-prefix dsh` for `^dsh web: ` (taking the **last**
match, so a stale token left by an earlier run never wins), strips the
erase-line escape Compose emits even with `--no-log-prefix`, extracts the
launch token, and pipes it over stdin to a one-shot helper container. Run only
the orchestrator:

```sh
export SPIKE_COOKIE="$(python spike/mint_cookie.py)"   # exactly one line
unset SPIKE_COOKIE
```

The script invokes `docker compose run --rm -T mint` internally and supplies
the token on stdin. Do not run that command by hand: it has no stdin source
and the helper exits with `launch token missing on stdin`. The `mint` service
uses the `tools` profile, so it is never started by `up`. `spike/mint_helper.py`
runs inside it, requests `http://dsh:3080/?token=...` with the
`DSH_PUBLIC_URL` authority as `Host`, and prints the first `dsh-auth-*` pair.
dsh 0.2.2-rc.1 answers a valid token with a **303** and `Set-Cookie`, so the
helper accepts any status and inspects headers rather than assuming 200. It
then probes `GET /` with the new cookie and requires **200**; a 401 aborts the
mint before anything is printed. Diagnostics print status and header names
only.

The launch token is per-process, not single-use: it stays stable for the life
of the `dsh` process and every mint issues a new cookie value (`issuedAt`
changes). Restarting that process (including a container restart) creates a
new token, so the mint always takes the **last** launch line. The script
prints the poll count on stderr, so redact the cookie when capturing stdout.

**The launch token is a secret.** `dsh` prints it in `docker compose logs`, and
anyone who can read the token can mint a new cookie. Do not paste raw logs into
tickets; redact `token=...`.

## Traefik and the dynamic contract (M0.2)

`spike/traefik/traefik.yml` and `spike/traefik/dynamic/_shared.yml` are
committed. `spike/render_dynamic.py` creates `dynamic/` if needed and writes
`spike/traefik/dynamic/spike.yml` atomically with the minted cookie (mkstemp in
the target directory with mode `0600`, then rename). That file contains a live
session credential, so it is gitignored. On Windows there is no POSIX mode:
`ls -l` reports `rw-r--r--` (0644) and `os.chmod` only toggles the read-only
attribute. Do not rely on the mode there; keep the file out of sync and out of
the build context instead (see below).

The EISDIR hazard is about the **directory**, not the file: Docker creates a
missing bind-mount source as a directory. Mounting the whole `./traefik`
directory means `traefik.yml`, `dynamic/_shared.yml` and `dynamic/` must exist
before the first start. After that, the renderer only replaces a file inside
the existing `dynamic/`.

```sh
export SPIKE_COOKIE="$(python spike/mint_cookie.py)"
python spike/render_dynamic.py
unset SPIKE_COOKIE
docker compose -p dshp-spike -f spike/docker-compose.yml up -d traefik
```

On a later re-render use `restart traefik`, not `up -d traefik`: `up -d` is a
no-op for an already-running container, and the reload below does not work on
Windows.

**Credential handling.** `spike.yml` holds a 30-day bearer cookie, and this
repository lives under a BaiduSyncdisk-synced folder. The file is gitignored
and excluded by `spike/.dockerignore`, but BaiduSyncdisk still copies it. Keep
it out of sync, or move the generated file outside the repository, if the
machine's sync account is not trusted with the dsh session.

**Host finding: dynamic reload does not work on Docker Desktop for Windows.**
The container sees rewritten `spike.yml`, but Traefik 3.2.5 never reloads it:
bind-mount fsnotify events are not propagated from the Windows host into the
VM (an in-place write and a write from another container both fail too).
Traefik keeps serving the config loaded at startup, and v3.2.5 has no
"configuration reloaded" log message. On Windows, restart `traefik` after
re-rendering; on a Linux host the file provider `watch: true` works as
specified. A shared named volume is the likely Windows-dev fix, but that is an
M1 decision, not part of this spike.

With `auth-stub` absent, `GET /dsh/spike/` matches router `dsh-spike@file`
(shown in the access log) and returns **500**, not 404. Traefik's ForwardAuth
middleware returns 500 when the auth upstream is unreachable, not 502; the
important property is that the route matched and the request never reached
dsh. `GET /dsh/spike` returns 302 to `/dsh/spike/`.

## Cookie lifecycle

The spike renders one cookie and never manages its lifetime. Recorded facts:

- dsh issues the cookie with `Max-Age`/`Expires` derived from
  `cookieMaxAgeDays=30`, so it is valid for **30 days**
  (`expiresAt - issuedAt = 2,592,000,000 ms`).
- The signing secret persists in `spike/data/dsh-home/.credentials.yaml`.
  **Restarting `dsh` does not invalidate an old cookie**; only clearing that
  file (or otherwise rotating the secret) does.
- **Re-minting does not revoke previously issued cookies.** Every mint adds
  another valid cookie until it expires or the secret rotates.
- When the cookie expires, dsh answers `401` with `dsh web authentication
  required; reopen the URL printed by dsh web.` The `platform-auth` middleware
  still passes, so the user sees a bare 401 / broken SPA rather than the
  platform login, and the dsh healthcheck stays green.

To rotate deliberately: clear `spike/data/dsh-home/.credentials.yaml`, restart
`dsh`, then re-mint, re-render, and restart `traefik` (Windows; on Linux the
file provider reloads). `mint_cookie.py` now probes the new cookie and fails
loudly if dsh rejects it, so a stale token cannot be rendered silently. It
cannot detect a wrong public authority: the probe reuses the same
`DSH_PUBLIC_URL` authority it minted the cookie with and talks to `dsh:3080`
directly rather than through Traefik, so an authority override on the browser
side (a different Host, port, or base path) still passes the probe. dsh binds
the cookie to the minted authority: with the current configuration
`Host: 127.0.0.1:8080` returns 200 while `Host: localhost:8080` returns 401
against the same `dsh` process.

The spike authority is **`127.0.0.1:8080`**, not `localhost:8080`.
`DSH_PUBLIC_URL` and `DSH_TRUSTED_HOST` in `docker-compose.yml` must both use
it: Playwright cannot override the per-request `Host` header, and `localhost`
resolution is unreliable on this host. Changing either value requires a new
mint, a re-render, and a `traefik` restart, because dsh binds the cookie to
the authority it was started with.

M2 must implement what the spike deliberately omits: mint-and-verify on
instance start, re-mint once on an upstream 401, reload (or restart) the proxy,
and per-user sessions instead of one shared injected cookie.

## Verifying the edge (M0.4)

`spike/check_edge.py` makes HTTP-level assertions against
`http://127.0.0.1:8080` using only the fixed platform cookie
`spike_session=ok`; Traefik injects the dsh bearer cookie, so the scripts never
read or print it. `spike/e2e.mjs` drives Chromium (1440×960) through the same
mount.

```sh
python spike/check_edge.py
pnpm --dir spike e2e
```

`spike` is a workspace package, so the root `pnpm-lock.yaml` governs it.
Install the browser without `--with-deps` (the image lacks `apt` access):

```sh
pnpm --dir spike exec playwright install chromium
```

If the Chromium download stalls, set
`PLAYWRIGHT_DOWNLOAD_HOST=https://cdn.npmmirror.com/binaries/playwright` and
retry. On this host the default CDN stalled at 0%; the mirror completed the
Chromium and headless-shell downloads (slowly but without errors).

The e2e's proof that the client bundle executed is the registered settings
section `data-testid="platform-spike-placeholder"`; the spike plugin
deliberately exposes no global marker. That section is **SPIKE ONLY — remove in
M3**; M3 replaces it with the real project/quota/queue panel. Its section id
and `data-testid` are both explicitly named placeholders.

Check 11 asserts `#root` has child nodes and a visible `#root button:visible`
(not merely a non-empty title). Check 12 verifies HTTP requests from
`page.on('request')` and WebSockets from `page.on('websocket')` separately,
because `page.on('request')` never reports `ws:` URLs. Check 13 requires the
socket pathname to start with `/dsh/spike/api/remote.mux`, not merely end with
`remote.mux`. Check 8 requires time-to-first-frame < 2 s, at least five frames
with a minimum gap of 0.5 s, a total span of at least 3.5 s, and a maximum gap
under 2.5 s, so a buffered burst fails. Check 17 starts a throwaway Traefik and
header-echo container on the `spike` network (host port 18082), sends
`Cookie: spike_session=ok; foo=bar` through the same
`platform-auth -> inject-spike` chain, and asserts the echo saw exactly one
`Cookie` header equal to the injected `dsh-auth-*` pair with neither
`spike_session` nor `foo`. Both probe containers are removed before the script
exits.

**Upload limitation (Windows, this host).** `DSH_HOME` is a bind mount whose
root is owned by `root` inside the VM, so dsh's attachment store fails its
`chmod` with `EPERM`. Through the edge, uploads of 64 KiB and larger return
`502`: dsh aborts the still-unread request stream after the storage failure and
**Traefik synthesizes the 502 from that aborted upstream; dsh does not send the
502**. Uploads of 16 KiB and smaller return `200` with dsh's JSON error. Check
7 therefore has two branches: `200` with `{"ok": true}`, or a `5xx`/aborted
response **plus a dsh-process log line for the same file name containing the
storage `EPERM`**. The log line comes from the SPIKE ONLY
`spike/upload_observer.mjs` plugin, which wraps `fileUploads.uploadStream`,
logs the error dsh otherwise swallows, and rethrows it unchanged. A 502 with no
such line fails the check, so a dead dsh or broken auth cannot pass. The
`200 {"ok": true}` branch is unreachable on this host for exactly that reason;
re-verify it on a Linux host whose bind mount supports `chmod`.

The dsh 300 MiB request-body cap applies only to **buffered** routes. Check 7b
sends 1 MiB and 100 MiB to `settings/describe`, gets `400 body is not JSON` for
both, and requires the 100 MiB elapsed time to scale with the body. A direct
probe with a declared 301 MiB body returned `413` in 0.67 s without reading it
(the declared length is checked before buffering). `uploadFileBinary` is a
**streaming** route, so that cap does not govern it.

Running dsh as root or moving `DSH_HOME` to a named volume would fix storage,
but both are M1/M2 decisions, not this spike's.

## Running

```sh
pnpm --dir plugin build
mkdir -p spike/data/dsh-home spike/data/workspace
docker compose -p dshp-spike -f spike/docker-compose.yml build dsh
docker compose -p dshp-spike -f spike/docker-compose.yml up -d --wait dsh
docker compose -p dshp-spike -f spike/docker-compose.yml logs --no-log-prefix dsh
```

Compose prefixes log lines with the container name and an ANSI erase-line
sequence. Use `--no-log-prefix` and strip the escape if you need to match
`^dsh web: https?://` literally; `docker logs dshp-spike-dsh` has no prefix.

Traefik is not started in M0.1. The bind mount covers the whole `./traefik`
directory (`./traefik:/etc/traefik:ro`), so Docker never has to invent a path
inside it. Docker creates a missing bind-mount **source** as a directory:
`traefik.yml` and `dynamic/_shared.yml` must be committed, and `dynamic/` must
exist before the first `traefik` start (`render_dynamic.py` creates it).

Traefik is pinned to `traefik:v3.2.5`: the floating `v3.2` tag stalls on every
registry mirror here. Both `docker.1ms.run/traefik:v3.2.5` and
`traefik:v3.2.5` are present locally and resolve to the same image ID. If
Docker Hub is unreachable, pre-pull through the mirror:

```sh
docker pull docker.1ms.run/library/traefik:v3.2.5
docker tag docker.1ms.run/library/traefik:v3.2.5 traefik:v3.2.5
```

## Resetting state

There are no named volumes, only bind mounts, so `docker compose down -v`
resets nothing. To reset the dsh home, remove its contents on the host:

```sh
docker compose -p dshp-spike -f spike/docker-compose.yml down
rm -rf spike/data/dsh-home/* spike/data/dsh-home/.[!.]*
```

Removing the home deletes the signing secret, so every rendered cookie becomes
invalid: re-mint, re-render, and restart `traefik` (on Linux the file provider
reloads) before testing the edge again.

`spike/data/dsh-home/.credentials.yaml` is gitignored but still synchronized
by BaiduSyncdisk, because the repository itself lives under that folder. The
same applies to the rendered `spike/traefik/dynamic/spike.yml`. For anything
beyond this throwaway spike, put the home and the generated config on a
non-synced path or a named volume; do not let real credentials sync through
the repo directory.

## Not a pattern

`auth-stub`, `sse`, and `traefik` are deliberately unhardened spike services:
no `read_only`, no `cap_drop`, no resource limits, and they run as root. They
exist to exercise the M0 edge contract and must not be copied into production
or the M1+ runtime.

`spike/upload_observer.mjs` is a spike-only observation hook, not product
code: it wraps the upload service to log the storage error dsh swallows and
rethrows it unchanged. Remove it with the rest of the spike in M1/M3.