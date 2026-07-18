import assert from 'node:assert/strict'

import { test } from 'vitest'

import { createLivenessStreak } from './liveness-streak'

test('drops only after the configured consecutive failure threshold', () => {
  const streak = createLivenessStreak({ threshold: 3 })

  assert.deepEqual(streak.recordFailure('https://one.example'), {
    drop: false,
    count: 1,
    threshold: 3,
    firstOfStreak: true
  })
  assert.equal(streak.recordFailure('https://one.example').drop, false)
  assert.equal(streak.recordFailure('https://one.example').drop, true)
})

test('success and target changes reset the failure streak', () => {
  const streak = createLivenessStreak({ threshold: 2 })

  streak.recordFailure('https://one.example')
  streak.recordSuccess()
  assert.equal(streak.recordFailure('https://one.example').count, 1)
  assert.equal(streak.recordFailure('https://two.example').count, 1)
})

test('threshold clamps to one for invalid values', () => {
  for (const threshold of [0, -1, Number.NaN]) {
    assert.equal(createLivenessStreak({ threshold }).recordFailure().drop, true)
  }
})
