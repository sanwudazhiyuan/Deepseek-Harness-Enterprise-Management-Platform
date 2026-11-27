import { build } from 'esbuild'
import { readFile } from 'node:fs/promises'

const sharedExternal = ['react', 'react-dom']

await Promise.all([
  build({
    entryPoints: ['src/index.ts'],
    outfile: 'lib/index.js',
    bundle: true,
    format: 'esm',
    platform: 'node',
    target: 'node24',
    // The host bundle is copied into the dsh deployment without node_modules,
    // so only cordis stays external (and it is used as a type-only import).
    external: ['@deepseek-ai/cordis', ...sharedExternal],
    sourcemap: true,
  }),
  build({
    entryPoints: ['src/client/index.tsx'],
    outfile: 'lib/client.js',
    bundle: true,
    // dsh evaluates client entries as classic scripts that register through
    // window.__ModuleLoader__.load({ id, factory }), not as ES modules.
    format: 'cjs',
    platform: 'browser',
    target: 'es2022',
    banner: {
      js: 'window.__ModuleLoader__.load({ id: "dsh-platform-plugin", factory: (require) => { var module = { exports: {} }; var exports = module.exports;',
    },
    footer: {
      js: 'return module.exports; } });',
    },
    external: ['@deepseek-ai/*', ...sharedExternal],
    sourcemap: true,
  }),
])

const hostBundle = await readFile('lib/index.js', 'utf8')
const clientBundle = await readFile('lib/client.js', 'utf8')

const hostHasBareDeepseekImport =
  /(?:^|\n)\s*(?:import|export)\b[^\n]*["']@deepseek-ai\//.test(hostBundle) ||
  /require\s*\(\s*["']@deepseek-ai\//.test(hostBundle)

if (hostHasBareDeepseekImport) {
  throw new Error(
    'lib/index.js must be self-contained: found a bare @deepseek-ai/ import. ' +
      'Bundle schemastery into the host build instead of marking it external.',
  )
}

if (!clientBundle.startsWith('window.__ModuleLoader__.load')) {
  throw new Error(
    'lib/client.js must start with window.__ModuleLoader__.load so it can run as a classic script.',
  )
}

if (!clientBundle.includes('id: "dsh-platform-plugin"')) {
  throw new Error(
    'lib/client.js must register the module id "dsh-platform-plugin".',
  )
}