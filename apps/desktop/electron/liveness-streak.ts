export interface LivenessFailure {
  drop: boolean
  count: number
  threshold: number
  firstOfStreak: boolean
}

export interface LivenessStreak {
  recordFailure: (key?: string) => LivenessFailure
  recordSuccess: () => void
}

export function createLivenessStreak(options: { threshold?: number } = {}): LivenessStreak {
  const threshold = Math.max(1, Math.floor(Number(options.threshold) || 1))
  let count = 0
  let streakKey: string | null = null

  return {
    recordFailure(key = '') {
      const nextKey = String(key || '')

      if (nextKey !== streakKey) {
        streakKey = nextKey
        count = 0
      }

      count += 1

      const result = {
        drop: count >= threshold,
        count,
        threshold,
        firstOfStreak: count === 1
      }

      if (result.drop) {
        count = 0
        streakKey = null
      }

      return result
    },

    recordSuccess() {
      count = 0
      streakKey = null
    }
  }
}
