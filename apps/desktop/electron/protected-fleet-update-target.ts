export interface ProtectedFleetUpdateTarget {
  role: 'consumer'
  remote: string
  branch: string
  targetRef: string
}

export function buildProtectedFleetConfigEnv(
  processEnv: NodeJS.ProcessEnv,
  hermesHome: string,
  backendEnv: NodeJS.ProcessEnv = {}
): NodeJS.ProcessEnv {
  return {
    ...processEnv,
    ...backendEnv,
    HERMES_HOME: hermesHome
  }
}

export function buildProtectedFleetConfigArgs(profile: string | null): string[] {
  return [...(profile ? ['--profile', profile] : []), 'config', 'get', 'updates.protected_fleet', '--json']
}

export function parseProtectedFleetConfigOutput(output: string): ProtectedFleetUpdateTarget | null {
  let raw: unknown
  try {
    raw = JSON.parse(output)
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error)
    throw new Error(`Protected fleet config output is not JSON: ${message}`)
  }
  return parseProtectedFleetUpdateTarget(raw)
}

const SAFE_REMOTE_NAME = /^[A-Za-z0-9][A-Za-z0-9._-]*$/
const INVALID_BRANCH_PARTS = ['..', '@{', '\\', ' ', '~', '^', ':', '?', '*', '[']

function isSafeGitBranch(value: string): boolean {
  const components = value.split('/')

  return !(
    !value ||
    value.startsWith('-') ||
    value.startsWith('/') ||
    value.endsWith('/') ||
    value.endsWith('.') ||
    value.endsWith('.lock') ||
    value.includes('//') ||
    INVALID_BRANCH_PARTS.some(part => value.includes(part)) ||
    components.some(component => !component || component.startsWith('.') || component.startsWith('-')) ||
    components.some(component => component.endsWith('.') || component.endsWith('.lock'))
  )
}

export function parseProtectedFleetUpdateTarget(raw: unknown): ProtectedFleetUpdateTarget | null {
  if (raw === null || raw === undefined) {
    return null
  }

  if (typeof raw !== 'object' || Array.isArray(raw)) {
    throw new Error('updates.protected_fleet must be a mapping')
  }

  const config = raw as Record<string, unknown>
  const roleValue = Object.prototype.hasOwnProperty.call(config, 'role') ? config.role : 'standalone'
  const role = String(roleValue).trim().toLowerCase()
  const remote = typeof config.remote === 'string' ? config.remote.trim() : ''
  const branch = typeof config.branch === 'string' ? config.branch.trim() : ''

  if (!['standalone', 'authority', 'consumer'].includes(role)) {
    throw new Error('updates.protected_fleet.role must be standalone, authority, or consumer')
  }

  if (role === 'standalone') {
    return null
  }

  if (!SAFE_REMOTE_NAME.test(remote) || !isSafeGitBranch(branch)) {
    throw new Error('Configured protected fleet target is not a safe Git remote/ref')
  }

  if (role === 'authority') {
    return null
  }

  return {
    role: 'consumer',
    remote,
    branch,
    targetRef: `refs/remotes/${remote}/${branch}`
  }
}

export function buildProtectedFleetFetchArgs(target: ProtectedFleetUpdateTarget): string[] {
  const refspec = `+refs/heads/${target.branch}:${target.targetRef}`
  return ['fetch', '--quiet', target.remote, '--', refspec]
}
