"""
The check-in asks the question the program was set up to answer.

Reported: "the whole thing about asking user on their progress never
happened. We set a goal for users as a target at the start of workout and
then the whole point is to ask the user what's the latest now to get a
better idea. Why did that not happen?"

Because the first version of the card asked how the body felt and whether
the goal was met as a yes/no, and reported first-to-last weight per lift.
All of that is either computed or subjective. `program_target` has carried
the real goal since the plan was created -- {metric, label,
recommended_value, current_value}, so the goal AND the starting
measurement -- and nothing read it. The reporter's own plan says: target
weight, started 196.9lb, aiming for 191.9. One number closes that, and
only the client has it.

Also covers the span reported alongside each lift: "these numbers of +5
and +10 seem to be from week 7 to week 8 and not from week 1 to 8." A lift
first trained in week 5 was reporting a real change over a span the card
never stated.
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


class ProgramTargetCheckinTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(email='tgt@test.local',
                                             password='x')
        self.profile = UserProfile.objects.create(
            user=self.user, preferred_unit='lb')
        self.client = APIClient()
        self.client.force_authenticate(self.user)
        self.started = timezone.now() - timedelta(weeks=8)
        self.plan = WorkoutPlan.objects.create(
            user=self.user, title='8 weeks', is_active=True,
            duration_weeks=8, current_week=8,
            activated_at=self.started,
            program_target={'metric': 'weight_lb', 'label': 'Target weight',
                            'current_value': 196.9,
                            'recommended_value': 191.9})

    def summary(self):
        res = self.client.get(
            reverse('workout-plan-summary', args=[self.plan.id]))
        self.assertEqual(res.status_code, 200)
        return res.data

    # -- the target ---------------------------------------------------------

    def test_the_summary_carries_the_goal_and_the_starting_measurement(self):
        target = self.summary()['target']
        self.assertEqual(target['label'], 'Target weight')
        self.assertEqual(target['start_value'], 196.9)
        self.assertEqual(target['target_value'], 191.9)
        self.assertEqual(target['unit'], 'lb')
        self.assertTrue(target['lower_is_better'])
        self.assertIsNone(target['latest_value'], 'nothing answered yet')

    def test_the_app_offers_what_it_already_knows(self):
        self.profile.weight_kg = 193.0 * KG_PER_LB
        self.profile.save(update_fields=['weight_kg'])
        self.assertEqual(self.summary()['target']['known_value'], 193.0)

    def test_a_bulk_target_counts_up(self):
        self.plan.program_target = {
            'metric': 'weight_lb', 'label': 'Target weight',
            'current_value': 150.0, 'recommended_value': 160.0}
        self.plan.save(update_fields=['program_target'])
        self.assertFalse(self.summary()['target']['lower_is_better'])

    def test_a_plan_with_no_target_reports_none(self):
        self.plan.program_target = None
        self.plan.save(update_fields=['program_target'])
        self.assertIsNone(self.summary()['target'])

    # -- answering it -------------------------------------------------------

    def test_the_reading_is_stored_against_the_target_metric(self):
        res = self.client.post(
            reverse('workout-plan-checkin', args=[self.plan.id]),
            {'felt': 'Stronger', 'target_value': 193.4}, format='json')
        self.assertEqual(res.status_code, 200)

        row = ProgramCheckin.objects.get(plan=self.plan, metric='weight_lb')
        self.assertEqual(row.start_value, 196.9)
        self.assertEqual(row.end_value, 193.4)
        self.assertEqual(res.data['target']['latest_value'], 193.4)

    def test_a_weight_reading_also_updates_the_profile(self):
        self.client.post(
            reverse('workout-plan-checkin', args=[self.plan.id]),
            {'target_value': 193.4}, format='json')
        self.profile.refresh_from_db()
        self.assertAlmostEqual(self.profile.weight_kg, 193.4 * KG_PER_LB,
                               places=3)

    def test_a_reading_that_is_not_a_number_is_refused(self):
        res = self.client.post(
            reverse('workout-plan-checkin', args=[self.plan.id]),
            {'target_value': 'heavier'}, format='json')
        self.assertEqual(res.status_code, 400)
        self.assertEqual(ProgramCheckin.objects.count(), 0)

    def test_no_reading_stores_no_target_row(self):
        self.client.post(
            reverse('workout-plan-checkin', args=[self.plan.id]),
            {'felt': 'Beat up'}, format='json')
        self.assertFalse(
            ProgramCheckin.objects.filter(metric='weight_lb').exists())
        self.assertTrue(
            ProgramCheckin.objects.filter(metric='reflection').exists())

    # -- the span on each lift ---------------------------------------------

    def test_a_lift_first_trained_late_reports_the_weeks_it_covers(self):
        day = WorkoutDay.objects.create(
            plan=self.plan, day_number=1, week_number=5, name='Pull')
        row = Exercise.objects.create(
            day=day, name='Chest-Supported T-Bar Row', sets=1, reps='8-10',
            order=0, measurement_type=et.WEIGHT_REPS)

        # Week 5 at 60 lb, week 8 at 70 -- the reporter's real numbers.
        for week, lb in ((5, 60), (8, 70)):
            when = self.started + timedelta(weeks=week - 1, days=1)
            s = WorkoutSession.objects.create(
                user=self.user, day_name='Pull', exercise_day=day,
                is_completed=True, completed_at=when)
            WorkoutSession.objects.filter(pk=s.pk).update(started_at=when)
            SetLog.objects.create(
                workout_session=s, exercise=row,
                exercise_name=row.name, set_number=1,
                weight_kg=lb * KG_PER_LB, reps_completed=8,
                is_completed=True)

        lift = self.summary()['lifts'][0]
        self.assertEqual(lift['start_value'], 60.0)
        self.assertEqual(lift['end_value'], 70.0)
        self.assertEqual(lift['first_week'], 5,
                         'reported as if it started in week 1')
        self.assertEqual(lift['last_week'], 8)
