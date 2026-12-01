import { useState, useEffect } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import { useAuth } from '../hooks/useAuth'
import { api, type WorkoutPlan, type WorkoutPlanDetail, type DietPlanDetail, type BodyScanResult, type WorkoutSessionSummary } from '../lib/api'
import PageHeader from '../components/PageHeader'
import { LogoMark } from '../components/NavIcons'
import { useToast } from '../components/Toast'

function StatCard({ label, value, sub, color = 'emerald' }: {
  label: string; value: string | number; sub?: string; color?: string
}) {
  const colorMap: Record<string, string> = {
    emerald: 'bg-accent-50 text-accent-600',
    blue: 'bg-info-50 text-info-600',
    amber: 'bg-warning-50 text-warning-600',
    // The plan card was the last purple in the app -- a leftover from
    // before the navy-and-orange palette, not a decision. This is the one
    // deliberate visual change in the token sweep.
    accent: 'bg-accent-50 text-accent-600',
  }
  return (
    <div className={`rounded-2xl p-4 ${colorMap[color] ?? colorMap.emerald}`}>
      <p className="text-xs font-semibold opacity-70 uppercase tracking-wide mb-1">{label}</p>
      <p className="text-2xl font-bold">{value}</p>
      {sub && <p className="text-xs opacity-70 mt-0.5">{sub}</p>}
    </div>
  )
}

function SectionHeader({ title, to, linkLabel }: { title: string; to?: string; linkLabel?: string }) {
  return (
    <div className="flex items-center justify-between mb-3">
      <h2 className="text-base font-bold text-gray-800">{title}</h2>
      {to && <Link to={to} className="text-xs text-accent-600 hover:underline">{linkLabel ?? 'View all'}</Link>}
    </div>
  )
}

