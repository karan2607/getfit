"""
Record which program and which week each set belongs to.

Both links were already SET_NULL -- `SetLog.exercise` and
`WorkoutSession.exercise_day` -- and the model comments say why: the names
are denormalized so they "survive plan edits". The plan and the week were
not, and they are what the end-of-program summary groups by, so an AI plan
edit that replaced an Exercise row took its sets out of their own program's
totals without a trace.

The backfill resolves what it still can: from the set's exercise, then from
its session's day. It prints how many it could not resolve -- those are sets
whose plan link was already lost, and that number is the size of the hole
this field closes.
"""
from django.db import migrations, models


def backfill(apps, schema_editor):
    SetLog = apps.get_model('api', 'SetLog')
    resolved = orphaned = 0
    rows = (SetLog.objects
            .filter(plan__isnull=True)
            .select_related('exercise__day', 'workout_session__exercise_day'))
    for log in rows.iterator(chunk_size=500):
        day = getattr(getattr(log, 'exercise', None), 'day', None)
        if day is None:
            # The exercise row is gone. The session still names the day it
            # was performed on, which carries the same plan and week.
            day = getattr(log.workout_session, 'exercise_day', None)
        if day is None:
            orphaned += 1
            continue
        log.plan_id = day.plan_id
        log.week_number = day.week_number
        log.save(update_fields=['plan', 'week_number'])
        resolved += 1
    print('[0064] stamped %d set(s); %d could not be resolved '
          '(their plan link was already lost)' % (resolved, orphaned))


def unstamp(apps, schema_editor):
    SetLog = apps.get_model('api', 'SetLog')
    SetLog.objects.update(plan=None, week_number=None)


class Migration(migrations.Migration):

    dependencies = [
        ('api', '0063_plan_completed_at'),
    ]

    operations = [
        migrations.AddField(
            model_name='setlog',
            name='plan',
            field=models.ForeignKey(blank=True, null=True,
                                    on_delete=models.SET_NULL,
                                    related_name='set_logs',
                                    to='api.workoutplan'),
        ),
        migrations.AddField(
            model_name='setlog',
            name='week_number',
            field=models.PositiveIntegerField(blank=True, null=True),
        ),
        migrations.RunPython(backfill, unstamp),
    ]
