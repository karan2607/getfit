"""
A finished program moves into the past, on finishing.

Reported, after the check-in shipped: "what about the finishing the plan
feedback? Currently it doesn't work. It should go away from workouts
sessions page and go into its own past or completed page right on
finishing?"

It did not work because nothing recorded that a program was over.
`is_active` cannot: it is read by the dashboard, the MCP tools and the
chat's plan context, so clearing it would take "your current plan" away
from the agent exactly when the client wants to talk about what they just
finished -- and it is already spoken for, since activating the next plan
clears it.

So `completed_at` is the new fact, and it is set where a program can
actually become finished: the last workout, End week on the last week, and
the check-in.
"""
from datetime import timedelta

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from api import exercise_types as et, views
from api.models import (
    Exercise, SetLog, User, UserProfile, WorkoutDay, WorkoutPlan,
    WorkoutSession,
)

KG_PER_LB = 0.453592


class ProgramFinishedTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(email='fin@test.local',
                                             password='x')
        UserProfile.objects.create(user=self.user, preferred_unit='lb')
        self.client = APIClient()
        self.client.force_authenticate(self.user)
        self.plan = WorkoutPlan.objects.create(
            user=self.user, title='2 weeks', is_active=True,
            duration_weeks=2, current_week=2)

    def day(self, week, number, rest=False, done=False, name='Push'):
        d = WorkoutDay.objects.create(
            plan=self.plan, day_number=number, week_number=week, name=name,
            is_rest_day=rest,
            last_completed_at=timezone.now() if done else None)
        if not rest:
            Exercise.objects.create(
                day=d, name='Machine Chest Press', sets=1, reps='8',
                order=0, measurement_type=et.WEIGHT_REPS)
        return d

    # -- the rule ----------------------------------------------------------

    def test_a_program_with_work_left_is_not_finished(self):
        self.day(2, 1, done=True)
        self.day(2, 2)
        self.assertFalse(views.program_is_finished(self.plan))

    def test_rest_days_do_not_hold_a_program_open(self):
        self.day(2, 1, done=True)
        self.day(2, 2, rest=True)
        self.assertTrue(views.program_is_finished(self.plan))

    def test_an_earlier_week_is_not_the_end(self):
        self.plan.current_week = 1
        self.plan.save(update_fields=['current_week'])
        self.day(1, 1, done=True)
        self.day(2, 1)
        self.assertFalse(views.program_is_finished(self.plan))

    def test_a_week_of_nothing_but_rest_is_not_a_finished_program(self):
        self.day(2, 1, rest=True)
        self.assertFalse(views.program_is_finished(self.plan))

    # -- "right on finishing" ---------------------------------------------

    def test_finishing_the_last_workout_moves_the_program_into_the_past(self):
        last = self.day(2, 1)
        row = last.exercises.first()

        st, _ = (self.client.post(reverse('workout-sessions'),
                                  {'exercise_day_id': str(last.id)},
                                  format='json'), None)
        self.assertEqual(st.status_code, 201, st.data)
        session_id = st.data['id']

        self.plan.refresh_from_db()
        self.assertIsNone(self.plan.completed_at, 'starting is not finishing')

        self.client.post(
            reverse('workout-session-log-set', args=[session_id]),
            {'exercise_id': str(row.id), 'set_number': 1,
             'weight_kg': 25 * KG_PER_LB, 'reps_completed': 8,
             'is_completed': True}, format='json')
        res = self.client.patch(
            reverse('workout-session-detail', args=[session_id]),
            {'is_completed': True}, format='json')
        self.assertEqual(res.status_code, 200)

        self.plan.refresh_from_db()
        self.assertIsNotNone(
            self.plan.completed_at,
            'finishing the last workout left the program in the present')
        self.assertTrue(self.plan.is_active,
                        'is_active was cleared; the agent loses the plan')

    def test_the_completion_time_is_not_overwritten_by_a_repeat(self):
        last = self.day(2, 1, done=True)
        views._mark_program_finished(self.plan)
        self.plan.refresh_from_db()
        first = self.plan.completed_at
        self.assertIsNotNone(first)

        # Repeating a day months later must not re-date the program.
        last.last_completed_at = timezone.now() + timedelta(days=30)
        last.save(update_fields=['last_completed_at'])
        views._mark_program_finished(self.plan)
        self.plan.refresh_from_db()
        self.assertEqual(self.plan.completed_at, first)

    def test_end_week_on_the_last_week_also_marks_it(self):
        self.day(2, 1, done=True)
        res = self.client.post(
            reverse('workout-plan-advance-week', args=[self.plan.id]))
        self.assertTrue(res.data['program_complete'])
        self.plan.refresh_from_db()
        self.assertIsNotNone(self.plan.completed_at)

    def test_the_checkin_marks_it_too(self):
        self.day(2, 1, done=True)
        self.client.post(reverse('workout-plan-checkin', args=[self.plan.id]),
                         {'dismissed': True}, format='json')
        self.plan.refresh_from_db()
        self.assertIsNotNone(self.plan.completed_at)

    def test_the_summary_reports_it(self):
        self.day(2, 1, done=True)
        views._mark_program_finished(self.plan)
        res = self.client.get(
            reverse('workout-plan-summary', args=[self.plan.id]))
        self.assertIsNotNone(res.data['completed_at'])

    # -- the backfill ------------------------------------------------------

    def test_the_backfill_dates_a_finished_program_by_its_last_workout(self):
        from importlib import import_module
        from django.apps import apps as registry

        when = timezone.now() - timedelta(days=5)
        d1 = self.day(2, 1, done=True)
        d2 = self.day(2, 2, done=True)
        WorkoutDay.objects.filter(pk=d1.pk).update(
            last_completed_at=when - timedelta(days=2))
        WorkoutDay.objects.filter(pk=d2.pk).update(last_completed_at=when)

        unfinished = WorkoutPlan.objects.create(
            user=self.user, title='mid-flight', duration_weeks=4,
            current_week=2)
        WorkoutDay.objects.create(plan=unfinished, day_number=1,
                                  week_number=4, name='Push')

        import_module('api.migrations.0063_plan_completed_at').backfill(
            registry, None)

        self.plan.refresh_from_db()
        unfinished.refresh_from_db()
        self.assertEqual(self.plan.completed_at, when,
                         'dated by the migration run, not the last workout')
        self.assertIsNone(unfinished.completed_at)
