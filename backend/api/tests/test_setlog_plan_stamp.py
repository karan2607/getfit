"""
A set stays in its own program after a plan edit.

Raised while reading the end-of-program summary: "sounds like in the
backend we should store more metadata on each excercise right that tracks
not only which day but also which active session and which week the exc
was performed in".

The session was already recorded -- `SetLog.workout_session` is CASCADE and
never null. The gap was the plan and the week. Both links above them are
SET_NULL, and the model says why: `exercise_name` and
`WorkoutSession.day_name` are denormalized so they "survive plan edits".
The plan and the week were still derived through exercise -> day -> plan,
which is what the summary groups by -- so an AI plan edit that replaced an
Exercise row took its sets out of their own program's totals with nothing
to show it had happened.
"""
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from api import exercise_types as et
from api.models import (
    Exercise, SetLog, User, UserProfile, WorkoutDay, WorkoutPlan,
    WorkoutSession,
)

KG_PER_LB = 0.453592


class SetLogPlanStampTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(email='stamp@test.local',
                                             password='x')
        UserProfile.objects.create(user=self.user, preferred_unit='lb')
        self.client = APIClient()
        self.client.force_authenticate(self.user)
        self.plan = WorkoutPlan.objects.create(
            user=self.user, title='P', is_active=True, duration_weeks=8,
            current_week=3)
        self.day = WorkoutDay.objects.create(
            plan=self.plan, day_number=1, week_number=3, name='Pull')
        self.row = Exercise.objects.create(
            day=self.day, name='Cable Row', sets=2, reps='8-10', order=0,
            measurement_type=et.WEIGHT_REPS)

    def log_a_set(self):
        res = self.client.post(reverse('workout-sessions'),
                               {'exercise_day_id': str(self.day.id)},
                               format='json')
        self.assertEqual(res.status_code, 201, res.data)
        session_id = res.data['id']
        res = self.client.post(
            reverse('workout-session-log-set', args=[session_id]),
            {'exercise_id': str(self.row.id), 'set_number': 1,
             'weight_kg': 60 * KG_PER_LB, 'reps_completed': 9,
             'is_completed': True}, format='json')
        self.assertEqual(res.status_code, 200, res.data)
        return SetLog.objects.get(workout_session_id=session_id,
                                  set_number=1)

    def test_a_set_records_its_program_and_week_when_logged(self):
        log = self.log_a_set()
        self.assertEqual(log.plan_id, self.plan.id)
        self.assertEqual(log.week_number, 3)

    def test_the_stamp_outlives_the_exercise_row(self):
        log = self.log_a_set()

        # What a plan edit does: the row is replaced, so the FK goes null.
        self.row.delete()
        log.refresh_from_db()
        self.assertIsNone(log.exercise_id, 'SET_NULL stopped working')
        self.assertEqual(log.plan_id, self.plan.id,
                         'the set lost its program with its exercise row')
        self.assertEqual(log.week_number, 3)

    def test_such_a_set_still_counts_in_the_program_summary(self):
        self.log_a_set()
        self.row.delete()

        res = self.client.get(
            reverse('workout-plan-summary', args=[self.plan.id]))
        self.assertEqual(res.status_code, 200)
        self.assertEqual(
            res.data['sets_completed'], 1,
            'a plan edit made the set vanish from its own program')

    def test_the_week_is_the_recorded_one_not_counted_from_the_calendar(self):
        """
        Someone who trains ahead of schedule logs week 3 in calendar week 1.
        The stamp knows; date arithmetic does not.
        """
        self.plan.activated_at = timezone.now()
        self.plan.save(update_fields=['activated_at'])
        for n in (1, 2):
            s = WorkoutSession.objects.create(
                user=self.user, day_name='Pull', exercise_day=self.day,
                is_completed=True, completed_at=timezone.now())
            SetLog.objects.create(
                workout_session=s, exercise=self.row,
                exercise_name='Cable Row', set_number=n,
                weight_kg=60 * KG_PER_LB, reps_completed=9,
                is_completed=True, plan=self.plan, week_number=3)

        res = self.client.get(
            reverse('workout-plan-summary', args=[self.plan.id]))
        lift = res.data['lifts'][0]
        self.assertEqual(lift['first_week'], 3)
        self.assertEqual(lift['last_week'], 3)

    # -- the backfill ------------------------------------------------------

    def test_the_backfill_falls_back_to_the_sessions_day(self):
        from importlib import import_module
        from django.apps import apps as registry

        session = WorkoutSession.objects.create(
            user=self.user, day_name='Pull', exercise_day=self.day,
            is_completed=True, completed_at=timezone.now())
        # A set logged before 0064 whose exercise row is already gone: only
        # the session's day can still say which program it was.
        log = SetLog.objects.create(
            workout_session=session, exercise=None,
            exercise_name='Cable Row', set_number=1,
            weight_kg=60 * KG_PER_LB, reps_completed=9, is_completed=True)
        SetLog.objects.filter(pk=log.pk).update(plan=None, week_number=None)

        import_module('api.migrations.0064_setlog_plan_and_week').backfill(
            registry, None)

        log.refresh_from_db()
        self.assertEqual(log.plan_id, self.plan.id)
        self.assertEqual(log.week_number, 3)

    def test_the_backfill_leaves_a_truly_orphaned_set_alone(self):
        from importlib import import_module
        from django.apps import apps as registry

        session = WorkoutSession.objects.create(
            user=self.user, day_name='Gone', exercise_day=None,
            is_completed=True, completed_at=timezone.now())
        log = SetLog.objects.create(
            workout_session=session, exercise=None,
            exercise_name='Cable Row', set_number=1,
            weight_kg=60 * KG_PER_LB, reps_completed=9, is_completed=True)

        import_module('api.migrations.0064_setlog_plan_and_week').backfill(
            registry, None)

        log.refresh_from_db()
        self.assertIsNone(log.plan_id, 'invented a program for an orphan')
