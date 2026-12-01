"""
When a program ended, plus the programs that have already ended.

Without the backfill a plan that is finished today only moves into the past
after its owner finishes another workout -- and there is no workout left to
finish, so it would sit in the current-program UI forever. The reporter's
own plan is in exactly that state: week 8 of 8 with every training day
done.

A program is finished when its last week's training days are all done, and
the honest completion time is the last of those days rather than the moment
this migration runs.
"""
from django.db import migrations, models


def backfill(apps, schema_editor):
    WorkoutPlan = apps.get_model('api', 'WorkoutPlan')
    marked = 0
    for plan in WorkoutPlan.objects.filter(completed_at__isnull=True):
        weeks = [d.week_number for d in plan.days.all()]
        if not weeks:
            continue
        last_week = max(max(weeks), plan.duration_weeks or 1)
        if (plan.current_week or 1) < last_week:
            continue
        training = [d for d in plan.days.all()
                    if d.week_number == last_week and not d.is_rest_day]
        if not training or not all(d.last_completed_at for d in training):
            continue
        plan.completed_at = max(d.last_completed_at for d in training)
        plan.save(update_fields=['completed_at'])
        marked += 1
    print('[0063] moved %d finished program(s) into the past' % marked)


def unmark(apps, schema_editor):
    """Reversible: the field itself is about to be dropped anyway."""
    WorkoutPlan = apps.get_model('api', 'WorkoutPlan')
    WorkoutPlan.objects.update(completed_at=None)


class Migration(migrations.Migration):

    dependencies = [
        ('api', '0062_unshow_the_unshown_checkin'),
    ]

    operations = [
        migrations.AddField(
            model_name='workoutplan',
            name='completed_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.RunPython(backfill, unmark),
    ]
