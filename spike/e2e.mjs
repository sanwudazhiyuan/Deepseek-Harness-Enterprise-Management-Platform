import { chromium } from 'playwright'
import { execFileSync } from 'node:child_process'
import { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'

const base = 'http://127.0.0.1:8080'
const mount = `${base}/dsh/spike/`
const wsMount = 'ws://127.0.0.1:8080/dsh/spike/'
// M3 replaced the spike placeholder with the real project panel; the harness
// now targets that section and its navigation label.
const PANEL_TESTID = 'platform-project-panel'
const PANEL_LABEL = '项目与配额'
const SECTION_SELECTOR = `[data-testid="${PANEL_TESTID}"]`

const watchdog = setTimeout(() => {
  console.error('e2e watchdog: no result within 180s')
  process.exit(2)
}, 180000)

const results = []
function assert(name, ok, detail = '') {
  results.push(ok)
  console.log(`${ok ? 'PASS' : 'FAIL'} ${name}${detail ? ` [${detail}]` : ''}`)
}

function docker(args) {
  return execFileSync('docker', args, { encoding: 'utf8', stdio: ['ignore', 'pipe', 'pipe'] })
}

function dockerQuiet(args) {
  try {
    execFileSync('docker', args, { stdio: 'ignore' })
  } catch {}
}

const ECHO_SOURCE = `import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps({"headers": list(self.headers.items())}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


ThreadingHTTPServer(("0.0.0.0", 9001), Handler).serve_forever()
`

function probeTraefikConfig() {
  return `entryPoints:
  web:
    address: ":80"
providers:
  file:
    directory: /etc/traefik/dynamic
    watch: false
log:
  level: INFO
`
}

function probeDynamicConfig(cookiePair) {
  return `http:
  middlewares:
    platform-auth:
      forwardAuth:
        address: http://auth-stub:8080/internal/forward-auth
        trustForwardHeader: false
        authRequestHeaders:
          - Cookie
          - X-Forwarded-Uri
          - X-Forwarded-Host
          - X-Forwarded-Proto
          - X-Forwarded-For
          - Accept
    inject-spike:
      headers:
        customRequestHeaders:
          Cookie: ${cookiePair}
    strip-probe:
      stripPrefix:
        prefixes: ["/dsh/spike/probe/"]
  routers:
    spike-header-probe:
      rule: "PathPrefix(\`/dsh/spike/probe/\`)"
      priority: 200
      middlewares: ["platform-auth@file", "inject-spike", "strip-probe"]
      service: spike-header-probe
  services:
    spike-header-probe:
      loadBalancer:
        servers:
          - url: http://dshp-spike-probe-echo:9001
`
}

/**
 * Start a throwaway Traefik + header-echo pair on the spike network. The
 * router uses the same platform-auth -> inject-spike chain as the dsh route,
 * so the echo sees exactly what dsh would see. The probe is scratch only and
 * is removed in the caller's finally block.
 */
async function startHeaderProbe(cookiePair) {
  const dir = mkdtempSync(join(tmpdir(), 'dshp-header-probe-'))
  mkdirSync(join(dir, 'traefik', 'dynamic'), { recursive: true })
  writeFileSync(join(dir, 'echo.py'), ECHO_SOURCE)
  writeFileSync(join(dir, 'traefik', 'traefik.yml'), probeTraefikConfig())
  writeFileSync(join(dir, 'traefik', 'dynamic', 'probe.yml'), probeDynamicConfig(cookiePair))
  dockerQuiet(['rm', '-f', 'dshp-spike-probe-echo', 'dshp-spike-probe-traefik'])
  try {
    docker([
      'run', '-d', '--rm', '--name', 'dshp-spike-probe-echo',
      '--network', 'dshp-spike_spike',
      '-v', `${join(dir, 'echo.py')}:/app/echo.py:ro`,
      'python:3.12-slim', 'python', '/app/echo.py',
    ])
    docker([
      'run', '-d', '--rm', '--name', 'dshp-spike-probe-traefik',
      '--network', 'dshp-spike_spike',
      '-p', '127.0.0.1:18082:80',
      '-v', `${join(dir, 'traefik')}:/etc/traefik:ro`,
      'traefik:v3.2.5',
    ])
  } catch (error) {
    dockerQuiet(['rm', '-f', 'dshp-spike-probe-traefik', 'dshp-spike-probe-echo'])
    rmSync(dir, { recursive: true, force: true })
    throw error
  }
  return {
    dir,
    url: 'http://127.0.0.1:18082/dsh/spike/probe/',
    cleanup() {
      dockerQuiet(['rm', '-f', 'dshp-spike-probe-traefik', 'dshp-spike-probe-echo'])
      rmSync(dir, { recursive: true, force: true })
    },
  }
}

const browser = await chromium.launch()
const context = await browser.newContext({ viewport: { width: 1440, height: 960 } })
await context.addCookies([{ name: 'spike_session', value: 'ok', url: base }])

const page = await context.newPage()
const requests = []
const sockets = []
const bundleProbes = []

page.on('request', (request) => requests.push(request.url()))
page.on('websocket', (socket) => {
  const record = { url: socket.url(), sent: 0, received: 0 }
  sockets.push(record)
  socket.on('framesent', () => {
    record.sent += 1
  })
  socket.on('framereceived', () => {
    record.received += 1
  })
})
page.on('response', (response) => {
  if (!response.url().includes('dsh-platform-plugin/client.js')) return
  bundleProbes.push(
    response
      .text()
      .then((text) => ({ url: response.url(), hasMarker: text.includes(PANEL_TESTID) }))
      .catch(() => ({ url: response.url(), hasMarker: false })),
  )
})

const isMountedSocket = (url) => {
  try {
    const parsed = new URL(url)
    return parsed.pathname.startsWith('/dsh/spike/api/remote.mux')
  } catch {
    return false
  }
}

let probeCleanup = () => {}
let proof15 = 'none'
try {
  await page.goto(mount, { waitUntil: 'load', timeout: 60000 })
  await page.waitForSelector('#root', { timeout: 30000 })

  // 11. A real rendered node, not just a title (any dsh page has a title).
  const title = await page.title()
  const rootChildren = await page.locator('#root > *').count()
  const rootButtons = await page.locator('#root button:visible').count()
  assert(
    '11. #root renders real UI nodes',
    title.length > 0 && rootChildren > 0 && rootButtons > 0,
    `title=${JSON.stringify(title)} root_children=${rootChildren} ` +
      `selector="#root button:visible" count=${rootButtons}`,
  )

  // Wait until the client connection has had a chance to open its mux.
  const deadline = Date.now() + 10000
  while (
    Date.now() < deadline &&
    !sockets.some((socket) => isMountedSocket(socket.url) && socket.sent > 0 && socket.received > 0)
  ) {
    await page.waitForTimeout(200)
  }
  await page.waitForTimeout(500)

  // 12. No HTTP request and no WebSocket escapes the mount. Playwright's
  // `request` event never reports `ws:` URLs, so sockets are checked from
  // their own event.
  const httpRequests = requests.filter((url) => /^https?:/i.test(url))
  const escaped = httpRequests.filter((url) => !url.startsWith(mount))
  const escapedSockets = sockets
    .map((socket) => socket.url)
    .filter((url) => !url.startsWith(wsMount))
  assert(
    '12. every HTTP request and WebSocket stays under /dsh/spike/',
    escaped.length === 0 && escapedSockets.length === 0,
    `http=${httpRequests.length} escaped_http=${escaped.length} ` +
      `ws=${sockets.length} escaped_ws=${escapedSockets.length}` +
      (escaped.length > 0 ? ` http_escaped=${escaped.slice(0, 3).join(',')}` : '') +
      (escapedSockets.length > 0 ? ` ws_escaped=${escapedSockets.slice(0, 3).join(',')}` : ''),
  )

  // 13. The mux must be at the mounted path, not merely end in remote.mux.
  const muxSockets = sockets.filter((socket) => isMountedSocket(socket.url))
  const sent = muxSockets.reduce((total, socket) => total + socket.sent, 0)
  const received = muxSockets.reduce((total, socket) => total + socket.received, 0)
  assert(
    '13. /dsh/spike/api/remote.mux exchanges frames both ways',
    muxSockets.length > 0 && sent > 0 && received > 0,
    `mounted_mux_sockets=${muxSockets.length} all_sockets=${sockets.length} ` +
      `sent=${sent} received=${received}`,
  )

  // 14. A relative fetch from the page resolves under the mount. The endpoint
  // and envelope shape are taken from dsh's own client protocol
  // (dsh-client-connection rpcFetchHandler -> /api/<namespace>/<method>).
  const relative = await page.evaluate(async () => {
    const response = await fetch('api/settings/describe', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({
        type: 'client-request',
        rpcId: 'spike-relative',
        method: 'settings/describe',
        payload: { args: {} },
      }),
    })
    let parsed = null
    try {
      parsed = await response.json()
    } catch {}
    return { status: response.status, result: parsed?.result ?? null }
  })
  assert(
    '14. a relative api/ fetch from the page succeeds',
    relative.status === 200 && relative.result?.ok === true,
    `status=${relative.status} result.ok=${relative.result?.ok}`,
  )

  // 15. The client plugin bundle is served under the mount and executed.
  // Preferred proof: the registered placeholder section in the DOM.
  let domProof = false
  try {
    const dialog = page.locator('[role="dialog"][aria-modal="true"]')
    // A fresh unconfigured deployment opens an onboarding modal that blocks
    // the settings shortcut. Dismiss it before opening settings.
    if ((await dialog.count()) > 0) {
      await page.keyboard.press('Escape')
      await dialog.waitFor({ state: 'hidden', timeout: 5000 }).catch(() => {})
    }
    // Primary entry: the settings.open shortcut shown by the account menu
    // (Ctrl+Alt+, on Windows). The account menu is the localized fallback.
    try {
      await page.keyboard.press('Control+Alt+,')
      await dialog.waitFor({ state: 'visible', timeout: 5000 })
    } catch {
      const labeledButtons = page.locator('button[aria-label]')
      const labels = await labeledButtons.evaluateAll((nodes) =>
        nodes.map((node) => node.getAttribute('aria-label') ?? ''),
      )
      const accountLabel = labels.find((label) => /账号菜单|account menu|account/i.test(label))
      await page.locator(`button[aria-label="${accountLabel ?? '账号菜单'}"]`).click({ timeout: 15000 })
      await page.getByRole('menuitem', { name: /设置|settings/i }).click({ timeout: 15000 })
      await dialog.waitFor({ state: 'visible', timeout: 10000 })
    }
    const navEntry = dialog.locator('nav button', { hasText: PANEL_LABEL }).first()
    await navEntry.waitFor({ state: 'visible', timeout: 15000 })
    await navEntry.click()
    const section = page.locator(SECTION_SELECTOR)
    await section.waitFor({ state: 'visible', timeout: 10000 })
    domProof = (await section.innerText()).length > 0
  } catch (error) {
    console.log(`      settings DOM path failed: ${String(error).split('\n')[0]}`)
  }

  if (domProof) {
    proof15 = `DOM ${SECTION_SELECTOR}`
    assert('15. the client plugin bundle is served and executed', true, proof15)
  } else {
    // Fallback only: the spike plugin intentionally exposes no global marker;
    // if this branch is reached the DOM proof must be fixed, not replaced.
    const bundleProof = (await Promise.all(bundleProbes)).some((probe) => probe.hasMarker)
    proof15 = bundleProof ? 'bundle served (marker in body), execution unproven' : 'none'
    assert('15. the client plugin bundle is served and executed', false, proof15)
  }

  const bundles = await Promise.all(bundleProbes)
  console.log(
    `      15 detail: bundle responses=${bundles.length} ` +
      `marker=${bundles.some((probe) => probe.hasMarker)} proof=${proof15}`,
  )

  // 16. No dsh bearer cookie reaches browser storage.
  const cookies = await context.cookies()
  const storage = await page.evaluate(() =>
    JSON.stringify({ local: { ...localStorage }, session: { ...sessionStorage } }),
  )
  assert(
    '16. no dsh-auth-* cookie appears in cookies or web storage',
    cookies.every((cookie) => !cookie.name.startsWith('dsh-auth-')) &&
      !storage.includes('dsh-auth-'),
    `cookies=${cookies.length} platform=${cookies.some((c) => c.name === 'spike_session')}`,
  )

  // 17. Direct upstream-header evidence. A throwaway Traefik with the same
  // platform-auth -> inject-spike chain forwards the request to a header echo
  // service. The browser header must be replaced, not prepended: exactly one
  // Cookie header, equal to the injected pair, with no spike_session/foo.
  try {
    const yaml = readFileSync(new URL('./traefik/dynamic/spike.yml', import.meta.url), 'utf8')
    const pairMatch = /Cookie:\s*(dsh-auth-[A-Za-z0-9_-]+=v[0-9]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+)/.exec(yaml)
    if (pairMatch === null) throw new Error('no rendered dsh cookie pair')
    const cookiePair = pairMatch[1]
    const probe = await startHeaderProbe(cookiePair)
    probeCleanup = probe.cleanup
    let probeHeaders = null
    const probeDeadline = Date.now() + 15000
    while (Date.now() < probeDeadline) {
      try {
        const response = await fetch(probe.url, {
          headers: { cookie: 'spike_session=ok; foo=bar' },
          redirect: 'manual',
        })
        if (response.status === 200) {
          probeHeaders = (await response.json()).headers ?? []
          break
        }
      } catch {}
      await page.waitForTimeout(250)
    }
    if (probeHeaders === null) throw new Error('probe Traefik never answered')
    const cookieHeaderValues = probeHeaders
      .filter(([name]) => String(name).toLowerCase() === 'cookie')
      .map(([, value]) => String(value))
    const onlyInjected =
      cookieHeaderValues.length === 1 && cookieHeaderValues[0] === cookiePair
    const noPlatform = cookieHeaderValues.every((value) => !value.includes('spike_session'))
    const noExtra = cookieHeaderValues.every((value) => !/(?:^|;\s*)foo=/.test(value))
    assert(
      '17. the platform session cookie is not forwarded upstream',
      onlyInjected && noPlatform && noExtra,
      `method=direct-upstream-header-probe cookie_headers=${cookieHeaderValues.length} ` +
        `equals_injected=${onlyInjected} contains_platform=${!noPlatform} contains_extra=${!noExtra}`,
    )
  } catch (error) {
    assert(
      '17. the platform session cookie is not forwarded upstream',
      false,
      `probe failed: ${String(error).split('\n')[0]}`,
    )
  }
} finally {
  probeCleanup()
  await browser.close()
}

clearTimeout(watchdog)
const failed = results.filter((ok) => !ok).length
console.log(`\n${results.length - failed}/${results.length} checks passed`)
if (failed > 0) process.exitCode = 1