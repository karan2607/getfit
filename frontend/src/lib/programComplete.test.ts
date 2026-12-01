import { describe, expect, it } from 'vitest'
import { isProgramComplete, partitionPlans, shouldAskCheckin } from './programComplete'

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


describe('partitionPlans', () => {
  const a = { id: 'a', completed_at: null }
  const b = { id: 'b', completed_at: '2026-10-01T00:00:00Z' }
  const c = { id: 'c', completed_at: '2026-11-20T00:00:00Z' }

  it('keeps unfinished plans current', () => {
    expect(partitionPlans([a, b]).current.map((p) => p.id)).toEqual(['a'])
  })

  it('puts the most recently finished program first', () => {
    expect(partitionPlans([b, a, c]).past.map((p) => p.id)).toEqual(['c', 'b'])
  })

  it('a plan with no completed_at field at all is current', () => {
    const legacy: { id: string; completed_at?: string | null }[] = [{ id: 'd' }]
    expect(partitionPlans(legacy).current.map((p) => p.id)).toEqual(['d'])
  })
})
