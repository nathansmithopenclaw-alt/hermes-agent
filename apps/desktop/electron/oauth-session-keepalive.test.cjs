const test = require('node:test')
const assert = require('node:assert/strict')

const {
  DEFAULT_KEEPALIVE_INTERVAL_MS,
  MIN_KEEPALIVE_INTERVAL_MS,
  createOAuthSessionKeepalive,
  normalizeIntervalMs,
  normalizeTargets,
  safeTargetLabel
} = require('./oauth-session-keepalive.cjs')

test('normalizeIntervalMs defaults and floors to the minimum interval', () => {
  assert.equal(normalizeIntervalMs(undefined), DEFAULT_KEEPALIVE_INTERVAL_MS)
  assert.equal(normalizeIntervalMs('nope'), DEFAULT_KEEPALIVE_INTERVAL_MS)
  assert.equal(normalizeIntervalMs(10), MIN_KEEPALIVE_INTERVAL_MS)
  assert.equal(normalizeIntervalMs(MIN_KEEPALIVE_INTERVAL_MS + 123), MIN_KEEPALIVE_INTERVAL_MS + 123)
})

test('normalizeTargets dedupes by baseUrl and strips unsafe display detail from labels', () => {
  const targets = normalizeTargets([
    { baseUrl: 'https://gw.example.com/path?token=secret' },
    { baseUrl: 'https://gw.example.com/path?token=secret' },
    { baseUrl: 'https://other.example.com/hermes' },
    { baseUrl: '' },
    null
  ])

  assert.deepEqual(targets, [
    { baseUrl: 'https://gw.example.com/path?token=secret', label: 'https://gw.example.com' },
    { baseUrl: 'https://other.example.com/hermes', label: 'https://other.example.com' }
  ])
})

test('safeTargetLabel never includes path or query material', () => {
  assert.equal(safeTargetLabel('https://gw.example.com/hermes?x=secret'), 'https://gw.example.com')
  assert.equal(safeTargetLabel('not a url'), 'remote gateway')
})

test('keepalive refreshes all unique OAuth targets without leaking full URLs in logs', async () => {
  const refreshed = []
  const logs = []
  const keepalive = createOAuthSessionKeepalive({
    getTargets: async () => [
      { baseUrl: 'https://gw.example.com/hermes?x=secret' },
      { baseUrl: 'https://gw.example.com/hermes?x=secret' },
      { baseUrl: 'https://other.example.com' }
    ],
    intervalMs: 60_000,
    log: line => logs.push(line),
    refreshTarget: async baseUrl => {
      refreshed.push(baseUrl)
    },
    setInterval: () => ({ unref() {} }),
    clearInterval: () => {}
  })

  const result = await keepalive.tick('test')

  assert.equal(result.ok, true)
  assert.deepEqual(refreshed, ['https://gw.example.com/hermes?x=secret', 'https://other.example.com'])
  assert.equal(logs.length, 2)
  assert.match(logs[0], /https:\/\/gw\.example\.com/)
  assert.doesNotMatch(logs[0], /secret|\/hermes/)
})

test('keepalive treats a false refresh result as a quiet no-live-session skip', async () => {
  const logs = []
  const keepalive = createOAuthSessionKeepalive({
    getTargets: async () => [{ baseUrl: 'https://gw.example.com' }],
    log: line => logs.push(line),
    refreshTarget: async () => false
  })

  const result = await keepalive.tick('test')

  assert.equal(result.ok, true)
  assert.equal(result.results[0].skipped, 'no-live-session')
  assert.deepEqual(logs, [])
})

test('keepalive reports refresh failures but continues to later targets', async () => {
  const logs = []
  const refreshed = []
  const keepalive = createOAuthSessionKeepalive({
    getTargets: async () => [{ baseUrl: 'https://bad.example.com' }, { baseUrl: 'https://good.example.com' }],
    log: line => logs.push(line),
    refreshTarget: async baseUrl => {
      if (baseUrl.includes('bad')) {
        const error = new Error('401: expired')
        error.statusCode = 401
        throw error
      }
      refreshed.push(baseUrl)
    }
  })

  const result = await keepalive.tick('test')

  assert.equal(result.ok, false)
  assert.deepEqual(refreshed, ['https://good.example.com'])
  assert.match(logs[0], /failed/)
  assert.match(logs[1], /refreshed/)
})
