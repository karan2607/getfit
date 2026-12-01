"""
Un-set a flag that was never earned.

`goal_check_in_shown` gates the end-of-program check-in, and until now the
only code that touched it was in `advance_week`: reaching the last week set
it to True. So the flag records "this plan reached its end", not "the client
was shown a check-in" -- and no client ever was, because `ProgramCheckin`
has been a table with no code since migration 0020.

Which means the one person who reported "nothing happens on program
complete" would still see nothing: their plan is on week 8 of 8 with the
flag already True, so the new card would be dismissed before it rendered.
Found by reading production state before promoting, not by the suite.

A plan with no `ProgramCheckin` rows has never had a check-in answered, and
dismissal is new code that nothing has run yet, so there is no plan whose
True is honest. The condition is written out anyway rather than a blanket
`update(False)`: it stays correct if this ever runs twice, and it says what
the rule is.
"""
from django.db import migrations


def unshow(apps, schema_editor):
    WorkoutPlan = apps.get_model('api', 'WorkoutPlan')
    ProgramCheckin = apps.get_model('api', 'ProgramCheckin')
    answered = set(
        ProgramCheckin.objects.values_list('plan_id', flat=True).distinct())
    cleared = (
        WorkoutPlan.objects
        .filter(goal_check_in_shown=True)
        .exclude(id__in=answered)
        .update(goal_check_in_shown=False)
    )
    print('[0062] re-opened the check-in on %d plan(s)' % cleared)


def noop(apps, schema_editor):
    """
    Irreversible on purpose.

    Re-setting the flag would re-hide the check-in on plans that have since
    answered it, and there is nothing recorded that says which plans had it
    set before this ran.
    """


class Migration(migrations.Migration):

    dependencies = [
        ('api', '0061_profile_unit_confirmed_at'),
    ]

    operations = [
        migrations.RunPython(unshow, noop),
    ]
