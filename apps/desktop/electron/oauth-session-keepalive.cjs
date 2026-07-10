'use strict'

const DEFAULT_KEEPALIVE_INTERVAL_MS = 10 * 60 * 1000
const MIN_KEEPALIVE_INTERVAL_MS = 60 * 1000

function safeTargetLabel(target) {
  const raw = typeof target === 'string' ? target : target?.baseUrl
  try {
    const url = new URL(String(raw || ''))
    return url.origin
  } catch {
    return 'remote gateway'
  }
}

function normalizeIntervalMs(value) {
  const parsed = Number(value)
  if (!Number.isFinite(parsed) || parsed <= 0) return DEFAULT_KEEPALIVE_INTERVAL_MS
  return Math.max(MIN_KEEPALIVE_INTERVAL_MS, Math.floor(parsed))
}

function normalizeTargets(targets) {
  if (!Array.isArray(targets)) return []
  const seen = new Set()
  const out = []

  for (const target of targets) {
    const baseUrl = String((typeof target === 'string' ? target : target?.baseUrl) || '').trim()
    if (!baseUrl || seen.has(baseUrl)) continue
    seen.add(baseUrl)
    out.push({ baseUrl, label: safeTargetLabel(baseUrl) })
  }

  return out
}

function createOAuthSessionKeepalive(options = {}) {
  const getTargets = typeof options.getTargets === 'function' ? options.getTargets : async () => []
  const refreshTarget = typeof options.refreshTarget === 'function' ? options.refreshTarget : null
  if (!refreshTarget) throw new Error('createOAuthSessionKeepalive requires refreshTarget')

  const log = typeof options.log === 'function' ? options.log : () => {}
  const setIntervalFn = options.setInterval || setInterval
  const clearIntervalFn = options.clearInterval || clearInterval
  const intervalMs = normalizeIntervalMs(options.intervalMs)
  let timer = null
  let running = false
  let stopped = false

  async function tick(reason = 'interval') {
    if (stopped || running) return { ok: true, skipped: running ? 'already-running' : 'stopped' }
    running = true
    const results = []

    try {
      const targets = normalizeTargets(await getTargets())
      for (const target of targets) {
        try {
          const result = await refreshTarget(target.baseUrl, reason)
          if (result === false) {
            results.push({ baseUrl: target.baseUrl, ok: true, skipped: 'no-live-session' })
            continue
          }
          log(`[oauth] remote gateway session keepalive refreshed ${target.label} (${reason})`)
          results.push({ baseUrl: target.baseUrl, ok: true })
        } catch (error) {
          const status = error && error.statusCode ? `status ${error.statusCode}` : error?.message || 'unknown error'
          log(`[oauth] remote gateway session keepalive failed for ${target.label}: ${status}`)
          results.push({ baseUrl: target.baseUrl, ok: false, error })
        }
      }
      return { ok: results.every(r => r.ok), results }
    } finally {
      running = false
    }
  }

  function start({ immediate = true } = {}) {
    if (timer || stopped) return
    timer = setIntervalFn(() => {
      void tick('interval')
    }, intervalMs)
    if (typeof timer?.unref === 'function') timer.unref()
    if (immediate) void tick('startup')
  }

  function stop() {
    stopped = true
    if (timer) {
      clearIntervalFn(timer)
      timer = null
    }
  }

  return { intervalMs, start, stop, tick }
}

module.exports = {
  DEFAULT_KEEPALIVE_INTERVAL_MS,
  MIN_KEEPALIVE_INTERVAL_MS,
  createOAuthSessionKeepalive,
  normalizeIntervalMs,
  normalizeTargets,
  safeTargetLabel
}
