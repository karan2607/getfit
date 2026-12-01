"""
Give every session a program, including the ones whose day row is gone.

Found on a real account while reading an end-of-program summary: it
reported 20 workouts over 8 weeks and listed six lifts, all of them from
weeks 5-8. The truth was 42 completed sessions inside the program's own
dates. The other 22 -- every one of them from the program's first month --
had `exercise_day = NULL`, because regenerating a week deletes its day rows
and the FK is SET_NULL. A plan-scoped query cannot see them, so half the
program was invisible and the lifts trained early in it were missing
entirely.

0064 stamped the sets that still had a link. This one does the sessions,
and then re-attributes what is left by DATE: one plan is active at a time,
so a session that fell inside a plan's window belonged to that plan. The
window runs from a plan's activation to the next plan's activation.

`week_number` is deliberately NOT guessed for a re-attributed set. The day
row that knew it is gone, and the summary already falls back to counting
weeks from the plan's start for sets with no stamp. A derived week that
looks recorded is worse than one that is visibly derived.
"""
from django.db import migrations, models


def _windows(WorkoutPlan):
    """Each plan's [start, end) by activation order, newest end open."""
    plans = list(WorkoutPlan.objects.exclude(activated_at__isnull=True)
                 .order_by('activated_at')
                 .values_list('id', 'activated_at', 'user_id'))
    by_user = {}
    for pk, started, user_id in plans:
        by_user.setdefault(user_id, []).append((pk, started))
    windows = {}
    for user_id, rows in by_user.items():
        for i, (pk, started) in enumerate(rows):
            end = rows[i + 1][1] if i + 1 < len(rows) else None
            windows.setdefault(user_id, []).append((pk, started, end))
    return windows


def _plan_for(windows, user_id, when):
    for pk, start, end in windows.get(user_id, []):
        if when >= start and (end is None or when < end):
            return pk
    return None


def backfill(apps, schema_editor):
    WorkoutPlan = apps.get_model('api', 'WorkoutPlan')
    WorkoutSession = apps.get_model('api', 'WorkoutSession')
    SetLog = apps.get_model('api', 'SetLog')

    windows = _windows(WorkoutPlan)
    linked = dated = homeless = 0

    rows = (WorkoutSession.objects.filter(plan__isnull=True)
            .select_related('exercise_day'))
    for session in rows.iterator(chunk_size=500):
        day = session.exercise_day
        if day is not None:
            session.plan_id = day.plan_id
            linked += 1
        else:
            pk = _plan_for(windows, session.user_id, session.started_at)
            if pk is None:
                homeless += 1
                continue
            session.plan_id = pk
            dated += 1
        session.save(update_fields=['plan'])

    print('[0065] sessions: %d from their day, %d re-attributed by date, '
          '%d still unattributable' % (linked, dated, homeless))

    # Sets whose own link was already lost now inherit their session's.
    stamped = 0
    orphans = (SetLog.objects.filter(plan__isnull=True)
               .select_related('workout_session'))
    for log in orphans.iterator(chunk_size=500):
        pk = log.workout_session.plan_id
        if pk is None:
            continue
        log.plan_id = pk
        log.save(update_fields=['plan'])
        stamped += 1
    print('[0065] sets: %d recovered through their session' % stamped)


def unstamp(apps, schema_editor):
    apps.get_model('api', 'WorkoutSession').objects.update(plan=None)


class Migration(migrations.Migration):

    dependencies = [
        ('api', '0064_setlog_plan_and_week'),
    ]

    operations = [
        migrations.AddField(
            model_name='workoutsession',
            name='plan',
            field=models.ForeignKey(blank=True, null=True,
                                    on_delete=models.SET_NULL,
                                    related_name='sessions',
                                    to='api.workoutplan'),
        ),
        migrations.RunPython(backfill, unstamp),
    ]
