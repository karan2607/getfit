"""
The end of a program does something.

Reported 1 Dec: "Nothing happens on program complete. What happened on
progress questions and stuff? No way to see the actual workout card as
done. Nothing."

Nothing happened, and the reason was two lines in `advance_week`: reaching
the last week set `goal_check_in_shown = True`. That flag gates the goal
check-in, so the event that should have raised the check-in was the event
that dismissed it -- and the check-in did not exist anyway. `ProgramCheckin`
shipped as a table in migration 0020 and no code has written to it since.

These tests pin the three things that were missing: the flag is not set by
finishing, the summary is computed from logged sets, and answering writes
the rows.
"""
from datetime import timedelta

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from api import exercise_types as et
from api.models import (
    Exercise, ProgramCheckin, SetLog, User, UserProfile, WorkoutDay,
    WorkoutPlan, WorkoutSession,
)

KG_PER_LB = 0.453592


class ProgramCheckinTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(email='done@test.local',
                                             password='x')
        UserProfile.objects.create(user=self.user, preferred_unit='lb')
        self.client = APIClient()
        self.client.force_authenticate(self.user)
        self.plan = WorkoutPlan.objects.create(
            user=self.user, title='8 weeks', is_active=True,
            duration_weeks=2, current_week=2, specific_goal='Get stronger')

    def row(self, week, lb_first, lb_last, name='Barbell Bench Press'):
        day = WorkoutDay.objects.create(
            plan=self.plan, day_number=1, week_number=week, name='Push',
            last_completed_at=timezone.now())
        ex = Exercise.objects.create(
            day=day, name=name, sets=2, reps='8-10', order=0,
            measurement_type=et.WEIGHT_REPS)
        for offset, lb in ((14, lb_first), (1, lb_last)):
            s = WorkoutSession.objects.create(
                user=self.user, day_name='Push', exercise_day=day,
                is_completed=True,
                completed_at=timezone.now() - timedelta(days=offset))
            WorkoutSession.objects.filter(pk=s.pk).update(
                started_at=timezone.now() - timedelta(days=offset))
            SetLog.objects.create(
                workout_session=s, exercise=ex, exercise_name=name,
                set_number=1, weight_kg=lb * KG_PER_LB, reps_completed=10,
                target_reps='8-10', is_completed=True)
        return ex

    # -- the flag ----------------------------------------------------------

    def test_finishing_the_program_does_not_mark_the_checkin_shown(self):
        self.row(2, 95, 115)
        res = self.client.post(
            reverse('workout-plan-advance-week', args=[self.plan.id]))
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.data['program_complete'])

        self.plan.refresh_from_db()
        self.assertFalse(
            self.plan.goal_check_in_shown,
            'reaching the last week dismissed the check-in it should raise')

    # -- the summary -------------------------------------------------------

    def test_the_summary_reports_what_was_actually_logged(self):
        self.row(1, 95, 105)
        self.row(2, 105, 115)

        res = self.client.get(
            reverse('workout-plan-summary', args=[self.plan.id]))
        self.assertEqual(res.status_code, 200)
        body = res.data

        self.assertEqual(body['workouts_completed'], 4)
        self.assertEqual(body['sets_completed'], 4)
        self.assertEqual(body['unit'], 'lb')
        self.assertEqual(body['specific_goal'], 'Get stronger')
        self.assertFalse(body['checked_in'])

        bench = [l for l in body['lifts']
                 if 'Bench' in l['metric']]
        self.assertEqual(len(bench), 1, 'one lift, not one per week')
        self.assertEqual(bench[0]['start_value'], 95.0)
        self.assertEqual(bench[0]['end_value'], 115.0)
        self.assertEqual(bench[0]['change'], 20.0)

    def test_a_lift_logged_once_is_not_called_progress(self):
        day = WorkoutDay.objects.create(
            plan=self.plan, day_number=2, week_number=2, name='Pull')
        ex = Exercise.objects.create(
            day=day, name='Cable Row', sets=1, reps='10', order=0,
            measurement_type=et.WEIGHT_REPS)
        s = WorkoutSession.objects.create(
            user=self.user, day_name='Pull', exercise_day=day,
            is_completed=True, completed_at=timezone.now())
        SetLog.objects.create(
            workout_session=s, exercise=ex, exercise_name='Cable Row',
            set_number=1, weight_kg=50 * KG_PER_LB, reps_completed=10,
            is_completed=True)

        res = self.client.get(
            reverse('workout-plan-summary', args=[self.plan.id]))
        self.assertEqual(res.data['lifts'], [])

    def test_another_plan_is_not_credited_to_this_one(self):
        other = WorkoutPlan.objects.create(
            user=self.user, title='Old', duration_weeks=4, current_week=4)
        day = WorkoutDay.objects.create(
            plan=other, day_number=1, week_number=1, name='Push')
        ex = Exercise.objects.create(
            day=day, name='Squat', sets=1, reps='5', order=0,
            measurement_type=et.WEIGHT_REPS)
        for offset in (30, 20):
            s = WorkoutSession.objects.create(
                user=self.user, day_name='Push', exercise_day=day,
                is_completed=True,
                completed_at=timezone.now() - timedelta(days=offset))
            SetLog.objects.create(
                workout_session=s, exercise=ex, exercise_name='Squat',
                set_number=1, weight_kg=200 * KG_PER_LB, reps_completed=5,
                is_completed=True)

        self.row(2, 95, 115)
        res = self.client.get(
            reverse('workout-plan-summary', args=[self.plan.id]))
        self.assertEqual(
            [l['metric'] for l in res.data['lifts']],
            ['Barbell Bench Press'])
        self.assertEqual(res.data['workouts_completed'], 2)

    # -- answering ---------------------------------------------------------

    def test_answering_stores_the_answers_and_the_numbers(self):
        self.row(2, 95, 115)
        res = self.client.post(
            reverse('workout-plan-checkin', args=[self.plan.id]),
            {'felt': 'Stronger', 'met_goal': True,
             'notes': 'Knee held up fine.'}, format='json')
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.data['checked_in'])

        self.plan.refresh_from_db()
        self.assertTrue(self.plan.goal_check_in_shown)

        reflection = ProgramCheckin.objects.get(plan=self.plan,
                                                metric='reflection')
        self.assertIn('Stronger', reflection.notes)
        self.assertIn('Met the goal: yes', reflection.notes)
        self.assertIn('Knee held up fine.', reflection.notes)

        lift = ProgramCheckin.objects.get(plan=self.plan,
                                          metric='Barbell Bench Press')
        self.assertEqual(lift.start_value, 95.0)
        self.assertEqual(lift.end_value, 115.0)

    def test_skipping_stores_nothing_but_still_closes_the_card(self):
        self.row(2, 95, 115)
        res = self.client.post(
            reverse('workout-plan-checkin', args=[self.plan.id]),
            {'dismissed': True}, format='json')
        self.assertEqual(res.status_code, 200)

        self.plan.refresh_from_db()
        self.assertTrue(self.plan.goal_check_in_shown)
        self.assertEqual(ProgramCheckin.objects.count(), 0)

    def test_another_users_plan_is_not_reachable(self):
        intruder = User.objects.create_user(email='nope@test.local',
                                            password='x')
        client = APIClient()
        client.force_authenticate(intruder)
        for url in (reverse('workout-plan-summary', args=[self.plan.id]),
                    reverse('workout-plan-checkin', args=[self.plan.id])):
            res = (client.get(url) if 'summary' in url
                   else client.post(url, {'dismissed': True}, format='json'))
            self.assertEqual(res.status_code, 404)


