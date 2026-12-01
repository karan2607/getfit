import { describe, expect, it } from 'vitest'
import { isProgramComplete, shouldAskCheckin } from './programComplete'

const done = { is_rest_day: false, last_completed_at: '2026-11-30T10:00:00Z' }
const todo = { is_rest_day: false, last_completed_at: null }
const rest = { is_rest_day: true, last_completed_at: null }

describe('isProgramComplete', () => {
  it('is not complete mid-program', () => {
    expect(isProgramComplete({ days: [done, done], currentWeek: 4, maxWeek: 8 }))
      .toBe(false)
  })

  it('is not complete with a training day still to go', () => {
    expect(isProgramComplete({ days: [done, todo], currentWeek: 8, maxWeek: 8 }))
      .toBe(false)
  })

  it('ignores rest days', () => {
    expect(isProgramComplete({ days: [done, rest], currentWeek: 8, maxWeek: 8 }))
      .toBe(true)
  })

  it('is not complete for a week with no training days at all', () => {
    expect(isProgramComplete({ days: [rest], currentWeek: 8, maxWeek: 8 }))
      .toBe(false)
  })
})

describe('shouldAskCheckin', () => {
  it('asks once the last week is done', () => {
    expect(shouldAskCheckin({
      days: [done], currentWeek: 8, maxWeek: 8, checkedIn: false,
    })).toBe(true)
  })

  it('stops asking once answered, though the program stays complete', () => {
    const opts = { days: [done], currentWeek: 8, maxWeek: 8 }
    expect(shouldAskCheckin({ ...opts, checkedIn: true })).toBe(false)
    expect(isProgramComplete(opts)).toBe(true)
  })
})
