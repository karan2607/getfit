/**
 * The end of a program.
 *
 * Reported 1 Dec: "Nothing happens on program complete. What happened on
 * progress questions and stuff? No way to see the actual workout card as
 * done. Nothing."
 *
 * The numbers come first and are not asked for -- eight weeks of set logs
 * already say what happened, and a card that opens with questions makes the
 * client do the summarising. Only two things are asked, because only the
 * client knows them: how it felt, and whether the goal was actually met.
 *
 * Answers are stored as `ProgramCheckin` rows: the table has existed since
 * migration 0020 and this is the first thing to write to it.
 */
import { useEffect, useState } from 'react'
import { api, type ProgramSummary } from '../../lib/api'
import { getErrorMessage } from '../../lib/errors'
import { SkeletonText } from '../Skeleton'

const FEELINGS = ['Stronger', 'About the same', 'Beat up'] as const

export function ProgramCompleteCard({
  planId,
  onDone,
}: {
  planId: string
  /** Called once answered or dismissed, so the page can drop the prompt. */
  onDone: (summary: ProgramSummary) => void
}) {
  const [summary, setSummary] = useState<ProgramSummary | null>(null)
  const [error, setError] = useState('')
  const [felt, setFelt] = useState('')
  const [reading, setReading] = useState('')
  const [metGoal, setMetGoal] = useState<boolean | null>(null)
  const [notes, setNotes] = useState('')
  const [saving, setSaving] = useState(false)

  useEffect(() => {
    let live = true
    api.workouts
      .planSummary(planId)
      .then((s) => {
        if (!live) return
        setSummary(s)
        // Prefilled with what the app already knows, so the question is
        // "is this still right?" rather than homework.
        const known = s.target?.latest_value ?? s.target?.known_value
        if (known != null) setReading(String(known))
      })
      .catch((err) => { if (live) setError(getErrorMessage(err)) })
    return () => { live = false }
  }, [planId])

  async function submit(dismissed: boolean) {
    setSaving(true)
    try {
      const parsed = Number(reading)
      const saved = await api.workouts.programCheckin(planId, dismissed
        ? { dismissed: true }
        : {
            felt,
            ...(metGoal === null ? {} : { met_goal: metGoal }),
            notes,
            ...(reading.trim() !== '' && Number.isFinite(parsed)
              ? { target_value: parsed }
              : {}),
          })
      onDone(saved)
    } catch (err) {
      setError(getErrorMessage(err))
    } finally {
      setSaving(false)
    }
  }

  /*
   * Where the typed number lands against the goal.
   *
   * Direction comes from the target itself (`lower_is_better`), because a
   * target weight is a cut for one client and a bulk for the next.
   */
  const verdict = (() => {
    const t = summary?.target
    const value = Number(reading)
    if (!t || reading.trim() === '' || !Number.isFinite(value)) return ''
    const hit = t.lower_is_better
      ? value <= t.target_value
      : value >= t.target_value
    if (hit) return '✓ target hit'
    const gap = Math.round(Math.abs(value - t.target_value) * 10) / 10
    return `${gap}${t.unit} to go`
  })()

  // A failed summary must not hide the fact that the program is over, which
  // is the whole complaint. The headline stands without the numbers.
  return (
    <div className="bg-ink-600 text-white rounded-2xl p-6 mb-6">
      <p className="text-xs font-bold uppercase tracking-wider text-accent-200">
        Program complete
      </p>
      <h2 className="text-xl font-bold mt-1">
        {summary ? `${summary.weeks} weeks, done` : 'Done'}
      </h2>

      {!summary && !error && (
        <div className="mt-4 opacity-60"><SkeletonText lines={3} /></div>
      )}
      {error && <p className="text-sm text-accent-200 mt-3">{error}</p>}

      {summary && (
        <>
          <div className="grid grid-cols-3 gap-3 mt-5">
            <Stat
              value={`${summary.workouts_completed}`}
              // "of N" only while it reads as a fraction. Completed counts
              // SESSIONS and planned counts distinct training days, so
              // repeating a day -- which the staging run did, and people do
              // -- produced "3 of 2 workouts".
              label={summary.workouts_planned
                && summary.workouts_completed <= summary.workouts_planned
                ? `of ${summary.workouts_planned} workouts`
                : 'workouts done'}
            />
            <Stat value={`${summary.sets_completed}`} label="sets logged" />
            <Stat
              value={summary.volume.toLocaleString()}
              label={`${summary.unit} lifted`}
            />
          </div>

          {summary.lifts.length > 0 && (
            <div className="mt-5 bg-white/5 rounded-xl divide-y divide-white/10">
              {summary.lifts.map((lift) => (
                <div
                  key={lift.metric}
                  className="flex items-center justify-between px-4 py-2.5 text-sm"
                >
                  <span className="truncate pr-3">
                    {lift.metric}
                    {/* Which weeks this actually covers. Without it a lift
                        first trained in week 5 read as the whole program --
                        reported as "+5 and +10 seem to be from week 7 to
                        week 8 and not from week 1 to 8". */}
                    {lift.first_week != null && lift.last_week != null
                      && lift.first_week !== lift.last_week && (
                      <span className="text-white/40 ml-2 text-xs">
                        wks {lift.first_week}–{lift.last_week}
                      </span>
                    )}
                  </span>
                  <span className="flex-shrink-0 tabular-nums">
                    <span className="text-white/50">
                      {lift.start_value}
                    </span>
                    <span className="text-white/30 mx-1.5">→</span>
                    <span className="font-semibold">{lift.end_value}</span>
                    <span className="text-white/50 ml-1">{summary.unit}</span>
                    {lift.change > 0 && (
                      <span className="text-accent-400 font-semibold ml-2">
                        +{lift.change}
                      </span>
                    )}
                  </span>
                </div>
              ))}
            </div>
          )}

          {summary.specific_goal && (
            <p className="text-sm text-white/60 mt-5">
              You started this for:{' '}
              <span className="text-white">{summary.specific_goal}</span>
            </p>
          )}

          {/*
            The question the program was actually set up to answer.
            `program_target` has carried the goal and the starting
            measurement since the plan was created, and the first version of
            this card never asked for the other end of it -- it asked how
            the body felt and called that the check-in.
          */}
          {summary.target && (
            <div className="mt-6 bg-white/5 rounded-xl p-4">
              <p className="text-sm font-semibold">{summary.target.label}</p>
              <p className="text-sm text-white/60 mt-1">
                {summary.target.start_value != null
                  ? `You started at ${summary.target.start_value}${summary.target.unit} aiming for ${summary.target.target_value}${summary.target.unit}.`
                  : `You were aiming for ${summary.target.target_value}${summary.target.unit}.`}
              </p>
              <label className="block mt-3">
                <span className="text-sm">What is it now?</span>
                <div className="flex items-center gap-2 mt-2">
                  <input
                    type="number"
                    inputMode="decimal"
                    step="any"
                    value={reading}
                    onChange={(e) => setReading(e.target.value)}
                    className="w-28 bg-white/10 border border-white/20 rounded-lg px-3 py-2 text-sm tabular-nums focus:outline-none focus:border-accent-400"
                  />
                  <span className="text-sm text-white/60">
                    {summary.target.unit}
                  </span>
                  {verdict && (
                    <span className="text-sm font-semibold text-accent-400 ml-1">
                      {verdict}
                    </span>
                  )}
                </div>
              </label>
            </div>
          )}

          {/* The two questions the logs cannot answer. */}
          <div className="mt-6">
            <p className="text-sm font-semibold">How does your body feel?</p>
            <div className="flex flex-wrap gap-2 mt-2">
              {FEELINGS.map((f) => (
                <button
                  key={f}
                  type="button"
                  onClick={() => setFelt(felt === f ? '' : f)}
                  className={`text-sm px-3 py-1.5 rounded-full border transition-colors ${
                    felt === f
                      ? 'bg-accent-500 border-accent-500 text-white font-semibold'
                      : 'border-white/25 text-white/80 hover:bg-white/10'
                  }`}
                >
                  {f}
                </button>
              ))}
            </div>
          </div>

          <div className="mt-5">
            <p className="text-sm font-semibold">Did you get what you wanted?</p>
            <div className="flex gap-2 mt-2">
              {[
                { label: 'Yes', value: true },
                { label: 'Not yet', value: false },
              ].map((opt) => (
                <button
                  key={opt.label}
                  type="button"
                  onClick={() => setMetGoal(metGoal === opt.value ? null : opt.value)}
                  className={`text-sm px-3 py-1.5 rounded-full border transition-colors ${
                    metGoal === opt.value
                      ? 'bg-accent-500 border-accent-500 text-white font-semibold'
                      : 'border-white/25 text-white/80 hover:bg-white/10'
                  }`}
                >
                  {opt.label}
                </button>
              ))}
            </div>
          </div>

          <textarea
            value={notes}
            onChange={(e) => setNotes(e.target.value)}
            rows={3}
            placeholder="Anything you want the next program to know? (optional)"
            className="w-full mt-5 bg-white/10 border border-white/20 rounded-xl px-3 py-2.5 text-sm placeholder-white/40 focus:outline-none focus:border-accent-400"
          />

          <div className="flex items-center gap-3 mt-4">
            <button
              onClick={() => submit(false)}
              disabled={saving}
              className="bg-accent-500 hover:bg-accent-600 disabled:opacity-60 text-white text-sm font-semibold px-4 py-2.5 rounded-xl transition-colors"
            >
              {saving ? 'Saving…' : 'Save check-in'}
            </button>
            <button
              onClick={() => submit(true)}
              disabled={saving}
              className="text-sm text-white/60 hover:text-white transition-colors"
            >
              Skip
            </button>
          </div>
        </>
      )}
    </div>
  )
}

function Stat({ value, label }: { value: string; label: string }) {
  return (
    <div className="bg-white/5 rounded-xl px-3 py-3">
      <p className="text-2xl font-bold tabular-nums">{value}</p>
      <p className="text-xs text-white/55 mt-0.5">{label}</p>
    </div>
  )
}
