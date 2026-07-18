import assert from 'node:assert/strict'
import fs from 'node:fs'

import { test } from 'vitest'

const source = fs.readFileSync(new URL('./main.ts', import.meta.url), 'utf8')

test('remote revalidation uses an eight-second tunable consecutive-failure budget', () => {
  assert.match(source, /HERMES_DESKTOP_REVALIDATE_TIMEOUT_MS\) \|\| 8_000/)
  assert.match(source, /HERMES_DESKTOP_REVALIDATE_FAILURES\) \|\| 3/)
  assert.match(source, /primaryLivenessStreak\.recordFailure\(base\)/)

  const start = source.indexOf('async function revalidatePrimaryConnection()')
  const body = source.slice(start, source.indexOf('async function revalidatePooledRemoteBackends()'))

  assert.doesNotMatch(body, /timeoutMs: 2_500/)
  assert.match(body, /if \(!failure\.drop\)/)
})

test('remote ticket transport failures remain retryable while 401 and 403 require login', () => {
  const start = source.indexOf('async function buildRemoteConnection(')
  const body = source.slice(start, source.indexOf('async function resolveRemoteBackend('))

  assert.match(body, /status !== 401 && status !== 403/)
  assert.match(body, /Could not reach the remote Hermes gateway/)
  assert.match(body, /err\.needsOauthLogin = true/)
})

test('global remote profiles share the primary descriptor before pool lookup', () => {
  const start = source.indexOf('async function ensureBackend(')
  const body = source.slice(start, source.indexOf('function touchPoolBackend('))
  const shared = body.indexOf('globalRemoteActive() && !profileHasRemoteOverride(key)')
  const pool = body.indexOf('backendPool.get(key)')

  assert.ok(shared >= 0)
  assert.ok(pool > shared)
  assert.match(body, /return \{ \.\.\.conn, profile: key \}/)
})

test('revalidation also drops stale pooled remote descriptors', () => {
  const start = source.indexOf('async function revalidatePooledRemoteBackends()')
  const body = source.slice(start, source.indexOf("ipcMain.handle('hermes:backend:touch'"))

  assert.match(body, /!entry\.process && entry\.remoteBaseUrl/)
  assert.match(body, /stopPoolBackend\(profile\)/)
})

test('merged profile sessions use the auth-mode-aware request path', () => {
  const start = source.indexOf('async function mergeRemoteProfileSessions(')
  const body = source.slice(start, source.indexOf("ipcMain.handle('hermes:api'"))

  assert.match(body, /fetchJsonForProfile\(null, `\/api\/profiles\/sessions\?\$\{searchParams\}`\)/)
})
