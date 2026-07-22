import { describe, expect, it } from 'vitest'

import {
  buildProtectedFleetConfigArgs,
  buildProtectedFleetConfigEnv,
  buildProtectedFleetFetchArgs,
  parseProtectedFleetConfigOutput,
  parseProtectedFleetUpdateTarget
} from './protected-fleet-update-target'

describe('protected fleet desktop update target', () => {
  it('mirrors the explicit primary Desktop profile into the config command', () => {
    expect(buildProtectedFleetConfigArgs('prod')).toEqual([
      '--profile',
      'prod',
      'config',
      'get',
      'updates.protected_fleet',
      '--json'
    ])
    expect(buildProtectedFleetConfigArgs(null)).toEqual(['config', 'get', 'updates.protected_fleet', '--json'])
  })

  it('forces the resolved Desktop HERMES_HOME while preserving the process environment', () => {
    expect(
      buildProtectedFleetConfigEnv({ PATH: '/usr/bin', HERMES_HOME: '/wrong-process-home' }, '/resolved/hermes-home', {
        PYTHONPATH: '/runtime',
        HERMES_HOME: '/wrong-backend-home'
      })
    ).toEqual({
      PATH: '/usr/bin',
      PYTHONPATH: '/runtime',
      HERMES_HOME: '/resolved/hermes-home'
    })
  })

  it('fails closed when the canonical config command does not return JSON', () => {
    expect(() => parseProtectedFleetConfigOutput('warning: unavailable')).toThrow(
      'Protected fleet config output is not JSON'
    )
  })

  it('selects the configured canonical remote ref for a consumer', () => {
    const target = parseProtectedFleetUpdateTarget({
      role: 'consumer',
      remote: 'fork',
      branch: 'smith-crafts/live'
    })

    expect(target).toEqual({
      role: 'consumer',
      remote: 'fork',
      branch: 'smith-crafts/live',
      targetRef: 'refs/remotes/fork/smith-crafts/live'
    })
    expect(buildProtectedFleetFetchArgs(target!)).toEqual([
      'fetch',
      '--quiet',
      'fork',
      '--',
      '+refs/heads/smith-crafts/live:refs/remotes/fork/smith-crafts/live'
    ])
  })

  it.each([
    null,
    {},
    { role: 'standalone', remote: 'fork', branch: 'smith-crafts/live' },
    { role: 'authority', remote: 'fork', branch: 'smith-crafts/live' }
  ])('ignores absent or non-consumer policy %#', raw => {
    expect(parseProtectedFleetUpdateTarget(raw)).toBeNull()
  })

  it.each([
    [],
    'consumer',
    { role: null, remote: 'fork', branch: 'smith-crafts/live' },
    { role: 42, remote: 'fork', branch: 'smith-crafts/live' },
    { role: 'consumre', remote: 'fork', branch: 'smith-crafts/live' }
  ])('fails closed for malformed fleet policy %#', raw => {
    expect(() => parseProtectedFleetUpdateTarget(raw)).toThrow()
  })

  it.each([
    { role: 'consumer', remote: '--upload-pack=evil', branch: 'smith-crafts/live' },
    { role: 'consumer', remote: 'fork', branch: 'origin/--upload-pack=evil' },
    { role: 'consumer', remote: 'fork', branch: 'bad..ref' }
  ])('fails closed for unsafe consumer policy %#', raw => {
    expect(() => parseProtectedFleetUpdateTarget(raw)).toThrow(/safe Git remote\/ref/)
  })
})
