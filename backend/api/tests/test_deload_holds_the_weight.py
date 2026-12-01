"""
A deload week never asks for more weight than was lifted.

Reported 28 Nov, twice, both times with the number:

  "Deload week - stay at 27.5lb and stop at the prescribed 8 reps." - it
  says stay at 27.5 but my last ones were at 25

  "Deload week - stay at 40.0lb ..." - last week was 35. I think I see the
  issue. It is taking the suggested weight from last week in this weeks
  suggestion instead of actual weight that was done.

The reading was right about the symptom and wrong about the cause: no
suggestion is ever read back as history (`test_recorded_suggestions`
guards that, and the engine selects its columns explicitly). What happened
is that the sentence and the number came from two different places. The
prose knew it was a deload; `suggest_weight` did not. So it did what it
does in a strength block -- a target cut from 12 reps to 8 reads as "fewer
reps, so heavier", and topping the range last time earns an increment on
top -- and the drawer printed the result after the word "stay".

Two assertions, one per screen, because the engine now answers both and a
hold that only the drawer applies is the two-numbers-for-one-lift bug
again.
"""
from datetime import timedelta

from django.test import TestCase
from django.utils import timezone

from api import views, weights, exercise_types as et
from api.models import (
    Exercise, SetLog, User, UserProfile, WorkoutDay, WorkoutPlan,
    WorkoutSession,
)

KG_PER_LB = 0.453592


class DeloadHoldsTheWeightTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(email='hold@test.local',
                                             password='x')
        UserProfile.objects.create(user=self.user, preferred_unit='lb')
        self.plan = WorkoutPlan.objects.create(
            user=self.user, title='P', is_active=True, duration_weeks=8,
            current_week=8, program_outline=[])

    def week(self, number, sets, reps, name='Cable Row'):
        day = WorkoutDay.objects.create(
            plan=self.plan, day_number=1, week_number=number, name='Pull')
        return Exercise.objects.create(
            day=day, name=name, sets=sets, reps=reps, order=0,
            measurement_type=et.WEIGHT_REPS)

    def log(self, row, days_ago, lb, reps):
        s = WorkoutSession.objects.create(
            user=self.user, day_name='Pull', is_completed=True,
            exercise_day=row.day,
            completed_at=timezone.now() - timedelta(days=days_ago))
        WorkoutSession.objects.filter(pk=s.pk).update(
            started_at=timezone.now() - timedelta(days=days_ago))
        for n in range(1, row.sets + 1):
            SetLog.objects.create(
                workout_session=s, exercise=row, exercise_name=row.name,
                set_number=n, weight_kg=lb * KG_PER_LB, reps_completed=reps,
                target_reps=row.reps, is_completed=True)
        return s

    # -- the reported case -------------------------------------------------

    def test_the_drawer_holds_the_weight_that_was_actually_lifted(self):
        hard = self.week(7, sets=4, reps='10-12')
        self.log(hard, 10, 25, 12)
        self.log(hard, 3, 25, 12)
        easy = self.week(8, sets=2, reps='8')

        advice = views._build_exercise_advice(
            self.user, hard.name, et.WEIGHT_REPS, '8', 'lb', exercise=easy)
        line = advice['recommended_weight'] or ''

        self.assertIn('25', line)
        self.assertNotIn('27.5', line)
        self.assertIn('Deload', line)

    def test_the_session_screen_holds_the_same_weight(self):
        hard = self.week(7, sets=4, reps='10-12')
        self.log(hard, 10, 35, 12)
        self.log(hard, 3, 35, 12)
        easy = self.week(8, sets=2, reps='8')

        out = weights.suggest_weight(self.user, easy, target_reps='8',
                                     unit='lb')
        self.assertEqual(out['weight'], 35.0)
        self.assertIn('deload', out['basis'])

    def test_a_deload_may_still_come_down(self):
        """The ceiling is on the way up only. Missed reps still pull back."""
        hard = self.week(7, sets=3, reps='10-12')
        self.log(hard, 4, 100, 6)       # missed the range badly
        easy = self.week(8, sets=2, reps='8')

        out = weights.suggest_weight(self.user, easy, target_reps='8',
                                     unit='lb')
        self.assertLess(out['weight'], 100.0)

    # -- a deload written on the day, not the week ------------------------

    def labelled_day(self, number, name='Pull', focus=''):
        day = WorkoutDay.objects.create(
            plan=self.plan, day_number=1, week_number=number, name=name,
            focus=focus)
        return Exercise.objects.create(
            day=day, name='Cable Row', sets=3, reps='10-12', order=0,
            measurement_type=et.WEIGHT_REPS)

    def test_a_day_named_deload_holds_on_the_session_screen(self):
        """
        Reported again: "I am being asked to increase lbs in a de-load
        week." The generated plan labels the DAY ("Pull - Deload") with no
        phase map and no cut in the rows, so the week check said no and the
        topped range earned an increment.
        """
        hard = self.week(7, sets=3, reps='10-12')
        self.log(hard, 10, 25, 12)
        self.log(hard, 3, 25, 12)
        easy = self.labelled_day(8, name='Pull - Deload')
        self.assertFalse(views.looks_like_a_deload(self.plan, 8))

        session = WorkoutSession.objects.create(
            user=self.user, day_name=easy.day.name, exercise_day=easy.day)
        out = weights.suggest_for_session(session, unit='lb')[str(easy.id)]
        self.assertEqual(out['weight'], 25.0)
        self.assertIn('deload', out['basis'])

    def test_a_day_whose_focus_says_deload_holds_in_the_drawer(self):
        hard = self.week(7, sets=3, reps='10-12')
        self.log(hard, 10, 25, 12)
        self.log(hard, 3, 25, 12)
        easy = self.labelled_day(8, focus='Deload (Back, Biceps)')

        out = weights.suggest_weight(self.user, easy, target_reps='10-12',
                                     unit='lb')
        self.assertEqual(out['weight'], 25.0)
        advice = views._build_exercise_advice(
            self.user, easy.name, et.WEIGHT_REPS, '10-12', 'lb', exercise=easy)
        self.assertIn('Deload', advice['recommended_weight'] or '')
        self.assertNotIn('27.5', advice['recommended_weight'] or '')

    # -- and the week that is not a deload still progresses ---------------

    def test_an_ordinary_week_still_gets_its_increment(self):
        """
        The ceiling must not leak into normal weeks: topping the range is
        what earns the next plate, and that is the whole engine.
        """
        w1 = self.week(1, sets=3, reps='10-12')
        self.log(w1, 10, 25, 12)
        self.log(w1, 3, 25, 12)
        w2 = self.week(2, sets=3, reps='10-12')

        self.assertFalse(views.looks_like_a_deload(self.plan, 2))
        out = weights.suggest_weight(self.user, w2, target_reps='10-12',
                                     unit='lb')
        self.assertGreater(out['weight'], 25.0)
