/**
 * Runtime configuration for the instance-side plugin.
 *
 * `platform_api.services.instances` writes these variables into the container
 * at provisioning time, so they are the plugin's only source of identity and
 * endpoints. Anything required and missing is a startup error: running with a
 * partial identity would silently stop reporting usage.
 */
export interface RuntimeEnv {
  controlUrl: string
  leaseUrl: string
  instanceId: string
  instanceToken: string
  instanceSecret: string
  projectKey: string
  policyRefreshMs: number
  homeDir: string
}

function required(env: NodeJS.ProcessEnv, name: string): string {
  const value = env[name]
  if (value === undefined || value === '') throw new Error(`missing ${name}`)
  return value
}

/** Trim a trailing slash so paths can always be appended with `${base}/path`. */
function baseUrl(value: string): string {
  return value.replace(/\/+$/, '')
}

export function loadRuntimeEnv(env: NodeJS.ProcessEnv = process.env): RuntimeEnv {
  return {
    controlUrl: baseUrl(required(env, 'DSH_PLATFORM_CONTROL_URL')),
    leaseUrl: baseUrl(required(env, 'DSH_PLATFORM_LEASE_URL')),
    instanceId: required(env, 'DSH_PLATFORM_INSTANCE_ID'),
    instanceToken: required(env, 'DSH_PLATFORM_INSTANCE_TOKEN'),
    instanceSecret: required(env, 'DSH_PLATFORM_INSTANCE_SECRET'),
    projectKey: env.DSH_PLATFORM_PROJECT_KEY ?? '',
    policyRefreshMs: Number(env.DSH_PLATFORM_POLICY_REFRESH_MS ?? '60000'),
    homeDir: env.DSH_HOME ?? '/home/dsh/.dsh',
  }
}