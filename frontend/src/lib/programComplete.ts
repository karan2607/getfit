/**
 * When the plan page should show the end-of-program check-in.
 *
 * The sibling of `shouldPromptNextWeek`, and deliberately its mirror: that
 * one waits for every training day of a week to be done before offering the
 * next week, and this one waits for the same thing on the LAST week, where
 * there is no next week to offer.
 *
 * Reported 1 Dec: "Nothing happens on program complete." Nothing did -- the
 * only end-of-program code set the flag that was supposed to raise this
 * card.
 *
 * `checkedIn` is the server's `goal_check_in_shown`, which now means what it
 * says: the client has answered or dismissed. A finished program whose
 * check-in is done still reads as finished; it just stops asking.
 */
export interface ProgramDay {
  is_rest_day: boolean
  last_completed_at?: string | null
}

export function isProgramComplete(opts: {
  days: ProgramDay[]
  currentWeek: number
  maxWeek: number
}): boolean {
  const { days, currentWeek, maxWeek } = opts
  if (currentWeek < maxWeek) return false
  const training = days.filter((d) => !d.is_rest_day)
  return training.length > 0 && training.every((d) => d.last_completed_at)
}

export function shouldAskCheckin(opts: {
  days: ProgramDay[]
  currentWeek: number
  maxWeek: number
  checkedIn: boolean
}): boolean {
  return !opts.checkedIn && isProgramComplete(opts)
}