class ReopenTheCheckinMigrationTests(TestCase):
    """
    Migration 0062, against synthetic rows.

    The local database is empty, so a data migration proves nothing by
    running -- it has to be run against rows that look like production's.
    The migration function takes `apps`, so the real registry can stand in
    for the historical one here.
    """

    def setUp(self):
        from django.apps import apps as registry
        self.registry = registry
        self.user = User.objects.create_user(email='mig@test.local',
                                             password='x')

    def plan(self, title, shown):
        return WorkoutPlan.objects.create(
            user=self.user, title=title, duration_weeks=8, current_week=8,
            goal_check_in_shown=shown)

    def test_a_flag_set_by_finishing_is_re_opened(self):
        from importlib import import_module
        unshow = import_module(
            'api.migrations.0062_unshow_the_unshown_checkin').unshow

        stale = self.plan('reached the end', shown=True)
        answered = self.plan('actually answered', shown=True)
        ProgramCheckin.objects.create(user=self.user, plan=answered,
                                      metric='reflection', notes='felt good')
        untouched = self.plan('still mid-program', shown=False)

        unshow(self.registry, None)

        stale.refresh_from_db()
        answered.refresh_from_db()
        untouched.refresh_from_db()
        self.assertFalse(stale.goal_check_in_shown,
                         'a flag no card ever earned stays set')
        self.assertTrue(answered.goal_check_in_shown,
                        'an answered check-in was re-opened')
        self.assertFalse(untouched.goal_check_in_shown)

    def test_running_it_twice_changes_nothing_the_second_time(self):
        answered = self.plan('answered after the first run', shown=True)

        from importlib import import_module
        unshow_fn = import_module(
            'api.migrations.0062_unshow_the_unshown_checkin').unshow
        unshow_fn(self.registry, None)
        answered.refresh_from_db()
        self.assertFalse(answered.goal_check_in_shown)

        # The client answers, then the migration is replayed.
        ProgramCheckin.objects.create(user=self.user, plan=answered,
                                      metric='reflection', notes='done')
        answered.goal_check_in_shown = True
        answered.save(update_fields=['goal_check_in_shown'])
        unshow_fn(self.registry, None)
        answered.refresh_from_db()
        self.assertTrue(answered.goal_check_in_shown)