export default function Dashboard() {
  const { user } = useAuth()
  const navigate = useNavigate()
  const { showToast } = useToast()
  const [activePlan, setActivePlan] = useState<WorkoutPlanDetail | null>(null)
  const [startingWorkout, setStartingWorkout] = useState(false)
  const [activeDiet, setActiveDiet] = useState<DietPlanDetail | null>(null)
  const [recentSessions, setRecentSessions] = useState<WorkoutSessionSummary[]>([])
  const [latestBodyScan, setLatestBodyScan] = useState<BodyScanResult | null>(null)
  /** Every plan, so "none active" can be told apart from "none at all". */
  const [savedPlans, setSavedPlans] = useState<WorkoutPlan[]>([])
  const [loading, setLoading] = useState(true)

  useEffect(() => {
    Promise.allSettled([
      api.workouts.listPlans(),
      api.workouts.listSessions(),
      api.diet.listPlans(),
      api.body.history(),
    ]).then(async ([plansRes, sessionsRes, dietRes, bodyRes]) => {
      const secondary: Promise<unknown>[] = []

      if (plansRes.status === 'fulfilled') {
        const active = plansRes.value.find((p) => p.is_active)
        if (active) secondary.push(api.workouts.getPlan(active.id).then(setActivePlan).catch(() => {}))
        // Saved-but-inactive plans were discarded here, so a user with a
        // plan they had not activated was told they had none at all -- and
        // the only route out of that state is the Workouts page, which the
        // "no plan" copy does not mention.
        setSavedPlans(plansRes.value)
      }
      if (sessionsRes.status === 'fulfilled') {
        setRecentSessions(sessionsRes.value.slice(0, 5))
      }
      if (dietRes.status === 'fulfilled') {
        const active = dietRes.value.find((p) => p.is_active)
        if (active) secondary.push(api.diet.getPlan(active.id).then(setActiveDiet).catch(() => {}))
      }
      if (bodyRes.status === 'fulfilled' && bodyRes.value.length > 0) {
        setLatestBodyScan(bodyRes.value[0])
      }

      await Promise.all(secondary)
      setLoading(false)
    })
  }, [])

  const firstName = user?.name?.split(' ')[0] ?? 'there'
  const completedSessions = recentSessions.filter((s) => s.is_completed).length
  const todayDay = new Date().toLocaleDateString('en-US', { weekday: 'long' })

  // In-progress session takes priority; otherwise use current_day_order from plan.
  const anyInProgressSession = recentSessions.find((s) => !s.is_completed)
  /*
   * A finished program stops being the thing to do today.
   *
   * Reported: "It should go away from workouts page and go into its own
   * past or completed page right on finishing." The dashboard was the other
   * half of that -- week 8 kept offering a Start button after the program
   * was over, because nothing distinguished "pointed at this plan" from
   * "still running it".
   *
   * `is_active` is left alone on purpose, so the chat and the MCP tools can
   * still answer questions about the program that just ended.
   */
  const programDone = !!activePlan?.completed_at

  const inProgressDay = anyInProgressSession && activePlan
    ? activePlan.days.find((d) =>
        anyInProgressSession.exercise_day_id
          ? d.id === anyInProgressSession.exercise_day_id
          : d.name === anyInProgressSession.day_name
      )
    : undefined

  const currentWeekDays = activePlan
    ? [...activePlan.days]
        .filter((d) => d.week_number === (activePlan.current_week ?? 1))
        .sort((a, b) => a.day_number - b.day_number)
    : []
  const scheduledDay = currentWeekDays[activePlan?.current_day_order ?? 0]

  const todayWorkout = inProgressDay ?? scheduledDay
  const todayInProgressSession = inProgressDay ? anyInProgressSession : undefined

  function matchesTodayWorkout(s: typeof recentSessions[0]) {
    if (!todayWorkout) return false
    return s.exercise_day_id
      ? s.exercise_day_id === todayWorkout.id
      : s.day_name === todayWorkout.name
  }

  const todayCompletedSession = !todayInProgressSession
    ? recentSessions.find((s) => s.is_completed && matchesTodayWorkout(s))
    : undefined

  const [markingRestDone, setMarkingRestDone] = useState(false)

  async function handleStartWorkout() {
    if (!todayWorkout) return
    if (todayInProgressSession) {
      navigate(`/workouts/session/${todayInProgressSession.id}`)
      return
    }
    setStartingWorkout(true)
    try {
      const sessions = await api.workouts.listSessions()
      const existing = sessions.find(
        (s) => !s.is_completed && (s.exercise_day_id === todayWorkout.id || s.day_name === todayWorkout.name)
      )
      if (existing) {
        navigate(`/workouts/session/${existing.id}`)
      } else {
        const session = await api.workouts.startSession(todayWorkout.id)
        // Refresh plan to get updated current_day_order
        if (activePlan) api.workouts.getPlan(activePlan.id).then(setActivePlan).catch(() => {})
        navigate(`/workouts/session/${session.id}`)
      }
    } catch {
      showToast('Could not start workout', 'error')
    } finally {
      setStartingWorkout(false)
    }
  }

  async function handleMarkRestDone() {
    if (!activePlan || !todayWorkout) return
    setMarkingRestDone(true)
    try {
      const updated = await api.workouts.markRestDayDone(activePlan.id, todayWorkout.id)
      // Refresh plan detail to get new current_day_order
      const detail = await api.workouts.getPlan(updated.id)
      setActivePlan(detail)
    } catch {
      showToast('Could not mark rest day done', 'error')
    } finally {
      setMarkingRestDone(false)
    }
  }

  if (loading) {
    return (
      <div className="p-4 md:p-6 max-w-2xl">
        <div className="h-8 w-48 bg-gray-100 rounded-lg animate-pulse mb-6" />
        <div className="grid grid-cols-2 gap-3 mb-6">
          {[1, 2, 3, 4].map((i) => (
            <div key={i} className="h-20 bg-gray-100 rounded-2xl animate-pulse" />
          ))}
        </div>
      </div>
    )
  }

  return (
    <div>
      <PageHeader title={`Hey, ${firstName}`} subtitle={todayDay} />
      <div className="p-4 md:p-6 max-w-2xl">

      {/* Quick stats */}
      <div className="grid grid-cols-2 gap-3 mb-6">
        <StatCard
          label="Workouts (30d)"
          value={completedSessions}
          sub="sessions completed"
          color="emerald"
        />
        {activeDiet ? (
          <StatCard
            label="Daily Target"
            value={activeDiet.target_calories}
            sub="kcal target"
            color="blue"
          />
        ) : (
          <StatCard label="Diet Plan" value="—" sub="No active plan" color="blue" />
        )}
        {latestBodyScan ? (
          <StatCard
            label="Body Fat"
            value={latestBodyScan.body_fat_pct != null ? `${latestBodyScan.body_fat_pct}%` : '—'}
            sub={latestBodyScan.physique_category}
            color="amber"
          />
        ) : (
          <StatCard label="Body Scan" value="—" sub="No scans yet" color="amber" />
        )}
        <StatCard
          label={programDone ? 'Last Program' : 'Active Plan'}
          value={activePlan ? '✓' : '—'}
          // Never "No workout plan" while one is saved: that was read as the
          // plan having been lost, when it only needed activating.
          sub={
            activePlan?.title
            ?? (savedPlans.length
              ? `${savedPlans.length} saved, none active`
              : 'No workout plan')
          }
          color="accent"
        />
      </div>

      {/* Today's workout */}
      <div className="mb-6">
        <SectionHeader title="Today's Workout" to="/workouts" linkLabel="All workouts" />
        {programDone ? (
          <Link
            to={`/workouts/${activePlan!.id}`}
            className="block bg-white rounded-2xl border border-accent-200 bg-accent-50/40 p-5 hover:border-accent-300 transition-colors"
          >
            <p className="text-xs font-bold uppercase tracking-wider text-accent-600">
              Program complete
            </p>
            <h3 className="font-semibold text-ink-600 mt-1">{activePlan!.title}</h3>
            <p className="text-sm text-gray-500 mt-1">
              {activePlan!.goal_check_in_shown
                ? 'See how it went, or start your next program.'
                : 'There is a check-in waiting with how it went.'}
            </p>
          </Link>
        ) : activePlan && todayWorkout ? (
          <div className={`bg-white rounded-2xl border p-4 ${todayCompletedSession ? 'border-accent-200 bg-accent-50/40' : 'border-gray-100'}`}>
            <div className="flex items-center justify-between mb-3">
              <div>
                <p className="font-semibold text-gray-900">{todayWorkout.name}</p>
                {todayWorkout.focus && <p className="text-xs text-gray-400">{todayWorkout.focus}</p>}
              </div>
              {todayWorkout.is_rest_day ? (
                todayWorkout.last_completed_at ? (
                  <span className="text-xs text-accent-600 bg-accent-50 px-3 py-1 rounded-full font-medium">Done ✓</span>
                ) : (
                  <button
                    onClick={handleMarkRestDone}
                    disabled={markingRestDone}
                    className="text-xs font-medium px-3 py-1.5 rounded-lg bg-gray-100 hover:bg-gray-200 text-gray-600 transition-colors disabled:opacity-50"
                  >
                    {markingRestDone ? 'Marking…' : 'Mark done'}
                  </button>
                )
              ) : todayCompletedSession ? (
                <Link
                  to={`/workouts/session/${todayCompletedSession.id}`}
                  className="text-xs bg-accent-500 text-white font-semibold px-3 py-1.5 rounded-lg hover:bg-accent-600 transition-colors cursor-pointer"
                >
                  Done ✓ · Review
                </Link>
              ) : (
                <button
                  onClick={handleStartWorkout}
                  disabled={startingWorkout}
                  className={`text-xs font-medium px-3 py-1.5 rounded-lg transition-colors disabled:opacity-50 ${
                    todayInProgressSession
                      ? 'bg-warning-500 hover:bg-warning-600 text-white'
                      : 'bg-accent-600 hover:bg-accent-700 text-white'
                  }`}
                >
                  {startingWorkout ? 'Opening…' : todayInProgressSession ? 'Continue →' : 'Start'}
                </button>
              )}
            </div>
            {!todayWorkout.is_rest_day && todayWorkout.exercises.length > 0 && (
              <div className="space-y-1">
                {todayWorkout.exercises.slice(0, 3).map((ex) => (
                  <div key={ex.id} className="flex items-center justify-between text-xs text-gray-500">
                    <span>{ex.name}</span>
                    <span className="text-gray-400">{ex.sets} × {ex.reps}</span>
                  </div>
                ))}
                {todayWorkout.exercises.length > 3 && (
                  <p className="text-xs text-gray-400">+{todayWorkout.exercises.length - 3} more</p>
                )}
              </div>
            )}
          </div>
        ) : activePlan ? (
          <div className="bg-white rounded-2xl border border-gray-100 p-4 text-sm text-gray-500">
            No session scheduled for today in your active plan.
          </div>
        ) : savedPlans.length > 0 ? (
          /* Saved, but nothing active. Previously identical to having no
             plan at all, which read as the plan having been lost -- and the
             copy sent you off to create another one. */
          <div className="bg-white rounded-2xl border border-gray-100 p-6 text-center">
            <h3 className="text-lg font-semibold text-ink-600">
              {savedPlans.length === 1
                ? 'Your plan is saved but not active'
                : `${savedPlans.length} plans saved, none active`}
            </h3>
            <p className="text-sm text-gray-500 mt-1 mb-4">
              {savedPlans.length === 1
                ? `"${savedPlans[0].title}" is ready. Set it active to see today's workout here.`
                : 'Set one active to see today’s workout here.'}
            </p>
            <Link
              to="/workouts"
              className="inline-flex items-center justify-center min-h-[44px] px-6 rounded-full bg-accent-500 hover:bg-accent-600 text-white text-sm font-medium"
            >
              {savedPlans.length === 1 ? 'Set it active' : 'Choose a plan'}
            </Link>
          </div>
        ) : (
          /* One card, one action. A new user previously met several
             separate "no plan" notices -- in the stat cards, here, and in
             the diet section -- none of which was obviously THE next step. */
          <div className="bg-white rounded-2xl border border-gray-100 p-6 text-center">
            <h3 className="text-lg font-semibold text-ink-600">Let's get started</h3>
            <p className="text-sm text-gray-500 mt-1 mb-4">
              Set up your plan once, and your workouts, diet and progress show up here.
            </p>
            <Link
              to="/workouts"
              className="inline-flex items-center justify-center min-h-[44px] px-6 rounded-full bg-accent-500 hover:bg-accent-600 text-white text-sm font-medium"
            >
              Create your plan
            </Link>
          </div>
        )}
      </div>

      {/* Active diet */}
      {activeDiet && (
        <div className="mb-6">
          <SectionHeader title="Today's Nutrition" to="/diet" linkLabel="View plan" />
          <div className="bg-white rounded-2xl border border-gray-100 p-4">
            <div className="flex items-center gap-4 mb-3">
              <div className="text-center">
                <p className="text-xl font-bold text-gray-900">{activeDiet.target_calories}</p>
                <p className="text-xs text-gray-400">kcal</p>
              </div>
              <div className="flex-1 grid grid-cols-3 gap-2 text-center text-xs">
                <div>
                  <p className="font-semibold text-accent-600">{activeDiet.protein_g}g</p>
                  <p className="text-gray-400">Protein</p>
                </div>
                <div>
                  <p className="font-semibold text-info-500">{activeDiet.carbs_g}g</p>
                  <p className="text-gray-400">Carbs</p>
                </div>
                <div>
                  <p className="font-semibold text-warning-500">{activeDiet.fat_g}g</p>
                  <p className="text-gray-400">Fat</p>
                </div>
              </div>
            </div>
            <div className="space-y-1">
              {activeDiet.meals.slice(0, 3).map((meal) => (
                <div key={meal.id} className="flex items-center justify-between text-xs text-gray-500">
                  <span className="capitalize">{meal.meal_type} — {meal.name}</span>
                  <span className="text-gray-400">{meal.calories} kcal</span>
                </div>
              ))}
              {activeDiet.meals.length > 3 && (
                <p className="text-xs text-gray-400">+{activeDiet.meals.length - 3} more meals</p>
              )}
            </div>
          </div>
        </div>
      )}

      {/* Recent sessions */}
      {recentSessions.length > 0 && (
        <div className="mb-6">
          <SectionHeader title="Recent Sessions" to="/sessions" />
          <div className="space-y-2">
            {recentSessions.map((s) => (
              <div key={s.id} className="bg-white rounded-xl border border-gray-100 px-4 py-3 flex items-center justify-between">
                <div>
                  <p className="text-sm font-medium text-gray-800">{s.day_name || 'Workout'}</p>
                  <p className="text-xs text-gray-400">
                    {new Date(s.started_at).toLocaleDateString('en-US', { month: 'short', day: 'numeric' })}
                  </p>
                </div>
                <span className={`text-xs font-medium px-2.5 py-1 rounded-full ${
                  s.is_completed ? 'bg-accent-100 text-accent-700' : 'bg-gray-100 text-gray-500'
                }`}>
                  {s.is_completed ? 'Done' : 'In progress'}
                </span>
              </div>
            ))}
          </div>
        </div>
      )}

      {/* Empty state CTA if everything is blank.
          `savedPlans.length === 0` is part of "blank": a user with a saved
          plan is not a new user, and this card repeated the same wrong
          message the Today's Workout card used to -- so the page said "no
          plan" twice over while one sat in the list. */}
      {!activePlan && !activeDiet && savedPlans.length === 0
        && recentSessions.length === 0 && (
        <div className="bg-gradient-to-br from-accent-50 to-accent-100 rounded-2xl p-6 text-center">
          <LogoMark className="mx-auto mb-2 text-accent-500" />
          <p className="font-bold text-gray-900 mb-1">Let's get started</p>
          <p className="text-sm text-gray-600 mb-4">Set up your workout plan and diet to see your progress here.</p>
          <div className="flex gap-3 justify-center flex-wrap">
            <Link to="/workouts" className="bg-accent-600 hover:bg-accent-700 text-white text-sm font-medium px-4 py-2 rounded-xl transition-colors">
              Create workout plan
            </Link>
            <Link to="/diet" className="bg-white hover:bg-gray-50 text-gray-700 text-sm font-medium px-4 py-2 rounded-xl border border-gray-200 transition-colors">
              Generate diet plan
            </Link>
          </div>
        </div>
      )}
      </div>
    </div>
  )
}
