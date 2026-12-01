import json
import logging
import os
import re
import uuid
from datetime import timedelta
from django.contrib.auth import get_user_model, authenticate
from django.core.exceptions import ValidationError
from django.db import connection, models, transaction
from django.db.models import Case, F, IntegerField, Q, Value, When

logger = logging.getLogger(__name__)
from django.http import StreamingHttpResponse, Http404
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime
from rest_framework.authtoken.models import Token
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework import status

from .models import (
    PasswordResetToken, UserProfile, ChatSession, ChatMessage,
    WorkoutPlan, WorkoutDay, Exercise, Composite, WorkoutSession, SetLog,
    MealLog, DietPlan, Meal, FoodScanResult, BodyScanResult,
    ExerciseGuide, MealGuide,
    HealthConnection, HealthDailySummary, HealthWorkout,
    Feedback, FeedbackMessage, ApiKey,
    PlanChange, PlanSnapshot, ProgramCheckin,
)
from .serializers import (
    RegisterSerializer,
    UserSerializer,
    UserProfileSerializer,
    PasswordResetRequestSerializer,
    PasswordResetConfirmSerializer,
    PasswordChangeSerializer,
    UpdateMeSerializer,
    ChatSessionSerializer,
    ChatSessionDetailSerializer,
    ChatMessageSerializer,
    WorkoutPlanSerializer,
    WorkoutPlanDetailSerializer,
    WorkoutDaySerializer,
    WorkoutSessionSerializer,
    WorkoutSessionListSerializer,
    SetLogSerializer,
    MealLogSerializer,
    DietPlanSerializer,
    DietPlanDetailSerializer,
    FoodScanResultSerializer,
    BodyScanResultSerializer,
    FeedbackSerializer,
    FeedbackMessageSerializer,
)
from .email import send_password_reset_email
from .gemini import stream_gemini_chat, call_gemini_json, GeminiError
from .claude import ClaudeError
from . import exercise_types
from . import exercise_names
from . import exercise_catalogue
from . import photo_audit
from . import plan_changes
from . import plan_templates
from . import agent_loop
from . import agent_router
from . import weights
from .user_time import user_today

User = get_user_model()


@api_view(['GET', 'HEAD'])
@permission_classes([AllowAny])
def health(request):
    """
    Liveness, which commit is answering, and whether the database is there.

    The commit is here because a staging deploy silently stopped firing for
    an hour while pushes kept landing on GitHub, and every verification run
    against it was really re-testing the old build.

    The database check earns its place twice. It reports the truth -- this
    endpoint answered a confident "ok" in 0.15s on 26 Nov while real
    requests took thirty seconds, because it touched nothing. And it keeps
    the pooled connection warm: Render polls this every few seconds, Neon
    suspends an idle compute, and a query here means the next real request
    does not pay the wake-up.

    The STATUS CODE stays 200 either way. Render restarts a service whose
    health check fails, and a brief database blip is not a reason to throw
    away a warm process -- the body says what is wrong, which is what a
    person reading it needs.
    """
    database = 'ok'
    try:
        with connection.cursor() as cursor:
            cursor.execute('SELECT 1')
            cursor.fetchone()
    except Exception as exc:                            # noqa: BLE001
        logger.error('health: database unreachable: %s', exc)
        database = 'unreachable'

    return Response({
        'status': 'ok',
        'commit': (os.environ.get('RENDER_GIT_COMMIT') or '')[:7],
        'database': database,
    })


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------

@api_view(['POST'])
@permission_classes([AllowAny])
def signup(request):
    serializer = RegisterSerializer(data=request.data)
    if not serializer.is_valid():
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
    user = serializer.save()
    token, _ = Token.objects.get_or_create(user=user)
    return Response({'token': token.key, 'user': UserSerializer(user).data}, status=status.HTTP_201_CREATED)


@api_view(['POST'])
@permission_classes([AllowAny])
def login(request):
    email = request.data.get('email', '').lower()
    password = request.data.get('password', '')
    user = authenticate(request, username=email, password=password)
    if user is None:
        return Response({'detail': 'Invalid email or password.'}, status=status.HTTP_400_BAD_REQUEST)
    token, _ = Token.objects.get_or_create(user=user)
    return Response({'token': token.key, 'user': UserSerializer(user).data})


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def logout(request):
    request.user.auth_token.delete()
    return Response({'detail': 'Logged out.'})


@api_view(['GET', 'PATCH'])
@permission_classes([IsAuthenticated])
def me(request):
    if request.method == 'PATCH':
        ser = UpdateMeSerializer(data=request.data)
        if not ser.is_valid():
            return Response(ser.errors, status=status.HTTP_400_BAD_REQUEST)
        update_fields = []
        if 'name' in ser.validated_data:
            request.user.name = ser.validated_data['name']
            update_fields.append('name')
        if 'email' in ser.validated_data:
            new_email = ser.validated_data['email'].lower()
            if User.objects.filter(email=new_email).exclude(pk=request.user.pk).exists():
                return Response({'email': 'This email is already in use.'}, status=status.HTTP_400_BAD_REQUEST)
            request.user.email = new_email
            update_fields.append('email')
        if update_fields:
            request.user.save(update_fields=update_fields)
        return Response(UserSerializer(request.user).data)
    return Response(UserSerializer(request.user).data)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def password_change(request):
    ser = PasswordChangeSerializer(data=request.data)
    if not ser.is_valid():
        return Response(ser.errors, status=status.HTTP_400_BAD_REQUEST)
    if not request.user.check_password(ser.validated_data['current_password']):
        return Response({'detail': 'Current password is incorrect.'}, status=status.HTTP_400_BAD_REQUEST)
    request.user.set_password(ser.validated_data['new_password'])
    request.user.save()
    Token.objects.filter(user=request.user).delete()
    token = Token.objects.create(user=request.user)
    return Response({'token': token.key})


@api_view(['POST'])
@permission_classes([AllowAny])
def password_reset_request(request):
    serializer = PasswordResetRequestSerializer(data=request.data)
    if not serializer.is_valid():
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    email = serializer.validated_data['email'].lower()
    frontend_base = request.data.get('frontend_base', 'http://localhost:5173')
    user = User.objects.filter(email=email).first()

    if user:
        token = PasswordResetToken.objects.create(user=user)
        reset_url = f'{frontend_base}/reset-password/{token.token}'
        try:
            send_password_reset_email(to_email=user.email, user_name=user.name, reset_url=reset_url)
        except Exception:
            pass

    return Response({'detail': 'If an account with that email exists, a reset link has been sent.'})


@api_view(['POST'])
@permission_classes([AllowAny])
def password_reset_confirm(request):
    serializer = PasswordResetConfirmSerializer(data=request.data)
    if not serializer.is_valid():
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    token_str = serializer.validated_data['token']
    new_password = serializer.validated_data['password']

    token = get_object_or_404(PasswordResetToken, token=token_str)
    if not token.is_valid:
        return Response({'detail': 'This reset link has expired or already been used.'}, status=status.HTTP_400_BAD_REQUEST)

    user = token.user
    user.set_password(new_password)
    user.save()

    from django.utils import timezone as tz
    token.used_at = tz.now()
    token.save(update_fields=['used_at'])

    return Response({'detail': 'Password reset successfully. You can now log in.'})


# ---------------------------------------------------------------------------
# Profile
# ---------------------------------------------------------------------------

@api_view(['GET', 'PUT', 'PATCH'])
@permission_classes([IsAuthenticated])
def profile(request):
    prof, _ = UserProfile.objects.get_or_create(user=request.user)

    if request.method == 'GET':
        return Response(UserProfileSerializer(prof).data)

    partial = request.method == 'PATCH'
    ser = UserProfileSerializer(prof, data=request.data, partial=partial)
    if not ser.is_valid():
        return Response(ser.errors, status=status.HTTP_400_BAD_REQUEST)
    ser.save()

    # Sending a unit IS confirming it. The field records the difference
    # between a unit someone chose and the model default nobody saw, which
    # is the difference between 80 kg and "176.4 lb" appearing on a profile
    # with no explanation. Stamped here rather than in the serializer so a
    # read never writes.
    if 'preferred_unit' in request.data and prof.unit_confirmed_at is None:
        prof.unit_confirmed_at = timezone.now()
        prof.save(update_fields=['unit_confirmed_at'])
        return Response(UserProfileSerializer(prof).data)
    return Response(ser.data)


# ---------------------------------------------------------------------------
# Chat
# ---------------------------------------------------------------------------

def _wire_group_numbers(exercises):
    """
    Map each composite id to a small integer, for the AI wire format.

    Storage is a `Composite` container; the model is taught a flat
    `superset_group` integer, because that is what it handles reliably -- see
    _composite_for. This is the outbound half of that translation.

    Numbering is per day and follows `order`, so the integers read 1, 2 in the
    sequence the user sees rather than in container-creation order.
    """
    numbers = {}
    for exercise in exercises:
        composite_id = getattr(exercise, 'composite_id', None)
        if composite_id and composite_id not in numbers:
            numbers[composite_id] = len(numbers) + 1
    return numbers


#: "week 3", "in week 12". Bounded to two digits so a rep scheme ("week of
#: 8-12") or a year cannot be read as a week number.
_WEEK_MENTION = re.compile(r'\bweeks?\s*(\d{1,2})\b', re.I)


def agent_week_context(user, plan_id, message, day_id=None):
    """
    The one week the turn is about, inlined for the agent.

    Measured on staging: a turn took 31.9s, of which 30.7s was before the
    first character appeared, across three tool rounds -- two of them
    `list_workout_plans`, asking for the plan the user was already looking
    at. Text only streams in the final round, so every lookup round is dead
    air. Handing the model the week up front removes the reason to ask.

    This is NOT the whole-plan blob `_build_system_prompt` builds. That one
    inlines all eight weeks (~32,000 tokens) and instructs the model to echo
    the complete plan back, which is both the cost and the original data-loss
    bug: anything the model failed to re-emit was deleted. The agent edits
    through `propose_plan_change`, naming only what changes, so it needs the
    week in front of it and nothing else.

    The phase map travels with the week regardless. Without it a week-local
    edit cannot tell accumulation from a deload, and will add volume to the
    week that exists to remove it.

    Returns '' when there is no plan to speak for, so the caller falls back.
    """
    from .models import WorkoutDay, WorkoutPlan
    from .plan_changes import snapshot_plan

    plan = WorkoutPlan.objects.filter(pk=plan_id, user=user).first() if plan_id else None
    if plan is None:
        return ''

    # An explicit "week 3" in the request wins over wherever the user has
    # reached, because asking about a week is not the same as being in it.
    week = plan.current_week or 1
    match = _WEEK_MENTION.search(message or '')
    if match:
        asked = int(match.group(1))
        if 1 <= asked <= (plan.duration_weeks or asked):
            week = asked

    try:
        snapshot = snapshot_plan(plan, week_numbers=[week])
    except Exception:                                   # noqa: BLE001
        logger.exception('agent week context failed for plan %s', plan.id)
        return ''

    days = snapshot.get('weeks', {}).get(str(week), [])
    if not days:
        return ''

    payload = {
        'plan_id': str(plan.id),
        'title': plan.title,
        'week_number': week,
        'weeks_total': plan.duration_weeks,
        'program_outline': plan.program_outline or [],
        'days': days,
    }

    focus = ''
    if day_id:
        day = WorkoutDay.objects.filter(pk=day_id, plan=plan).first()
        if day is not None:
            focus = (f'\n\nThe user is looking at Day {day.day_number}: '
                     f'{day.name}. Changes they describe without naming a day '
                     'belong to this one.')

    return (
        '\n\nTHE WEEK THIS CONVERSATION IS ABOUT (already loaded for you):\n'
        f'```json\n{json.dumps(payload, indent=2, default=str)}\n```\n'
        'This is week '
        f'{week} of {plan.duration_weeks}. You do NOT need to call '
        '`list_workout_plans` or `get_plan_week` to see it -- it is above, '
        'and calling them for this week wastes a round the user spends '
        'waiting. Call `get_plan_week` only for a DIFFERENT week.\n'
        'To change this plan, call `propose_plan_change` with plan_id '
        f'"{plan.id}", naming only what changes. Never restate the week.'
        + focus
    )


def _build_system_prompt(user, plan_id=None, plan_context=None, day_id=None, diet_plan_id=None, meal_id=None) -> str:
    preferred_unit = 'lb'
    try:
        p = user.profile
        preferred_unit = getattr(p, 'preferred_unit', 'lb') or 'lb'
        body_weight = None
        if p.weight_kg:
            if preferred_unit == 'lb':
                body_weight = f'{round(p.weight_kg * 2.20462, 1)} lb'
            else:
                body_weight = f'{p.weight_kg} kg'
        profile_lines = [
            f'- Name: {user.name}',
            f'- Height: {p.height_cm}cm' if p.height_cm else None,
            f'- Body weight: {body_weight}' if body_weight else None,
            f'- Age: {p.age}' if p.age else None,
            f'- Gender: {p.gender}' if p.gender else None,
            f'- Fitness goal: {p.fitness_goal}' if p.fitness_goal else None,
            f'- Experience level: {p.experience_level}' if p.experience_level else None,
            f'- Dietary preference: {p.dietary_preference}' if p.dietary_preference else None,
            f'- Activity level: {p.activity_level}' if p.activity_level else None,
            f'- Preferred weight unit: {preferred_unit}',
        ]
        profile_text = '\n'.join(line for line in profile_lines if line)
    except Exception:
        profile_text = f'- Name: {user.name}'

    plan_schema = (
        '{\n'
        '  "title": "string",\n'
        '  "description": "string",\n'
        '  "duration_weeks": number,\n'
        '  "weeks": [\n'
        '    [\n'
        '      {\n'
        '        "day_number": number,\n'
        '        "name": "string",\n'
        '        "focus": "string",\n'
        '        "is_rest_day": boolean,\n'
        '        "exercises": [\n'
        '          {"name": "string", "sets": number, "reps": "string", "rest_seconds": number, "notes": "string"}\n'
        '        ]\n'
        '      }\n'
        '    ]\n'
        '    // one sub-array per week — must equal duration_weeks total\n'
        '  ]\n'
        '}'
    )

    # Personal notes (injuries, preferences)
    notes_text = ''
    try:
        if user.profile.personal_notes:
            notes_text = f'\nPersonal notes / injuries / preferences:\n{user.profile.personal_notes}'
    except Exception:
        pass

    # Today's meal log summary
    meal_text = ''
    try:
        today = user_today(user)
        todays_logs = MealLog.objects.filter(user=user, date=today)
        if todays_logs.exists():
            total_cal = sum(m.calories for m in todays_logs)
            total_p = sum(m.protein_g for m in todays_logs)
            total_c = sum(m.carbs_g for m in todays_logs)
            total_f = sum(m.fat_g for m in todays_logs)
            meal_names = ', '.join(m.food_name for m in todays_logs[:5])
            meal_text = (
                f"\nToday's nutrition log: {total_cal} kcal eaten "
                f"({total_p:.0f}g protein, {total_c:.0f}g carbs, {total_f:.0f}g fat). "
                f"Foods: {meal_names}."
            )
    except Exception:
        pass

    # Health data context — last 7 days
    health_text = ''
    try:
        health_rows = HealthDailySummary.objects.filter(user=user).order_by('-date')[:7]
        if health_rows:
            health_lines = []
            for row in health_rows:
                parts = [f"  {row.date}:"]
                if row.steps is not None:
                    parts.append(f"steps={row.steps}")
                if row.active_calories is not None:
                    parts.append(f"active_cal={row.active_calories:.0f}kcal")
                if row.resting_heart_rate is not None:
                    parts.append(f"rhr={row.resting_heart_rate:.0f}bpm")
                health_lines.append(" ".join(parts))
            health_text = "\nRecent health data (last 7 days):\n" + "\n".join(health_lines) + "\n"
    except Exception:
        pass

    # Recent weight history — last 3 completed sessions
    weight_history_text = ''
    try:
        from .models import WorkoutSession, SetLog as _SetLog
        recent_sessions = (
            WorkoutSession.objects
            .filter(user=user, is_completed=True)
            .prefetch_related('set_logs')
            .order_by('-completed_at')[:3]
        )
        session_lines = []
        for ws in recent_sessions:
            date_str = ws.completed_at.strftime('%b %d') if ws.completed_at else 'unknown date'
            sets_by_exercise: dict = {}
            for sl in ws.set_logs.filter(is_completed=True, weight_kg__isnull=False):
                name = sl.exercise_name
                w_kg = sl.weight_kg
                if preferred_unit == 'lb':
                    w_display = f'{round(w_kg * 2.20462, 1)} lb'
                else:
                    w_display = f'{w_kg} kg'
                reps = f'×{sl.reps_completed}' if sl.reps_completed else ''
                sets_by_exercise.setdefault(name, []).append(f'{w_display}{reps}')
            if sets_by_exercise:
                exercises_str = '; '.join(f'{ex}: {", ".join(sets)}' for ex, sets in sets_by_exercise.items())
                session_lines.append(f'  {date_str}: {exercises_str}')
        if session_lines:
            weight_history_text = '\n\nRecent workout weight history (use this to suggest appropriate weights and track progression):\n' + '\n'.join(session_lines)
    except Exception:
        pass

    # Current workout plan context (when chatting from the plan detail or preview page)
    plan_text = ''
    if plan_id:
        try:
            import json as _json2
            from .models import WorkoutPlan
            plan_obj = WorkoutPlan.objects.prefetch_related('days__exercises').get(pk=plan_id, user=user)
            weeks_map: dict = {}
            for day in plan_obj.days.order_by('week_number', 'order').prefetch_related('exercises'):
                wk = day.week_number or 1
                if wk not in weeks_map:
                    weeks_map[wk] = []
                day_groups = _wire_group_numbers(day.exercises.all())
                weeks_map[wk].append({
                    'day_number': day.day_number,
                    'name': day.name,
                    'focus': day.focus or '',
                    'is_rest_day': day.is_rest_day,
                    # measurement_type and superset_group are included
                    # DELIBERATELY, and their absence was a live data-loss bug:
                    # chat outputs the COMPLETE plan back, so any field missing
                    # here was silently dropped on every edit. Supersets came
                    # back ungrouped and timed exercises came back as lifts.
                    #
                    # Groups are rendered as the flat integer the model is
                    # taught, not as the stored container -- see
                    # _composite_for on why the wire format stays flat.
                    'exercises': [
                        {'name': ex.name, 'sets': ex.sets, 'reps': ex.reps,
                         'rest_seconds': ex.rest_seconds, 'notes': ex.notes or '',
                         'measurement_type': ex.measurement_type,
                         **({'superset_group': day_groups[ex.composite_id]}
                            if ex.composite_id else {})}
                        for ex in day.exercises.all()
                    ],
                })
            weeks_list = [weeks_map[wk] for wk in sorted(weeks_map.keys())]
            plan_json = _json2.dumps({
                'title': plan_obj.title,
                'description': plan_obj.description or '',
                'duration_weeks': plan_obj.duration_weeks,
                'weeks': weeks_list,
            }, indent=2)
            day_focus_text = ''
            if day_id:
                try:
                    from .models import WorkoutDay
                    day_obj = WorkoutDay.objects.prefetch_related('exercises').get(pk=day_id, plan=plan_obj)
                    focus_groups = _wire_group_numbers(
                        day_obj.exercises.order_by('order'))
                    day_exercises = [
                        f'  - {ex.name}: {ex.sets} sets × {ex.reps}'
                        + (f', {ex.rest_seconds}s rest' if ex.rest_seconds else '')
                        # The day listing is what the model edits from when the
                        # user clicks Edit on one day, so an existing group has
                        # to be visible HERE too, not only in the JSON above.
                        + (f' [superset_group {focus_groups[ex.composite_id]}]'
                           if ex.composite_id else '')
                        + (f' | {ex.notes}' if ex.notes else '')
                        for ex in day_obj.exercises.order_by('order')
                    ]
                    day_focus_text = (
                        f'\n\nThe user clicked "Edit" on Day {day_obj.day_number}: {day_obj.name}'
                        + (f' ({day_obj.focus})' if day_obj.focus else '')
                        + '.\nCurrent exercises for this day:\n'
                        + '\n'.join(day_exercises)
                        + '\n\nFocus your suggestions on this specific day. '
                        'When outputting an updated plan, include ALL days in the workout-plan block but only modify this day unless the user asks otherwise.'
                    )
                except Exception:
                    pass
            plan_text = (
                f'\n\nCURRENT WORKOUT PLAN (the user is viewing this plan and may ask you to modify it):\n'
                f'```json\n{plan_json}\n```\n'
                'When the user asks to modify, adjust, swap exercises, or update this plan, '
                'output the COMPLETE updated plan as a "workout-plan" code block using the weeks[][] format. '
                'Include ALL weeks in the output — never omit weeks or collapse to a single week. '
                'If the user asks to change duration_weeks, adjust the number of sub-arrays in weeks accordingly. '
                'Preserve existing week structure unless the user explicitly asks to change it. '
                'Every exercise above carries "measurement_type", and some carry '
                '"superset_group". PRESERVE BOTH VERBATIM on exercises you are not '
                'changing — dropping them silently reclassifies timed work as lifts '
                'and ungroups supersets.\n\n'
                + SUPERSET_PROMPT_RULES
                + f'{day_focus_text}'
            )
        except Exception:
            pass
    elif plan_context:
        plan_text = (
            f'\n\nCURRENT WORKOUT PLAN PREVIEW (not yet saved — the user is reviewing this generated plan):\n'
            f'```json\n{plan_context}\n```\n'
            'The user wants to refine this plan before saving it. '
            'When they describe changes, output the COMPLETE updated plan as a "workout-plan" code block using the weeks[][] format. '
            'Include ALL weeks in the output — never collapse to a single week. '
            'If the user asks to change duration_weeks, update the number of sub-arrays accordingly. '
            'Preserve each exercise\'s "measurement_type" and "superset_group" verbatim '
            'unless you are deliberately changing that exercise.\n\n'
            + SUPERSET_PROMPT_RULES
        )

    # Diet plan context (when chatting from a diet plan detail page)
    diet_plan_text = ''
    if diet_plan_id:
        try:
            import json as _json3
            from .models import DietPlan as _DietPlan
            diet_obj = _DietPlan.objects.prefetch_related('meals').get(pk=diet_plan_id, user=user)
            meals_data = [
                {
                    'day_number': m.day_number,
                    'meal_type': m.meal_type,
                    'name': m.name,
                    'calories': m.calories,
                    'protein_g': m.protein_g,
                    'carbs_g': m.carbs_g,
                    'fat_g': m.fat_g,
                    'description': m.description or '',
                }
                for m in diet_obj.meals.order_by('day_number', 'order')
            ]
            diet_json = _json3.dumps({
                'title': diet_obj.title,
                'description': diet_obj.description or '',
                'target_calories': diet_obj.target_calories,
                'protein_g': diet_obj.protein_g,
                'carbs_g': diet_obj.carbs_g,
                'fat_g': diet_obj.fat_g,
                'meals': meals_data,
            }, indent=2)
            diet_schema = (
                '{\n'
                '  "title": "string",\n'
                '  "description": "string",\n'
                '  "target_calories": number,\n'
                '  "protein_g": number,\n'
                '  "carbs_g": number,\n'
                '  "fat_g": number,\n'
                '  "meals": [\n'
                '    {\n'
                '      "day_number": number,\n'
                '      "meal_type": "breakfast|lunch|dinner|snack",\n'
                '      "name": "string",\n'
                '      "description": "string",\n'
                '      "calories": number,\n'
                '      "protein_g": number,\n'
                '      "carbs_g": number,\n'
                '      "fat_g": number\n'
                '    }\n'
                '  ]\n'
                '}'
            )
            diet_plan_text = (
                f'\n\nCURRENT DIET PLAN (the user is viewing this plan and may ask you to modify it):\n'
                f'```json\n{diet_json}\n```\n'
                'When the user asks to modify, adjust meals, change macros, or update this plan, '
                'output the COMPLETE updated plan as a fenced code block with the language identifier "diet-plan" '
                'followed by valid JSON matching this schema:\n'
                f'```diet-plan\n{diet_schema}\n```\n'
                'Include ALL days and ALL meals. Do not truncate the JSON.'
            )
        except Exception:
            pass

    meal_context_text = ''
    if meal_id and diet_plan_id:
        try:
            meal_obj = Meal.objects.get(pk=meal_id)
            meal_context_text = (
                f'\n\nYOU ARE EDITING A SPECIFIC MEAL: "{meal_obj.name}" '
                f'(Day {meal_obj.day_number}, {meal_obj.meal_type}). '
                f'Current macros: {meal_obj.calories} kcal, {meal_obj.protein_g}g protein, '
                f'{meal_obj.carbs_g}g carbs, {meal_obj.fat_g}g fat. '
                f'Description: {meal_obj.description or "none"}. '
                'Only change this meal. Keep all other meals in the plan identical. '
                'Output the COMPLETE updated diet plan as a diet-plan block.'
            )
        except Exception:
            pass

    return (
        'You are a certified AI personal trainer and fitness coach. '
        'Respond conversationally, helpfully, and concisely. '
        'Use markdown for formatting when helpful (e.g. bullet lists for exercises). '
        'Always recommend consulting a doctor for medical concerns.\n\n'
        f'Always express weights in {preferred_unit}. '
        'When suggesting weights for exercises, put the recommendation in the exercise "notes" field only '
        f'(e.g. "Start at 135 lb. Add 5 lb when all sets are clean."). '
        'The "reps" field should be a rep range or scheme like "8-15", "8-25", "AMRAP", "30 sec" — never include weight in reps.\n\n'
        'WORKOUT PLAN CREATION: When the user asks you to create, generate, or build a workout plan, '
        'respond with a brief intro sentence, then output the complete plan as a fenced code block '
        'with the language identifier "workout-plan" followed by valid JSON matching this schema:\n'
        f'```workout-plan\n{plan_schema}\n```\n'
        'Always include all days (including rest days). Do not truncate the JSON.\n\n'
        f'User profile:\n{profile_text}'
        f'{notes_text}'
        f'{meal_text}'
        f'{health_text}'
        f'{weight_history_text}'
        f'{plan_text}'
        f'{diet_plan_text}'
        f'{meal_context_text}'
    )


@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
def chat_sessions(request):
    """
    List or start conversations.

    GET with no context lists the MAIN-page chats, as it always has.
    Threads opened from inside the app are deliberately not in that list:
    one row per day, meal and workout you ever asked about would bury the
    handful of conversations the AI page is for. They are reached by
    opening the thing they belong to.

    GET with `context_type` and `context_id` lists that thing's threads,
    newest first -- which is how the drawer finds the conversation you had
    here last time instead of starting another one.
    """
    context_type = (request.data.get('context_type')
                    if request.method == 'POST'
                    else request.GET.get('context_type')) or ''
    context_id = (request.data.get('context_id')
                  if request.method == 'POST'
                  else request.GET.get('context_id')) or ''
    context_type = str(context_type)[:32]
    context_id = str(context_id)[:64]

    valid_contexts = {c for c, _label in ChatSession.CONTEXT_CHOICES}
    if context_type and context_type not in valid_contexts:
        return Response({'detail': 'unknown context_type'},
                        status=status.HTTP_400_BAD_REQUEST)
    # Half a context is not a context. Keying a thread on a type with no id
    # would collide every plan's thread into one.
    if bool(context_type) != bool(context_id):
        return Response(
            {'detail': 'context_type and context_id go together'},
            status=status.HTTP_400_BAD_REQUEST)

    if request.method == 'GET':
        if context_type:
            sessions = ChatSession.objects.filter(
                user=request.user,
                context_type=context_type, context_id=context_id)
        else:
            sessions = ChatSession.objects.filter(
                user=request.user, source=ChatSession.SOURCE_MAIN)
        return Response(ChatSessionSerializer(sessions, many=True).data)

    source = request.data.get('source', ChatSession.SOURCE_MAIN)
    session = ChatSession.objects.create(
        user=request.user, source=source,
        context_type=context_type, context_id=context_id)
    return Response(ChatSessionSerializer(session).data, status=status.HTTP_201_CREATED)


@api_view(['GET', 'PATCH', 'DELETE'])
@permission_classes([IsAuthenticated])
def chat_session_detail(request, session_id):
    session = get_object_or_404(ChatSession, pk=session_id, user=request.user)

    if request.method == 'GET':
        return Response(ChatSessionDetailSerializer(session).data)

    if request.method == 'PATCH':
        title = request.data.get('title', '').strip()
        if title:
            session.title = title[:100]
            session.save(update_fields=['title'])
        return Response(ChatSessionSerializer(session).data)

    session.delete()
    return Response(status=status.HTTP_204_NO_CONTENT)


def _uuid_or_none(value):
    """
    A usable UUID, or None for anything else.

    Context ids arrive in the request body and go straight into `filter(pk=)`,
    where a non-UUID string raises ValidationError rather than matching
    nothing. Absent and unusable deserve the same treatment here: answer the
    turn without that context instead of 500ing on it.
    """
    if not value:
        return None
    try:
        return str(uuid.UUID(str(value)))
    except (ValueError, AttributeError, TypeError):
        return None


@permission_classes([IsAuthenticated])
def chat_message_stream(request, session_id):
    if request.method != 'POST':
        from django.http import HttpResponseNotAllowed
        return HttpResponseNotAllowed(['POST'])

    from rest_framework.authentication import TokenAuthentication
    from rest_framework.exceptions import AuthenticationFailed

    auth = TokenAuthentication()
    try:
        user_auth_tuple = auth.authenticate(request)
    except AuthenticationFailed:
        from django.http import HttpResponse
        return HttpResponse(status=401)

    if user_auth_tuple is None:
        from django.http import HttpResponse
        return HttpResponse(status=401)

    user, _ = user_auth_tuple

    import json as _json
    try:
        body = _json.loads(request.body)
    except _json.JSONDecodeError:
        from django.http import HttpResponse
        return HttpResponse(status=400)

    content = body.get('content', '').strip()
    if not content:
        from django.http import HttpResponse
        return HttpResponse(status=400)

    # Coerce the ids, because a malformed one used to 500 AFTER the user's
    # message was saved: `agent_week_context` passes plan_id straight into a
    # `filter(pk=...)` and a non-UUID string raises ValidationError there,
    # where its siblings in `_build_system_prompt` are wrapped. The response
    # had not started yet, so the client got an HTML 500 where it expected
    # text/event-stream, and the session showed a question with no reply.
    # An unusable id is treated as absent -- the turn still answers, just
    # without that context.
    plan_id = _uuid_or_none(body.get('plan_id'))
    plan_context = body.get('plan_context')  # raw plan JSON for unsaved previews
    day_id = _uuid_or_none(body.get('day_id'))
    diet_plan_id = _uuid_or_none(body.get('diet_plan_id'))
    meal_id = _uuid_or_none(body.get('meal_id'))

    try:
        session = ChatSession.objects.get(pk=session_id, user=user)
    except ChatSession.DoesNotExist:
        from django.http import HttpResponse
        return HttpResponse(status=404)

    ChatMessage.objects.create(session=session, role='user', content=content)

    history = [
        {'role': msg.role if msg.role == 'user' else 'model', 'parts': [{'text': msg.content}]}
        for msg in reversed(list(session.messages.order_by('-created_at')[:20]))
    ]

    # AGENT_CHAT_ENABLED routes workout turns through the tool-calling loop.
    #
    # ON by default, with the flag kept as an off switch. It shipped off so
    # the rollout was reversible without a deploy, but off is the path that
    # asks the model for all 56 days of an 8-week plan and offers no draft to
    # confirm: minutes of silence, and an edit that lands unreviewed. Leaving
    # the fix behind a variable someone has to remember to set in a dashboard
    # means a deploy that looks successful and changes nothing.
    #
    # Set AGENT_CHAT_ENABLED=0 to fall back.
    use_agent = os.getenv('AGENT_CHAT_ENABLED', '1').lower() in ('1', 'true', 'yes')
    domain = agent_router.classify(content)
    run_state = agent_loop.AgentRun()

    # The agent gets ONE week inlined; the Gemini path still gets the
    # whole-plan blob it has always been given, because it has no tools and
    # answers from the prompt alone. Passing plan_id=None here is what keeps
    # the eight-week blob (and its "echo the complete plan back" instruction)
    # out of the agent's context -- the two cannot both be present without
    # telling the model to do the thing the tools exist to replace.
    agent_turn = use_agent and domain == agent_router.WORKOUT
    week_context = (
        agent_week_context(user, plan_id, content, day_id=day_id)
        if agent_turn else '')
    system_prompt = _build_system_prompt(
        user,
        plan_id=None if week_context else plan_id,
        plan_context=None if week_context else plan_context,
        day_id=None if week_context else day_id,
        diet_plan_id=diet_plan_id, meal_id=meal_id,
    ) + week_context

    def _chunks():
        """
        Text for this turn, from whichever engine is in play.

        Both paths are generators yielding plain text, so the SSE framing
        below is identical either way -- which is what the pinned contract
        tests in test_chat_stream.py are checking.
        """
        if agent_turn:
            return agent_loop.run(
                user=user, system_prompt=system_prompt, history=history,
                domain=domain, run_state=run_state, session=session)
        return stream_gemini_chat(system_prompt=system_prompt, history=history)

    def event_stream():
        """
        One turn, and ALWAYS exactly one terminal frame.

        Every way out of here used to be able to end in silence. The catch
        was `(GeminiError, ClaudeError)` only, so any other exception escaped
        mid-iteration with the headers already sent: the client got a
        truncated body, no frame at all, and sat there until its own 90s idle
        timeout. The save lived in `finally`, so a dropped database
        connection -- entirely ordinary after a 60s model call -- REPLACED
        whatever frame was about to be sent and lost the reply with it. And
        the `done` frame was gated on `assistant_msg`, which only exists when
        the model produced text, so a final round that was all tool calls
        ended the stream with nothing.

        A draft is the expensive thing to lose: `propose_plan_change` has
        already committed a PlanChange row by the time any of this runs, so a
        turn that dies silently leaves the server holding a change the user
        was never offered. That is the "no update plan button" report, twice.
        So the draft rides on the terminal frame whichever one it is.
        """
        full_response = ''
        assistant_msg = None
        failure = None
        try:
            for chunk in _chunks():
                # A dict is a progress frame, not an answer. It gets its own
                # frame and is deliberately NOT accumulated: the saved reply
                # is what the AI said, not a transcript of it working.
                if isinstance(chunk, dict):
                    yield f'data: {_json.dumps(chunk)}\n\n'
                    continue
                full_response += chunk
                yield f'data: {_json.dumps({"chunk": chunk})}\n\n'
        # ClaudeError and GeminiError are failures the user can be told
        # about. They were told, but nobody else was: this path did not log,
        # so Sentry saw nothing and the only record of a model outage was the
        # user reporting it.
        except (GeminiError, ClaudeError) as e:
            logger.error('chat turn failed for session %s: %s', session.id, e)
            failure = str(e)
        except Exception:
            # A bug, not a model failure, so it is not dressed up as one --
            # but the user still gets a frame instead of a hung screen.
            logger.exception('chat turn crashed for session %s', session.id)
            failure = ('Something went wrong on our side partway through '
                       'this reply.')

        # Saving sits OUTSIDE the try above so that a failure here cannot
        # swallow a failure there, and outside `finally` so it cannot replace
        # the frame at all.
        if full_response:
            try:
                assistant_msg = ChatMessage.objects.create(
                    session=session, role='assistant', content=full_response
                )
                session.title = _auto_title(session, content)
                session.save(update_fields=['title', 'updated_at'])
            except Exception:
                logger.exception('chat reply could not be saved for session %s',
                                 session.id)
                failure = failure or ('The reply arrived but could not be '
                                      'saved. Copy anything you need from it '
                                      'before leaving this page.')
        elif failure is None:
            # Nothing said and nothing wrong is still not a usable turn.
            # Silence here used to mean no frame at all.
            failure = 'The coach finished without writing a reply.'

        terminal = {
            # Additive only. The frontend reads `done`/`error` and
            # `message_id` and ignores the rest until it is taught otherwise.
            'tool_calls': run_state.tool_calls,
            # Lifted out of the tool result so the client renders a confirm
            # card from the EXACT draft, not from a paraphrase of it in the
            # reply text.
            'proposed_change': run_state.proposed_change,
            'applied_change': None,
            'verification_diff': None,
            'needs_confirmation': bool(run_state.proposed_change),
            # Both were set and never read. `stopped_early` means the loop
            # hit its round ceiling, so the only signal was an apology
            # appended to whatever half-answer had already streamed;
            # `truncated` means the model ran out of tokens mid-sentence
            # and nothing said so at all.
            'stopped_early': bool(getattr(run_state, 'stopped_early', False)),
            'truncated': bool(getattr(run_state, 'truncated', False)),
        }
        # `error` and `done` stay mutually exclusive: a client that sees both
        # would have to guess which won, and the pinned contract test says a
        # done frame never follows an error.
        if failure is not None:
            terminal['error'] = failure
        else:
            terminal['done'] = True
        if assistant_msg is not None:
            terminal['message_id'] = str(assistant_msg.id)
        yield f'data: {_json.dumps(terminal)}\n\n'

    response = StreamingHttpResponse(event_stream(), content_type='text/event-stream')
    response['X-Accel-Buffering'] = 'no'
    response['Cache-Control'] = 'no-cache'
    return response


def _auto_title(session: ChatSession, first_user_message: str) -> str:
    if session.title != 'New Chat':
        return session.title
    words = first_user_message.split()
    title = ' '.join(words[:6])
    return (title[:97] + '...') if len(title) > 97 else title or 'New Chat'


# ---------------------------------------------------------------------------
# Workout Planner
# ---------------------------------------------------------------------------

# Shared by whole-plan generation, single-week generation AND the chat plan
# editor. Module level because it used to live only inside
# _workout_system_prompt, which chat does not use -- so when a user asked chat
# for a superset, the model had never been told the field existed and merged two
# exercises into one name with reps "12 + 10" instead. That is the defect this
# constant exists to prevent recurring: one copy, three call sites.
SUPERSET_PROMPT_RULES = (
    'SUPERSETS (optional, and only where they earn their place):\n'
    'A superset is two exercises done back to back. Mark them with the same\n'
    '"superset_group" integer on both; omit the field entirely otherwise.\n'
    'NEVER merge two exercises into one entry. "Bench Press + Push-ups" as a\n'
    'single name, or reps written as "12 + 10", is always wrong: there is then\n'
    'only one set of inputs, so the second exercise cannot be logged at all.\n'
    'Two entries sharing a superset_group is the ONLY correct form.\n'
    'Rules, all enforced server-side -- a group that breaks one is silently\n'
    'ungrouped, so there is no point guessing:\n'
    '  - at most 2 groups per day, and most days should have none\n'
    '  - never the day\'s first working exercise: that is the primary lift\n'
    '    and is done fresh and heavy\n'
    '  - both members need the SAME number of sets (it is N rounds of both)\n'
    '  - pair ANTAGONISTS (push with pull: bench press + row, curl with\n'
    '    triceps extension, leg extension + leg curl) or a lift with\n'
    '    non-competing core work. The resting muscle recovers while the\n'
    '    other works, so nothing is compromised and the session is shorter.\n'
    '  - NEVER two exercises that train the same muscle as compounds\n'
    '    (bench press + push-ups is wrong -- both push, both chest, each\n'
    '    ruins the other), and never two heavy compounds back to back\n'
    '  - never two timed holds (plank + side plank saves no time)\n'
    'Favour them on fat-loss and metabolic blocks where density is the\n'
    'point. On strength blocks, leave the main work unpaired.\n\n'
)


def _client_context_lines(profile, plan=None, preferred_unit='lb',
                          extra_notes=''):
    """
    Who the model is programming for. Shared by week 1 and week N.

    Why this is one function: `_week_generate_prompt` took `profile` as an
    argument and never read it -- the word appeared exactly once in the whole
    function, in the signature. So for an 8-week plan, weeks 2-8 were written
    with no age, sex, bodyweight, height, experience level, goals, and no
    INJURIES. A stated back problem constrained week 1 and then silently
    vanished for seven eighths of the program.

    One builder means the two prompts cannot drift, and a drifted copy is
    exactly how that happened.

    Demographics are emitted PER FIELD. The previous week-1 line was

        f'Client: {age}yo {gender}, {weight}, {height}cm'
            if all([age, gender, weight, height]) else ''

    so a single missing field deleted all four and the model was told nothing
    at all. Nothing requires those fields at signup, so that was reachable for
    any user with a gap.

    Injuries are folded in from `personal_notes` under the hard-constraint
    heading rather than a soft "Personal notes:" line. That field is documented
    on the model as holding "injuries, preferences, AI-remembered context", so
    constraint framing is what it deserves -- and it is the only injury source
    week N has, since there is no request-time notes field there.
    """
    lines = []

    # Formatting is preserved verbatim from the original week-1 line, so a
    # COMPLETE profile produces byte-identical output to before. Only the
    # all-or-nothing behaviour changes.
    age = getattr(profile, 'age', None) if profile else None
    gender = getattr(profile, 'gender', None) if profile else None
    weight_kg = getattr(profile, 'weight_kg', None) if profile else None
    height = getattr(profile, 'height_cm', None) if profile else None

    # age and gender read as one phrase ("29yo female"), the rest are
    # comma-separated -- matching the line this replaced.
    who = ' '.join(filter(None, [
        '%syo' % age if age else '',
        str(gender) if gender else '',
    ]))
    if weight_kg:
        weight_display = ('%slb' % round(weight_kg * 2.20462, 1)
                          if preferred_unit == 'lb' else '%skg' % weight_kg)
    else:
        weight_display = ''

    bits = [b for b in (who, weight_display,
                        '%scm' % height if height else '') if b]
    if bits:
        lines.append('Client: %s' % ', '.join(bits))

    # Collected at signup and previously reaching NO workout prompt at all.
    # It bears on recovery and how much volume the client can absorb.
    activity = getattr(profile, 'activity_level', None) if profile else None
    if activity:
        lines.append('Activity level outside training: %s'
                     % str(activity).replace('_', ' '))

    if plan is not None:
        if getattr(plan, 'specific_goal', ''):
            lines.append('Stated goals: %s' % plan.specific_goal)
        target = getattr(plan, 'program_target', None)
        if isinstance(target, dict) and target.get('label'):
            lines.append(
                'Program target: %s = %s (current: %s)'
                % (target.get('label'), target.get('recommended_value', '?'),
                   target.get('current_value', 'unknown')))

    notes = ' '.join(filter(None, [
        (getattr(profile, 'personal_notes', '') or '').strip() if profile else '',
        (extra_notes or '').strip(),
    ])).strip()
    lines.append(
        'INJURIES & LIMITATIONS (HARD CONSTRAINTS — apply every session, '
        'no exceptions):\n%s' % notes
        if notes else 'INJURIES & LIMITATIONS: None stated')

    return lines


def _contraindicated_identities(user):
    """
    Movement identities this client must not be offered, or an empty set.

    Reads the same `ExerciseLibraryEntry` rows the template filter reads, so
    "do not offer me this" means the same thing whether the plan comes from a
    template or from the model. Returns identities rather than spellings:
    the catalogue prints canonical names and the library stores its own.
    """
    if user is None:
        return frozenset()
    from .plan_templates import _contraindicated_keys

    return frozenset(exercise_names.key(k)
                     for k in _contraindicated_keys(user) if k)


def _workout_system_prompt(preferred_unit: str = 'lb',
                           equipment: str = '', user=None) -> str:
    """
    The coaching doctrine, shared by whole-plan and single-week generation.

    Extracted so a week generated later carries the SAME rules as week 1 --
    measurement types, the conventional rep brackets, the injury protocol and
    the ban on weights in notes. Two copies would drift, and the drift would
    show up as weeks 2+ quietly violating gates week 1 passes.

    `equipment` narrows the exercise catalogue below. It is the free text from
    the generation form, and a gym with everything -- the common case -- leaves
    the catalogue whole.
    """
    return (

        f'You are a certified personal trainer, strength and conditioning coach, and sports scientist '
        f'with 15+ years of experience. Design evidence-based programs for clients of all levels. '
        f'Return valid JSON only — no markdown, no explanation outside the JSON object. '
        f'Express all weights in {preferred_unit}.\n\n'

        'YOUR DESIGN PRINCIPLES:\n'
        '- Read every detail of the client profile before designing anything\n'
        '- Apply periodization based on goal + experience — never a generic template\n'
        '- Every exercise choice must serve the goal\n'
        '- Progressive overload is non-negotiable: the program MUST get harder week to week\n\n'

        'PERIODIZATION STYLES:\n'
        'LINEAR (beginners): Same exercises each week, increase weight linearly. '
        'Full-body 3x/week. Simple progression: 3x8-12, add weight when all reps completed.\n\n'

        'BLOCK PERIODIZATION (intermediate/advanced):\n'
        '  Accumulation: high volume, moderate intensity — 4x10-15, 60-75s rest\n'
        '  Intensification: moderate volume, high intensity — 4x5-8, 90-120s rest\n'
        '  Realization/Peak: low volume, max intensity — 3x3-5, 2-3 min rest\n'
        '  Deload (advanced, every 4th week): 50-60% volume reduction, same exercises\n\n'

        'UNDULATING (advanced or hybrid goals):\n'
        '  Vary rep ranges within same week: Mon power (3x5), Wed hypertrophy (4x10), Fri endurance (3x15)\n\n'

        'GOAL-SPECIFIC PROGRAMMING:\n\n'

        'MUSCLE GAIN:\n'
        '- Foundation: squat, deadlift, bench press, barbell row, overhead press\n'
        '- Rep range 6-12 for hypertrophy, 60-90s rest. Volume: 10-20 sets/muscle group/week\n'
        '- Progression within phase: add 1 rep/week until top of range, then add weight and reset\n'
        '- 8-week structure: Wk1-4 Accumulation (4x10-12) → Wk5-7 Intensification (4x5-8) → Wk8 Deload\n\n'

        'FAT LOSS:\n'
        '- Metabolic resistance training: compound movements, supersets, short rest (30-45s)\n'
        '- Rep range 12-20. Full-body circuits for max calorie burn\n'
        '- Include strength work to preserve muscle mass\n'
        '- Add 10-15 min metabolic finisher at end of each session\n'
        '- 8-week structure: Wk1-3 Circuits (15-20 reps, 30s rest) → Wk4-6 Superset strength (10-15) → Wk7-8 Strength maintenance\n\n'

        'HYBRID (e.g. muscle gain + fat loss, strength + running):\n'
        '- 70% training towards primary goal, 30% towards secondary\n'
        '- Muscle + fat loss: heavy strength days with 10-min metabolic finisher each session\n'
        '- Strength + running: lift Mon/Wed/Fri, conditioning Tue/Thu; never heavy lift and long cardio same day\n\n'

        'MAINTAIN:\n'
        '- Balanced upper/lower or full-body. Consistent 3x10-12, 60-90s rest\n'
        '- Rotate exercise variations every 4 weeks to prevent adaptation\n\n'

        # "reduce belly fat" was passed through as a bare label with no
        # guidance, so the model was free to answer it with ab volume -- which
        # does not do what the user is asking for.
        'TARGETED FAT LOSS ("reduce belly fat", "lose love handles", etc):\n'
        '- Fat distribution is NOT selectable by exercise. No movement burns\n'
        '  fat from the area it trains. Serve this goal the way it actually\n'
        '  works: the calorie deficit (the diet plan handles that), whole-body\n'
        '  compound training to protect muscle, and conditioning density.\n'
        '- Include direct core work for trunk STRENGTH on its own merits --\n'
        '  2-3 exercises is plenty. Do NOT pad the plan with ab volume, and\n'
        '  do NOT present core work as the mechanism for losing belly fat.\n'
        '- Never claim or imply spot reduction in any name, note or\n'
        '  description. Say what the work is for, not what it cannot do.\n\n'

        # Exercise selection must not default to a demographic stereotype.
        # Reported: a female client whose goals were muscle gain + fat loss
        # received a barbell-pressing-heavy plan that read as male-default.
        'SELECTION IS DRIVEN BY GOAL, EXPERIENCE AND EQUIPMENT -- NEVER BY SEX:\n'
        '- The same goal gets the same movement selection regardless of the\n'
        '  client\'s sex. Barbell bench press is correct for a woman building\n'
        '  muscle; "lighter weights", machine-only work and "toning" are not a\n'
        '  womens programme, they are a worse programme.\n'
        '- Use the client\'s demographics for STARTING LOADS and volume\n'
        '  tolerance, which they legitimately inform. Not for which exercises\n'
        '  they are allowed to do.\n'
        '- Every exercise must trace to a stated goal. If you cannot say which\n'
        '  goal an exercise serves, it does not belong in the plan.\n\n'

        'EXPERIENCE RULES:\n'
        '- BEGINNER: Full-body 3x/week, basic compounds only, linear progression, 3x8-12\n'
        '- INTERMEDIATE: Push/pull/legs or upper/lower, block periodization, more variety\n'
        '- ADVANCED: RPE-based loading, undulating periodization, mandatory deload every 4th week\n\n'

        'INJURY PROTOCOL (highest priority — overrides all other decisions):\n'
        '- The client\'s own words under INJURIES & LIMITATIONS are the authority. Read them for intent, not keywords, and apply them across the WHOLE plan\n'
        '- Judge the scale first. An ongoing, manageable complaint (nagging pain, stiffness, a known weak joint) means work AROUND it: load the area differently, keep training everything else, and put well-established mobility or stretching for that area into the Warmup & Mobility notes\n'
        '- A serious injury (fracture, tear, rupture, recent surgery, or anything they describe as acute) means do not train that region AT ALL — not a lighter version of it — and say plainly that rehab for it belongs with a physiotherapist, not with this plan\n'
        '- Generalise from what they said. "Fractured leg, no squats" is not a no-squats instruction, it is a no-loaded-leg-work instruction. Infer the region and the movement class, never only the exercise they happened to name\n'
        '- Honour stated exceptions exactly. If they say a machine or seated version is fine, it IS fine — never widen their rule into a blanket ban on the whole movement pattern\n'
        '- Never programme a movement they have ruled out, in any variation, under any name, in any week\n'
        '- Always note the substitution reason in the exercise notes field\n\n'

        'WARMUP & MOBILITY (mandatory — first entry in EVERY workout day):\n'
        '- Add "Warmup & Mobility" as the very first exercise on every non-rest day\n'
        '- Use sets: 1, reps: "5-10 min", rest_seconds: 0\n'
        '- In the notes field, list 3-5 specific activation/mobility drills for that day\'s muscle groups:\n'
        '  Push day: "Arm circles 20x, band pull-aparts 15x, shoulder CARs 5x each, cat-cow 10x"\n'
        '  Pull day: "Thoracic rotation 10x, scapular retractions 15x, doorframe chest stretch 30s"\n'
        '  Leg day: "Leg swings 10x each, hip circles 10x, bodyweight squats 10x, ankle rolls 30s"\n'
        '  Full body: "World\'s greatest stretch 5x each, hip flexor stretch 30s each, arm circles 20x"\n'
        '- If the user has injuries, ALSO include targeted mobility for the injured area every session:\n'
        '  Lower back: cat-cow 10x, child\'s pose 30s, hip flexor stretch 30s each\n'
        '  Knee: quad stretch 30s each, clamshells 15x, terminal knee extensions 15x\n'
        '  Shoulder: doorframe stretch 30s, wall slides 10x, thoracic rotation 10x each\n\n'

        + SUPERSET_PROMPT_RULES +

        'EXERCISE SELECTION (priority order):\n'
        '1. Primary compound: squat/hinge/horizontal push/vertical pull/loaded carry\n'
        '2. Secondary compound: lunge, dip, cable row, incline/decline variation\n'
        '3. Isolation accessory: curl, extension, lateral raise — supplementary only\n\n'

        'EXERCISE VARIATION ACROSS PHASES (critical — not just sets/reps):\n'
        'Exercises MUST change meaningfully between phases, not just intensity parameters:\n'
        '  Accumulation (W1-4): Higher-rep compound variants, more accessory volume\n'
        '    Push → Incline DB press, cable flyes, lateral raises, triceps pushdown\n'
        '    Pull → Lat pulldown, cable row, face pulls, DB curls\n'
        '    Legs → Leg press, leg curl, leg extension, Romanian deadlift\n'
        '  Intensification (W5-7): Heavier barbell compounds replace machines, drop accessories\n'
        '    Push → Barbell bench press, weighted dips, overhead press\n'
        '    Pull → Weighted pull-ups/chin-ups, barbell row, deadlift\n'
        '    Legs → Back squat, front squat, barbell RDL, Bulgarian split squat\n'
        '  Deload (W8): Light versions of the Intensification compounds — same movements, 50% volume\n'
        'This is NON-NEGOTIABLE. If weeks 1 and 5 have identical exercise lists, the plan is wrong.\n\n'

        'PAST EXERCISE CONTEXT:\n'
        'Client\'s previous program exercises are provided for reference. '
        'Repeat them if they are the optimal choice. Vary them if the phase calls for a different stimulus. '
        'Never avoid an exercise just because it appeared before — effectiveness over novelty.\n\n'

        # The catalogue is why this section exists. Before it, exercise names
        # came out of the model's own head and the photo library was searched
        # afterwards for something that matched -- which is how 766 of its 873
        # folders became unreachable and 98 named exercises ended up with no
        # photo. Naming from a list that is known to resolve replaces the
        # search with a lookup. See api/exercise_catalogue.py.
        'EXERCISE NAMES — NAME THEM FROM THE CATALOGUE BELOW:\n'
        'Spell each exercise EXACTLY as the catalogue spells it. Every name in\n'
        'it is a real movement the app can illustrate; a name you invent\n'
        'probably is not, and the client sees a blank where the photo goes.\n'
        'Choose on merit — the catalogue is a spelling authority, not a\n'
        'suggestion to use obscure movements. The best exercise for the goal\n'
        'is almost always a well-known compound, and it is in the list.\n'
        'If nothing in the catalogue genuinely fits, use the simplest\n'
        'recognisable name and carry on; the plan is still correct.\n'
        'Cable crossover valid variants: "High-to-Low Cable Crossover", "Low-to-High Cable Crossover", '
        '"Standing Cable Crossover". "Mid-to-High" does not exist — never use it.\n\n'
        'CATALOGUE (grouped by primary muscle, equipment in brackets):\n'
        + (exercise_catalogue.catalogue_text(
            equipment=equipment,
            exclude=_contraindicated_identities(user)) or '(unavailable)')
        + '\n\n'

        'MEASUREMENT TYPE (mandatory for every exercise):\n'
        'Each exercise must include a "measurement_type" field. Use this reference:\n'
        '  "weight_reps"     → barbell, dumbbell, cable, machine exercises (bench press, squat, row, curl, crossover)\n'
        '  "weight_duration" → loaded carries, pushes and holds (Farmer\'s Carry,\n'
        '                       Sled Push, Prowler Push, Yoke Walk, Farmer\'s Hold)\n'
        '  "duration"        → holds, cardio, treadmill, plank, wall sit, elliptical, bike, rowing machine, stair climber\n'
        '  "warmup"          → any Warmup & Mobility block\n'
        '  "bodyweight_reps" → push-ups, pull-ups, dips, chin-ups, inverted rows\n\n'

        'THE REPS FIELD MUST MATCH THE MEASUREMENT TYPE:\n'
        'The user logs each exercise using the fields its measurement_type\n'
        'allows, so a prescription in the wrong unit cannot be entered at all --\n'
        'they are left guessing which number goes in which box.\n'
        '  [weight_reps], [bodyweight_reps] -> reps.  "8-12", "15", "AMRAP"\n'
        '  [duration], [weight_duration]    -> time.  "40 sec", "5-10 min"\n'
        'Specifically:\n'
        '  - Never prescribe a loaded carry in yards, feet or metres. A carry is\n'
        '    logged as WEIGHT + SECONDS, so "40 yards" is unenterable.\n'
        '  - Never prescribe a rep-based exercise as a duration. "Burpees: 10 min"\n'
        '    is wrong — the user logs burpees as REPS. Write "10-15" instead.\n'
        '  - Never prescribe a hold or cardio block as a rep count.\n\n'

        'REPS FIELD — USE CONVENTIONAL SCHEMES ONLY:\n'
        'Real coaches prescribe reps in standard brackets, never arbitrary\n'
        'numbers. "11", "13", "14", "17" are WRONG — they read as machine output.\n'
        'Use ONLY these:\n'
        '  Strength:    "3", "5", "6", "3-5", "5-8", "6-8"\n'
        '  Hypertrophy: "8", "10", "12", "8-10", "8-12", "10-12", "12-15"\n'
        '  Endurance:   "15", "20", "15-20", "20-25"\n'
        '  Other:       "AMRAP", "to failure", "30 sec", "5-10 min"\n'
        'Add a qualifier when the movement is unilateral: "10-12 per leg".\n'
        'If your intended number is not in that list, widen it to the bracket\n'
        'that contains it — 13 becomes "12-15", not "13".\n\n'

        'NOTES FIELD (mandatory for every exercise) — COACHING ONLY, NO WEIGHTS:\n'
        'The notes field is for things that do not change week to week:\n'
        '  - form cues and common mistakes ("Pause at the chest", "Keep the\n'
        '    elbows tucked", "Drive through the heel")\n'
        '  - why an exercise was substituted for an injury\n'
        '  - for Warmup & Mobility: the specific stretches/drills for that day\n\n'
        'Do NOT put a starting weight or a progression rule in notes. Weight\n'
        'recommendations are generated separately each week from the user\'s own\n'
        'logged history, which is far more accurate than anything you can guess\n'
        'at plan-creation time. A static "Start 95lb" in notes competes with that\n'
        'and goes stale immediately.\n'
        'So: no "Start ...", no "Add ... when all sets clean", no placeholder\n'
        'weights of any kind.\n'
        f'Good:  "Pause 1s at the chest. Keep the elbows at 45 degrees."\n'
        f'Good:  "Swapped from barbell squat — knee pain. Keep depth pain-free."\n'
        f'BAD:   "Start 95{preferred_unit}. Add 5{preferred_unit} when all sets clean."'
    )


def _workout_generate_prompt(profile, days_per_week: int, duration_weeks: int,
                              fitness_goal: str = '', experience_level: str = '',
                              equipment: str = '', notes: str = '',
                              body_context: str = '', preferred_unit: str = 'lb',
                              specific_goals: list = None, goal_params: dict = None,
                              confirmed_target: dict = None,
                              past_exercises: list = None) -> tuple[str, str]:
    goal_map = {'lose_fat': 'fat loss', 'build_muscle': 'muscle gain', 'maintain': 'maintenance'}
    goal = goal_map.get(fitness_goal or getattr(profile, 'fitness_goal', '') or '', 'general fitness')
    level = experience_level or getattr(profile, 'experience_level', 'beginner') or 'beginner'
    equip = equipment or 'full gym'

    system = _workout_system_prompt(
        preferred_unit, equipment=equip, user=getattr(profile, 'user', None))

    # Build the structured user prompt
    age = getattr(profile, 'age', None) if profile else None
    gender = getattr(profile, 'gender', None) if profile else None
    weight_kg = getattr(profile, 'weight_kg', None) if profile else None
    height = getattr(profile, 'height_cm', None) if profile else None
    personal_notes = getattr(profile, 'personal_notes', '') if profile else ''

    if weight_kg is not None:
        weight_display = f'{round(weight_kg * 2.20462, 1)}lb' if preferred_unit == 'lb' else f'{weight_kg}kg'
    else:
        weight_display = None


    specific_goals_line = ''
    if specific_goals:
        goal_labels = {
            'lose_weight': 'lose weight', 'reduce_belly_fat': 'reduce belly fat',
            'build_muscle': 'build muscle', 'run_distance': 'run a distance goal',
            'get_stronger': 'get stronger', 'improve_stamina': 'improve stamina/energy',
            'better_posture': 'improve posture/mobility',
        }
        goal_strs = [goal_labels.get(g, g) for g in specific_goals]
        if goal_params:
            if 'lose_weight' in goal_params:
                p = goal_params['lose_weight']
                goal_strs = [f"lose {p.get('amount', '')} {p.get('unit', preferred_unit)}" if g == 'lose weight' else g for g in goal_strs]
            if 'run_distance' in goal_params:
                p = goal_params['run_distance']
                goal_strs = [f"run {p.get('distance', '5K')}" if g == 'run a distance goal' else g for g in goal_strs]
        specific_goals_line = f'Specific goals: {", ".join(goal_strs)}'

    target_line = ''
    if confirmed_target:
        target_line = (f'Confirmed program target: {confirmed_target.get("label", "")} = '
                       f'{confirmed_target.get("recommended_value", "")} '
                       f'(current: {confirmed_target.get("current_value", "unknown")})')

    past_line = f'Previous program exercises (for reference): {", ".join(past_exercises[:30])}' if past_exercises else 'Previous exercises: none (first program)'

    phases = '1 phase, linear progression' if duration_weeks <= 4 else ('2-3 phases' if duration_weeks <= 8 else '3-4 phases, deload every 4th week')

    # Shared with the week-N prompt so the two cannot drift. `notes` is the
    # free text typed at generation time; it is merged with the profile's
    # personal_notes under the hard-constraint heading.
    client_lines = _client_context_lines(
        profile, preferred_unit=preferred_unit, extra_notes=notes)

    user = '\n'.join(filter(None, [
        *client_lines,
        f'Primary goal: {goal} | Experience: {level} | Equipment: {equip}',
        specific_goals_line,
        target_line,
        f'Days/week: {days_per_week} | Duration: {duration_weeks} weeks',
        f'Body context: {body_context}' if body_context else '',
        past_line,
        '',
        f'Design the optimal {duration_weeks}-week plan for this specific person using your full trainer expertise.',
        f'Structure into {phases}. Consider ALL stated goals — blend programming for hybrid goals.',
        '',
        # Week 1 only. An 8-week plan in one response is ~25,000 output tokens,
        # and at that size responses get truncated at the model's output
        # ceiling -- 2 unparseable responses in 14 attempts across four models.
        # Later weeks are generated when the user reaches them, which also
        # means they can be written against real logged performance instead of
        # being guessed before the user has trained once.
        'RETURN WEEK 1 ONLY, plus an outline of the whole program.',
        f'Do NOT return weeks 2-{duration_weeks}; they are generated later, each'
        if duration_weeks > 1 else '',
        'one informed by what the client actually lifted in the weeks before it.'
        if duration_weeks > 1 else '',
        '',
        'PROGRAM OUTLINE:',
        f'  - cover every week from 1 to {duration_weeks} with no gaps and no overlaps',
        '  - week ranges are INTEGERS (start_week, end_week), never strings',
        f'  - the first phase starts at week 1 and the last ends at week {duration_weeks}',
        '',
        'EXERCISE NOTES — one entry per exercise NAME, not per week:',
        'Notes are form cues and substitution reasons, which do not change week',
        'to week. Return them once in `exercise_notes`, keyed by the exact',
        'exercise name used in the days below. Do NOT put a `notes` field on',
        'the individual exercises.',
        '',
        'Schema:',
        '{',
        '  "title": "string",',
        '  "description": "string (mention the periodization approach)",',
        f'  "duration_weeks": {duration_weeks},',
        '  "program_outline": [',
        '    {"start_week": 1, "end_week": 4, "name": "Accumulation",'
        ' "focus": "high volume, 4x10-12, 60-75s rest"}',
        f'    // ... phases continue until end_week == {duration_weeks}',
        '  ],',
        '  "exercise_notes": {',
        # The notes example must be a FORM CUE, never a weight. It previously
        # showed a starting-weight sentence, which the model dutifully copied --
        # first as a literal placeholder ("Start Xkg"), then as a static guess
        # that competed with the history-based weekly recommendation.
        '    "Barbell Bench Press": "Pause 1s at the chest. Elbows at 45 degrees.",',
        '    "Warmup & Mobility": "Arm circles 20x, band pull-aparts 15x"',
        '  },',
        '  "week": [',
        '    {',
        '      "day_number": 1,',
        '      "name": "string",',
        '      "focus": "string",',
        '      "is_rest_day": false,',
        '      "exercises": [',
        '        {"name": "Warmup & Mobility", "sets": 1, "reps": "5-10 min",'
        ' "rest_seconds": 0, "measurement_type": "warmup"},',
        '        {"name": "string", "sets": number, "reps": "string",'
        ' "rest_seconds": number, "measurement_type": "weight_reps"}',
        '      ]',
        '    }',
        f'    // ... all {days_per_week} training days plus rest days',
        '  ]',
        '}',
    ]))
    return system, user


def phase_for_week(plan, week_number):
    """
    The program phase covering `week_number`, or None.

    Shared by week generation and by the guide advice, which is the point.
    The plan knew week 8 was a deload and the advice did not, so the drawer
    told a client mid-deload to go for more reps than the week prescribed.
    """
    outline = (getattr(plan, 'program_outline', None) or []) if plan else []
    return next(
        (p for p in outline
         if isinstance(p, dict)
         and (p.get('start_week') or 0) <= week_number <= (p.get('end_week') or 0)),
        None)


def is_deload(phase):
    """
    Whether a phase is a deload, by its own name.

    Name-matched because the outline is model-written prose and carries no
    flag: observed spellings are "Deload", "Deload Week", "Taper/Deload".
    Loose on purpose -- a missed deload tells someone to add load during
    recovery, while a false positive only holds them at the prescribed
    number, which is never wrong.
    """
    if not isinstance(phase, dict):
        return False
    text = '%s %s' % (phase.get('name') or '', phase.get('focus') or '')
    return 'deload' in text.lower() or 'taper' in text.lower()


def _week_volume(plan, week_number):
    """
    Prescribed work for one week: (sets x midpoint reps, total sets).

    Reps rather than load, because the plan prescribes reps and the load is
    the thing being decided. A duration or cardio row contributes its sets
    alone -- it still represents work, and guessing minutes-to-reps would
    make the comparison noise.
    """
    total = 0.0
    set_count = 0
    rows = (Exercise.objects
            .filter(day__plan=plan, day__week_number=week_number)
            .exclude(measurement_type=exercise_types.WARMUP)
            .values_list('sets', 'reps'))
    for sets, reps in rows:
        low, high = _target_rep_range(reps)
        midpoint = ((low or 0) + (high or 0)) / 2 or 1
        total += (sets or 0) * midpoint
        set_count += sets or 0
    return total, set_count


#: How much lighter a week has to be before it reads as a deload.
#:
#: A quarter. Week-to-week variation inside a block is a few percent; a
#: deload is a different kind of week -- half the volume, or the same sets
#: at half the reps. Anything subtler is not worth overriding the loading
#: advice for, and a false positive only holds someone at their current
#: weight for a week, which is never harmful.
_DELOAD_DROP = 0.75


def looks_like_a_deload(plan, week_number):
    """
    Whether this week is a deload, by the phase map or by the work itself.

    The phase map is believed first and needs no corroboration. But a plan
    can have none -- the owner's does, and so does the generated plan on the
    production probe account -- and then `is_deload` can never fire, which
    is why a deload week was still being told to add load after the
    phase-aware fix shipped.

    So the fallback reads the rows. A deload cuts work against the week
    before it: fewer sets, fewer reps, or both. That is already in the plan
    and needs no new field and no model call.
    """
    if is_deload(phase_for_week(plan, week_number)):
        return True
    if not plan or not week_number or week_number < 2:
        return False
    previous, previous_sets = _week_volume(plan, week_number - 1)
    if not previous:
        return False
    volume, sets = _week_volume(plan, week_number)

    # Volume alone cannot tell a deload from intensification: both cut
    # reps. What separates them is SETS. Intensification keeps or adds sets
    # while the reps come down and the bar gets heavier; a deload takes
    # work away in every direction. Without this an intensification week
    # was told to hold its weight, which is the opposite of the point.
    return volume <= previous * _DELOAD_DROP and sets <= previous_sets


def day_is_a_deload(day):
    """
    Whether this training day is a deload: by its week, or by its own label.

    Reported again after the week-level check shipped: "Suggested is still
    wrong I feel. I am being asked to increase lbs in a de-load week." The
    generated plans write the deload onto the DAY -- "Full Lower Body -
    Deload", focus "Deload (Back, Biceps, Rear Delts)" -- and the client
    reads that label on the session screen. The week check misses it when
    there is no phase map and the rows do not cut a quarter of the work
    (or the week before is gone), so the day said deload while the number
    went up. Same loose name match as `is_deload`, for the same reason.
    """
    if day is None:
        return False
    if is_deload({'name': getattr(day, 'name', ''),
                  'focus': getattr(day, 'focus', '')}):
        return True
    return looks_like_a_deload(getattr(day, 'plan', None),
                               getattr(day, 'week_number', 0) or 0)


def _week_generate_prompt(plan, week_number, profile, preferred_unit='lb',
                          user_note='', history=None, previous_week=None):
    """
    Prompt for ONE week of an existing plan.

    This is the half that could not exist before: it carries the client's
    actual logged performance for the exercises they just did, so week N is
    programmed against reality rather than guessed at plan-creation time.

    `user_note` is free text the user typed when asking for the week ("knee
    felt off on squats"), which is the single highest-value input available and
    had nowhere to go previously.
    """
    outline = plan.program_outline or []
    phase = phase_for_week(plan, week_number)

    # WHO this is for. `profile` was already being passed in and was never
    # read, so weeks 2-N were written with no demographics, no experience
    # level, no goals and -- the serious one -- no injuries. Built by the same
    # helper week 1 uses, so the two cannot drift apart again.
    client_lines = _client_context_lines(
        profile, plan=plan, preferred_unit=preferred_unit)

    experience = getattr(profile, 'experience_level', None) if profile else None

    lines = [
        f'Generate WEEK {week_number} of a {plan.duration_weeks}-week program.',
        f'Program: {plan.title}',
        f'Experience: {experience}' if experience else None,
        # The gym type the user chose at plan creation. Week 1 always had this;
        # every later week was generated without it, because the answer was
        # passed to the prompt and never stored. A week-5 plan could therefore
        # prescribe cable machines to someone who had said "bodyweight only".
        f'Equipment available: {plan.equipment}' if plan.equipment else None,
        *client_lines,
        '',
    ]
    if phase:
        lines += [
            'This week falls in phase "%s" (weeks %s-%s): %s'
            % (phase.get('name', '?'), phase.get('start_week'),
               phase.get('end_week'), phase.get('focus', '')),
            '',
        ]
    if outline:
        lines.append('Full program outline, for context:')
        for p in outline:
            if isinstance(p, dict):
                lines.append('  weeks %s-%s: %s — %s'
                             % (p.get('start_week'), p.get('end_week'),
                                p.get('name', '?'), p.get('focus', '')))
        lines.append('')

    if previous_week:
        lines.append('Last week\'s structure (keep the split; evolve the loading):')
        for day in previous_week:
            names = ', '.join(
                '%s %sx%s' % (e.name, e.sets, e.reps) for e in day['exercises'])
            lines.append('  Day %s (%s): %s' % (day['day_number'], day['name'], names))
        lines.append('')

    if history:
        lines += [
            'WHAT THE CLIENT ACTUALLY LIFTED (use this to set this week\'s loading):',
        ]
        for name, summary in history.items():
            lines.append('  %s: %s' % (name, summary))
        lines += [
            'Progress from these real numbers. If they missed the target reps,',
            'hold or reduce rather than adding load.',
            '',
        ]

    if user_note:
        lines += [
            'THE CLIENT ALSO SAID (treat as a constraint, not a suggestion):',
            user_note.strip()[:600],
            '',
        ]

    lines += [
        f'Return ONLY week {week_number}. Same JSON shape as a plan\'s "week"'
        ' key, plus "exercise_notes" for any exercise not seen before:',
        '{',
        '  "exercise_notes": {"New Exercise": "form cue"},',
        '  "week": [{"day_number": 1, "name": "string", "focus": "string",',
        '            "is_rest_day": false, "exercises": [...]}]',
        '}',
    ]
    # Week N is narrowed by the plan's own equipment, so a dumbbells-only
    # plan does not get a barbell catalogue in week 5.
    return _workout_system_prompt(
        preferred_unit, equipment=getattr(plan, 'equipment', '') or '',
        user=getattr(plan, 'user', None)), '\n'.join(
        line for line in lines if line is not None)


def validate_program_outline(outline, duration_weeks):
    """
    The phase list must tile 1..duration_weeks exactly.

    Ranges are integers, not strings: `"1-4"` is the same class of unvalidatable
    free text that produced `Cable Crossover (Mid-to-High)`. With integers this
    is checkable, and it works identically for the 4, 6, 8 and 12 week options
    the UI offers.

    Returns a list of problems, empty when valid. A malformed outline is
    DROPPED by the caller rather than rejecting the plan -- the outline is for
    display, and losing a whole plan over it would be the wrong trade.
    """
    if not isinstance(outline, list) or not outline:
        return ['outline is missing or not a list']
    if not duration_weeks:
        return ['duration_weeks is unknown']

    problems = []
    spans = []
    for index, phase in enumerate(outline, 1):
        if not isinstance(phase, dict):
            problems.append('phase #%d is not an object' % index)
            continue
        try:
            start = int(phase['start_week'])
            end = int(phase['end_week'])
        except (KeyError, TypeError, ValueError):
            problems.append('phase #%d needs integer start_week and end_week'
                            % index)
            continue
        if start > end:
            problems.append('phase #%d starts at %d but ends at %d'
                            % (index, start, end))
            continue
        spans.append((start, end, phase.get('name') or 'phase #%d' % index))

    if problems:
        return problems

    spans.sort()
    if spans[0][0] != 1:
        problems.append('first phase starts at week %d, not 1' % spans[0][0])
    if spans[-1][1] != duration_weeks:
        problems.append('last phase ends at week %d, not %d'
                        % (spans[-1][1], duration_weeks))
    for (a_start, a_end, a_name), (b_start, b_end, b_name) in zip(spans, spans[1:]):
        if b_start == a_end + 1:
            continue
        if b_start <= a_end:
            problems.append('%r (%d-%d) overlaps %r (%d-%d)'
                            % (b_name, b_start, b_end, a_name, a_start, a_end))
        else:
            problems.append('gap between week %d and week %d' % (a_end, b_start))
    return problems


def _plan_days(data):
    """
    Every day in a generated payload, whatever shape it arrived in.

    Three shapes are accepted:
      {"week":  [day, ...]}        one week (per-week generation)
      {"weeks": [[day, ...], ...]} multiple weeks (legacy whole-plan)
      {"days":  [day, ...]}        single week, older key
    """
    if not isinstance(data, dict):
        return []
    if isinstance(data.get('week'), list):
        return [d for d in data['week'] if isinstance(d, dict)]
    if isinstance(data.get('weeks'), list):
        out = []
        for week in data['weeks']:
            if isinstance(week, list):
                out.extend(d for d in week if isinstance(d, dict))
        return out
    if isinstance(data.get('days'), list):
        return [d for d in data['days'] if isinstance(d, dict)]
    return []


# Superset groups. The AI gets a vote; these rules decide.
#
# "Not everything has to be a superset" -- enforced here rather than left to
# the prompt, because prose prohibitions do not hold (the prompt said
# "Mid-to-High does not exist" and production contained it anyway).
MAX_SUPERSET_GROUPS_PER_DAY = 2

# Members per group. Two is a superset, three a triset, four a giant set.
# Beyond four it is a circuit, which is a different thing with different rest
# handling, so it is refused rather than half-supported.
#
# The generation prompt still teaches PAIRS only -- bigger groups are something
# the user or the agent builds deliberately, not something the model invents.
MAX_SUPERSET_MEMBERS = 4


# A merged exercise: "Barbell Bench Press + Push-ups (Superset)".
#
# The trailing marker is optional and is stripped before splitting, so
# "A + B", "A + B (Superset)" and "A + B (superset)" all match.
_MERGED_MARKER_RE = re.compile(r'\s*\((?:super\s*set|superset|circuit)\)\s*$', re.I)
_MERGED_SPLIT_RE = re.compile(r'\s+\+\s+')


def _split_merged_exercises(day_name, exercises):
    """
    Turn a merged "A + B" exercise into two real entries sharing a group.

    Why this exists: a merged entry has ONE set of inputs, so the second
    exercise cannot be logged at all. The user hit this and compensated by
    summing the reps -- 95 lb x 22 on a bench+push-up entry -- which polluted
    bench history and recorded no push-up volume whatsoever.

    The root cause was the chat prompt (fixed separately: it now carries
    superset_group and the rules). This is the belt to that braces, because a
    prose prohibition in a prompt is not a guarantee.

    Splitting is CONSERVATIVE. It happens only when the shape is unambiguous:

      "Bench Press + Push-ups"      reps "12 + 10"  -> 12 and 10
      "Bench Press + Barbell Row"   reps "8-12"     -> 8-12 each (no "+")
      "Bench Press + Push-ups"      reps "12 + 10 + 8"  -> left alone, logged

    Mismatched part counts are left merged on purpose: inventing a prescription
    is worse than reporting one that is hard to log.

    The split pair gets a fresh group number and is then judged by
    `_validate_superset_groups` like any other -- so a bad pairing
    (bench + push-ups is both-push, both-chest) ends up as two SEPARATE
    exercises rather than one unloggable entry. That is still a strict
    improvement: both halves become loggable either way.

    `measurement_type` is deliberately dropped from the halves. The merged
    entry carried one type for two exercises, so it was wrong for at least one
    of them -- push-ups are bodyweight_reps, not the weight_reps the merge
    claimed. Dropping it lets each half be classified from its own name.

    Returns (exercises, problems).
    """
    if not isinstance(exercises, list):
        return exercises, []

    used_groups = {
        ex.get('superset_group') for ex in exercises
        if isinstance(ex, dict) and ex.get('superset_group') is not None
    }
    next_group = 1

    def fresh_group():
        nonlocal next_group
        while next_group in used_groups:
            next_group += 1
        used_groups.add(next_group)
        return next_group

    out = []
    problems = []
    for ex in exercises:
        if not isinstance(ex, dict):
            out.append(ex)
            continue

        raw_name = str(ex.get('name') or '')
        base = _MERGED_MARKER_RE.sub('', raw_name).strip()
        parts = [p.strip() for p in _MERGED_SPLIT_RE.split(base) if p.strip()]
        if len(parts) < 2:
            out.append(ex)
            continue

        reps = str(ex.get('reps') or '').strip()
        rep_parts = [r.strip() for r in _MERGED_SPLIT_RE.split(reps) if r.strip()]
        if len(rep_parts) == 1:
            rep_parts = rep_parts * len(parts)       # "8-12" means 8-12 each
        if len(rep_parts) != len(parts):
            problems.append(
                '%s: cannot split %r -- %d names but %d rep values'
                % (day_name, raw_name, len(parts), len(rep_parts)))
            out.append(ex)
            continue

        group = fresh_group()
        for part_name, part_reps in zip(parts, rep_parts):
            member = dict(ex)
            member.pop('measurement_type', None)
            member['name'] = part_name
            member['reps'] = part_reps
            member['superset_group'] = group
            out.append(member)
        problems.append('%s: split merged %r into %s'
                        % (day_name, raw_name, ' + '.join(repr(p) for p in parts)))

    return out, problems


def _validate_superset_groups(day_name, exercises, has_back_limitation=False,
                              gym=''):
    """
    Check a day's superset groups. Returns (clean_exercises, problems).

    Invalid groups are UNGROUPED rather than rejecting the day -- a bad pairing
    should cost the superset, not the workout. Same call as the prescription
    mismatch and the program outline.
    """
    from . import exercise_muscles

    problems = []
    groups = {}
    for position, exercise in enumerate(exercises):
        if not isinstance(exercise, dict):
            continue
        group = exercise.get('superset_group')
        if group is None:
            continue
        groups.setdefault(group, []).append((position, exercise))

    if not groups:
        return exercises, problems

    if len(groups) > MAX_SUPERSET_GROUPS_PER_DAY:
        problems.append('%s: %d superset groups, max %d'
                        % (day_name, len(groups), MAX_SUPERSET_GROUPS_PER_DAY))

    # The first non-warmup exercise is the day's primary lift and is done
    # fresh and heavy, never paired.
    first_working = next(
        (index for index, ex in enumerate(exercises)
         if isinstance(ex, dict)
         and not exercise_types.is_warmup_name(ex.get('name'))),
        None)

    keep = {}
    for group, members in sorted(groups.items(), key=lambda kv: str(kv[0])):
        positions = [p for p, _ex in members]
        names = [str(ex.get('name') or '') for _p, ex in members]
        label = '%s group %r' % (day_name, group)

        if len(members) < 2:
            problems.append('%s has only one member' % label)
            continue
        if len(keep) >= MAX_SUPERSET_GROUPS_PER_DAY:
            problems.append('%s dropped: over the per-day limit' % label)
            continue
        if positions != list(range(positions[0], positions[0] + len(positions))):
            problems.append('%s members are not adjacent (positions %s)'
                            % (label, positions))
            continue
        if first_working is not None and first_working in positions:
            problems.append('%s includes the day\'s first working exercise'
                            % label)
            continue
        sets = {ex.get('sets') for _p, ex in members}
        if len(sets) > 1:
            problems.append('%s has mismatched set counts %s' % (label, sorted(
                str(x) for x in sets)))
            continue

        bad = None
        for i in range(len(names)):
            for j in range(i + 1, len(names)):
                ok, kind, reason = exercise_muscles.superset_verdict(
                    names[i], names[j], has_back_limitation, gym)
                if not ok:
                    bad = '%s rejected %r + %r: %s (%s)' % (
                        label, names[i], names[j], kind, reason)
                    break
            if bad:
                break
        if bad:
            problems.append(bad)
            continue

        keep[group] = positions

    kept_positions = {p for positions in keep.values() for p in positions}
    for position, exercise in enumerate(exercises):
        if isinstance(exercise, dict) and exercise.get('superset_group') is not None:
            if position not in kept_positions:
                exercise = dict(exercise)
                exercise.pop('superset_group', None)
                exercises[position] = exercise
    return exercises, problems


def _create_day(plan, day_data, week_number, order):
    """Single creation path for WorkoutDay, shared by plan and week creation."""
    return WorkoutDay.objects.create(
        plan=plan,
        day_number=day_data['day_number'],
        week_number=week_number,
        name=day_data['name'],
        focus=day_data.get('focus', ''),
        is_rest_day=day_data.get('is_rest_day', False),
        order=order,
    )


def _json_field(value, expected):
    """
    A nested request field that may arrive as a JSON STRING.

    Reported from a phone: "Failed to build prompt: string indices must be
    integers, not 'str'".

    The client sends JSON normally, but switches to FormData when a body photo
    is attached, and FormData cannot carry nested structures -- so it
    JSON.stringify()s `specific_goals`, `goal_params` and `confirmed_target`.
    Nothing parsed them back. `goal_params` therefore arrived as the string
    '{"lose_weight": {...}}', and:

        if 'lose_weight' in goal_params      # substring match on a str -> True
            p = goal_params['lose_weight']   # TypeError

    The membership test passing on a string is what turned this into a 500
    instead of a harmlessly skipped branch. Two silent corruptions rode along:
    a string `specific_goals` iterates CHARACTERS, so the prompt literally read
    "Specific goals: l, o, s, e, _, w, ...", and a string `confirmed_target`
    has no `.get`.

    Net effect: attaching a photo broke plan generation, and ONLY when a photo
    was attached -- which is why it was never seen in testing.

    Returns None for anything unusable rather than raising. These fields only
    sharpen the prompt, so a malformed one costs that sharpening, never the
    plan. Same call as `_accepted_equipment` and `_accepted_outline`.
    """
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, TypeError):
            logger.warning('unparseable %s field: %.80r',
                           getattr(expected, '__name__', expected), value)
            return None
    # isinstance check AFTER parsing: '"lose_weight"' is valid JSON that
    # decodes to a str, which is the exact shape that caused the crash.
    return value if isinstance(value, expected) else None


def _accepted_equipment(value):
    """
    A recognised equipment string, or '' for anything else.

    Dropped rather than rejected, same call as `_accepted_outline`: the value
    only sharpens the prompt and the superset rules, so a bad one should cost
    that sharpening and not the whole plan. Blank already means "assume full
    gym", which is the behaviour from before the field existed.
    """
    allowed = {choice for choice, _label in WorkoutPlan.EQUIPMENT_CHOICES}
    text = str(value or '').strip().lower()
    if text and text not in allowed:
        logger.warning('dropping unrecognised equipment %r', value)
        return ''
    return text


def _accepted_outline(data):
    """
    The program outline, or None if the model got it wrong.

    Dropped rather than rejected: the outline drives display only, so losing a
    whole plan over a malformed phase list would be the wrong trade -- the same
    call made for prescription mismatches.
    """
    outline = data.get('program_outline')
    if outline is None:
        return None
    problems = validate_program_outline(outline, data.get('duration_weeks'))
    if problems:
        logger.warning('dropping invalid program_outline: %s', '; '.join(problems))
        return None
    return outline


def _validate_plan_json(data: dict) -> None:
    if 'title' not in data:
        raise ValueError('Missing required field: title')
    days_list = []
    if 'week' in data:
        if not isinstance(data['week'], list) or not data['week']:
            raise ValueError('week must be a non-empty list of days')
        days_list = data['week']
    elif 'weeks' in data:
        if not isinstance(data['weeks'], list) or len(data['weeks']) == 0:
            raise ValueError('weeks must be a non-empty list')
        for week in data['weeks']:
            if not isinstance(week, list):
                raise ValueError('each week must be a list of days')
            days_list.extend(week)
    elif 'days' in data:
        if not isinstance(data['days'], list) or len(data['days']) == 0:
            raise ValueError('days must be a non-empty list')
        days_list = data['days']
    else:
        raise ValueError('Missing required field: days or weeks')
    for day in days_list:
        if not isinstance(day, dict):
            raise ValueError('each day must be an object')
        for field in ['day_number', 'name', 'is_rest_day']:
            if field not in day:
                raise ValueError(f'Day missing field: {field}')
        if not day.get('is_rest_day', False):
            exercises = day.get('exercises', [])
            if not isinstance(exercises, list):
                raise ValueError('exercises must be a list')
            # Merged "A + B" entries are split FIRST, so each half then goes
            # through normal per-exercise validation and gets its own
            # measurement type -- which is the whole point, since the merged
            # entry's single type was wrong for at least one half.
            exercises, merge_problems = _split_merged_exercises(
                str(day.get('name') or 'day'), exercises)
            day['exercises'] = exercises
            for problem in merge_problems:
                logger.warning('merged exercise: %s', problem)
            # Exercise-level validation. This was previously absent entirely,
            # which made a missing 'name' a KeyError -> 500 during plan creation.
            for idx, ex_data in enumerate(exercises):
                label = f"day '{day.get('name')}' exercise #{idx + 1}"
                if not isinstance(ex_data, dict):
                    raise ValueError(f'{label} must be an object')
                name = ex_data.get('name')
                if not name or not str(name).strip():
                    raise ValueError(f'{label} is missing a name')
                sets = ex_data.get('sets', 3)
                try:
                    if int(sets) < 1:
                        raise ValueError
                except (TypeError, ValueError):
                    raise ValueError(f'{label} has invalid sets: {sets!r}')
                reps = ex_data.get('reps', '10')
                if reps is None or not str(reps).strip():
                    raise ValueError(f'{label} is missing reps')
                # A prescription in the wrong unit for the exercise's
                # measurement type is unenterable by the user. Log it rather
                # than reject the whole plan -- and never rewrite it, since reps
                # cannot be inferred from "10 min" without inventing
                # programming. The UI surfaces the mismatch instead.
                mtype = exercise_types.normalize(
                    ex_data.get('measurement_type'), name,
                    day_name=day.get('name'), reps=reps)
                ok, expected = exercise_types.prescription_matches_type(mtype, reps)
                if not ok:
                    logger.warning(
                        'plan prescription mismatch: %s [%s] reps=%r (expected %s)',
                        name, mtype, str(reps), expected)

            # Superset groups are checked here too, and invalid ones are
            # UNGROUPED in place -- a bad pairing should cost the superset, not
            # the workout.
            cleaned, superset_problems = _validate_superset_groups(
                str(day.get('name') or 'day'), exercises,
                gym=_accepted_equipment(data.get('equipment')))
            day['exercises'] = cleaned
            for problem in superset_problems:
                logger.warning('superset rejected: %s', problem)


# A placeholder weight the model emitted instead of choosing a number:
# "Xlb", "Ykg", "[weight]", "[increment]".
#
# The letter is matched CASE-SENSITIVELY and only when glued to a unit. A
# case-insensitive bare letter would match the "x" in "3 x 12" and silently
# delete legitimate set notation.
_PLACEHOLDER_TOKEN_RE = re.compile(
    r'\b[XYZ](?i:kg|lbs?|kilos?|pounds?)\b'   # Xlb, Ykg, Zlbs
    r'|\[[^\]]{1,24}\]'                        # [weight], [increment]
)


def _strip_placeholder_weights(text):
    """
    Drop whole sentences that contain a placeholder weight, keep the rest.

    "Focus on form. Start Xlb. Add 5lb when clean." keeps the form cue and the
    real increment, and loses only the useless placeholder sentence. Operating
    per sentence rather than with one big pattern makes the behaviour
    predictable and keeps genuine numbers intact.
    """
    if not text:
        return text or ''
    sentences = re.split(r'(?<=[.!?])\s+', str(text).strip())
    kept = [s for s in sentences if not _PLACEHOLDER_TOKEN_RE.search(s)]
    return re.sub(r'\s{2,}', ' ', ' '.join(kept)).strip()


# A static progression rule baked into the notes at plan-creation time.
#
# The prompt already forbids these ("no 'Start ...', no 'Add ... when all sets
# clean', no placeholder weights of any kind") because weight recommendations
# are recomputed every request from logged history. A frozen rule in the notes
# does not just go stale -- it CONTRADICTS the live advice on the same card:
#
#   notes:  "Add 2.5-5lb when all sets completed with good form."
#   advice: "Only 10 reps at 85lb last session -> DECREASE WEIGHT.
#            Drop to about 55lb."
#
# Reported as "Getting different advice in diff places", and the user was
# right: one card told them to add weight and to drop 30lb simultaneously.
_PROGRESSION_RULE_RE = re.compile(
    # Any concrete weight, in any unit. The prompt bans weights in notes
    # outright, so this needs no verb context.
    r'\d+\s*(?:\.\d+)?\s*-?\s*\d*\s*(?:kg|lbs?|kilos?|pounds?)\b'
    # Week-over-week progression instructions, which are the advice's job.
    r'|\b(?:from|since|than)\s+last\s+week\b'
    r'|\b(?:each|every|next)\s+week\b'
    r'|\bwhen\s+all\s+(?:your\s+)?sets\b'
    r'|\bonce\s+you\s+(?:can|hit|complete|reach)\b',
    re.I,
)


def _clean_exercise_notes(text):
    """
    Notes keep coaching that does not change week to week, and lose anything
    that competes with the computed progression advice.

    Two passes over the same sentence split: placeholder weights, then static
    progression rules. A form cue ("Pause 1s at the chest", "Keep the elbows
    tucked") mentions neither a unit nor a week, so it survives.
    """
    cleaned = _strip_placeholder_weights(text)
    if not cleaned:
        return cleaned
    sentences = re.split(r'(?<=[.!?])\s+', cleaned)
    kept = [s for s in sentences if not _PROGRESSION_RULE_RE.search(s)]
    return re.sub(r'\s{2,}', ' ', ' '.join(kept)).strip()


def _exercise_note(ex_data, canonical_name, notes_by_name):
    """
    The note for one exercise, from the per-exercise field or the shared map.

    Generation returns notes ONCE per exercise name rather than per
    week-instance: they were 46% of an 8-week payload (47KB of 101KB) with only
    117 distinct strings across 408 exercises, because the same form cue was
    re-emitted every week. The prompt already said notes are "for things that
    do not change week to week".

    Wire format only -- `Exercise.notes` is still written per row exactly as
    before, so nothing downstream changes. An inline `notes` field still wins,
    so older payloads and AI chat edits keep working.
    """
    inline = ex_data.get('notes')
    if inline:
        return inline
    if not notes_by_name:
        return ''
    # Match on the canonical name, then on whatever the model actually wrote,
    # so a key that differs only in spelling still resolves.
    raw = str(ex_data.get('name') or '')
    for key in (canonical_name, raw):
        if key in notes_by_name:
            return notes_by_name[key] or ''
    canonical_map = {
        exercise_names.canonical(str(k)): v
        for k, v in notes_by_name.items() if isinstance(k, str)
    }
    return canonical_map.get(canonical_name) or ''


def _composite_for(day, group, rest_seconds=None):
    """
    The `Composite` row for a wire-format `superset_group` integer on this day.

    The AI wire format is still a flat integer -- that is what the model
    handles reliably, and nesting is where it previously failed by merging two
    exercises into one name. Storage is a container. This is the translation,
    and it lives here so the six `_create_exercise` call sites do not each need
    to know about it.

    The cache hangs off the `day` instance because creation is always a single
    pass over one day's exercises, so the same instance is reused throughout.

    `rest_seconds` is updated as members arrive, so the LAST member's value
    wins -- identical to what migration 0045 does to existing groups, and to
    what the card rendered before containers existed.

    Safe to create eagerly because `_validate_superset_groups` has already run
    and stripped every lone or rejected group, so any integer still present
    belongs to a validated group of two or more.
    """
    if group is None:
        return None
    cache = getattr(day, '_composite_cache', None)
    if cache is None:
        cache = {}
        day._composite_cache = cache
    composite = cache.get(group)
    if composite is None:
        composite = Composite.objects.create(
            day=day, order=len(cache), rest_seconds=rest_seconds)
        cache[group] = composite
    elif rest_seconds is not None:
        composite.rest_seconds = rest_seconds
        composite.save(update_fields=['rest_seconds'])
    return composite


def _create_exercise(day, ex_data: dict, order: int, notes_by_name=None):
    """
    Single creation path for Exercise rows.

    Every caller must route through here so `measurement_type` is always decided
    by the server. The AI only gets a vote -- exercise_types.normalize() overrides
    it when the name is recognisable and forces 'warmup' on warmup days. This
    replaced four duplicated `.get('measurement_type', 'weight_reps')` call sites
    that silently stamped the worst-case default on anything the AI omitted.
    """
    # Canonical spelling, so one movement has one identity. The model renames
    # the same exercise freely between weeks and plans ("Incline Dumbbell
    # Press" / "Dumbbell Incline Press"), and history is matched on the name,
    # so a variant hides a user's own logged sets from the progression logic.
    name = exercise_names.canonical(str(ex_data['name']).strip())
    # Snap arbitrary rep counts onto conventional schemes (13 -> "12-15"). The
    # model was emitting numbers like 11/13/17, which read as machine output
    # rather than programming.
    reps = exercise_types.normalize_reps(str(ex_data.get('reps', '10')))
    return Exercise.objects.create(
        day=day,
        name=name,
        sets=ex_data.get('sets', 3),
        reps=reps,
        rest_seconds=ex_data.get('rest_seconds'),
        notes=_clean_exercise_notes(_exercise_note(ex_data, name, notes_by_name)),
        order=order,
        measurement_type=exercise_types.normalize(
            ex_data.get('measurement_type'),
            name,
            day_name=getattr(day, 'name', None),
            reps=reps,
        ),
        composite=_composite_for(day, ex_data.get('superset_group'),
                                 ex_data.get('rest_seconds')),
    )


def _incoming_days(data):
    """
    The payload's days with their week numbers, across all three wire shapes.

    'weeks' (legacy whole-plan), 'week' (one week, per-week generation) and
    'days' (older single week). The old PUT branch handled only two of the
    three and raised KeyError on 'week'.
    """
    if 'weeks' in data:
        for week_idx, week_days in enumerate(data['weeks'], start=1):
            for day_data in week_days:
                yield week_idx, day_data
        return
    for day_data in (data.get('week') or data.get('days') or []):
        yield day_data.get('week_number', 1), day_data


def _looks_like_a_rename(old_name, new_name):
    """
    True when two names at the same position are the same movement renamed.

    `same_movement` is exact token-set identity -- correct for reuniting
    history, too strict here. The model freely writes "Barbell Bench Press
    (Flat)" for "Barbell Bench Press", and a strict comparison reads that as a
    replacement. A subset relation covers the qualifier case while keeping a
    genuinely different movement out: "Barbell Bench Press" and "Machine
    Incline Press" have no subset relation, so that stays a replace.

    This distinction is not cosmetic. If a replacement were treated as a
    rename, the row would keep its pk, its SetLogs would stay attached, and
    upgrade step 9 would then rewrite `SetLog.exercise_name` to match the new
    name -- silently relabelling bench-press history as machine-press history.
    A replace orphans the FK instead, which keeps the logged rows and their
    denormalised `exercise_name` intact for history lookups by name.
    """
    if exercise_names.same_movement(old_name, new_name):
        return True
    old_tokens = set(exercise_names.tokens(old_name))
    new_tokens = set(exercise_names.tokens(new_name))
    if not old_tokens or not new_tokens:
        return False
    return old_tokens <= new_tokens or new_tokens <= old_tokens


def _seed_composite_cache(day, incoming, matches):
    """
    Pre-load `_composite_for`'s cache with the containers a group already uses.

    Without this, a grouping that did not change still gets a brand-new
    `Composite` row on every edit, because the wire format carries only a
    group integer and has no way to name the container it means.
    """
    groups = {}
    for ex_data, matched in zip(incoming, matches):
        group = ex_data.get('superset_group')
        if group is None:
            continue
        groups.setdefault(group, []).append(matched)

    cache = {}
    for group, members in groups.items():
        ids = {m.composite_id for m in members if m is not None and m.composite_id}
        if len(ids) != 1:
            continue                      # split, merged or brand new -- rebuild
        composite = Composite.objects.filter(id=ids.pop()).first()
        if composite is not None:
            cache[group] = composite
    day._composite_cache = cache


def _prune_composites(day):
    """
    Drop containers that no longer hold a group, and renumber the survivors.

    A composite with one member is not a superset; `_validate_superset_groups`
    already strips those from the payload, so one left here means the edit
    removed a member.
    """
    survivors = []
    for composite in day.composites.all():
        members = list(composite.exercises.all())
        if len(members) < 2:
            Exercise.objects.filter(composite=composite).update(composite=None)
            composite.delete()
        else:
            survivors.append((min(m.order for m in members), composite))

    for index, (_, composite) in enumerate(sorted(survivors, key=lambda p: p[0])):
        if composite.order != index:
            composite.order = index
            composite.save(update_fields=['order'])


def _update_exercise(exercise, day, ex_data, name, order, notes_by_name=None):
    """
    The in-place twin of `_create_exercise` -- same fields, same server-side
    decisions, same single path for `measurement_type`. Kept adjacent to it so
    a field added to one is obviously missing from the other.
    """
    reps = exercise_types.normalize_reps(str(ex_data.get('reps', '10')))
    exercise.name = name
    exercise.sets = ex_data.get('sets', 3)
    exercise.reps = reps
    exercise.rest_seconds = ex_data.get('rest_seconds')
    exercise.notes = _clean_exercise_notes(
        _exercise_note(ex_data, name, notes_by_name))
    exercise.order = order
    exercise.measurement_type = exercise_types.normalize(
        ex_data.get('measurement_type'),
        name,
        day_name=getattr(day, 'name', None),
        reps=reps,
    )
    exercise.composite = _composite_for(day, ex_data.get('superset_group'),
                                        ex_data.get('rest_seconds'))
    exercise.save()
    return exercise


def _apply_day_exercises(day, incoming, notes_by_name=None):
    """
    Reconcile one day's exercises with the payload, reusing rows where we can.

    Three matching passes, in this order:

      1. same position AND same movement -- the overwhelmingly common case
      2. same movement at a different position -- a reorder
      3. same position, a renamed movement (see `_looks_like_a_rename`)

    Position is a co-primary key rather than a tiebreak because the model
    regenerates whole days and varies names between weeks; matching on name
    alone reads a qualifier change as a delete plus a create and throws the
    row's identity away.

    Returns the renames it applied, so the caller can report them.
    """
    existing = list(day.exercises.order_by('order'))
    names = [exercise_names.canonical(str(ex_data['name']).strip())
             for ex_data in incoming]
    matches = [None] * len(incoming)
    claimed = set()

    for index, name in enumerate(names):
        if index < len(existing) and existing[index].id not in claimed \
                and exercise_names.same_movement(existing[index].name, name):
            matches[index] = existing[index]
            claimed.add(existing[index].id)

    for index, name in enumerate(names):
        if matches[index] is not None:
            continue
        for candidate in existing:
            if candidate.id in claimed:
                continue
            if exercise_names.same_movement(candidate.name, name):
                matches[index] = candidate
                claimed.add(candidate.id)
                break

    renames = []
    for index, name in enumerate(names):
        if matches[index] is not None or index >= len(existing):
            continue
        candidate = existing[index]
        if candidate.id in claimed or not _looks_like_a_rename(candidate.name, name):
            continue
        matches[index] = candidate
        claimed.add(candidate.id)
        renames.append((candidate.name, name))

    # Remove dropped rows before writing orders, so no unique/order collision
    # can occur mid-pass. SetLog rows survive this: `SetLog.exercise` is
    # SET_NULL and `exercise_name` is denormalised, so history looked up by
    # name is unaffected by an exercise leaving the plan.
    for candidate in existing:
        if candidate.id not in claimed:
            candidate.delete()

    _seed_composite_cache(day, incoming, matches)

    for index, ex_data in enumerate(incoming):
        if matches[index] is None:
            _create_exercise(day, ex_data, index, notes_by_name)
        else:
            _update_exercise(matches[index], day, ex_data, names[index],
                             index, notes_by_name)

    _prune_composites(day)
    return renames


def _payload_weeks(data):
    """The week numbers a payload actually covers."""
    return {week for week, _day in _incoming_days(data)}


def _apply_plan_diff(plan, data, notes_by_name=None, scope_weeks=None):
    """
    Apply a whole-plan payload by mutating the plan's existing rows.

    This replaced `plan.days.all().delete()` followed by a full rebuild, which
    was the most destructive line in the codebase and ran on EVERY AI chat plan
    edit. Deleting the days cascaded `Composite` (every superset in the plan),
    and SET_NULL'd both `SetLog.exercise` (every logged set orphaned from the
    movement it was performed on) and `WorkoutSession.exercise_day`, while
    `WorkoutDay.last_completed_at` went with the row. None of it was visible in
    the UI, and upgrade step 9 deliberately leaves orphans alone, so the damage
    accumulated permanently.

    It is also why an exercise could "disappear" after an edit: the server
    rebuilt the plan from whatever JSON came back, so anything the model
    omitted was deleted along with its history. That is a server behaviour, not
    a model failure, and no better model or confirmation flow fixes it.

    Days are matched on (week_number, day_number); exercises within a day by
    `_apply_day_exercises`. Caller is responsible for the transaction.

    `scope_weeks` limits deletion to the weeks named, so a payload carrying
    ONE week leaves the other seven alone. Without it, a week-scoped edit
    would delete every week it did not mention -- which is why chat has always
    had to send and re-emit the whole plan: 8 weeks is ~32,000 tokens in and
    ~32,000 back out for a one-exercise change, and every one of those 56
    re-emitted days is a chance for the model to drop something.

    Omitted (the default) keeps whole-plan semantics, which is what the
    legacy PUT means by a plan replace.

    Returns the renames applied, as (old_name, new_name) pairs.
    """
    existing_days = {(d.week_number, d.day_number): d for d in plan.days.all()}
    seen = set()
    renames = []
    order_counter = 0

    for week_number, day_data in _incoming_days(data):
        key = (week_number, day_data['day_number'])
        day = existing_days.get(key)
        if day is None:
            day = _create_day(plan, day_data, week_number, order_counter)
        else:
            day.name = day_data['name']
            day.focus = day_data.get('focus', '')
            day.is_rest_day = day_data.get('is_rest_day', False)
            day.order = order_counter
            day.save(update_fields=['name', 'focus', 'is_rest_day', 'order'])
        seen.add(key)
        order_counter += 1
        renames.extend(_apply_day_exercises(
            day, day_data.get('exercises', []), notes_by_name))

    scope = set(scope_weeks) if scope_weeks is not None else None
    for key, day in existing_days.items():
        if key in seen:
            continue
        if scope is not None and key[0] not in scope:
            continue                  # a week this payload does not speak for
        day.delete()

    return renames



# ---------------------------------------------------------------------------
# Plan changes: draft -> confirm -> apply -> verify
# ---------------------------------------------------------------------------
#
# Real @api_view decorators here, unlike chat_message_stream where
# @permission_classes sits on a plain Django view and DRF never reads it. That
# one is gated by a hand-rolled TokenAuthentication block in the body; do not
# copy the shape.

def _owned_plan(request, plan_id):
    return WorkoutPlan.objects.filter(pk=plan_id, user=request.user).first()


def _pending_change(plan):
    """
    The newest draft on this plan that can still be applied, or None.

    STALE DRAFTS ARE NOT OFFERED. `base_hash` is a digest of the plan as it
    stood when the draft was made, and apply refuses on a mismatch -- so
    offering one would put up a Confirm button that can only fail. A draft the
    plan has moved past is not a pending decision, it is history.

    Shaped exactly like the `proposed_change` payload on the chat `done`
    frame, so one card renders either, and a draft found on load is
    indistinguishable from one just proposed.
    """
    change = (PlanChange.objects
              .filter(plan=plan, status=PlanChange.PROPOSED)
              .order_by('-created_at').first())
    if change is None:
        return None
    digest = plan_changes.plan_digest(plan_changes.snapshot_plan(plan))
    if digest != change.base_hash:
        return None
    return {
        'change_id': str(change.id),
        'plan_id': str(plan.id),
        'needs_confirmation': True,
        'applied': False,
        'warnings': change.warnings,
        'draft': change.draft,
        'keep_list': change.keep_list,
    }


# How far back to look for an answerable draft when no plan is named.
# Deep enough to see past a run of drafts the plan has moved past, shallow
# enough that the digest work stays bounded.
_PENDING_SCAN = 20


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def workout_pending_change(request):
    """
    The draft this user still has to answer, on whichever plan it belongs to.

    The plan-scoped GET below needs a plan id. The main chat page does not
    have one: a proposal made there can target any plan -- including one that
    is not active -- and the page only learns which from the draft itself. So
    a draft proposed in chat survived exactly one render, and was afterwards
    reachable only from the workout drawer, which is not where it was made.
    Reload the page, switch chats, or come back tomorrow, and the Confirm
    button was gone while the draft sat here perfectly applicable.

    Only ONE draft is offered, the newest answerable one. Two outstanding
    drafts cannot both be confirmed -- applying either makes the other stale
    -- so a list would be a list of buttons that mostly fail.
    """
    recent = (PlanChange.objects
              .filter(plan__user=request.user, status=PlanChange.PROPOSED)
              .select_related('plan')
              .order_by('-created_at')[:_PENDING_SCAN])
    checked = set()
    for change in recent:
        if change.plan_id in checked:
            continue
        checked.add(change.plan_id)
        pending = _pending_change(change.plan)
        if pending is not None:
            return Response({'proposed_change': pending})
    return Response({'proposed_change': None})


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def workout_plan_snapshot(request, plan_id):
    """The plan's full recorded contents, optionally scoped to ?weeks=1,2."""
    plan = _owned_plan(request, plan_id)
    if plan is None:
        return Response(status=status.HTTP_404_NOT_FOUND)

    weeks = request.GET.get('weeks')
    week_numbers = None
    if weeks:
        try:
            week_numbers = [int(w) for w in weeks.split(',') if w.strip()]
        except ValueError:
            return Response({'detail': 'weeks must be integers'},
                            status=status.HTTP_400_BAD_REQUEST)

    snapshot = plan_changes.snapshot_plan(plan, week_numbers)
    return Response({'snapshot': snapshot,
                     'digest': plan_changes.plan_digest(snapshot)})


@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
def workout_plan_propose_change(request, plan_id):
    """
    GET the draft still awaiting confirmation; POST records a new one.

    GET exists because a recorded draft used to be reachable from exactly one
    place: the React state of the turn that proposed it. Ask the coach one more
    question and the Confirm button was gone, while the draft sat here
    perfectly applicable -- and a draft proposed by anything other than the
    chat page (an agent on the user's own API key, say) could never be
    confirmed at all. A proposal the server is holding has to be answerable.

    POST records a draft. Applies NOTHING.

    The draft is stored verbatim so the verification diff is checked against
    exactly what the user was shown, not against a later re-description of it.
    """
    plan = _owned_plan(request, plan_id)
    if plan is None:
        return Response(status=status.HTTP_404_NOT_FOUND)

    if request.method == 'GET':
        return Response({'proposed_change': _pending_change(plan)})

    # One validator, shared with the agent's propose_plan_change.
    #
    # That tool checked only that the list was non-empty, so the two doors
    # into the same table enforced different rules -- and the laxer one let
    # through drafts that could only ever fail at the confirm button.
    draft = request.data.get('changes')
    try:
        plan_changes.validate_draft(draft, plan=plan)
    except plan_changes.DraftError as exc:
        return Response({'detail': str(exc)},
                        status=status.HTTP_400_BAD_REQUEST)

    keep_list = request.data.get('keep_list') or []
    if not isinstance(keep_list, list):
        return Response({'detail': 'keep_list must be a list'},
                        status=status.HTTP_400_BAD_REQUEST)

    snapshot = plan_changes.snapshot_plan(plan)
    change = PlanChange.objects.create(
        plan=plan,
        draft=draft,
        keep_list=keep_list,
        warnings=plan_changes.library_warnings(draft, user=request.user),
        base_hash=plan_changes.plan_digest(snapshot),
    )
    PlanSnapshot.objects.create(
        plan=plan, change_id=change.id, phase=PlanSnapshot.BEFORE,
        data=snapshot)

    return Response({
        'change_id': str(change.id),
        'draft': change.draft,
        'keep_list': change.keep_list,
        'warnings': change.warnings,
        'needs_confirmation': True,
        'applied': False,
    }, status=status.HTTP_201_CREATED)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def workout_plan_apply_change(request, plan_id, change_id):
    """
    Apply a confirmed draft, then read the plan back and diff it.

    Idempotent: re-sending a confirmed change_id returns the recorded result
    instead of applying twice. A timed-out request that actually succeeded is
    the normal way this happens, and double-applying would be a silent edit
    the user never approved.
    """
    plan = _owned_plan(request, plan_id)
    if plan is None:
        return Response(status=status.HTTP_404_NOT_FOUND)

    # The payload is BUILT from the recorded draft, not supplied by the
    # caller. The model never re-emits the plan: that was the original
    # failure, where chat was shown all eight weeks and asked to return all
    # eight, so one dropped line in a 56-day reply deleted an exercise and its
    # history. An exercise the draft does not mention cannot be dropped here,
    # because nothing re-states it.
    #
    # A caller MAY still pass an explicit plan (the legacy chat block path),
    # in which case it is validated as before.
    # Day-level operations -- renaming a day, moving it to another slot in
    # the week -- are carried out on the WorkoutDay rows FIRST, inside the
    # same transaction, and the exercise payload is then built from the plan
    # as they left it. Two reasons that order is not arbitrary:
    #
    #   * a draft may rename a day and then change an exercise on it, and the
    #     exercise half has to be able to find the day; and
    #   * a move must not travel as payload content. Days are matched on
    #     (week_number, day_number), so a payload that swapped two days'
    #     contents would hand one day's exercises to the other day's row and
    #     orphan every SetLog behind them.
    #
    # The whole block is one atomic unit so a draft that fails validation
    # halfway cannot leave the week reordered and the exercises unchanged.
    #
    # The row is LOCKED for the whole operation, checks included.
    #
    # `is_applied` and the staleness digest used to be plain reads outside
    # any transaction, so two confirms landing together -- a double tap, or
    # a client retrying an apply that had actually succeeded but timed out
    # -- both saw `proposed`, both passed the digest check, and both
    # applied. For an `add` that puts the exercise in the plan twice. The
    # docstring promised idempotence and delivered it only against
    # SEQUENTIAL retries, which is also all the test covered.
    #
    # Holding the lock across the mutation rather than claiming the row up
    # front matters: a draft that fails validation halfway must roll back
    # to `proposed`, not sit there marked applied with nothing applied.
    try:
        with transaction.atomic():
            change = (PlanChange.objects.select_for_update()
                      .filter(pk=change_id, plan=plan).first())
            if change is None:
                return Response(status=status.HTTP_404_NOT_FOUND)

            if change.is_applied:
                return Response({
                    'change_id': str(change.id),
                    'applied': True,
                    'already_applied': True,
                    'verification_diff': change.verification_diff,
                })

            before = plan_changes.snapshot_plan(plan)
            if plan_changes.plan_digest(before) != change.base_hash:
                # The plan moved on since the draft was made. Applying
                # anyway would overwrite work the user never saw.
                return Response({
                    'detail': 'This plan changed since the draft was made. '
                              'Re-propose the change so you can see it '
                              'against the current plan.',
                    'code': 'stale_draft',
                }, status=status.HTTP_409_CONFLICT)

            plan_changes.apply_day_structure(plan, change.draft)

            payload = request.data.get('plan')
            if payload is None:
                payload, _weeks = plan_changes.build_payload(plan, change.draft)
            if not isinstance(payload, dict):
                raise plan_changes.DraftError('plan payload required')
            _validate_plan_json(payload)

            # A draft that speaks for one week must not delete the other
            # seven. The whole point of week-scoped editing is that chat
            # stops sending and re-emitting all 8 weeks (~32,000 tokens each
            # way) to change one exercise -- and every re-emitted day is a
            # chance to drop something.
            scope_weeks = _payload_weeks(payload)
            _apply_plan_diff(plan, payload, scope_weeks=scope_weeks)
            after = plan_changes.snapshot_plan(plan)
            diff = plan_changes.diff_snapshots(
                before, after, approved=change.draft,
                keep_list=change.keep_list)

            PlanSnapshot.objects.create(
                plan=plan, change_id=change.id, phase=PlanSnapshot.AFTER,
                data=after)
            change.status = PlanChange.APPLIED
            change.applied_at = timezone.now()
            change.verification_diff = diff
            change.save(update_fields=['status', 'applied_at',
                                       'verification_diff'])
    except plan_changes.DraftError as exc:
        return Response({'detail': str(exc), 'code': 'bad_draft'},
                        status=status.HTTP_400_BAD_REQUEST)
    except ValueError as exc:
        return Response({'detail': str(exc)},
                        status=status.HTTP_400_BAD_REQUEST)

    return Response({
        'change_id': str(change.id),
        'applied': True,
        'verification_diff': diff,
        # The caller must NOT report success on a non-clean diff. Surfaced as
        # a field rather than left for the caller to derive, so there is one
        # answer to "did this do what was approved".
        'clean': diff['clean'],
    })



@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
def workout_plan_templates(request):
    """
    List the plan templates, or create a plan from one.

    GET returns what is on offer for THIS user: anything contraindicated has
    already been filtered out, because offering someone a barbell-squat
    template the day after they said their knee is injured reads as the app
    having read their note and disagreed.

    POST creates the plan through the same path a generated plan takes, so
    measurement types, canonical names and the field contract are decided by
    the server identically. A separate write path would be a second place for
    those rules to drift.
    """
    templates = plan_templates.available_templates(request.user)

    if request.method == 'GET':
        return Response({'templates': [
            {'key': t['key'], 'name': t['name'], 'summary': t['summary'],
             'description': t['description'],
             'days_per_week': len(t['days']),
             'adjusted': t['adjusted']}
            for t in templates
        ]})

    key = request.data.get('template')
    chosen = next((t for t in templates if t['key'] == key), None)
    if chosen is None:
        return Response({'detail': 'unknown template'},
                        status=status.HTTP_400_BAD_REQUEST)

    weeks = request.data.get('duration_weeks')
    payload = plan_templates.to_plan_payload(
        chosen, duration_weeks=int(weeks) if weeks else 8)
    try:
        _validate_plan_json(payload)
    except ValueError as exc:
        return Response({'detail': str(exc)},
                        status=status.HTTP_400_BAD_REQUEST)

    with transaction.atomic():
        plan = WorkoutPlan.objects.create(
            user=request.user,
            title=payload['title'],
            description=payload['description'],
            duration_weeks=payload['duration_weeks'],
            generated_by_ai=False,
            equipment=_accepted_equipment(payload.get('equipment')),
        )
        for order, day_data in enumerate(payload['week']):
            day = _create_day(plan, day_data, 1, order)
            for i, ex_data in enumerate(day_data.get('exercises', [])):
                _create_exercise(day, ex_data, i)

    return Response(WorkoutPlanDetailSerializer(plan).data,
                    status=status.HTTP_201_CREATED)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def workout_plan_suggest_target(request):
    """Light Gemini call: given user profile + goals, return a recommended measurable target."""
    from .claude import call_claude_json, ClaudeError as _GeminiError

    try:
        profile = request.user.profile
    except Exception:
        profile = None

    preferred_unit = getattr(profile, 'preferred_unit', 'lb') or 'lb'
    age = getattr(profile, 'age', None) if profile else None
    gender = getattr(profile, 'gender', None) if profile else None
    weight_kg = getattr(profile, 'weight_kg', None) if profile else None
    height = getattr(profile, 'height_cm', None) if profile else None

    if weight_kg is not None:
        weight_display = f'{round(weight_kg * 2.20462, 1)}lb' if preferred_unit == 'lb' else f'{weight_kg}kg'
    else:
        weight_display = None

    fitness_goal = request.data.get('fitness_goal', '')
    experience_level = request.data.get('experience_level', '')
    days_per_week = request.data.get('days_per_week', 4)
    duration_weeks = request.data.get('duration_weeks', 8)
    specific_goals = _json_field(request.data.get('specific_goals'), list) or []
    goal_params = _json_field(request.data.get('goal_params'), dict) or {}
    notes = request.data.get('notes', '')
    body_context = request.data.get('body_context', '')

    goal_label_map = {
        'lose_weight': 'lose weight', 'reduce_belly_fat': 'reduce belly fat',
        'build_muscle': 'build muscle', 'run_distance': 'run a distance goal',
        'get_stronger': 'get stronger', 'improve_stamina': 'improve stamina/energy',
        'better_posture': 'improve posture/mobility',
    }
    goal_strs = [goal_label_map.get(g, g) for g in specific_goals]
    if goal_params.get('lose_weight'):
        p = goal_params['lose_weight']
        goal_strs = [f"lose {p.get('amount', '')} {p.get('unit', preferred_unit)}" if 'lose weight' in g else g for g in goal_strs]
    if goal_params.get('run_distance'):
        p = goal_params['run_distance']
        goal_strs = [f"run {p.get('distance', '5K')}" if 'distance' in g else g for g in goal_strs]

    system = (
        'You are a certified personal trainer and sports scientist with 15 years of experience. '
        'Analyze the client profile and goals and return a realistic, motivating, personalized '
        'program target recommendation as JSON only. No markdown, no explanation.\n\n'
        'REALISTIC TARGET RATES:\n'
        '- Weight loss: 0.5-1 kg/week (1-2 lb/week) is healthy. Never recommend exceeding this.\n'
        '- Muscle gain: 0.5-1 kg/month for intermediate, 0.25-0.5 kg/month for advanced.\n'
        '- Running: beginner 0→5K in 6-8 wks; 5K→10K in 6-8 wks; 10K→half marathon in 10-12 wks.\n'
        '- Strength: beginner adds 5 lb/week on main lifts; intermediate 5 lb/month.\n'
        '- Body fat reduction: 0.5-1% per month realistic with resistance training.\n\n'
        'If user has multiple specific goals, pick the single most important measurable target. '
        'Mention secondary goals in the message.\n\n'
        'Return exactly:\n'
        '{\n'
        '  "message": "2-3 sentences, warm and direct. Start with your assessment. State the recommendation with reasoning. End with motivation.",\n'
        '  "program_target": {\n'
        '    "metric": "weight_kg|weight_lb|running_km|running_miles|lift_kg|lift_lb|body_fat_pct",\n'
        '    "label": "Human-readable label e.g. Target weight",\n'
        '    "recommended_value": <number>,\n'
        '    "current_value": <number or null>\n'
        '  }\n'
        '}'
    )

    goal_map = {'lose_fat': 'fat loss', 'build_muscle': 'muscle gain', 'maintain': 'maintenance'}
    primary = goal_map.get(fitness_goal, fitness_goal or 'general fitness')

    user_question = request.data.get('user_question', '')
    previous_recommendation = request.data.get('previous_recommendation', '')

    user_parts = [
        f'Client profile: {age}yo {gender}, current weight {weight_display}, height {height}cm' if all([age, gender, weight_display, height]) else 'Client profile: not provided',
        f'Primary goal: {primary} | Experience: {experience_level or "unknown"}',
        f'Duration: {duration_weeks} weeks, {days_per_week} days/week',
        f'Specific goals: {", ".join(goal_strs)}' if goal_strs else 'No specific secondary goals',
        f'Notes / limitations: {notes}' if notes else '',
        f'Body context: {body_context}' if body_context else '',
        f'Previous recommendation: {previous_recommendation}' if previous_recommendation else '',
        f'User follow-up: {user_question}' if user_question else '',
    ]
    user_prompt = '\n'.join(p for p in user_parts if p)

    try:
        result = call_claude_json(system_prompt=system, user_prompt=user_prompt)
    except _GeminiError as e:
        return Response({'detail': str(e)}, status=status.HTTP_503_SERVICE_UNAVAILABLE)

    return Response(result)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def workout_plan_generate(request):
    from .claude import call_claude_json, ClaudeError as _AIError
    # Vision stays on Gemini; Claude handles the workout JSON.
    from .gemini import call_gemini_vision_text, GeminiError as _GeminiError
    days_per_week = int(request.data.get('days_per_week', 4))
    duration_weeks = int(request.data.get('duration_weeks', 8))
    days_per_week = max(1, min(days_per_week, 7))
    duration_weeks = max(1, min(duration_weeks, 16))
    fitness_goal = request.data.get('fitness_goal', '')
    experience_level = request.data.get('experience_level', '')
    equipment = request.data.get('equipment', '')
    notes = request.data.get('notes', '')
    body_context = request.data.get('body_context', '')  # pre-built text from latest scan

    # If a new photo is uploaded, run a quick body analysis and append it to notes
    photo_file = request.FILES.get('body_photo')
    if photo_file and not body_context:
        try:
            photo_bytes = photo_file.read()
            mime = photo_file.content_type or 'image/jpeg'
            scan_system = 'You are a fitness assessment AI. Briefly describe the person\'s physique, estimated body fat %, muscle development, and any notes relevant for building a workout plan. Be concise — 3-5 sentences.'
            scan_user = 'Analyze this photo and provide a brief physique assessment for workout planning purposes.'
            analysis = call_gemini_vision_text(
                system_prompt=scan_system,
                user_prompt=scan_user,
                image_bytes=photo_bytes,
                mime_type=mime,
            )
            body_context = f'Body photo analysis: {analysis}'
        except Exception:
            pass

    # Coerced because a body photo forces multipart, which stringifies these.
    specific_goals = _json_field(request.data.get('specific_goals'), list) or []
    goal_params = _json_field(request.data.get('goal_params'), dict) or {}
    confirmed_target = _json_field(request.data.get('confirmed_target'), dict)

    try:
        profile = request.user.profile
    except Exception:
        profile = None

    preferred_unit = 'lb'
    try:
        preferred_unit = getattr(profile, 'preferred_unit', 'lb') or 'lb'
    except Exception:
        pass

    # Gather past exercises as context for the AI (not a blocklist — AI decides whether to repeat)
    past_exercises = []
    try:
        for pp in WorkoutPlan.objects.filter(user=request.user).prefetch_related(
                'days__exercises').order_by('-created_at')[:2]:
            for day in pp.days.all():
                for ex in day.exercises.all():
                    if ex.name not in past_exercises:
                        past_exercises.append(ex.name)
    except Exception:
        pass

    try:
        system, user_prompt = _workout_generate_prompt(
            profile, days_per_week, duration_weeks,
            fitness_goal=fitness_goal, experience_level=experience_level,
            equipment=equipment, notes=notes, body_context=body_context,
            preferred_unit=preferred_unit,
            specific_goals=specific_goals, goal_params=goal_params,
            confirmed_target=confirmed_target, past_exercises=past_exercises,
        )
    except Exception as e:
        logger.exception('workout_plan_generate: prompt build failed')
        return Response({'detail': f'Failed to build prompt: {e}'}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    try:
        plan_data = call_claude_json(system_prompt=system, user_prompt=user_prompt)
    # Both providers are in play in this view -- Claude for the plan JSON,
    # Gemini for the body photo -- so both failure types have to be caught.
    except (_AIError, _GeminiError) as e:
        return Response({'detail': str(e)}, status=status.HTTP_503_SERVICE_UNAVAILABLE)

    try:
        _validate_plan_json(plan_data)
    except ValueError as e:
        return Response({'detail': f'AI returned invalid plan: {e}'}, status=status.HTTP_502_BAD_GATEWAY)

    # The old "returned fewer weeks than requested, retry with a stronger
    # prompt" branch is gone: generation now returns ONE week by design, and
    # the rest are prepared as the user reaches them. That retry existed
    # because asking for 8 weeks at once routinely came back short -- a
    # symptom of the output-size problem this change removes.
    #
    # A model that ignores the instruction and returns `weeks` anyway is
    # tolerated: keep week 1 and drop the speculative rest, since weeks 2+
    # generated before the user has trained are exactly what we are replacing.
    plan_data['duration_weeks'] = duration_weeks
    if isinstance(plan_data.get('weeks'), list) and plan_data['weeks']:
        first = plan_data['weeks'][0]
        if isinstance(first, list) and first:
            logger.info('plan generate: model returned %d weeks, keeping week 1',
                        len(plan_data['weeks']))
            plan_data['week'] = first
        plan_data.pop('weeks', None)

    # Attach the confirmed target so the frontend can save it with the plan
    if confirmed_target:
        plan_data['program_target'] = confirmed_target

    # Carry the gym type into the preview so SAVING the plan persists it. The
    # frontend posts the preview object straight back, so this needs no client
    # change -- and without it the answer the user gave is used once for week 1
    # and then lost, leaving every later week generated blind.
    if equipment:
        plan_data['equipment'] = equipment

    return Response(plan_data)


@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
def workout_plans(request):
    if request.method == 'GET':
        plans = WorkoutPlan.objects.filter(user=request.user)
        return Response(WorkoutPlanSerializer(plans, many=True).data)

    # POST — save a plan (from AI preview or manual)
    data = request.data
    try:
        _validate_plan_json(data)
    except ValueError as e:
        return Response({'detail': str(e)}, status=status.HTTP_400_BAD_REQUEST)

    plan = WorkoutPlan.objects.create(
        user=request.user,
        title=data['title'],
        description=data.get('description', ''),
        duration_weeks=data.get('duration_weeks'),
        generated_by_ai=data.get('generated_by_ai', True),
        specific_goal=data.get('specific_goal', ''),
        program_target=data.get('program_target'),
        program_outline=_accepted_outline(data),
        equipment=_accepted_equipment(data.get('equipment')),
    )

    notes_by_name = data.get('exercise_notes') or None

    # Three accepted shapes: 'week' (one week, per-week generation), 'weeks'
    # (legacy whole-plan), 'days' (older single week).
    order_counter = 0
    if 'weeks' in data:
        for week_idx, week_days in enumerate(data['weeks'], start=1):
            for day_data in week_days:
                day = _create_day(plan, day_data, week_idx, order_counter)
                order_counter += 1
                for j, ex_data in enumerate(day_data.get('exercises', [])):
                    _create_exercise(day, ex_data, j, notes_by_name)
    else:
        for day_data in (data.get('week') or data.get('days') or []):
            day = _create_day(plan, day_data, day_data.get('week_number', 1),
                              order_counter)
            order_counter += 1
            for j, ex_data in enumerate(day_data.get('exercises', [])):
                _create_exercise(day, ex_data, j, notes_by_name)

    import threading
    threading.Thread(target=_bg_cache_plan_guides, args=(plan.id,), daemon=True).start()

    return Response(WorkoutPlanDetailSerializer(plan).data, status=status.HTTP_201_CREATED)


@api_view(['GET', 'PATCH', 'PUT', 'DELETE'])
@permission_classes([IsAuthenticated])
def workout_plan_detail(request, plan_id):
    plan = get_object_or_404(WorkoutPlan, pk=plan_id, user=request.user)

    if request.method == 'GET':
        return Response(WorkoutPlanDetailSerializer(plan).data)

    if request.method == 'PATCH':
        if 'title' in request.data:
            plan.title = request.data['title']
        if 'description' in request.data:
            plan.description = request.data['description']
        plan.save()
        return Response(WorkoutPlanSerializer(plan).data)

    if request.method == 'PUT':
        data = request.data
        try:
            _validate_plan_json(data)
        except ValueError as e:
            return Response({'detail': str(e)}, status=status.HTTP_400_BAD_REQUEST)

        with transaction.atomic():
            plan.title = data['title']
            plan.description = data.get('description', '')
            plan.duration_weeks = data.get('duration_weeks', plan.duration_weeks)
            plan.save()

            # Mutate the existing rows rather than deleting and rebuilding.
            # The rebuild cascaded every Composite in the plan and orphaned
            # every logged set from its exercise, on every AI chat edit. See
            # `_apply_plan_diff`.
            renames = _apply_plan_diff(plan, data)
            for old_name, new_name in renames:
                logger.info('plan %s: renamed %r -> %r',
                            plan.id, old_name, new_name)
        return Response(WorkoutPlanDetailSerializer(plan).data)

    plan.delete()
    return Response(status=status.HTTP_204_NO_CONTENT)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def workout_plan_activate(request, plan_id):
    plan = get_object_or_404(WorkoutPlan, pk=plan_id, user=request.user)
    from django.utils import timezone as _tz
    WorkoutPlan.objects.filter(user=request.user, is_active=True).update(is_active=False)
    plan.is_active = True
    plan.activated_at = _tz.now()
    plan.save(update_fields=['is_active', 'activated_at'])
    return Response(WorkoutPlanSerializer(plan).data)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def workout_plan_advance_week(request, plan_id):
    plan = get_object_or_404(WorkoutPlan, pk=plan_id, user=request.user)
    from django.db.models import Max as _Max
    day_max = plan.days.aggregate(m=_Max('week_number'))['m'] or 1
    max_week = max(day_max, plan.duration_weeks or 1)
    if plan.current_week >= max_week:
        # The program is over. This used to set `goal_check_in_shown` right
        # here, which is why nothing ever happened: the flag that gates the
        # check-in was marked "shown" by the very event that should have
        # raised it, and the check-in itself was never built at all --
        # `ProgramCheckin` has been a table with no code since migration
        # 0020. Reported 1 Dec: "Nothing happens on program complete. What
        # happened on progress questions and stuff?"
        #
        # The flag is now set where it means something: when the client has
        # actually answered, or dismissed, the check-in.
        _mark_program_finished(plan)
        return Response({'detail': 'Program complete',
                         'current_week': plan.current_week,
                         'program_complete': True})
    plan.current_week += 1
    plan.current_day_order = 0
    plan.save(update_fields=['current_week', 'current_day_order'])
    return Response(WorkoutPlanSerializer(plan).data)


# ---------------------------------------------------------------------------
# The end of a program.
#
# Reported 1 Dec: "Nothing happens on program complete. What happened on
# progress questions and stuff? No way to see the actual workout card as
# done. Nothing."
#
# Nothing happened because nothing was built. `ProgramCheckin` shipped as an
# empty table in migration 0020, `goal_check_in_shown` shipped beside it, and
# the only line that ever touched the flag was in `advance_week` -- which set
# it to True at the exact moment the check-in should have appeared. The
# client's single toast was the whole feature.
#
# What a check-in has to answer is "did eight weeks of this do anything",
# and the app already holds the evidence: every set that was logged. So the
# summary is computed from set logs rather than asked for, and the only
# things asked are the ones only the client knows -- how it felt, and
# whether the goal was met.
# ---------------------------------------------------------------------------

def _session_in_plan(plan):
    """Sessions belonging to one program: the stamp, else the old chain."""
    from django.db.models import Q
    return Q(plan=plan) | Q(plan__isnull=True, exercise_day__plan=plan)


def _in_plan(plan):
    """
    Sets belonging to one program.

    The recorded stamp first (0064), falling back to the FK chain for sets
    logged before it that the backfill could not resolve. Both, because
    neither alone is complete: old rows may have no stamp, and a row whose
    Exercise was edited away has no chain.
    """
    from django.db.models import Q
    return Q(plan=plan) | Q(plan__isnull=True, exercise__day__plan=plan)


def _last_week_of(plan):
    """The last week the plan has, by its rows or its stated duration."""
    from django.db.models import Max as _Max
    day_max = plan.days.aggregate(m=_Max('week_number'))['m'] or 1
    return max(day_max, plan.duration_weeks or 1)


def program_is_finished(plan):
    """
    Whether every training day of the plan's last week is done.

    The same rule the plan page draws the finished state from, so the
    client and the server cannot disagree about whether a program is over.
    Rest days do not count: a program whose last week ends in two rest days
    is over when the training stops, not two days later.
    """
    if plan is None:
        return False
    last_week = _last_week_of(plan)
    if (plan.current_week or 1) < last_week:
        return False
    training = [d for d in plan.days.all()
                if d.week_number == last_week and not d.is_rest_day]
    return bool(training) and all(d.last_completed_at for d in training)


def _mark_program_finished(plan):
    """
    Move a finished program into the past, once.

    Called where a program can become finished rather than from a single
    place, because there are three: finishing the last workout (the usual
    way, and the one the report meant by "right on finishing"), pressing
    End week on the last week, and answering the check-in.

    `is_active` is deliberately NOT cleared -- see the field's comment on
    the model. Best-effort: this must never be the reason completing a
    workout fails.
    """
    if plan is None or plan.completed_at:
        return False
    try:
        if not program_is_finished(plan):
            return False
        from django.utils import timezone as tz
        plan.completed_at = tz.now()
        plan.save(update_fields=['completed_at'])
        return True
    except Exception as exc:
        logger.warning('could not mark plan %s finished: %s',
                       getattr(plan, 'id', '?'), exc)
        return False


#: The unit each program_target metric is measured in.
#:
#: `program_target` is set when the plan is created -- the AI proposes it and
#: the client confirms -- as {metric, label, recommended_value,
#: current_value}. That is the goal AND the starting measurement, which is
#: the one start-to-end pair the client cannot get from their set logs.
_TARGET_UNITS = {
    'weight_kg': 'kg', 'weight_lb': 'lb',
    'body_fat_pct': '%',
    'running_km': 'km', 'running_miles': 'mi',
    'lift_kg': 'kg', 'lift_lb': 'lb',
}


def _known_latest(user, metric):
    """
    The newest value the app already holds for a target metric, or None.

    So the question reads "is this still right?" rather than sending the
    client off to find a number the app could have offered.
    """
    try:
        if metric in ('weight_kg', 'weight_lb'):
            kg = getattr(getattr(user, 'profile', None), 'weight_kg', None)
            if kg:
                return (round(kg / KG_PER_LB, 1) if metric == 'weight_lb'
                        else round(kg, 1))
        if metric == 'body_fat_pct':
            scan = (BodyScanResult.objects
                    .filter(user=user, body_fat_pct__isnull=False)
                    .order_by('-created_at').first())
            if scan:
                return round(scan.body_fat_pct, 1)
    except Exception:
        pass
    return None


def _target_progress(user, plan):
    """
    The goal set at the start, and where it stands.

    This is what the check-in was missing. The first version asked how the
    body felt and whether the goal was met as a yes/no, and reported
    first-to-last weight per lift -- all of it computed or subjective, none
    of it the measurement the program was actually aimed at. A target of
    191.9 lb from a start of 196.9 is answered by one number, and only the
    client has it.

    `latest_value` is what they have already told us for THIS plan;
    `known_value` is the app's own last reading, offered as the default.
    """
    target = plan.program_target if isinstance(plan.program_target, dict) else None
    if not target:
        return None
    metric = (target.get('metric') or '').strip()
    goal = target.get('recommended_value')
    start = target.get('current_value')
    if goal is None:
        return None

    answered = (ProgramCheckin.objects
                .filter(plan=plan, metric=metric, end_value__isnull=False)
                .order_by('-created_at').first())

    return {
        'metric': metric,
        'label': target.get('label') or 'Target',
        'unit': _TARGET_UNITS.get(metric, ''),
        'start_value': start,
        'target_value': goal,
        'latest_value': answered.end_value if answered else None,
        'known_value': _known_latest(user, metric),
        # Which way is progress. Read from the target itself rather than
        # from the metric name, because "target weight" is a cut for one
        # client and a bulk for the next.
        'lower_is_better': (start is not None and goal < start),
    }


#: How many lifts the summary reports progress on. More than this and the
#: card becomes a spreadsheet; the point is the headline.
_SUMMARY_LIFTS = 6


def _program_lift_progress(user, plan, unit):
    """
    First-to-last working weight for the lifts this plan actually trained.

    Grouped by canonical name, so "Lat Pulldown" and "Lat Pull-Down" are one
    lift and not two half-histories -- the same aliasing that made a plan
    edit drop four exercises silently.

    Only sets logged against THIS plan's rows count. A lift carried over
    from a previous program would otherwise show its whole career here and
    credit this program with it.
    """
    rows = (
        SetLog.objects
        .filter(_in_plan(plan), workout_session__user=user,
                is_completed=True, weight_kg__isnull=False,
                weight_kg__gt=0)
        .values('exercise_name', 'weight_kg', 'reps_completed',
                'week_number', 'workout_session__started_at')
        .order_by('workout_session__started_at')
    )

    started = plan.activated_at or plan.created_at

    def week_of(when, recorded=None):
        """
        Which week of the program a session falls in.

        Reported: "these numbers of +5 and +10 seem to be from week 7 to
        week 8 and not from week 1 to 8." Half right, and the useful half:
        the first T-Bar Row set in that plan was logged in week 5, because
        the lift was not in the plan's earlier weeks at all. So first-to-last
        was a real number over a span the card never stated, and a reader
        reasonably assumed it meant the whole program.

        Reporting the span is the fix. Hiding a lift that joined late would
        throw away real progress, and stretching it back to week 1 would
        invent a starting weight that was never lifted.

        From the stamp written at log time where there is one; the date
        arithmetic is only for sets logged before 0064. Counting calendar
        weeks from the plan's start gets it wrong for anyone who trained
        ahead of or behind the schedule, which is most people.
        """
        if recorded:
            return recorded
        if not started or not when:
            return None
        week = int((when - started).days // 7) + 1
        return max(1, min(week, plan.duration_weeks or week))

    by_lift = {}
    for row in rows:
        name = row['exercise_name'] or ''
        canonical = exercise_names.canonical(name)
        slot = by_lift.setdefault(exercise_names.key(canonical), {
            'name': canonical, 'first': None, 'last': None, 'sets': 0,
            'first_week': None, 'last_week': None,
        })
        slot['sets'] += 1
        when = row['workout_session__started_at']
        week = week_of(when, row.get('week_number'))
        if slot['first'] is None:
            slot['first'] = row['weight_kg']
            slot['first_week'] = week
        slot['last'] = row['weight_kg']
        slot['last_week'] = week

    def to_unit(kg):
        return round(kg / KG_PER_LB, 1) if unit == 'lb' else round(kg, 1)

    out = []
    for slot in by_lift.values():
        # One session is not a trend, and a lift that was logged once tells
        # the client nothing about eight weeks.
        if slot['sets'] < 2 or slot['first'] is None:
            continue
        start, end = to_unit(slot['first']), to_unit(slot['last'])
        out.append({
            'metric': slot['name'],
            'start_value': start,
            'end_value': end,
            'change': round(end - start, 1),
            'sets': slot['sets'],
            'first_week': slot['first_week'],
            'last_week': slot['last_week'],
        })

    # Biggest gain first; the lifts that went nowhere are still shown, below.
    out.sort(key=lambda r: (-(r['change']), -r['sets']))
    return out[:_SUMMARY_LIFTS]


def _program_summary(user, plan):
    """What the program actually produced, from the logs it produced."""
    unit = _user_unit(user)

    sessions = (
        WorkoutSession.objects
        .filter(_session_in_plan(plan), user=user, is_completed=True)
    )
    workouts = sessions.count()

    sets = SetLog.objects.filter(
        _in_plan(plan), workout_session__user=user, is_completed=True)
    set_count = sets.count()

    volume_kg = 0.0
    for row in sets.values('weight_kg', 'reps_completed'):
        if row['weight_kg'] and row['reps_completed']:
            volume_kg += row['weight_kg'] * row['reps_completed']
    volume = (round(volume_kg / KG_PER_LB) if unit == 'lb'
              else round(volume_kg))

    planned = (
        WorkoutDay.objects
        .filter(plan=plan, is_rest_day=False)
        .count()
    )

    return {
        'plan_id': str(plan.id),
        'title': plan.title,
        'weeks': plan.duration_weeks or plan.current_week or 0,
        'workouts_completed': workouts,
        'workouts_planned': planned,
        'sets_completed': set_count,
        'volume': volume,
        'unit': unit,
        'specific_goal': plan.specific_goal or '',
        'program_target': plan.program_target or None,
        'lifts': _program_lift_progress(user, plan, unit),
        'target': _target_progress(user, plan),
        'checked_in': plan.goal_check_in_shown,
        'completed_at': plan.completed_at,
    }


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def workout_plan_summary(request, plan_id):
    """The end-of-program numbers. Read-only, and safe to call at any time."""
    plan = get_object_or_404(WorkoutPlan, pk=plan_id, user=request.user)
    return Response(_program_summary(request.user, plan))


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def workout_plan_checkin(request, plan_id):
    """
    Record the client's answers, and only now mark the check-in done.

    A dismissal (`{"dismissed": true}`) closes the card without storing an
    opinion the client did not give. Either way the flag is set here, which
    is the one place that can honestly claim the check-in was shown.
    """
    plan = get_object_or_404(WorkoutPlan, pk=plan_id, user=request.user)

    if not request.data.get('dismissed'):
        notes = (request.data.get('notes') or '').strip()
        felt = (request.data.get('felt') or '').strip()
        met_goal = request.data.get('met_goal')

        # The number the whole program was aimed at. Stored against the
        # target's own metric with the starting measurement beside it, which
        # is what `ProgramCheckin.start_value`/`end_value` were added for in
        # migration 0020 and what nothing had ever written.
        target = _target_progress(request.user, plan)
        reading = request.data.get('target_value')
        if target and reading not in (None, ''):
            try:
                reading = float(reading)
            except (TypeError, ValueError):
                return Response(
                    {'target_value': 'Must be a number.'},
                    status=status.HTTP_400_BAD_REQUEST)
            ProgramCheckin.objects.create(
                user=request.user, plan=plan, metric=target['metric'],
                start_value=target['start_value'], end_value=reading)
            # A current weight belongs on the profile too, or it is stranded
            # in a check-in row and the next plan is still targeted off the
            # old reading.
            if target['metric'] in ('weight_kg', 'weight_lb'):
                try:
                    profile = request.user.profile
                    profile.weight_kg = (reading * KG_PER_LB
                                         if target['metric'] == 'weight_lb'
                                         else reading)
                    profile.save(update_fields=['weight_kg'])
                except Exception as exc:
                    logger.warning('could not store weight from check-in: %s',
                                   exc)

        reflection = []
        if felt:
            reflection.append('Felt: %s' % felt)
        if met_goal is not None:
            reflection.append('Met the goal: %s'
                              % ('yes' if met_goal else 'not yet'))
        if notes:
            reflection.append(notes)

        if reflection:
            ProgramCheckin.objects.create(
                user=request.user, plan=plan, metric='reflection',
                notes='\n'.join(reflection))

        # The measured half, stored beside the answers so the numbers that
        # were on screen when they answered are the numbers kept. Recomputing
        # later would re-read a plan that may since have been edited -- the
        # same reason `SetLog.target_reps` is written rather than followed.
        for lift in _program_lift_progress(request.user, plan,
                                           _user_unit(request.user)):
            ProgramCheckin.objects.create(
                user=request.user, plan=plan, metric=lift['metric'],
                start_value=lift['start_value'],
                end_value=lift['end_value'])

    if not plan.goal_check_in_shown:
        plan.goal_check_in_shown = True
        plan.save(update_fields=['goal_check_in_shown'])
    _mark_program_finished(plan)

    return Response(_program_summary(request.user, plan))


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def workout_plan_mark_rest_day(request, plan_id):
    from django.utils import timezone as tz
    plan = get_object_or_404(WorkoutPlan, pk=plan_id, user=request.user)
    day_id = request.data.get('day_id')
    if not day_id:
        return Response({'detail': 'day_id is required.'}, status=status.HTTP_400_BAD_REQUEST)
    day = get_object_or_404(WorkoutDay, pk=day_id, plan=plan)
    day.last_completed_at = tz.now()
    day.save(update_fields=['last_completed_at'])

    week_days = list(WorkoutDay.objects.filter(plan=plan, week_number=plan.current_week).order_by('day_number'))
    current_idx = next((i for i, d in enumerate(week_days) if d.id == day.id), plan.current_day_order)
    next_idx = min(current_idx + 1, len(week_days) - 1)
    plan.current_day_order = next_idx
    plan.save(update_fields=['current_day_order'])
    return Response(WorkoutPlanSerializer(plan).data)


@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
def workout_sessions(request):
    if request.method == 'GET':
        sessions = WorkoutSession.objects.filter(user=request.user)[:50]
        return Response(WorkoutSessionListSerializer(sessions, many=True).data)

    day_id = request.data.get('exercise_day_id')
    if not day_id:
        return Response({'detail': 'exercise_day_id is required.'}, status=status.HTTP_400_BAD_REQUEST)

    day = get_object_or_404(WorkoutDay, pk=day_id, plan__user=request.user)
    force = request.data.get('force', False)

    # Resume if there's an incomplete session for this exact day
    same_day = WorkoutSession.objects.filter(
        user=request.user, exercise_day=day, is_completed=False
    ).first()
    if same_day:
        return Response(_session_data(same_day))

    # Warn if there's an incomplete session for a different day (unless force=true)
    if not force:
        other = WorkoutSession.objects.filter(
            user=request.user, is_completed=False
        ).exclude(exercise_day=day).select_related('exercise_day__plan').first()
        if other:
            # Auto-clean orphaned sessions (day deleted or plan no longer active)
            day_belongs_to_active_plan = (
                other.exercise_day is not None and
                other.exercise_day.plan.user == request.user
            )
            if not day_belongs_to_active_plan:
                other.is_completed = True
                other.save(update_fields=['is_completed'])
            else:
                conflict_name = other.day_name or (
                    other.exercise_day.name if other.exercise_day else 'a previous session'
                )
                data = WorkoutSessionSerializer(other).data
                data['already_active'] = True
                data['conflict_day_name'] = conflict_name
                return Response(data, status=status.HTTP_200_OK)

    # `plan` is stamped here for the same reason `day_name` is: the day row
    # it points at does not survive a week being regenerated.
    session = WorkoutSession.objects.create(
        user=request.user, exercise_day=day, day_name=day.name,
        plan=day.plan)

    # Track current day in plan
    plan = day.plan
    week_days = list(WorkoutDay.objects.filter(plan=plan, week_number=plan.current_week).order_by('day_number'))
    idx = next((i for i, d in enumerate(week_days) if d.id == day.id), 0)
    plan.current_day_order = idx
    plan.save(update_fields=['current_day_order'])

    # Pre-populate set logs from the plan
    for exercise in day.exercises.all():
        for set_num in range(1, exercise.sets + 1):
            SetLog.objects.create(
                workout_session=session,
                exercise=exercise,
                exercise_name=exercise.name,
                target_reps=exercise.reps,
                set_number=set_num,
            )

    _record_suggestions(session, _user_unit(request.user))

    return Response(_session_data(session), status=status.HTTP_201_CREATED)


def _record_suggestions(session, unit):
    """
    Stamp each new set with the weight the app is about to recommend.

    Written at session creation, which is when the number is on the screen.
    Writing it at log time would record whatever the suggestion had become
    after the client had already typed something, which is not what they
    were shown.

    Best-effort: a failure here must never stop a workout from starting, and
    an unstamped set simply shows no recommendation later.
    """
    try:
        suggestions = weights.suggest_for_session(session, unit=unit)
    except Exception:
        logger.exception('recording suggestions failed for session %s',
                         session.id)
        return
    for exercise_id, suggestion in (suggestions or {}).items():
        weight_kg = (suggestion or {}).get('weight_kg')
        if weight_kg is None:
            continue
        SetLog.objects.filter(
            workout_session=session, exercise_id=exercise_id
        ).update(suggested_weight_kg=weight_kg)


def _session_data(session, actuals=None):
    """
    The session payload, plus a suggested weight per exercise instance.

    `weight_suggestions` is advisory and lives beside `set_logs`, never in
    them: a suggestion written into a SetLog would become history the next
    suggestion is computed from. Best-effort -- a failure here must never stop
    a workout from opening.
    """
    data = WorkoutSessionSerializer(session).data
    try:
        data['weight_suggestions'] = weights.suggest_for_session(
            session, unit=_user_unit(session.user), actuals=actuals)
    except Exception:
        logger.exception('weight suggestions failed for session %s', session.id)
        data['weight_suggestions'] = {}
    return data


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def workout_session_suggestions(request, session_id):
    """
    Recompute suggestions from today's actuals, including sets the client has
    typed but not saved yet (`actuals`). Read-only: nothing is logged.
    """
    session = get_object_or_404(WorkoutSession, pk=session_id, user=request.user)
    actuals = request.data.get('actuals') or []
    if not isinstance(actuals, list):
        actuals = []
    try:
        suggestions = weights.suggest_for_session(
            session, unit=_user_unit(request.user), actuals=actuals)
    except Exception:
        logger.exception('weight suggestions failed for session %s', session.id)
        suggestions = {}
    return Response({'weight_suggestions': suggestions})


@api_view(['GET', 'PATCH'])
@permission_classes([IsAuthenticated])
def workout_session_detail(request, session_id):
    session = get_object_or_404(WorkoutSession, pk=session_id, user=request.user)

    if request.method == 'GET':
        return Response(_session_data(session))

    if 'is_completed' in request.data and request.data['is_completed']:
        from django.utils import timezone as tz
        session.is_completed = True
        session.completed_at = tz.now()
        if session.exercise_day_id:
            session.exercise_day.last_completed_at = tz.now()
            session.exercise_day.save(update_fields=['last_completed_at'])
    if 'notes' in request.data:
        session.notes = request.data['notes']
    session.save()

    # Finishing the last training day of a week starts the next one generating,
    # so the user does not wait when they get there. Best-effort by design --
    # it must never affect completing a workout.
    if session.is_completed:
        _maybe_autoprepare_next_week(session)
        # "It should go away from workouts page and go into its own past or
        # completed page right on finishing." This is the "on finishing".
        day = session.exercise_day
        _mark_program_finished(getattr(day, 'plan', None) if day else None)

    return Response(WorkoutSessionSerializer(session).data)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def workout_session_log_set(request, session_id):
    session = get_object_or_404(WorkoutSession, pk=session_id, user=request.user)
    if session.is_completed:
        return Response({'detail': 'Session already completed.'}, status=status.HTTP_400_BAD_REQUEST)

    exercise_id = request.data.get('exercise_id')
    set_number = request.data.get('set_number')
    if not exercise_id or set_number is None:
        return Response({'detail': 'exercise_id and set_number are required.'}, status=status.HTTP_400_BAD_REQUEST)

    exercise = get_object_or_404(Exercise, pk=exercise_id, day__plan__user=request.user)

    # Canonicalised here as well as in _create_exercise, because plans created
    # before canonicalisation still carry variant names on the Exercise row and
    # every set logged against them would inherit one.
    canonical_name = exercise_names.canonical(exercise.name)
    log, _ = SetLog.objects.get_or_create(
        workout_session=session,
        exercise=exercise,
        set_number=set_number,
        defaults={'exercise_name': canonical_name},
    )
    log.exercise_name = canonical_name
    # Recorded once: a plan edit later in the session must not rewrite what
    # this set was asked for.
    if not log.target_reps:
        log.target_reps = exercise.reps

    # Which program and which week, stamped at log time for the same reason.
    # The FK chain through `exercise` answers with the plan as it is now and
    # answers nothing at all once a plan edit has deleted the row.
    if log.plan_id is None:
        day = getattr(exercise, 'day', None)
        if day is not None:
            log.plan_id = day.plan_id
            log.week_number = day.week_number

    # Enforce the measurement-type field contract on write. This endpoint
    # previously accepted whatever the client sent, which is how seconds ended up
    # in `weight_kg` for duration exercises. The Exercise row is already loaded
    # above, so there is no excuse not to use it.
    #
    # Start from what is already stored so a partial update stays partial, then
    # overlay only the keys the client actually sent, then coerce. Using a
    # sentinel (rather than `is not None`) means a client CAN clear a field by
    # sending an explicit null.
    incoming = {
        'weight_kg': log.weight_kg,
        'reps_completed': log.reps_completed,
        'duration_seconds': log.duration_seconds,
    }
    for field in exercise_types.ALL_SET_FIELDS:
        if field in request.data:
            incoming[field] = request.data[field]

    coerced = exercise_types.coerce_set_fields(exercise.measurement_type, incoming)
    # Assigned by iterating the contract rather than naming fields, so adding
    # a metric to exercise_types.ALL_SET_FIELDS does not need a change here.
    for _field in exercise_types.ALL_SET_FIELDS:
        setattr(log, _field, coerced[_field])

    if 'is_completed' in request.data:
        log.is_completed = bool(request.data['is_completed'])
    if 'notes' in request.data:
        log.notes = request.data['notes'] or ''
    log.save()
    return Response(SetLogSerializer(log).data)


def _bg_cache_plan_guides(plan_id):
    """Background thread: pre-cache ExerciseGuide for all unique exercises in a plan."""
    import logging as _logging
    _log = _logging.getLogger(__name__)
    try:
        from .claude import call_claude_json, ClaudeError as _GeminiError
        plan = WorkoutPlan.objects.get(pk=plan_id)
        names = list(
            Exercise.objects.filter(day__plan=plan)
            .values_list('name', flat=True).distinct()
        )
        # Skip exercises that already have a generic (user=None) guide cached.
        names = [
            n for n in names
            if not ExerciseGuide.objects.filter(user=None, name__iexact=n).exists()
        ]
        if not names:
            return
        kb = _load_exercise_kb()
        prompt_lines = [
            'Return a JSON array. Each element corresponds to one exercise.',
            'For each exercise return: exercise (the exercise name, copied '
            'EXACTLY as written below), steps (4-6 strings), muscles (2-4 '
            'strings), tips (2-3 strings), category '
            '(squat/push/pull/hinge/core/cardio/other), '
            'kb_key (best matching image library key or null).',
            'The "exercise" field is how each answer is matched back to its '
            'exercise, so copy it verbatim and return one element per '
            'exercise, in order, omitting none.',
            'Prefer the most specific kb_key that contains all words from the exercise name.',
            '', 'Exercises:',
        ]
        for i, name in enumerate(names, 1):
            candidates = _get_kb_candidates(name, top_n=8)
            cands_str = ', '.join(candidates[:6]) if candidates else 'none'
            prompt_lines.append(f'{i}. {name} | Image library candidates: {cands_str}')
        guides_list = call_claude_json(
            system_prompt='You are a certified personal trainer. Provide exercise instructions.',
            user_prompt='\n'.join(prompt_lines),
        )
        if not isinstance(guides_list, list):
            return
        for name, guide in _pair_guides_with_names(names, guides_list):
            if not isinstance(guide, dict):
                continue
            kb_key = guide.pop('kb_key', None)
            guide['images'] = _images_for_exercise(name, kb_key)
            guide['kb_match_version'] = KB_MATCH_VERSION
            # These rows are GENERIC (user=None) and shared by every user, so they
            # must never carry personalised advice. Per-user weight/coaching
            # recommendations are written only by workout_plan_prepare_week
            # against the requesting user's own row.
            guide.pop('recommended_weight', None)
            guide.pop('recommended_target', None)
            guide.pop('coaching_note', None)
            try:
                ExerciseGuide.objects.get_or_create(
                    user=None, name=name, defaults={'data': guide})
            except Exception:
                pass
    except Exception as exc:
        _log.warning('_bg_cache_plan_guides failed for plan %s: %s', plan_id, exc)


KG_PER_LB = 0.453592


def _user_unit(user):
    """The user's preferred weight unit, defaulting to 'lb' (the model default)."""
    profile = getattr(user, 'profile', None)
    return getattr(profile, 'preferred_unit', 'lb') or 'lb'


def _to_display_weight(kg, unit):
    """kg (storage) -> the user's preferred display unit."""
    if kg is None:
        return None
    if unit == 'lb':
        return round(kg / KG_PER_LB, 1)
    return round(kg, 1)


def _increment_for(unit, body_part):
    """Sensible progression increment, expressed in the user's unit."""
    if unit == 'lb':
        return 5 if body_part == 'upper' else 10
    return 2.5 if body_part == 'upper' else 5


def _duration_increment(seconds):
    """
    How much time to add to a hold that is ready to progress.

    Proportional, not flat. A flat +15 sec is a 29% jump on a 52-second plank --
    which is what the advice used to recommend, and is far more than anyone adds
    between sessions. 10% rounded to the nearest 5 seconds keeps the jump
    proportionate, with a 5-second floor so short holds still move and a
    15-second ceiling so a 3-minute hold does not get a 20-second demand.
    """
    step = round(seconds * 0.10 / 5) * 5
    return max(5, min(15, int(step)))


def _target_reps_from(reps):
    """
    Pull a numeric rep target out of the free-text `reps` field ("8-12" -> 12).

    Returns None when the field is a time prescription or otherwise unparseable,
    which tells _analyze_progression to use its default.

    Kept as a thin wrapper over _target_rep_range for readability; callers that
    need to reason about hitting the range should use the range directly.
    """
    low, high = _target_rep_range(reps)
    return high


def _target_rep_range(reps):
    """
    Pull the (low, high) rep target out of the free-text `reps` field.

        "10-12"  -> (10, 12)
        "15"     -> (15, 15)
        "30 sec" -> (None, None)

    A range has TWO thresholds and the old code collapsed it to max(): hitting
    10 reps on a prescribed "10-12" was scored as a failure even though 10 is
    inside the range. That is why the advice could not tell "needs to back off"
    from "working within the range":

        >= high  -> topped the range, add weight
        >= low   -> in the range, add reps
        <  low   -> below the range, reduce weight
    """
    if not reps:
        return None, None
    text = str(reps)
    if re.search(r'\b(sec|secs|second|seconds|min|mins|minute|minutes|'
                 r'hour|hours|yard|yards|meter|meters|mile|miles|km)\b',
                 text, re.I):
        return None, None
    nums = [int(n) for n in re.findall(r'\d+', text)]
    if not nums:
        return None, None
    return min(nums), max(nums)


def _format_metric_bits(log, unit):
    """Optional cardio/carry detail, appended when present."""
    bits = []
    speed = log.get('speed_kmh')
    if speed:
        bits.append('%.1f %s' % (speed / 1.609344, 'mph') if unit == 'lb'
                    else '%.1f km/h' % speed)
    incline = log.get('incline_pct')
    if incline:
        bits.append('%.1f%% incline' % incline)
    distance = log.get('distance_m')
    if distance:
        bits.append('%.0f yd' % (distance * 1.0936133) if unit == 'lb'
                    else '%.0f m' % distance)
    return (' (' + ', '.join(bits) + ')') if bits else ''


def _format_set_for_prompt(log, measurement_type, unit):
    """
    Render one SetLog for an AI prompt using the right field and unit.

    The old version hardcoded f"{weight_kg}kg x {reps}" for every exercise, so a
    plank was described to the model as "180kg x ?" while the user's profile said
    lb -- the direct cause of nonsensical "start Xlb" advice.
    """
    if measurement_type == exercise_types.CARDIO_MACHINE:
        return '%ss%s' % (log.get('duration_seconds') or '?',
                          _format_metric_bits(log, unit))
    if measurement_type == exercise_types.WEIGHT_DISTANCE:
        return '%s%s%s' % (
            _to_display_weight(log.get('weight_kg'), unit) or '?', unit,
            _format_metric_bits(log, unit) or ' for %ss' % (
                log.get('duration_seconds') or '?'))
    if measurement_type == exercise_types.DURATION:
        return '%ss' % (log.get('duration_seconds') or '?')
    if measurement_type == exercise_types.WEIGHT_DURATION:
        return '%s%s for %ss' % (
            _to_display_weight(log.get('weight_kg'), unit) or '?',
            unit,
            log.get('duration_seconds') or '?',
        )
    if measurement_type == exercise_types.BODYWEIGHT_REPS:
        return '%s reps (bodyweight)' % (log.get('reps_completed') or '?')
    return '%s%s x %s' % (
        _to_display_weight(log.get('weight_kg'), unit) or '?',
        unit,
        log.get('reps_completed') or '?',
    )


def _session_date(value):
    """
    Date key for a SetLog's session timestamp.

    `.values()` hands back a real datetime, so the previous `value[:10]` raised
    TypeError for every exercise that actually had history -- one of the two bugs
    that made prepare_week 500 on every call.
    """
    if value is None:
        return ''
    if hasattr(value, 'date'):
        return value.date().isoformat()
    return str(value)[:10]


def _describe_reps(reps):
    """
    Describe a session's reps without implying every set was identical.

    The advice used to render the MEAN as a bare figure, so sets of 15/14/13
    came out as "14 reps at 115lb" -- reported as "I think 14 might be avg of
    last session. If so, it should mention that." It was, and it should.

    Uniform sets read as before; varying sets name the actual numbers.
    """
    worked = [int(r) for r in reps if r]
    if not worked:
        return '0 reps', 0.0
    average = sum(worked) / float(len(worked))
    if len(set(worked)) == 1:
        return '%d reps' % worked[0], average
    return ('%s reps (avg %.0f)' % ('/'.join(str(r) for r in worked), average),
            average)


def _analyze_progression(logs, target_reps=None, measurement_type=None, unit='kg',
                         exercise_name=None):
    """
    Group SetLog history by session date and detect a progression signal.

    NOT a view -- it is called internally. It previously carried @api_view and
    @permission_classes decorators that belonged to workout_plan_prepare_week,
    which both broke that endpoint and turned this into a DRF view that could not
    be called with a plain list.

    Branches on measurement_type so a plank progresses on time and a pull-up on
    reps, instead of everything being treated as a barbell lift. Summaries are
    written in `unit` so the AI is never handed kg while the user thinks in lb.
    """
    measurement_type = measurement_type or exercise_types.DEFAULT_TYPE
    if measurement_type == exercise_types.WARMUP:
        return {'direction': None, 'summary': None}
    if not logs or len(logs) < 3:
        return {'direction': None, 'summary': None}

    # Which field carries the progression signal for this exercise type.
    #
    # The two new types mirror the ones they replace exactly, so reclassifying
    # an exercise cannot change the advice it was already giving:
    #   cardio_machine  <- duration        (progress on time)
    #   weight_distance <- weight_duration (progress on time)
    if measurement_type in (exercise_types.DURATION,
                            exercise_types.WEIGHT_DURATION,
                            exercise_types.CARDIO_MACHINE,
                            exercise_types.WEIGHT_DISTANCE):
        metric_field, metric_label = 'duration_seconds', ' sec'
    elif measurement_type == exercise_types.BODYWEIGHT_REPS:
        metric_field, metric_label = 'reps_completed', 'reps'
    else:
        metric_field, metric_label = 'weight_kg', unit

    by_session = {}
    for log in logs:
        by_session.setdefault(_session_date(log['workout_session__started_at']), []).append(log)

    # Look back 8 sessions, not 4. The most useful datum when someone has
    # over-jumped is the weight they last hit the target at, which can easily be
    # several sessions back.
    sessions = sorted(by_session.items(), reverse=True)[:8]
    if len(sessions) < 2:
        return {'direction': None, 'summary': None}

    # A prescribed range has two thresholds. `low` is "did they reach the
    # range at all", `high` is "did they top it and earn more weight".
    # target_reps may be a bare int (legacy callers) or a (low, high) tuple.
    if isinstance(target_reps, (tuple, list)):
        target_low, target_high = target_reps
    else:
        target_low = target_high = target_reps
    has_target = bool(target_high)
    target_high = target_high or 10
    target_low = target_low or target_high
    target = target_high          # retained for the summary strings

    results = []
    for _date, sets in sessions:
        values = [s[metric_field] for s in sets if s.get(metric_field)]
        if not values:
            continue
        reps = [s['reps_completed'] or 0 for s in sets]
        best = max(values)
        # Each session is judged against the range it was asked for. Scoring
        # an accumulation-phase 12 against an intensification 6-8 (or the
        # reverse) is how the guide advice ignored phase changes the plan
        # itself had made. Sets from before targets were recorded fall back to
        # today's range, which is what every session used to be judged by.
        own_low, own_high = None, None
        for s in sets:
            own_low, own_high = _target_rep_range(
                s.get('target_reps') or s.get('exercise__reps'))
            if own_high:
                break
        s_low, s_high = ((own_low, own_high) if own_high
                         else (target_low, target_high))
        if metric_field == 'weight_kg':
            best = _to_display_weight(best, unit)
            worked = [r for r in reps if r > 0]
            # Reached the range -> not a failure, even if the top wasn't hit.
            hit_all = bool(worked) and all(r >= s_low for r in worked)
            # Topped the range -> eligible for more weight.
            topped = bool(worked) and all(r >= s_high for r in worked)
        else:
            # For time/rep-driven work the metric IS the target -- which is
            # the reason to compare it against the range, not the reason to
            # skip the comparison. Hardcoding True meant the prescription
            # gated nothing: a deload week prescribing 5 reps still read as
            # "topped the range, keep progressing" off a 12-rep session from
            # the block before.
            hit_all = (not s_low) or best >= s_low
            topped = bool(s_high) and best >= s_high
        results.append({'value': best, 'hit_all': hit_all, 'topped': topped,
                        'reps': reps, 'range': (s_low, s_high)})

    if len(results) < 2:
        return {'direction': None, 'summary': None}

    recent, prev = results[0], results[1]

    def fmt(value):
        return f'{value}{metric_label}' if metric_label != 'reps' else f'{value} reps'

    if metric_field != 'weight_kg':
        # Already at or past what the plan asks for. Comparing only recent
        # against previous is what produced "go for 14" against a prescribed
        # 5: both sessions were from the block before, the trend was up, and
        # nothing in the comparison knew what this week wants.
        #
        # Reps only. A duration prescription is seconds and `reps` is a rep
        # count, so comparing a 52-second plank against a "45" would cap it
        # on a number that does not mean the same thing. Holding a plank
        # during a deload is handled by the phase, which is explicit.
        # `has_target`, not `target_high`: an absent prescription defaults
        # the range to 10 for the summary strings, and capping on that
        # invented number held a 15-rep set at a target nobody set.
        if (metric_field == 'reps_completed' and has_target
                and recent['value'] >= target_high):
            return {'direction': 'at_target', 'last_value': recent['value'],
                    'target_high': target_high,
                    'summary': 'At the prescribed %d → HOLD' % target_high}
        # Time/reps: progress when the latest session matched or beat the previous.
        if recent['value'] > prev['value']:
            direction, summary = 'increase', (
                f"Improved to {fmt(recent['value'])} from {fmt(prev['value'])} "
                f"→ KEEP PROGRESSING")
        elif recent['value'] == prev['value']:
            direction, summary = 'increase', (
                f"Held {fmt(recent['value'])} for 2 sessions → INCREASE TARGET")
        else:
            direction, summary = 'maintain', (
                f"Dropped to {fmt(recent['value'])} from {fmt(prev['value'])} "
                f"→ REBUILD CONSISTENCY")
        return {'direction': direction, 'last_value': recent['value'], 'summary': summary}

    # The heaviest weight at which the target rep count was actually achieved,
    # across all the history we were given. This is the single most useful fact
    # for recovering from an over-ambitious jump, and it was previously ignored.
    # Only sessions done for TODAY's range count: hitting 12 reps in an
    # accumulation block says nothing about where 6-8 reps sits.
    proven = [r['value'] for r in results
              if r['hit_all'] and r['value'] is not None
              and r['range'] == (target_low, target_high)]
    best_at_target = max(proven) if proven else None

    def range_str(low, high):
        return f'{low}-{high}' if low != high else str(high)

    target_str = range_str(target_low, target_high)

    # The plan moved to a different rep range since the last session (say
    # accumulation 10-12 -> intensification 6-8). Neither "topped the old
    # range, add 5lb" nor "short of the new range, drop" is right: the load
    # should move with the range. Estimated the way the weight suggestion
    # does it, about 2.5% per rep, so the two cannot disagree in direction.
    if has_target and recent['range'] != (target_low, target_high):
        recent_desc, recent_avg = _describe_reps(recent['reps'])
        factor = 1.0
        if recent_avg and recent_avg < target_low:
            factor = max(0.75, 1.0 - weights._REP_STEP * (target_low - recent_avg))
        elif recent_avg and recent_avg > target_high:
            factor = min(1.10, 1.0 + weights._REP_STEP * (recent_avg - target_high))
        value = recent['value']
        # Rounded to what the equipment can make: a machine has no 102.5.
        estimate = (round(weights._round_to_increment(value * factor, unit,
                                                      exercise_name), 1)
                    if value and value > 0 and factor != 1.0 else value)
        if estimate is not None and value is not None and estimate > value:
            verdict = 'HEAVIER FOR FEWER REPS'
        elif estimate is not None and value is not None and estimate < value:
            verdict = 'LIGHTER FOR MORE REPS'
        else:
            verdict = 'KEEP THE WEIGHT'
        previous = range_str(*recent['range'])
        summary = (f"New rep range {target_str} (was {previous}). Last session "
                   f"{recent_desc} at {fmt(value)} → {verdict}")
        if estimate != value:
            summary += f", about {fmt(estimate)}"
        return {
            'direction': 'rerange',
            'last_value': value,
            'suggested_value': estimate,
            'previous_range': previous,
            'best_at_target': best_at_target,
            'summary': summary,
        }

    # Double progression: completing EVERY set at the top of the range earns a
    # weight increase next session. One such session is the standard trigger.
    #
    # This previously required two CONSECUTIVE top-of-range sessions at the same
    # weight, which is unusually conservative and gave visibly wrong advice: a
    # user hitting 4x12 at 100lb on an 8-12 target was told to "maintain" because
    # the session before that had been 10 reps -- and had been stuck at the same
    # weight since July, repeatedly topping the range, never once told to add
    # load.
    if recent['topped']:
        streak = ' for 2 sessions' if (
            prev['topped'] and recent['value'] == prev['value']) else ''
        return {
            'direction': 'increase',
            'last_value': recent['value'],
            'best_at_target': best_at_target,
            'summary': (
                f"Completed all sets at {target_high}+ reps with "
                f"{fmt(recent['value'])}{streak} → INCREASE WEIGHT"),
        }

    recent_desc, recent_avg = _describe_reps(recent['reps'])

    # One badly-missed session is enough.
    #
    # This used to require BOTH of the last two sessions to have failed, so a
    # jump from 50lb (20 reps) to 90lb (8 reps) fell through to "maintain" --
    # recommending the user stay at a weight they had just failed at by half.
    # Falling >25% short of the BOTTOM of the range is unambiguous on its own.
    if not recent['hit_all'] and recent_avg < target_low * 0.75:
        summary = (
            f"Only {recent_desc} at {fmt(recent['value'])} last session "
            f"(target {target_str}) → DECREASE WEIGHT")
        if best_at_target is not None and best_at_target < recent['value']:
            summary += (
                f". Previously hit {target_low}+ reps at {fmt(best_at_target)} "
                f"→ go back to about {fmt(best_at_target)}")
        return {
            'direction': 'decrease',
            'last_value': recent['value'],
            'best_at_target': best_at_target,
            'summary': summary,
        }

    # Inside the range but not topping it: hold the weight and chase reps. This
    # is the case that used to be misreported as a failure.
    if recent['hit_all'] and not recent['topped']:
        return {
            'direction': 'maintain',
            'last_value': recent['value'],
            'best_at_target': best_at_target,
            'summary': (
                f"{recent_desc} at {fmt(recent['value'])} — inside the "
                f"{target_str} range → HOLD WEIGHT, ADD REPS until "
                f"{target_high}"),
        }

    # Two consecutive mild misses also warrant backing off -- but only a little.
    # `mild` stops the advice from sending the user all the way back to
    # best_at_target: being a rep or two short at 37.5lb was answered with
    # "drop to about 20lb", because 20lb was the last weight that met TODAY's
    # target. Sets logged before targets were recorded are judged against
    # today's range, so an older, lower-rep target can still make a heavier
    # session look like a failure.
    if not recent['hit_all'] and not prev['hit_all']:
        return {
            'direction': 'decrease',
            'mild': True,
            'last_value': recent['value'],
            'best_at_target': best_at_target,
            'summary': (
                f"Short of the {target_str} range at {fmt(recent['value'])} for "
                f"2 sessions → DECREASE WEIGHT"),
        }

    return {
        'direction': 'maintain',
        'last_value': recent['value'] if recent.get('value') else None,
        'best_at_target': best_at_target,
        'summary': (
            f"Consistent at {fmt(recent['value'])}, maintaining"
            if recent.get('value') else None),
    }


# Bumped when the cached, AI-generated portion of a guide (steps/muscles/tips)
# should be regenerated because the prompt changed. The volatile advice fields
# are NOT cached at all, so they need no version.
ADVICE_VERSION = 2


def _matching_spellings(stored_names, exercise_name):
    """
    Of the spellings actually present in the database, those that refer to the
    same movement as `exercise_name`.

    Resolved against stored data rather than from a list of expected variants,
    so a spelling nobody anticipated is still matched as long as it
    canonicalises to the same movement.
    """
    # same_movement, not canonical-string equality: it also reunites variants
    # of an exercise that has no registry entry yet.
    matching = {name for name in stored_names
                if name and exercise_names.same_movement(name, exercise_name)}
    # Always include what was asked for, so behaviour is unchanged when the
    # movement is unregistered and nothing else matches.
    matching.add(exercise_name)
    return matching


def _logged_name_variants(user, exercise_name):
    """
    Every spelling under which this user has logged THIS movement.

    The history lookup used to be `exercise_name__iexact`, which is the defect
    that made the coach look stupid: 88 logged sets of "Incline Dumbbell Press"
    were invisible to a plan that said "Dumbbell Incline Press", and a week-5
    "T-Bar Row (Chest Supported)" reported no history at all despite nine
    logged sets under "Chest-Supported T-Bar Row".

    New writes are canonical, so this matters for rows written before that and
    is harmless afterwards.
    """
    return _matching_spellings(
        SetLog.objects
        .filter(workout_session__user=user)
        .values_list('exercise_name', flat=True)
        .distinct(),
        exercise_name,
    )


def _exercise_history(user, exercise_name, measurement_type, limit=30):
    """
    Recent completed sets for one exercise, filtered on the field that matters
    for its measurement type. Shared by prepare_week and the guide endpoint so
    they can never disagree about what the history is.
    """
    metric = exercise_types.CHART_CONTRACT.get(
        measurement_type,
        exercise_types.CHART_CONTRACT[exercise_types.DEFAULT_TYPE],
    )['metric']
    if not metric:
        return [], None
    logs = list(
        SetLog.objects
        .filter(
            workout_session__user=user,
            exercise_name__in=_logged_name_variants(user, exercise_name),
            is_completed=True,
            **{'%s__isnull' % metric: False}
        )
        .order_by('-workout_session__started_at')
        .values(
            'workout_session__started_at', 'set_number',
            'weight_kg', 'reps_completed', 'duration_seconds',
            'speed_kmh', 'incline_pct', 'distance_m',
            # What each set was asked for, so a session from an earlier phase
            # is judged against its own range rather than today's.
            'target_reps', 'exercise__reps',
        )[:limit]
    )
    return logs, metric


#: Measurement types that carry a load, so a weight can be suggested at all.
_WEIGHTED_TYPES = (exercise_types.WEIGHT_REPS,
                   exercise_types.WEIGHT_DURATION,
                   exercise_types.WEIGHT_DISTANCE)


def _build_exercise_advice(user, exercise_name, measurement_type, reps, unit,
                           exercise=None):
    """
    Progression advice for one exercise, computed from the plan row first.

    `exercise` is the row the user is looking at. Without it this function
    knew only a NAME, so it could not tell which week, which phase or which
    slot it was advising on -- and told a client in a deload week prescribing
    5 reps to "go for 14", off two sessions from the block before. The row is
    optional because some callers genuinely have only a name, but when it is
    present the plan wins: the phase decides whether progression is wanted at
    all, and the prescription caps it.

    Deliberately deterministic and uncached. The advice used to be AI prose
    baked into the ExerciseGuide row by prepare_week, which meant it was wrong
    the moment a new set was logged and stayed wrong until the next week was
    prepared -- all 31 production guides were still repeating "Maintain 90.0lb"
    days after the logic that produced it had been fixed.

    Computing it per request costs one query and no AI call, and cannot go
    stale. The cached guide keeps only the stable content (steps, muscles, tips,
    images), which genuinely does not change between sessions.

    Returns the three advice fields, any of which may be None.
    """
    blank = {'recommended_weight': None, 'recommended_target': None,
             'coaching_note': None}
    if measurement_type == exercise_types.WARMUP:
        return blank

    day = getattr(exercise, 'day', None)
    deload = day_is_a_deload(day)

    logs, metric = _exercise_history(user, exercise_name, measurement_type)
    if not logs:
        return blank

    low, high = _target_rep_range(reps)
    prog = _analyze_progression(
        logs, target_reps=(low, high), measurement_type=measurement_type,
        unit=unit, exercise_name=exercise_name,
    )
    direction = prog.get('direction')
    last = prog.get('last_value')
    proven = prog.get('best_at_target')

    # The engine needs ONE past session; the trend needs two. Returning
    # nothing whenever a trend could not be established meant the session
    # screen offered 95 lb and the drawer offered silence, for the same lift
    # on the same day -- found on staging with a single day of history, which
    # is what every new exercise looks like for its first week.
    early = None
    if exercise is not None and measurement_type in _WEIGHTED_TYPES:
        from . import weights
        early = weights.suggest_weight(
            user, exercise, target_reps=reps, unit=unit,
            # Already read above; passing it saves the engine reading two
            # weeks of rows again, and guarantees both screens hold on the
            # same answer rather than each deciding for itself.
            deload=deload).get('weight')

    if not direction or last is None:
        if early is None:
            return blank
        out = dict(blank)
        out['recommended_weight'] = (
            f'Deload week — stay at {early}{unit}.' if deload
            else f'Start at {early}{unit}.')
        return out

    out = dict(blank)
    # The summary is written by the trend analysis, which speaks in
    # "KEEP PROGRESSING". During a deload that contradicts the plan on the
    # same screen as the advice that respects it.
    out['coaching_note'] = ('Deload week — hold what you have.' if deload
                            else prog.get('summary'))

    if measurement_type in _WEIGHTED_TYPES:
        body = 'lower' if re.search(
            r'\b(squat|deadlift|leg|calf|lunge|hip|glute|hamstring)\b',
            exercise_name, re.I) else 'upper'
        step = _increment_for(unit, body)
        # ONE engine, when we have the plan row to run it on.
        #
        # `weights.suggest_weight` has been live all along -- but only on the
        # session screen, via `suggest_for_session`. The drawer computed its
        # own answer from history pooled by NAME, with no slot, no fatigue
        # discount and no day type, so the same lift showed two different
        # numbers depending on which screen you opened. The engine knows
        # which of the two is the careful one.
        #
        # The prose below stays for callers that have only a name: the
        # engine needs the row (its day and its order) and cannot run
        # without one.
        suggested = early

        target = f'{low}-{high}' if low and low != high else (high or low)
        if deload:
            # The plan has deliberately pulled the load back. Whatever the
            # history says, the number for this week is the one in the plan.
            hold = suggested if suggested is not None else last
            # "Stay at" has to be true. The engine cannot go above what was
            # lifted in a deload week any more, but it can still come down
            # for fatigue -- and a lower number announced as "stay" is the
            # same kind of lie the increase was.
            lead = (f'Deload week — stay at {hold}{unit}'
                    if last is None or hold >= last
                    else f'Deload week — ease back to {hold}{unit} '
                         f'from {last}{unit}')
            out['recommended_weight'] = (
                f'{lead} and stop at the prescribed {target} reps. '
                f'Recovery is the work.')
        elif suggested is not None:
            # The number is the engine's. The sentence keeps the wording the
            # prose path had earned, because "that is where you last hit the
            # target reps" tells the client something the number alone does
            # not -- and it is exactly what the engine's proven-weight floor
            # has just decided.
            if suggested > last:
                top = f' ({high} reps)' if high else ''
                out['recommended_weight'] = (
                    f'Go up to {suggested}{unit} — you did {last}{unit} in '
                    f'this slot last time{top}.')
            elif suggested < last:
                if proven is not None and abs(proven - suggested) < 0.01:
                    out['recommended_weight'] = (
                        f'Drop to about {suggested}{unit} — that is where '
                        f'you last hit the target reps. {last}{unit} was too '
                        f'heavy last session.')
                else:
                    out['recommended_weight'] = (
                        f'Come down to {suggested}{unit} for this slot — you '
                        f'used {last}{unit} last time.')
            else:
                build = (f' Build to {high} reps before adding load.'
                         if high else '')
                out['recommended_weight'] = (
                    f'Stay at {suggested}{unit}.{build}')
        elif direction == 'rerange':
            suggested = prog.get('suggested_value')
            change = (f'new {low}-{high} rep range' if low != high
                      else f'new {high}-rep target')
            was = prog.get('previous_range')
            if suggested is not None and suggested > last:
                out['recommended_weight'] = (
                    f'Go up to about {suggested}{unit} for the {change} — you '
                    f'used {last}{unit} for {was} reps.')
            elif suggested is not None and suggested < last:
                out['recommended_weight'] = (
                    f'Come down to about {suggested}{unit} for the {change} — '
                    f'you used {last}{unit} for {was} reps.')
            else:
                out['recommended_weight'] = (
                    f'Start the {change} at {last}{unit} — your last session '
                    f'already landed in it.')
        elif direction == 'increase':
            # Don't claim a session count here -- the streak is only known to
            # _analyze_progression, and asserting "twice" was wrong whenever a
            # single top-of-range session triggered the increase.
            top = f' ({high} reps)' if high else ''
            out['recommended_weight'] = (
                f'Go up to {round(last + step, 1)}{unit} — you completed every '
                f'set at the top of the range{top} with {last}{unit}.')
        elif direction == 'decrease':
            floor = proven if proven is not None and proven < last else 0
            drop = round(max(last - step, floor), 1)
            if prog.get('mild') and drop > 0:
                # A near miss earns one step down, not a return to an old weight.
                out['recommended_weight'] = (
                    f'Drop to {drop}{unit} — you were just short of the target '
                    f'reps at {last}{unit} two sessions running.')
            elif proven is not None and proven < last:
                out['recommended_weight'] = (
                    f'Drop to about {proven}{unit} — that is where you last hit '
                    f'the target reps. {last}{unit} was too heavy last session.')
            else:
                out['recommended_weight'] = (
                    f'Drop below {last}{unit} — you could not complete the '
                    f'target reps at it last session.')
        else:
            target_hint = f' Build to {high} reps before adding load.' if high else ''
            out['recommended_weight'] = f'Stay at {last}{unit}.{target_hint}'

    elif measurement_type in (exercise_types.DURATION,
                              exercise_types.CARDIO_MACHINE):
        if deload:
            out['recommended_target'] = (
                f'Deload week — hold {int(last)} sec, no longer.')
        elif direction == 'increase':
            step = _duration_increment(int(last))
            out['recommended_target'] = (
                f'Aim for {int(last) + step} sec — you held {int(last)} sec.')
        else:
            out['recommended_target'] = (
                f'Rebuild to {int(last)} sec with clean form.')

    elif measurement_type == exercise_types.BODYWEIGHT_REPS:
        prescribed = high or low
        if deload and prescribed:
            out['recommended_target'] = (
                f'Deload week — stay at {prescribed} reps. '
                f'You are not meant to push this week.')
        elif direction == 'at_target' and prescribed:
            out['recommended_target'] = (
                f'Stay at {prescribed} reps — that is what the plan asks '
                f'for, and you are already there.')
        elif direction == 'increase':
            # Capped at the prescription. Uncapped, this said last + 2
            # forever: 12 reps against a prescribed 5 became "go for 14".
            goal = min(int(last) + 2, prescribed) if prescribed else int(last) + 2
            if goal <= int(last):
                out['recommended_target'] = (
                    f'Stay at {prescribed} reps — the plan does not ask for '
                    f'more than that this week.')
            else:
                out['recommended_target'] = (
                    f'Go for {goal} reps — you hit {int(last)}.')
        else:
            out['recommended_target'] = (
                f'Rebuild to {int(last)} clean reps.')

    return out


def _prescription_row(user, exercise_name, exercise_id=None):
    """
    The plan row the user is looking at, or None.

    Returns the Exercise itself rather than two of its fields, because the
    advice needs the week and the phase as much as the rep count: knowing
    only the name is what let the drawer urge a client past a deload.

    `exercise_id` identifies the exact row the user is looking at and is the only
    unambiguous answer, because one name legitimately carries DIFFERENT
    prescriptions across weeks and plans. Leg Press, for this user, exists 14
    times at 10, 10-12, 12, 8-10 and 10-15 reps.

    Without an id this used to be an unordered `.first()`, so the advice was
    computed against an arbitrary one of those rows: the guide told the user
    "inside the 10-15 range" off a plan abandoned in June while the card in front
    of them said 10-12. The fallback ordering below is therefore deliberate --
    active plan first, then the week the plan is actually on, then the newest
    plan -- so that even the nameless lookup lands on the row the UI is showing.
    """
    qs = Exercise.objects.filter(day__plan__user=user)

    if exercise_id:
        try:
            # Still scoped to the user: an id from another account must not
            # resolve. A junk id is a 500 from the UUID field, so swallow it and
            # fall through rather than failing the whole guide request.
            row = qs.filter(pk=exercise_id).select_related('day__plan').first()
        except (ValidationError, ValueError, TypeError):
            row = None
        if row:
            return row
        # Fall through: a stale id (deleted plan) should degrade, not 404.

    # Match any spelling of the movement, for plans created before names were
    # canonicalised on write.
    row = (
        qs.filter(name__in=_matching_spellings(
            qs.values_list('name', flat=True).distinct(), exercise_name))
        .annotate(on_current_week=Case(
            When(day__week_number=F('day__plan__current_week'), then=Value(1)),
            default=Value(0),
            output_field=IntegerField(),
        ))
        .order_by('-day__plan__is_active', '-on_current_week',
                  '-day__plan__created_at', 'day__week_number', 'day__day_number')
        .select_related('day__plan')
        .first()
    )
    return row


def _exercise_prescription(user, exercise_name, exercise_id=None):
    """The measurement type and prescribed reps, for callers that want only those."""
    row = _prescription_row(user, exercise_name, exercise_id=exercise_id)
    if row is None:
        return exercise_types.classify(exercise_name), None
    return row.measurement_type or exercise_types.classify(exercise_name), row.reps


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def workout_plan_prepare_week(request, plan_id):
    """
    Bulk-generate per-user ExerciseGuide entries for the plan's current week,
    including progression advice derived from the user's own recent history.

    Previously non-functional: the @api_view/@permission_classes decorators had
    drifted onto _analyze_progression above, so this received a plain HttpRequest
    and returned an unrendered DRF Response (ContentNotRenderedError). Combined
    with a datetime being string-sliced, it 500'd on every single call -- which is
    why the personalised weight advice never appeared no matter how many times it
    was "fixed".
    """
    from .claude import call_claude_json, ClaudeError as _GeminiError
    plan = get_object_or_404(WorkoutPlan, pk=plan_id, user=request.user)
    current_week = plan.current_week

    unit = _user_unit(request.user)

    # Collect this week's exercises WITH their measurement types; fall back to all
    # weeks for legacy single-week plans.
    rows = list(
        Exercise.objects
        .filter(day__plan=plan, day__week_number=current_week)
        .values_list('name', 'measurement_type', 'reps')
        .distinct()
    )
    if not rows:
        rows = list(
            Exercise.objects
            .filter(day__plan=plan)
            .values_list('name', 'measurement_type', 'reps')
            .distinct()
        )
    if not rows:
        return Response({'detail': 'No exercises found for this week', 'generated': 0})

    # De-duplicate by name, keeping the first measurement type seen.
    type_by_name = {}
    exercise_names = []
    reps_by_name = {}
    for name, mtype, reps in rows:
        if name in type_by_name:
            continue
        type_by_name[name] = mtype or exercise_types.DEFAULT_TYPE
        reps_by_name[name] = reps
        exercise_names.append(name)

    # Build history context. Filter on the field that actually matters for the
    # type rather than blanket-requiring weight_kg, which previously excluded all
    # bodyweight and duration work from the analysis.
    history_ctx = {}
    for ex_name in exercise_names:
        logs, _metric = _exercise_history(
            request.user, ex_name, type_by_name[ex_name])
        if logs:
            history_ctx[ex_name] = logs

    kb = _load_exercise_kb()

    prompt_lines = ['Return a JSON array. Each element corresponds to one exercise in the list below.']
    prompt_lines.append('For each exercise, return an object with:')
    prompt_lines.append('  exercise: the exercise name, copied EXACTLY as written below')
    prompt_lines.append('  steps: array of 4-6 clear action strings')
    prompt_lines.append('  muscles: array of 2-4 primary muscle names')
    prompt_lines.append('  tips: array of 2-3 form cues or common mistakes to avoid')
    prompt_lines.append('  category: one of squat/push/press/pull/row/hinge/curl/lunge/core/cardio/other')
    prompt_lines.append('  kb_key: best matching key from the image library, or null')
    prompt_lines.append('')
    prompt_lines.append(
        'The "exercise" field is how each answer is matched back to its '
        'exercise, so copy it verbatim and return one element per exercise, '
        'in order, omitting none.')
    prompt_lines.append('')
    prompt_lines.append(
        f'ALL WEIGHTS ARE IN {unit.upper()}. The user thinks in {unit}. Never mention '
        f'any other unit, and never convert. Write every number as "{unit}".'
    )
    prompt_lines.append('')
    prompt_lines.append('')
    prompt_lines.append(
        'The PROGRESSION hint is computed from the user\'s own logged sets and\n'
        'OVERRIDES your own judgement. If it says DECREASE WEIGHT, your advice\n'
        'must lower the weight — do not suggest maintaining or "working on reps"\n'
        'at a load the user demonstrably could not complete the target reps at.\n'
        'If it names a weight the target was previously hit at, recommend that.\n'
        'If it says "New rep range", the plan has moved to a new training\n'
        'phase: set the load for the NEW range, as the hint says.\n')
    prompt_lines.append('Exercises (the [tag] is authoritative — respect it):')
    for i, name in enumerate(exercise_names, 1):
        mtype = type_by_name[name]
        prescribed = reps_by_name.get(name)
        hist = history_ctx.get(name)
        hist_str = ''
        if hist:
            sets_summary = '; '.join(
                '%s: %s' % (
                    _session_date(s['workout_session__started_at']),
                    _format_set_for_prompt(s, mtype, unit),
                )
                for s in hist[:3]
            )
            progression = _analyze_progression(
                hist,
                target_reps=_target_rep_range(prescribed),
                measurement_type=mtype,
                unit=unit,
                exercise_name=name,
            )
            hist_str = f' [Recent: {sets_summary}'
            if progression['summary']:
                hist_str += f' | PROGRESSION: {progression["summary"]}'
            hist_str += ']'
        candidates = _get_kb_candidates(name, top_n=10)
        cands_str = ', '.join(candidates[:5]) if candidates else 'none'
        # The prescribed target is stated explicitly. Without it the model gave
        # advice like "keep working on increasing that rep count" while the plan
        # actually called for 15-20 and the user was managing 8.
        target_str = f' TARGET: {prescribed}' if prescribed else ''
        prompt_lines.append(
            f'{i}. {name} [{mtype}]{target_str}{hist_str} | '
            f'Image library candidates: {cands_str}')

    prompt = '\n'.join(prompt_lines)

    try:
        guides_list = call_claude_json(
            system_prompt=(
                'You are a certified personal trainer providing exercise '
                f'instructions and progression advice. The user works in {unit}.'
            ),
            user_prompt=prompt,
        )
    except _GeminiError as e:
        return Response({'detail': str(e)}, status=status.HTTP_503_SERVICE_UNAVAILABLE)

    if not isinstance(guides_list, list):
        return Response({'detail': 'AI returned unexpected format'}, status=status.HTTP_502_BAD_GATEWAY)

    generated = 0
    for name, guide in _pair_guides_with_names(exercise_names, guides_list):
        if not isinstance(guide, dict):
            continue
        mtype = type_by_name.get(name, exercise_types.DEFAULT_TYPE)
        kb_key = guide.pop('kb_key', None)
        guide['images'] = _images_for_exercise(name, kb_key)
        guide['kb_match_version'] = KB_MATCH_VERSION
        guide['measurement_type'] = mtype
        guide['advice_version'] = ADVICE_VERSION

        # Advice is NOT cached. Strip anything advice-shaped the model volunteered
        # so a stale recommendation can never be served again; the guide endpoint
        # computes these fresh from logged history on every request.
        for volatile in ('recommended_weight', 'recommended_target',
                         'coaching_note'):
            guide.pop(volatile, None)

        # Personalised guides are per-user. update_or_create is safe now that
        # uniqueness is (user, name) -- the old code read with name__iexact but
        # created with the exact name, raising IntegrityError on case variants.
        ExerciseGuide.objects.update_or_create(
            user=request.user, name=name, defaults={'data': guide})
        generated += 1

    return Response({'generated': generated, 'exercises': exercise_names, 'unit': unit})


def _measurement_type_for_name(user, exercise_name):
    """
    Best-known measurement type for a logged exercise name.

    SetLog.exercise is SET_NULL, so history rows can outlive their Exercise row.
    Prefer a live Exercise owned by this user; fall back to the deterministic
    classifier so an orphaned row is still typed correctly.
    """
    qs = Exercise.objects.filter(day__plan__user=user)
    row = (
        qs.filter(name__in=_matching_spellings(
            qs.values_list('name', flat=True).distinct(), exercise_name))
        .values_list('measurement_type', flat=True)
        .first()
    )
    return row or exercise_types.classify(exercise_name)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def workout_exercises_list(request):
    """All exercises the user has ever logged, with summary stats."""
    from django.db.models import Max, Count
    rows = list(
        SetLog.objects
        .filter(workout_session__user=request.user, is_completed=True)
        .values('exercise_name')
        .annotate(
            last_session=Max('workout_session__started_at'),
            total_sessions=Count('workout_session', distinct=True),
            best_weight_kg=Max('weight_kg'),
            best_reps=Max('reps_completed'),
            best_duration_seconds=Max('duration_seconds'),
        )
        .order_by('-last_session')
    )
    # Tell the client how to interpret each row. Without this the UI guessed, and
    # `Max('weight_kg')` was shown as "last weight" even for timed exercises.
    for row in rows:
        row['measurement_type'] = _measurement_type_for_name(
            request.user, row['exercise_name'])
    return Response(rows)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def workout_exercise_history(request, exercise_name):
    """
    Full logged history for one exercise.

    Returns `measurement_type` so the caller can pick the right metric and unit
    instead of assuming weight. The old implementation filtered
    `weight_kg__isnull=False` with no type discriminator, which charted plank
    seconds as pounds and made bodyweight history invisible entirely.
    """
    measurement_type = _measurement_type_for_name(request.user, exercise_name)
    metric = exercise_types.CHART_CONTRACT.get(
        measurement_type, exercise_types.CHART_CONTRACT[exercise_types.DEFAULT_TYPE]
    )['metric']

    # Match every spelling of this movement. _exercise_history was switched to
    # canonical matching when exercise_names landed; this endpoint was missed,
    # so the progress view was still splitting a user's history by spelling
    # while the coaching advice no longer did.
    qs = SetLog.objects.filter(
        workout_session__user=request.user,
        exercise_name__in=_logged_name_variants(request.user, exercise_name),
        is_completed=True,
    )
    # Only require a value in the field that actually matters for this type.
    if metric:
        qs = qs.filter(**{'%s__isnull' % metric: False})

    logs = list(
        qs.order_by('workout_session__started_at')
        .values(
            'workout_session__started_at', 'set_number',
            'weight_kg', 'reps_completed', 'duration_seconds',
            'speed_kmh', 'incline_pct', 'distance_m',
            # What the app recommended at the time, beside what was done.
            'suggested_weight_kg',
            'target_reps', plan_reps=F('exercise__reps'),
        )
    )
    # The prescription each set was logged against, so the modal can show
    # "target 6" next to what was done. The set's own record wins: the plan
    # row is edited in place, so through the FK every past set showed whatever
    # the plan says today. Sets logged before that record existed fall back to
    # the plan row, and are null when that row has since been deleted.
    for row in logs:
        plan_reps = row.pop('plan_reps')
        row['target_reps'] = row['target_reps'] or plan_reps
    return Response({
        'exercise_name': exercise_name,
        'measurement_type': measurement_type,
        'metric': metric,
        'logs': logs,
    })


_EXERCISE_KB = None


def _load_exercise_kb() -> dict:
    global _EXERCISE_KB
    if _EXERCISE_KB is None:
        import json as _json
        import os as _os
        kb_path = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), '..', 'exercise_kb.json')
        try:
            with open(kb_path) as f:
                _EXERCISE_KB = _json.load(f)
            logger.info('exercise_kb loaded: %d entries', len(_EXERCISE_KB))
        except Exception as exc:
            logger.warning('exercise_kb load failed: %s', exc)
            _EXERCISE_KB = {}
    return _EXERCISE_KB


_MOVEMENT_WORDS = {'curl', 'press', 'row', 'pull', 'push', 'squat', 'deadlift', 'lunge', 'raise',
                   'extension', 'fly', 'flye', 'dip', 'shrug', 'thrust', 'swing', 'clean', 'snatch'}

# Modifiers that change WHICH MUSCLE the exercise trains. If one of these appears
# on only one side of a comparison, the two exercises are different movements no
# matter how many tokens they share -- a "lateral raise" is not a "lying REAR
# lateral raise", and a standing T-bar row is not a LYING T-bar row. (A
# chest-supported row IS the lying version; _KB_ALIASES maps those names.)
#
# Token overlap alone could not catch this: the extra word only cost a little
# precision, so "dumbbell lying rear lateral raise" still outscored the correct
# "side lateral raise" for a plain dumbbell lateral raise.
_FLIPPING_MODIFIERS = {
    'reverse', 'rear', 'lying', 'incline', 'decline', 'behind', 'front',
    # Direction reverses which muscles do the work. Reported: "Backward
    # walking treadmill has regular treadmill images" -- it was matching
    # `walking, treadmill` at 0.80 and showing someone walking forwards.
    'backward', 'backwards', 'forward', 'forwards',
    # Apparatus and body position change the exercise as surely as direction
    # does, and the matcher had no way to say so.
    #
    # 'preacher' -- a preacher bench fixes the upper arm, so a preacher hammer
    # curl is a different movement from a standing hammer curl. Without this,
    # "Dumbbell Hammer Curl" scored 'preacher hammer dumbbell curl' at 1.06
    # (recall 1.0 plus the equipment bonus) and beat the correct 'hammer
    # curls' at 0.95. Reported: "Dumbbell hammer curl also got wrong images".
    #
    # 'supported' -- appears in NO KB key, which is the point: a
    # chest-supported row has no entry, so any name carrying the word should
    # match nothing rather than scrape over the threshold. "Chest Supported
    # Row" was resolving to 'inverted row' at 0.55 against a 0.50 threshold.
    #
    # 'kneeling' -- kneeling changes which muscles stabilise the lift; it is
    # the same argument as 'lying', already here.
    'preacher', 'supported', 'kneeling',
}

# Implements. A key naming different equipment to the query is a different
# exercise: "sled overhead triceps extension" must not illustrate a DUMBBELL
# overhead triceps extension. Both score 0.90 on token overlap alone, so without
# this the winner was decided by JSON key order.
_EQUIPMENT_WORDS = {
    'dumbbell', 'barbell', 'cable', 'machine', 'sled', 'kettlebell', 'smith',
    'band', 'bands', 'lever', 'sledgehammer',
    # Cardio machines are equipment too. Without these, disqualifying
    # `walking, treadmill` for a BACKWARD walk let the next candidate through
    # -- `sled overhead backward walk`, which is a different machine entirely
    # and a worse illustration than the one being rejected.
    #
    # NOT 'rowing'/'rower': those stem to 'row', which is already a MOVEMENT
    # word, and treating it as equipment silently re-ranked every row exercise
    # (Single Arm Cable Row moved from a seated cable row to a kneeling high
    # pulley row). The rowing machine is already covered by 'machine'.
    'treadmill', 'elliptical', 'bike', 'bicycle',
    'stairmaster', 'stairmill', 'prowler',
}

_KB_STOP = {'the', 'a', 'an', 'with', 'on', 'in', 'of', 'to', 'and', 'or',
            'for', 'from', 'at', 'by'}


def _kb_stem(word: str) -> str:
    """
    Crude suffix stemmer shared by every KB comparison.

    The previous version tried suffixes in the order ing/ed/es/s and stripped the
    first that matched, which silently broke three common forms:

        'press'   -> 'pres'   but 'presses' -> 'press'   (never matched)
        'raises'  -> 'rais'   but 'raise'   -> 'raise'   (never matched)
        'lunges'  -> 'lung'   but 'lunge'   -> 'lunge'   (never matched)

    'press' also fell out of _MOVEMENT_WORDS, denying every press exercise the
    specificity bonus.

    Now 'es' is only stripped after a sibilant or 'y' ("presses", "crunches",
    "flyes"); every other plural loses just the 's'. Short words are left alone
    so 'swing' and 'lying' survive intact -- 'lying' in particular must stay
    whole, since it is a muscle-flipping modifier.
    """
    if word.endswith('ing') and len(word) > 5:
        return word[:-3]
    if word.endswith('ed') and len(word) > 4:
        return word[:-2]
    # Strip 'es' only when the remaining stem genuinely requires it -- i.e. it
    # ends in a sibilant or 'y'. Testing the WORD's ending instead of the STEM's
    # is what broke 'raises': it ends 'ses', so 'es' was stripped to give 'rais',
    # while 'raise' stayed whole and the two never matched.
    if word.endswith('es') and len(word) > 4 and word[:-2].endswith(
            ('ss', 'x', 'z', 'ch', 'sh', 'y')):
        return word[:-2]
    if word.endswith('s') and not word.endswith('ss') and len(word) > 3:
        return word[:-1]
    return word


def _kb_tokenize(text: str) -> set:
    words = re.sub(r'[^\w\s]', ' ', (text or '').lower()).split()
    return {_kb_stem(w) for w in words if w not in _KB_STOP}


# Stemmed once, so membership tests use the same form the tokenizer produces.
_MOVEMENT_STEMS = {_kb_stem(w) for w in _MOVEMENT_WORDS}
_FLIPPER_STEMS = {_kb_stem(w) for w in _FLIPPING_MODIFIERS}
_EQUIPMENT_STEMS = {_kb_stem(w) for w in _EQUIPMENT_WORDS}


_KB_KEY_TOKENS = None


def _kb_key_tokens() -> dict:
    """
    Stemmed tokens for every library key, computed once.

    `_resolve_kb_key` tokenizes all 873 keys on every call, and since the
    read path now re-resolves any guide row written under older rules, that
    runs on cache HITS too, not just misses. The keys never change at
    runtime, so tokenizing them per request is pure waste.
    """
    global _KB_KEY_TOKENS
    if _KB_KEY_TOKENS is None:
        _KB_KEY_TOKENS = {k: _kb_tokenize(k) for k in _load_exercise_kb()}
    return _KB_KEY_TOKENS


def _kb_score(query_words: set, key_words: set) -> float:
    """
    F1 over stemmed tokens, with a movement-word bonus.

    Two disqualifiers return 0 outright, because a wrong illustration is worse
    than no illustration:
      - a muscle-flipping modifier on only one side (lying/rear/reverse/...)
      - conflicting equipment (query says dumbbell, key says sled)
    """
    overlap = len(query_words & key_words)
    if overlap == 0:
        return 0.0

    if (query_words & _FLIPPER_STEMS) != (key_words & _FLIPPER_STEMS):
        return 0.0

    query_equip = query_words & _EQUIPMENT_STEMS
    key_equip = key_words & _EQUIPMENT_STEMS
    if query_equip and key_equip and not (query_equip & key_equip):
        return 0.0

    recall = overlap / len(query_words)
    precision = overlap / len(key_words)
    f1 = 2 * recall * precision / (recall + precision)
    # Bonus: if both query and key contain the same movement type word, prefer specificity
    shared_movement = bool((query_words & _MOVEMENT_STEMS) & key_words)
    # Tie-break toward matching equipment, so "dumbbell ..." beats "sled ..."
    # for a dumbbell exercise instead of JSON ordering deciding it.
    equip_match = bool(query_equip & key_equip)
    return f1 + (0.15 if shared_movement else 0.0) + (0.05 if equip_match else 0.0)


KB_MATCH_THRESHOLD = 0.5

# How far below the matcher's OWN best score an AI-chosen key may fall and
# still be preferred to it.
#
# The guard used to accept any key scoring above zero, which is barely a guard
# at all: measured across the 873-key library, a median of 43 keys -- and for
# the worst name 176 -- passed it for a single exercise, while the matcher
# picks exactly one. So whatever the model chose essentially always won. That
# is how 'kneeling single-arm high pulley row' (0.75) displaced the correct
# 'one-arm dumbbell row' (0.95) for a single-arm dumbbell row.
#
# A plain "must beat the matcher" rule is wrong in the other direction: the
# model is sometimes right and the matcher wrong. 'Incline Cable Fly' scores
# 0.72 for BOTH the correct 'incline cable flye' and the absurd 'cable
# incline pushdown' (a triceps exercise), so score alone cannot separate
# them, and a strict rule would have locked in the pushdown. 'Dumbbell Hammer
# Curl' and 'Bulgarian Split Squat' are the same shape: the model's answer is
# better and scores 0.11 and 0.13 BELOW the matcher's.
#
# 0.15 is chosen from those measurements -- wide enough to let every observed
# good override through, narrow enough to reject every observed bad one.
KB_AI_KEY_MARGIN = 0.15

# Bump whenever any matching rule above changes: the thresholds, the modifier
# sets, the scorer or the alias table.
#
# Guides are cached in ExerciseGuide rows, and the stored images were chosen
# by whatever rules were current when the row was written. Three migrations
# exist purely to delete rows with bad photos (0029, 0031, 0040) -- that is
# this problem being swept up by hand, one incident at a time. A version
# stamped on the row lets the read path notice a stale choice and re-resolve
# it instead, so a rules fix heals every affected row on next open.
#
# 2: the glute-ham raise family. The KB's own "glute ham raise" entry is
#    mislabelled (its photos are a GHD back extension), so every cached row
#    for that movement -- and for "nordic curl", which was resolving to
#    BARBELL CURL -- holds the wrong images and has to be re-resolved.
# 3: machine incline press, which was resolving to the Smith-machine
#    (barbell) incline bench press.
# 4: single-arm cable row, whose photos were reported as a glute press.
# 5: plain push-ups, which were resolving to handstand and clock push-ups.
# 6: the AI-key floor in _kb_key_is_consistent. Rows written before it could
#    hold 'backward drag' (a sled) for a backward treadmill walk, and a v5
#    stamp told the read path to trust them.
# 7: the photo audit. Two blind reads of all 873 folders moved 116 of them to
#    the exercise they actually depict and withheld those under their own
#    name, and resolution now tries the library's own spelling before the
#    canonical one. Every cached row predates all of it, so without this
#    bump an existing user keeps the pre-audit photos forever -- which is
#    how this was caught: a staging plan resolved Incline Dumbbell Press to
#    nothing because a stale row said so.
# 8: nothing is withheld on a model read any more, and an assignment now
#    outranks a per-request AI key. Cached rows written under v7 may hold a
#    blank where a photo exists, which is the state this change exists to
#    end, so they re-resolve.
KB_MATCH_VERSION = 8


def _alias_for(name: str):
    """
    Alias lookup that tolerates how the AI actually writes exercise names.

    Tries, in order: the name as written; with any parenthetical qualifier
    removed; with a leading "Label: " prefix removed; with both removed.

    Each pass earns its place. Without paren-stripping, "Lateral Raises
    (Dumbbell)" missed the "lateral raises" alias. Without prefix-stripping,
    every "Metabolic Finisher: X" name diluted its own token overlap enough to
    fall below the match threshold and show no image at all.
    """
    text = re.sub(r'\s+', ' ', (name or '').lower()).strip()
    no_parens = re.sub(r'\s*\([^)]*\)', '', text).strip()
    # Only strip a short leading label, so "squat: low bar" style names survive.
    no_prefix = re.sub(r'^[a-z][a-z\s&-]{0,24}:\s*', '', text).strip()
    no_both = re.sub(r'^[a-z][a-z\s&-]{0,24}:\s*', '', no_parens).strip()

    for candidate in (text, no_parens, no_prefix, no_both):
        if candidate and candidate in _KB_ALIASES:
            return _KB_ALIASES[candidate]
    return None


def _resolve_kb_key(name: str):
    """
    THE single entry point for turning an exercise name into a KB key.

    Alias table first, then best scored match above the threshold.

    Previously the alias table was consulted only by _get_kb_candidates, which
    merely builds the shortlist shown to the AI. The image lookup ran its own
    unaliased copy of the scoring loop, so whenever the AI returned
    `kb_key: null` -- or on the generic-guide path -- every alias was bypassed.
    That is why "Pec Deck Fly Machine" still resolved to "reverse machine flyes"
    after the alias was added: the fix only ever covered half the paths.

    Returns (key, score) with key=None on a miss.
    """
    exact = _resolve_exact_kb_key(name)
    if exact:
        return exact, 1.0

    return _best_scored_kb_key(name)


def _resolve_exact_kb_key(name: str):
    """
    The folder this name IS, with no scoring: alias, library spelling, or
    canonical spelling. None when the name is not one of the library's own.

    Split out from the scorer because the two answer different questions and
    the comparative AI-key guard needs them apart. An exact answer is not a
    score of 1.0 to be compared against -- `_kb_score` is unbounded and
    routinely exceeds 1 -- it is the answer, and an AI key that disagrees
    with it is simply wrong.
    """
    kb = _load_exercise_kb()

    alias = _alias_for(name)
    if alias and alias in kb:
        return alias

    # The library's own spelling is tried BEFORE the canonical one, and the
    # order is load-bearing. `canonical()` folds some library names into a
    # neighbour ("floor press", "hang clean", "cable shoulder press"), so
    # canonicalising first made six folders resolve to a DIFFERENT folder's
    # photos. A name that is already a folder is that folder; folding is for
    # names that are not.
    raw = (name or '').strip().lower()
    if raw in kb:
        return raw

    # An exact catalogue name. The plan generator now names exercises from
    # the library, so for a generated plan this is the common path and no
    # scoring happens at all -- which is the point: scoring a name against
    # folder names is what served a calf stretch for a plank.
    canonical_key = (exercise_names.canonical(name) or '').strip().lower()
    if canonical_key in kb:
        return canonical_key
    return None


def _best_scored_kb_key(name: str):
    """The scorer alone: the best-matching folder and its score."""
    kb = _load_exercise_kb()

    query_words = _kb_tokenize(name)
    if not query_words:
        return None, 0.0

    best_key, best_score = None, 0.0
    for key, key_words in _kb_key_tokens().items():
        score = _kb_score(query_words, key_words)
        if score > best_score:
            best_key, best_score = key, score

    # 3. The scorer, kept only as a fallback for names outside the catalogue,
    #    and still subject to the audit: a folder the readers could not agree
    #    on is not shown just because a name scored well against its label.
    if best_key and best_score >= KB_MATCH_THRESHOLD:
        logger.info('exercise_kb fell back to scoring for %r -> %r (%.2f)',
                    name, best_key, best_score)
        return best_key, best_score
    return None, best_score


def _kb_key_is_consistent(name: str, key: str) -> bool:
    """
    Guard for a kb_key the AI chose.

    Even with a correct shortlist the model can pick a key whose
    muscle-flipping modifiers contradict the exercise, so re-apply the same
    rules _kb_score uses -- including that the key must share at least one
    word with the name.

    Checking the modifiers alone let through keys with NOTHING in common with
    the exercise. "Glute-Ham Raise (GHR)" and "dumbbell bicep curl" carry no
    flipping modifier on either side, so they compared equal and a hamstring
    exercise was illustrated with a biceps curl. Reported: "Glute ham raise
    exercise shows biceps curls photo". The batch paths pair AI answers with
    names by position, so one dropped element is enough to hand an exercise
    its neighbour's key.
    """
    if not key:
        return False
    # An exact answer settles it. The alias branch has always worked this
    # way; a library or canonical spelling is just as certain, and comparing
    # a certain answer by score let 'upright cable row' through for a seated
    # cable row.
    exact = _resolve_exact_kb_key(name)
    if exact:
        return key == exact
    if key not in _load_exercise_kb():
        return False

    key_score = _kb_score(_kb_tokenize(name), _kb_tokenize(key))
    if key_score <= 0:
        return False

    # Compare against what the matcher would have picked, rather than against
    # zero. `_resolve_kb_key` reports its best score even when that best was
    # below the threshold, so a name with no real match in the library (a
    # backward treadmill walk, say) holds the AI key to the threshold itself
    # -- which is what rejects 'backward drag' at 0.40.
    _, best = _best_scored_kb_key(name)
    floor = max(best - KB_AI_KEY_MARGIN, KB_MATCH_THRESHOLD)
    return key_score >= floor


_KB_KEY_BY_IMAGE = None


def _norm_exercise_name(text) -> str:
    """Loose key for matching a model's echoed name back to ours."""
    if not isinstance(text, str):
        return ''
    return ' '.join(re.sub(r'[^\w\s]', ' ', text.lower()).split())


def _pair_guides_with_names(names, guides_list):
    """
    Pair a batch of model guides with the exercises they describe.

    WHY NOT zip(): zip pairs by POSITION, so one missing element silently
    shifts every exercise after it onto its neighbour's guide and drops the
    last one entirely. The images survive that -- the key guard rejects a
    shifted key and the matcher recovers -- but steps, muscles and tips carry
    no guard at all, so an exercise would be stored with another exercise's
    instructions and nothing anywhere would say so.

    So the prompt asks the model to echo each exercise name, and we pair on
    that. Position is used only as a fallback, and only when the lengths
    agree, which is the one case where position cannot be silently wrong.
    Anything that cannot be paired confidently is left out: a missing guide
    regenerates on demand, a wrong one persists in the cache.

    Returns a list of (name, guide) pairs.
    """
    if not isinstance(guides_list, list):
        return []

    by_name = {}
    for guide in guides_list:
        if not isinstance(guide, dict):
            continue
        echoed = _norm_exercise_name(guide.get('exercise') or guide.get('name'))
        if echoed:
            by_name.setdefault(echoed, guide)

    paired = []
    for n in names:
        key = _norm_exercise_name(n)
        if key in by_name:
            paired.append((n, by_name[key]))

    if len(paired) == len(names):
        return paired

    # Position is only trustworthy when the model returned exactly one OBJECT
    # per exercise. A non-dict in the list means the response is already
    # malformed, so "the lengths agree" is not the reassurance it looks like.
    if (len(guides_list) == len(names)
            and all(isinstance(g, dict) for g in guides_list)):
        logger.warning(
            'guide batch: echoed names matched %d/%d, falling back to '
            'position (one object per exercise)', len(paired), len(names))
        return list(zip(names, guides_list))

    logger.error(
        'guide batch: LENGTH MISMATCH (%d guides for %d exercises); only %d '
        'paired by name, writing those and letting the rest regenerate',
        len(guides_list), len(names), len(paired))
    return paired


def _kb_key_for_images(images):
    """The KB key a cached guide's images were taken from, or None."""
    global _KB_KEY_BY_IMAGE
    if _KB_KEY_BY_IMAGE is None:
        _KB_KEY_BY_IMAGE = {
            url: key for key, urls in _load_exercise_kb().items() for url in urls}
    for url in images or []:
        if url in _KB_KEY_BY_IMAGE:
            return _KB_KEY_BY_IMAGE[url]
    return None


def _lookup_exercise_images(name: str) -> list:
    """
    The photos to show for an exercise, or none.

    The photo audit is applied HERE and not in `_resolve_kb_key`, which also
    answers "what muscles does this work" for superset validation. Gating the
    shared resolver on photo verification meant an unverified PHOTO also
    removed the exercise's MUSCLE DATA, and `profile_for` started returning
    None for exercises it had always known -- two unrelated questions broken
    by one answer.
    """
    kb = _load_exercise_kb()

    # What the audit decided for this exercise by name: a folder re-pointed
    # at what it actually shows, or a human's answer from the review page.
    # `none` is a recorded answer -- nothing in the library depicts this --
    # and is honoured rather than fallen through.
    assigned = photo_audit.key_for(exercise_names.canonical(name))
    if assigned == 'none':
        logger.info('photo audit: %r deliberately has no photo', name)
        return []
    if assigned and assigned in kb:
        return kb[assigned][:2]

    key, score = _resolve_kb_key(name)
    if key and not photo_audit.may_serve(key, name=name):
        return []
    if key:
        logger.info('exercise_kb hit for %r via key %r (score=%.2f)', name, key, score)
        return kb[key][:2]
    logger.info('exercise_kb miss for %r (best score=%.2f)', name, score)
    return []


def _images_for_exercise(name: str, kb_key=None) -> list:
    """
    Images for one exercise, preferring an AI-chosen key but validating it.

    Replaces the `kb[kb_key][:2] if kb_key and kb_key in kb else
    _lookup_exercise_images(name)` expression that was duplicated across the
    guide-generating paths and performed no sanity check on kb_key.
    """
    kb = _load_exercise_kb()

    # An explicit assignment outranks a key the model picked for this one
    # request. The assignment is reviewable data in exercise_photos.json;
    # the key is a guess made per call, and `_kb_key_is_consistent` can only
    # say it is PLAUSIBLE, never that it matches the pictures. The order
    # used to be held together by withholding, which no longer exists.
    assigned = photo_audit.key_for(exercise_names.canonical(name))
    if assigned and assigned != 'none' and assigned in kb:
        return kb[assigned][:2]

    if (kb_key and kb_key in kb and _kb_key_is_consistent(name, kb_key)
            and photo_audit.may_serve(kb_key, name=name)):
        return kb[kb_key][:2]
    if kb_key:
        logger.info('exercise_kb rejected AI key %r for %r', kb_key, name)
    return _lookup_exercise_images(name)


#: KB entries whose own photos do not show the exercise their key names.
#:
#: An alias is normally forbidden from shadowing an exact KB key -- that bug
#: has been reported twice, for "dead bug" and "pallof press", where the alias
#: overrode a perfect match and served a different movement. This is the
#: narrow exception: when the ENTRY is wrong, the exact match is the thing
#: serving the wrong picture, and redirecting it is the only fix available.
#:
#: Membership requires having LOOKED at the images. Nothing is listed here on
#: the strength of a score.
MISLABELLED_KB_KEYS = frozenset({
    # Both photos are a GHD back extension: hips hinged over the pad, hands
    # behind the head. A glute-ham raise pivots at the KNEE with the torso and
    # thighs in one line. "natural glute ham raise" is the entry that shows it.
    'glute ham raise',
})


_KB_ALIASES = {
    # NOTE: no 'dead bug' alias. The KB contains "dead bug" verbatim, so the
    # alias was overriding a perfect exact match and illustrating a supine
    # opposite-limb drill with photos of a prone superman. Reported as "Dead
    # bug shows wrong images".
    #
    # And no 'bird dog' alias either, for the same reason the pec-deck alias
    # exists: a bird dog is a quadruped opposite-limb hold, not a superman.
    # There is no bird-dog entry in the KB, so the honest result is NO images
    # rather than the wrong ones.
    # NOTE: no 'pallof press' alias -- the KB contains "pallof press" verbatim,
    # so exact matching already finds it. The old alias pointed at
    # "cable pull through", which is not a KB key at all, so it silently did
    # nothing (and would have been the wrong exercise anyway).
    # The KB has no "pec deck" key. Fuzzy matching scored "reverse machine
    # flyes" highest (shared "machine" + "flye" tokens), so a CHEST exercise was
    # illustrated with REAR-DELT photos. "butterfly" is this machine's standard
    # name in the KB.
    'pec deck': 'butterfly',
    'pec deck fly': 'butterfly',
    'pec deck flye': 'butterfly',
    'pec deck fly machine': 'butterfly',
    'pec deck machine': 'butterfly',
    'pec fly': 'butterfly',
    'pec fly machine': 'butterfly',
    'machine chest fly': 'butterfly',
    'machine chest flye': 'butterfly',
    'chest fly machine': 'butterfly',
    'butterfly machine': 'butterfly',
    # Guard the opposite direction too: rear-delt work must not match the chest
    # machine now that "butterfly" is strongly aliased.
    'rear delt machine': 'reverse machine flyes',
    'rear delt fly machine': 'reverse machine flyes',
    'reverse pec deck': 'reverse machine flyes',
    'reverse fly machine': 'reverse machine flyes',
    'machine reverse fly': 'reverse machine flyes',
    # A selectorised shoulder press shares every token with "smith machine
    # overhead shoulder press", and the AI was told to prefer the most specific
    # key containing all the name's words -- so it picked the Smith one and
    # illustrated a barbell in a rack. Reported: "Machine shoulder press shows
    # wrong exercise photos".
    'machine shoulder press': 'machine shoulder (military) press',
    'shoulder press machine': 'machine shoulder (military) press',
    'seated machine shoulder press': 'machine shoulder (military) press',
    'machine overhead press': 'machine shoulder (military) press',
    'overhead press machine': 'machine shoulder (military) press',
    # Same failure on the incline: "Machine Incline Press" contains every word
    # of "smith machine incline bench press" and scored 0.95 against it, so a
    # barbell in a Smith rack beat the plate-loaded machine entry (0.72), which
    # the KB calls "leverage". Reported: "Machine incline press has barbell
    # incline press photos".
    'machine incline press': 'leverage incline chest press',
    'machine incline chest press': 'leverage incline chest press',
    'incline machine press': 'leverage incline chest press',
    'incline chest press machine': 'leverage incline chest press',
    'incline press machine': 'leverage incline chest press',
    'incline machine chest press': 'leverage incline chest press',
    'machine incline bench press': 'leverage incline chest press',
    'seated machine incline press': 'leverage incline chest press',
    # "Weighted Dips" shares 'weighted' and 'dip' with "weighted bench dip",
    # which outscored every bar-dip key -- so a belt-loaded dip on parallel
    # bars was illustrated with hands-behind-on-a-bench photos. Plain "Dips"
    # fell to "bench dips" the same way. Reported: "Weighted dips also has
    # wrong photos".
    'weighted dips': 'dips - chest version',
    'weighted dip': 'dips - chest version',
    'weighted chest dips': 'dips - chest version',
    'dips': 'dips - chest version',
    'dip': 'dips - chest version',
    # A chest-supported row is done lying face-down on a pad, and nothing in
    # these names says so to the matcher. "Chest-Supported T-Bar Row" fell to
    # the standing, bent-over "t-bar row with handle"; plain "Chest Supported
    # Row" shared only 'row' and fell to "inverted row" (bodyweight, under a
    # bar). The KB's prone versions carry 'lying'/'incline' in their names, so
    # the flipping-modifier rule ruled them out. Reported: "Chest supported
    # rows also has wrong images".
    'chest supported t-bar row': 'lying t-bar row',
    'chest supported t-bar rows': 'lying t-bar row',
    'chest-supported t-bar row': 'lying t-bar row',
    'chest-supported t-bar rows': 'lying t-bar row',
    'chest supported t bar row': 'lying t-bar row',
    'chest-supported t bar row': 'lying t-bar row',
    't-bar row (chest supported)': 'lying t-bar row',
    't-bar rows (chest supported)': 'lying t-bar row',
    't-bar row (chest-supported)': 'lying t-bar row',
    'chest supported dumbbell row': 'dumbbell incline row',
    'chest supported dumbbell rows': 'dumbbell incline row',
    'chest-supported dumbbell row': 'dumbbell incline row',
    'chest-supported dumbbell rows': 'dumbbell incline row',
    'dumbbell row (chest supported)': 'dumbbell incline row',
    'chest supported machine row': 'leverage iso row',
    'chest-supported machine row': 'leverage iso row',
    'chest supported row machine': 'leverage iso row',
    'chest supported row (machine)': 'leverage iso row',
    'chest-supported row (machine)': 'leverage iso row',
    'chest supported row': 'dumbbell incline row',
    'chest supported rows': 'dumbbell incline row',
    'chest-supported row': 'dumbbell incline row',
    'chest-supported rows': 'dumbbell incline row',
    # The KB calls this "one-arm dumbbell row", and "single" shares nothing
    # with "one". Scoring still found it, but the AI-chosen key was only
    # checked for sharing a word, so "dumbbell one-arm upright row" (a
    # shoulder exercise) or "kneeling single-arm high pulley row" got through
    # -- and a cached guide kept those photos. Reported: "Single Arm dumbbell
    # row also has wrong images".
    'single arm dumbbell row': 'one-arm dumbbell row',
    'single arm dumbbell rows': 'one-arm dumbbell row',
    'single-arm dumbbell row': 'one-arm dumbbell row',
    'single-arm dumbbell rows': 'one-arm dumbbell row',
    'one arm dumbbell row': 'one-arm dumbbell row',
    'one arm dumbbell rows': 'one-arm dumbbell row',
    'one-arm dumbbell rows': 'one-arm dumbbell row',
    'dumbbell single arm row': 'one-arm dumbbell row',
    'dumbbell single-arm row': 'one-arm dumbbell row',
    'single arm db row': 'one-arm dumbbell row',
    # The cable version scored highest against "seated one-arm cable pulley
    # rows", and every other key it could reach is also a row -- so the photo
    # reported as a glute press came from that entry itself. Reported: "Single
    # arm cable row also has wrong image. It's showing glute press". Not added
    # to MISLABELLED_KB_KEYS: nobody has looked at its photos yet, and that
    # list requires it. The two-arm seated cable row is the same pull from the
    # same seat.
    'single arm cable row': 'seated cable rows',
    'single arm cable rows': 'seated cable rows',
    'single-arm cable row': 'seated cable rows',
    'single-arm cable rows': 'seated cable rows',
    'one arm cable row': 'seated cable rows',
    'one-arm cable row': 'seated cable rows',
    'cable single arm row': 'seated cable rows',
    'cable single-arm row': 'seated cable rows',
    'seated single arm cable row': 'seated cable rows',
    'single arm seated cable row': 'seated cable rows',
    # The KB calls the plain push-up "pushups", one word, which shares no token
    # with "push" + "up(s)". So the hyphenated spellings fell to whichever
    # three-word variant came first in the file: "Push-Ups" to "handstand
    # push-ups" and "Push-Up" to "clock push-up". Reported: "Pushups also show
    # wrong images".
    'push-ups': 'pushups',
    'push-up': 'pushups',
    'push ups': 'pushups',
    'push up': 'pushups',
    'pushup': 'pushups',
    'bodyweight push-ups': 'pushups',
    'bodyweight push-up': 'pushups',
    'bodyweight push ups': 'pushups',
    'standard push-ups': 'pushups',
    'standard push-up': 'pushups',
    # A standing dumbbell lateral raise was matching "dumbbell lying rear
    # lateral raise" -- the model picked a LYING rear-delt exercise to
    # illustrate a standing side-delt one. "side lateral raise" is the right key.
    'lateral raise': 'side lateral raise',
    'lateral raises': 'side lateral raise',
    'dumbbell lateral raise': 'side lateral raise',
    'dumbbell lateral raises': 'side lateral raise',
    'db lateral raise': 'side lateral raise',
    'side lateral raise': 'side lateral raise',
    'side lateral raises': 'side lateral raise',
    'standing lateral raise': 'side lateral raise',
    'shoulder lateral raise': 'side lateral raise',
    'machine lateral raise': 'seated side lateral raise',
    'lateral raise machine': 'seated side lateral raise',
    'seated lateral raise': 'seated side lateral raise',
    'cable lateral raise': 'cable seated lateral raise',
    'cable lateral raises': 'cable seated lateral raise',
    # ...but a REAR lateral raise genuinely is the lying/bent-over movement.
    'rear lateral raise': 'dumbbell lying rear lateral raise',
    'rear delt raise': 'dumbbell lying rear lateral raise',
    'lying rear lateral raise': 'dumbbell lying rear lateral raise',
    'bent over lateral raise': 'bent over low-pulley side lateral',
    # Conditioning blocks. These arrive as "Metabolic Finisher: X" — the prefix
    # is stripped by _alias_for before lookup. The KB spells several of these
    # differently enough that token scoring never reaches the threshold.
    'battle ropes': 'battling ropes',
    'battle rope': 'battling ropes',
    'treadmill hiit': 'running, treadmill',
    'treadmill sprints': 'running, treadmill',
    'treadmill run': 'running, treadmill',
    'treadmill walk': 'walking, treadmill',
    'incline treadmill walk': 'walking, treadmill',
    'treadmill': 'walking, treadmill',
    'elliptical': 'elliptical trainer',
    'stationary bike': 'bicycling, stationary',
    'rowing machine': 'rowing, stationary',

    # The KB's own "glute ham raise" entry is MISLABELLED: both its photos
    # show a GHD back extension -- hips hinged over the pad, hands behind the
    # head -- which is a lower-back movement, not a knee-flexion one. So the
    # exact name match served the wrong exercise, and no amount of better
    # matching fixes a wrong label. "natural glute ham raise" is the entry
    # whose photos actually show the movement: knees anchored, torso and
    # thighs in one line, pivoting at the KNEE down to the hands. Checked by
    # looking at all four images, not by scoring names.
    #
    # Reported twice: "Glute ham raise excercise shows biceps curls photo",
    # then again after the first fix pointed it at the mislabelled entry.
    'glute ham raise': 'natural glute ham raise',
    'glute-ham raise': 'natural glute ham raise',
    'glute ham raises': 'natural glute ham raise',
    'glute-ham raises': 'natural glute ham raise',
    'ghr': 'natural glute ham raise',
    # Same movement, and both were resolving somewhere worse: "nordic curl"
    # scored highest against BARBELL CURL -- a biceps exercise on a hamstring
    # movement, the exact failure reported for Lying Hamstring Curl -- and
    # "nordic hamstring curl" landed on a seated band curl.
    'nordic curl': 'natural glute ham raise',
    'nordic curls': 'natural glute ham raise',
    'nordic ham curl': 'natural glute ham raise',
    'nordic hamstring curl': 'natural glute ham raise',
    'nordic hamstring curls': 'natural glute ham raise',
}


def _get_kb_candidates(name: str, top_n: int = 20) -> list:
    """
    Shortlist of KB keys for Gemini to choose from.

    Shares the tokenizer, stemmer and scoring rules with _resolve_kb_key, so the
    shortlist can never disagree with what the image lookup would pick.
    """
    kb = _load_exercise_kb()

    alias = _alias_for(name)
    if alias and alias in kb:
        return [alias]

    query_words = _kb_tokenize(name)
    if not query_words:
        return []

    scored = []
    for key, key_words in _kb_key_tokens().items():
        score = _kb_score(query_words, key_words)
        if score > 0:
            scored.append((score, key))

    scored.sort(reverse=True)
    return [key for _, key in scored[:top_n]]


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def exercise_guide(request):
    # The broad `except Exception` below already turns a ClaudeError into a
    # 503, so only the call is imported here.
    from .claude import call_claude_json
    name = request.GET.get('name', '').strip()
    if not name:
        return Response({'error': 'name is required'}, status=status.HTTP_400_BAD_REQUEST)

    unit = _user_unit(request.user)
    # The caller passes the id of the exact exercise row on the card, so the
    # advice is computed against the same prescription the user is reading.
    row = _prescription_row(
        request.user, name, exercise_id=request.GET.get('exercise_id') or None)
    measurement_type = ((row.measurement_type if row else None)
                        or exercise_types.classify(name))
    prescribed = row.reps if row else None

    # Progression advice is computed fresh on EVERY request, never served from
    # the cache. It is derived from logged history, so a cached copy is wrong the
    # moment a set is logged -- which is exactly how 31 guides ended up still
    # repeating "Maintain 90.0lb" days after that logic was fixed.
    advice = _build_exercise_advice(
        request.user, name, measurement_type, prescribed, unit, exercise=row)

    # The cache holds only stable content: steps, muscles, tips, images.
    # Prefer this user's row, fall back to the shared generic one. `.filter()
    # .first()` rather than `.get()` because name uniqueness is scoped per-user,
    # so a case variant can legitimately match more than one row.
    cached = (
        ExerciseGuide.objects
        .filter(user=request.user, name__iexact=name)
        .first()
        or ExerciseGuide.objects.filter(user=None, name__iexact=name).first()
    )
    if cached is not None and isinstance(cached.data, dict):
        stale = (cached.data.get('advice_version') or 0) < ADVICE_VERSION
        if not stale:
            logger.info('exercise_guide: DB hit for %r (personalised=%s)',
                        name, cached.user_id is not None)
            payload = dict(cached.data)
            # The cached images were chosen by whatever rules applied when the
            # row was written, so a row older than the current rules gets its
            # choice re-examined on read.
            #
            # This replaces an alias-only repair that could only fix a name
            # someone had already written an alias for -- which is why fixing
            # the rules used to need a migration to delete the stale rows.
            # `_images_for_exercise` keeps the cached key when today's guard
            # still accepts it, so a good AI pick survives; otherwise it falls
            # back to the matcher. Re-resolving is a few hundred token-set
            # comparisons, and nothing is written back: the read path stays
            # read-only and the row heals for real next time it is rebuilt.
            if (payload.get('kb_match_version') or 0) < KB_MATCH_VERSION:
                cached_key = _kb_key_for_images(payload.get('images'))
                payload['images'] = _images_for_exercise(name, cached_key)
            payload.update(advice)
            payload['measurement_type'] = measurement_type
            payload['unit'] = unit
            return Response(payload)
        logger.info('exercise_guide: stale cache for %r (v%s < v%s), regenerating',
                    name, cached.data.get('advice_version'), ADVICE_VERSION)

    # Get top KB candidates via F1 matching for Gemini to choose from
    kb_candidates = _get_kb_candidates(name, top_n=20)
    candidates_block = (
        f'\n\nExercise image library keys (pick the best match or null):\n{chr(10).join(kb_candidates)}'
        if kb_candidates else ''
    )

    prompt = f"""Return a JSON object for the exercise "{name}" with exactly these fields:
- "steps": array of 4-6 strings, each a clear action step for performing the exercise correctly
- "muscles": array of 2-4 strings, the primary muscles targeted (short names like "Quadriceps", "Glutes")
- "tips": array of 2-3 strings, common mistakes to avoid or form cues
- "category": exactly one of: squat, push, press, pull, row, hinge, curl, lunge, core, cardio, other
- "kb_key": the single best-matching key from the library below, or null if none is a good match{candidates_block}

Return only valid JSON, no extra text."""

    try:
        guide = call_claude_json(
            system_prompt='You are a certified personal trainer providing exercise instruction.',
            user_prompt=prompt,
        )
        kb_key = guide.pop('kb_key', None)
        guide['images'] = _images_for_exercise(name, kb_key)
        guide['kb_match_version'] = KB_MATCH_VERSION
        guide['advice_version'] = ADVICE_VERSION
        # Generic row: stable content only, shared across users. Advice is never
        # written here -- it is computed per request from the caller's history.
        for volatile in ('recommended_weight', 'recommended_target',
                         'coaching_note'):
            guide.pop(volatile, None)
        ExerciseGuide.objects.update_or_create(
            user=None, name=name, defaults={'data': guide})
        payload = dict(guide)
        payload.update(advice)
        payload['measurement_type'] = measurement_type
        payload['unit'] = unit
        return Response(payload)
    except Exception as exc:
        logger.error('exercise_guide failed for %r: %s', name, exc, exc_info=True)
        return Response({'error': str(exc)}, status=status.HTTP_503_SERVICE_UNAVAILABLE)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def meal_guide(request):
    name = request.GET.get('name', '').strip()
    if not name:
        return Response({'error': 'name is required'}, status=status.HTTP_400_BAD_REQUEST)

    try:
        cached = MealGuide.objects.get(name__iexact=name)
        logger.info('meal_guide: DB hit for %r', name)
        return Response(cached.data)
    except MealGuide.DoesNotExist:
        pass

    calories = request.GET.get('calories', '')
    protein = request.GET.get('protein', '')
    carbs = request.GET.get('carbs', '')
    fat = request.GET.get('fat', '')
    macro_hint = f' (target: {calories} kcal, {protein}g protein, {carbs}g carbs, {fat}g fat)' if calories else ''

    prompt = f"""Return a JSON object for the meal "{name}"{macro_hint} with exactly these fields:
- "ingredients": array of 6-10 strings, each an ingredient with quantity (e.g. "200g chicken breast", "1 tbsp olive oil")
- "steps": array of 4-7 strings, each a clear cooking/preparation step
- "prep_time": string, total prep + cook time (e.g. "25 minutes")
- "tips": array of 2-3 strings, tips for making it healthier, tastier, or easier

Return only valid JSON, no extra text."""

    try:
        guide = call_gemini_json(
            system_prompt='You are a professional chef and nutritionist providing healthy meal preparation guidance.',
            user_prompt=prompt,
        )
        MealGuide.objects.create(name=name, data=guide)
        return Response(guide)
    except Exception as exc:
        logger.error('meal_guide failed for %r: %s', name, exc, exc_info=True)
        return Response({'error': str(exc)}, status=status.HTTP_503_SERVICE_UNAVAILABLE)


# ---------------------------------------------------------------------------
# Diet Planner
# ---------------------------------------------------------------------------

def _compute_tdee(profile) -> int:
    if not profile or not all([profile.weight_kg, profile.height_cm, profile.age, profile.gender]):
        return 2000  # fallback

    w = profile.weight_kg
    h = profile.height_cm
    a = profile.age

    if profile.gender == 'male':
        bmr = 10 * w + 6.25 * h - 5 * a + 5
    else:
        bmr = 10 * w + 6.25 * h - 5 * a - 161

    activity_multipliers = {
        'sedentary': 1.2,
        'lightly_active': 1.375,
        'moderately_active': 1.55,
        'very_active': 1.725,
    }
    multiplier = activity_multipliers.get(profile.activity_level or 'sedentary', 1.2)
    tdee = bmr * multiplier

    goal_adjustments = {
        'lose_fat': -500,
        'build_muscle': +300,
        'maintain': 0,
    }
    tdee += goal_adjustments.get(profile.fitness_goal or 'maintain', 0)
    return max(1200, round(tdee))


def _diet_macro_splits(target_calories: int, goal: str) -> tuple[int, int, int]:
    if goal == 'lose_fat':
        protein_pct, fat_pct, carb_pct = 0.35, 0.30, 0.35
    elif goal == 'build_muscle':
        protein_pct, fat_pct, carb_pct = 0.30, 0.25, 0.45
    else:
        protein_pct, fat_pct, carb_pct = 0.25, 0.30, 0.45

    protein_g = round((target_calories * protein_pct) / 4)
    fat_g = round((target_calories * fat_pct) / 9)
    carbs_g = round((target_calories * carb_pct) / 4)
    return protein_g, carbs_g, fat_g


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def diet_plan_generate(request):
    from .gemini import call_gemini_json, GeminiError as _GeminiError

    try:
        profile = request.user.profile
    except Exception:
        profile = None

    target_calories = _compute_tdee(profile)
    goal = getattr(profile, 'fitness_goal', 'maintain') or 'maintain'
    diet_pref = getattr(profile, 'dietary_preference', 'non_veg') or 'non_veg'
    protein_g, carbs_g, fat_g = _diet_macro_splits(target_calories, goal)

    # Cultural/preference fields from request
    country = (request.data.get('country') or '').strip()
    cuisine_preference = (request.data.get('cuisine_preference') or '').strip()
    usual_foods = (request.data.get('usual_foods') or '').strip()
    duration_days = int(request.data.get('duration_days') or 7)
    if duration_days not in (7, 14):
        duration_days = 7

    cultural_lines = []
    if country:
        cultural_lines.append(f'Country/region: {country}')
    if cuisine_preference:
        cultural_lines.append(f'Cuisine preference: {cuisine_preference}')
    if usual_foods:
        cultural_lines.append(f'Usual foods / preferences: {usual_foods}')
    cultural_text = ('\n' + '\n'.join(cultural_lines)) if cultural_lines else ''

    # Instructions extracted from an uploaded dietitian document
    # (see diet_document_parse). These come from a professional who has seen the
    # user, so they outrank the computed targets.
    dietitian_notes = (request.data.get('dietitian_notes') or '').strip()
    dietitian_text = ''
    if dietitian_notes:
        dietitian_text = (
            "\n\nThe user's dietitian has given them these written instructions. "
            'They take PRECEDENCE over the calculated targets above — where they '
            'conflict, follow the dietitian and adjust the macros to match. Do '
            'not contradict any stated restriction:\n'
            + dietitian_notes[:4000]
        )

    system = (
        'You are a certified nutritionist. Generate a structured multi-day diet plan as valid JSON only. '
        'No markdown, no explanation — just the JSON object.'
    )
    user_prompt = (
        f'Generate a {duration_days}-day diet plan with daily targets of {target_calories} kcal, '
        f'{protein_g}g protein, {carbs_g}g carbs, {fat_g}g fat. '
        f'Dietary preference: {diet_pref}. Fitness goal: {goal}.{cultural_text}'
        f'{dietitian_text}\n'
        f'Each day should have 4 meals (breakfast, lunch, dinner, snack). '
        f'Vary meals across days — do not repeat the same meals every day. '
        'Return JSON matching exactly this schema:\n'
        '{\n'
        '  "title": "string",\n'
        '  "description": "string",\n'
        '  "meals": [\n'
        '    {\n'
        '      "day_number": number,\n'
        '      "meal_type": "breakfast|lunch|dinner|snack",\n'
        '      "name": "string",\n'
        '      "description": "string",\n'
        '      "calories": number,\n'
        '      "protein_g": number,\n'
        '      "carbs_g": number,\n'
        '      "fat_g": number\n'
        '    }\n'
        '  ]\n'
        '}\n'
        f'Include meals for all {duration_days} days (day_number 1 through {duration_days}). '
        'Do not truncate the JSON.'
    )

    try:
        plan_data = call_gemini_json(system_prompt=system, user_prompt=user_prompt)
    except _GeminiError as e:
        return Response({'detail': str(e)}, status=status.HTTP_503_SERVICE_UNAVAILABLE)

    if 'title' not in plan_data or 'meals' not in plan_data:
        return Response({'detail': 'AI returned invalid diet plan.'}, status=status.HTTP_502_BAD_GATEWAY)

    plan_data['target_calories'] = target_calories
    plan_data['protein_g'] = protein_g
    plan_data['carbs_g'] = carbs_g
    plan_data['fat_g'] = fat_g
    return Response(plan_data)


@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
def diet_plans(request):
    if request.method == 'GET':
        plans = DietPlan.objects.filter(user=request.user)
        return Response(DietPlanSerializer(plans, many=True).data)

    data = request.data
    if 'title' not in data or 'meals' not in data:
        return Response({'detail': 'title and meals are required.'}, status=status.HTTP_400_BAD_REQUEST)

    plan = DietPlan.objects.create(
        user=request.user,
        title=data['title'],
        description=data.get('description', ''),
        target_calories=data.get('target_calories', 2000),
        protein_g=data.get('protein_g', 0),
        carbs_g=data.get('carbs_g', 0),
        fat_g=data.get('fat_g', 0),
        generated_by_ai=True,
    )
    for i, meal_data in enumerate(data['meals']):
        Meal.objects.create(
            plan=plan,
            day_number=meal_data.get('day_number', 1),
            meal_type=meal_data.get('meal_type', 'snack'),
            name=meal_data['name'],
            description=meal_data.get('description', ''),
            calories=meal_data.get('calories', 0),
            protein_g=meal_data.get('protein_g', 0),
            carbs_g=meal_data.get('carbs_g', 0),
            fat_g=meal_data.get('fat_g', 0),
            order=i,
        )

    return Response(DietPlanDetailSerializer(plan).data, status=status.HTTP_201_CREATED)


@api_view(['GET', 'DELETE'])
@permission_classes([IsAuthenticated])
def diet_plan_detail(request, plan_id):
    plan = get_object_or_404(DietPlan, pk=plan_id, user=request.user)

    if request.method == 'GET':
        return Response(DietPlanDetailSerializer(plan).data)

    plan.delete()
    return Response(status=status.HTTP_204_NO_CONTENT)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def diet_plan_activate(request, plan_id):
    plan = get_object_or_404(DietPlan, pk=plan_id, user=request.user)
    DietPlan.objects.filter(user=request.user, is_active=True).update(is_active=False)
    plan.is_active = True
    plan.save(update_fields=['is_active'])
    return Response(DietPlanSerializer(plan).data)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def food_scan(request):
    from .gemini import call_gemini_vision_json, GeminiError as _GeminiError

    image_file = request.FILES.get('image')
    if not image_file:
        return Response({'detail': 'image is required.'}, status=status.HTTP_400_BAD_REQUEST)

    image_bytes = image_file.read()
    mime_type = image_file.content_type or 'image/jpeg'

    system = (
        'You are a nutrition expert. Analyze the food image and return macronutrient data as JSON only. '
        'No markdown, no explanation.'
    )
    user_prompt = (
        'Identify the food(s) in this image and estimate nutritional info for the visible serving. '
        'Return JSON matching exactly this schema:\n'
        '{\n'
        '  "food_name": "string",\n'
        '  "serving_size": "string (e.g. 1 plate, 200g)",\n'
        '  "calories": number,\n'
        '  "protein_g": number,\n'
        '  "carbs_g": number,\n'
        '  "fat_g": number,\n'
        '  "fiber_g": number or null,\n'
        '  "notes": "string"\n'
        '}'
    )

    try:
        result = call_gemini_vision_json(
            system_prompt=system,
            user_prompt=user_prompt,
            image_bytes=image_bytes,
            mime_type=mime_type,
        )
    except _GeminiError as e:
        return Response({'detail': str(e)}, status=status.HTTP_503_SERVICE_UNAVAILABLE)

    if 'food_name' not in result or 'calories' not in result:
        return Response({'detail': 'AI returned invalid food data.'}, status=status.HTTP_502_BAD_GATEWAY)

    scan = FoodScanResult.objects.create(
        user=request.user,
        food_name=result['food_name'],
        serving_size=result.get('serving_size', ''),
        calories=result.get('calories', 0),
        protein_g=result.get('protein_g', 0),
        carbs_g=result.get('carbs_g', 0),
        fat_g=result.get('fat_g', 0),
        fiber_g=result.get('fiber_g'),
        notes=result.get('notes', ''),
    )
    return Response(FoodScanResultSerializer(scan).data, status=status.HTTP_201_CREATED)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def food_scan_history(request):
    scans = FoodScanResult.objects.filter(user=request.user)[:50]
    return Response(FoodScanResultSerializer(scans, many=True).data)


# ---------------------------------------------------------------------------
# Body Scanner
# ---------------------------------------------------------------------------

@api_view(['POST'])
@permission_classes([IsAuthenticated])
def body_scan(request):
    from .gemini import call_gemini_vision_json, GeminiError as _GeminiError

    image_file = request.FILES.get('image')
    if not image_file:
        return Response({'detail': 'image is required.'}, status=status.HTTP_400_BAD_REQUEST)

    image_bytes = image_file.read()
    mime_type = image_file.content_type or 'image/jpeg'

    system = (
        'You are a certified fitness assessor. Analyze the body image and provide an assessment as JSON only. '
        'Always include a disclaimer that this is an AI estimate, not a medical assessment. '
        'No markdown, no explanation — just the JSON object.'
    )
    user_prompt = (
        'Analyze this body/physique image and provide a fitness assessment. '
        'Return JSON matching exactly this schema:\n'
        '{\n'
        '  "body_fat_pct": number or null,\n'
        '  "physique_category": "string (e.g. Lean, Athletic, Average, Overweight)",\n'
        '  "muscle_mass_note": "string",\n'
        '  "posture_notes": "string",\n'
        '  "recommendations": "string",\n'
        '  "disclaimer": "string"\n'
        '}'
    )

    try:
        result = call_gemini_vision_json(
            system_prompt=system,
            user_prompt=user_prompt,
            image_bytes=image_bytes,
            mime_type=mime_type,
        )
    except _GeminiError as e:
        return Response({'detail': str(e)}, status=status.HTTP_503_SERVICE_UNAVAILABLE)

    if 'physique_category' not in result:
        return Response({'detail': 'AI returned invalid body scan data.'}, status=status.HTTP_502_BAD_GATEWAY)

    scan = BodyScanResult.objects.create(
        user=request.user,
        body_fat_pct=result.get('body_fat_pct'),
        physique_category=result.get('physique_category', ''),
        muscle_mass_note=result.get('muscle_mass_note', ''),
        posture_notes=result.get('posture_notes', ''),
        recommendations=result.get('recommendations', ''),
        disclaimer=result.get('disclaimer', 'This is an AI estimate, not a medical assessment.'),
    )
    return Response(BodyScanResultSerializer(scan).data, status=status.HTTP_201_CREATED)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def body_scan_history(request):
    scans = BodyScanResult.objects.filter(user=request.user)[:20]
    return Response(BodyScanResultSerializer(scans, many=True).data)


# ---------------------------------------------------------------------------
# Meal Log
# ---------------------------------------------------------------------------

@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
def meal_logs(request):
    if request.method == 'GET':
        date_str = request.query_params.get('date')
        qs = MealLog.objects.filter(user=request.user)
        if date_str:
            qs = qs.filter(date=date_str)
        else:
            # The user's today, not the server's. This line is the reported
            # bug: at 11pm Eastern it asked for the next UTC day and returned
            # nothing against five logged meals.
            qs = qs.filter(date=user_today(request.user))
        return Response(MealLogSerializer(qs, many=True).data)

    ser = MealLogSerializer(data=request.data)
    if not ser.is_valid():
        return Response(ser.errors, status=status.HTTP_400_BAD_REQUEST)
    ser.save(user=request.user)
    return Response(ser.data, status=status.HTTP_201_CREATED)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def meal_log_daily(request):
    """
    Per-day macro totals for the trailing `days` (default 14) ending on the
    user's today, one row per day including empty ones so a chart shows gaps
    as gaps. fiber_g is null for a day where no meal recorded fiber.
    """
    try:
        days = max(1, min(int(request.query_params.get('days') or 14), 90))
    except ValueError:
        return Response({'detail': 'days must be an integer'},
                        status=status.HTTP_400_BAD_REQUEST)
    end = user_today(request.user)
    start = end - timedelta(days=days - 1)

    rows = {}
    for i in range(days):
        d = start + timedelta(days=i)
        rows[d] = {'date': d.isoformat(), 'meals': 0, 'calories': 0,
                   'protein_g': 0.0, 'carbs_g': 0.0, 'fat_g': 0.0,
                   'fiber_g': None}
    logs = MealLog.objects.filter(user=request.user, date__gte=start, date__lte=end)
    for m in logs:
        row = rows[m.date]
        row['meals'] += 1
        row['calories'] += m.calories or 0
        row['protein_g'] += m.protein_g or 0
        row['carbs_g'] += m.carbs_g or 0
        row['fat_g'] += m.fat_g or 0
        if m.fiber_g is not None:
            row['fiber_g'] = (row['fiber_g'] or 0) + m.fiber_g
    return Response(list(rows.values()))


@api_view(['DELETE'])
@permission_classes([IsAuthenticated])
def meal_log_detail(request, log_id):
    log = get_object_or_404(MealLog, pk=log_id, user=request.user)
    log.delete()
    return Response(status=status.HTTP_204_NO_CONTENT)


# ---------------------------------------------------------------------------
# Health Sync (Apple Shortcuts)
# ---------------------------------------------------------------------------

@api_view(['GET', 'DELETE'])
@permission_classes([IsAuthenticated])
def health_connect(request):
    """GET: returns the user's auth token for use in the Shortcuts setup.
       DELETE: disconnects and wipes all health data."""
    if request.method == 'DELETE':
        try:
            request.user.health_connection.delete()
        except HealthConnection.DoesNotExist:
            pass
        HealthDailySummary.objects.filter(user=request.user).delete()
        HealthWorkout.objects.filter(user=request.user).delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    # The model mints the token on save; no derivation here. This used to
    # duplicate the md5 scheme, so fixing the model alone would not have been
    # enough.
    conn, _ = HealthConnection.objects.get_or_create(
        user=request.user, defaults={'provider': 'APPLE'})
    return Response({'token': conn.sync_token})


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def health_connect_rotate(request):
    """
    Issue a fresh sync token, invalidating the old one.

    Previously impossible: both save() and health_connect only filled a blank
    field, so a leaked token could only be dealt with by DELETE -- which wipes
    every health record the user has. Rotating keeps the data.
    """
    conn, _ = HealthConnection.objects.get_or_create(
        user=request.user, defaults={'provider': 'APPLE'})
    token = conn.rotate_sync_token()
    logger.warning('health sync token rotated for %s', request.user.email)
    return Response({
        'token': token,
        'detail': 'Previous token is now invalid. Update your Shortcut.',
    })


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def health_status(request):
    try:
        conn = request.user.health_connection
    except HealthConnection.DoesNotExist:
        return Response({'connected': False, 'provider': None,
                         'connected_at': None, 'last_sync_at': None,
                         'has_data': False, 'latest_summary_date': None})

    has_data = (
        HealthDailySummary.objects.filter(user=request.user).exists() or
        HealthWorkout.objects.filter(user=request.user).exists()
    )
    latest = (HealthDailySummary.objects
              .filter(user=request.user).order_by('-date').first())
    # `connected` now means "a connection exists", not "data has arrived".
    # Conflating them made a freshly connected user look disconnected until
    # their first successful sync, which is exactly when they need to see that
    # the connection is live.
    return Response({
        'connected': True,
        'provider': conn.provider,
        'connected_at': conn.connected_at.isoformat(),
        'last_sync_at': conn.last_sync_at.isoformat() if conn.last_sync_at else None,
        'has_data': has_data,
        'latest_summary_date': latest.date.isoformat() if latest else None,
    })


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def health_summary(request):
    summaries = HealthDailySummary.objects.filter(user=request.user).order_by('-date')[:30]
    data = [
        {
            'date': s.date.isoformat(),
            'steps': s.steps,
            'active_calories': s.active_calories,
            'resting_calories': s.resting_calories,
            'resting_heart_rate': s.resting_heart_rate,
            'sleep_hours': s.sleep_hours,
        }
        for s in summaries
    ]
    return Response(data)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def health_series(request):
    """
    Time-bucketed health metrics for the charts.

    ?range=daily|weekly|monthly  (14 days / 12 weeks / 6 months)

    Bucketing lives in api/health_series.py so this endpoint, the UI and the
    MCP tool all agree on what a range means.
    """
    from .health_series import build_series, RANGES, DEFAULT_RANGE

    range_key = (request.GET.get('range') or DEFAULT_RANGE).lower()
    if range_key not in RANGES:
        return Response(
            {'detail': 'range must be one of %s' % sorted(RANGES)},
            status=status.HTTP_400_BAD_REQUEST)
    return Response(build_series(request.user, range_key))


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def health_workouts(request):
    workouts = HealthWorkout.objects.filter(user=request.user).order_by('-start_time')[:20]
    data = [
        {
            'id': str(w.id),
            'activity_type': w.activity_type,
            'start_time': w.start_time.isoformat(),
            'duration_seconds': w.duration_seconds,
            'calories': w.calories,
            'avg_heart_rate': w.avg_heart_rate,
            'distance_meters': w.distance_meters,
        }
        for w in workouts
    ]
    return Response(data)


# One spec instead of five near-identical try/except blocks. (key, caster)
_HEALTH_DAILY_FIELDS = (
    ('steps', lambda v: int(float(v))),
    ('active_calories', float),
    ('resting_calories', float),
    ('resting_heart_rate', float),
    ('sleep_hours', float),
)

_HEALTH_WORKOUT_FIELDS = (
    ('duration_seconds', lambda v: int(float(v))),
    ('calories', float),
    ('avg_heart_rate', float),
    ('distance_meters', float),
)

# Sanity bounds. A sync client sending nonsense is more likely than a human
# genuinely walking four million steps, and a bad value poisons the AI prompts
# and the calorie maths downstream.
_HEALTH_LIMITS = {
    'steps': (0, 200000),
    'active_calories': (0, 20000),
    'resting_calories': (0, 10000),
    'resting_heart_rate': (20, 220),
    'sleep_hours': (0, 24),
}


def _clean_number(value):
    """Shortcuts sends thousands separators and stray whitespace."""
    return str(value).replace(',', '').strip()


def _parse_health_payload(body):
    """
    Parse a sync payload, tolerating the one malformation Shortcuts produces.

    Apple Shortcuts substitutes an empty string when a HealthKit query returns
    no samples, yielding `"steps": ,` -- invalid JSON. The previous code patched
    that with regex over the RAW BODY, which would also corrupt any string value
    containing ": " before a comma or brace (an activity_type of
    "Run: morning, easy" became mangled).

    Strict parse first; only fall back to the narrow repair if that fails, and
    report an error rather than silently returning {}.

    Returns (data, error_message).
    """
    try:
        raw = body.decode('utf-8')
    except (UnicodeDecodeError, AttributeError) as exc:
        return {}, 'body is not valid UTF-8 (%s)' % exc

    if not raw.strip():
        return {}, 'body is empty'

    try:
        data = json.loads(raw)
    except ValueError:
        repaired = re.sub(r':\s*(?=[,}])', ': null', raw)
        try:
            data = json.loads(repaired)
        except ValueError as exc:
            return {}, 'invalid JSON (%s)' % exc

    if not isinstance(data, dict):
        return {}, 'payload must be a JSON object'
    return data, None


# A sync client sending a date this far back is almost certainly sending a
# STATIC date rather than today's. Not an error -- backfilling old days is
# legitimate -- but it must be visible.
HEALTH_STALE_DATE_DAYS = 7


def _parse_health_date(value, user=None):
    """
    Validate the summary date. Returns (date, error_message).

    The raw string used to go straight into a DateField lookup, so a malformed
    value was a 500 and a typo'd year silently created a summary in 2206.

    `user` sets which "today" an omitted date means, and which future dates are
    rejected. A Shortcut syncing at 11pm local means the local day.
    """
    from django.utils import timezone as _tz
    today = user_today(user) if user is not None else _tz.now().date()
    if value in (None, ''):
        return today, None

    parsed = parse_date(str(value).strip())
    if parsed is None:
        return None, 'date must be ISO format (YYYY-MM-DD), got %r' % (value,)
    if parsed > today + timedelta(days=1):
        return None, 'date %s is in the future' % parsed.isoformat()
    if parsed < today - timedelta(days=3650):
        return None, 'date %s is implausibly old' % parsed.isoformat()
    return parsed, None


def _stale_date_warning(supplied, resolved, user=None):
    """
    Warn when a client keeps writing to a long-past date.

    A real Apple Shortcut was built with the date captured as a STATIC value, so
    for five months every sync overwrote one row dated the day before setup.
    Nothing was ever filed under today, yet the endpoint reported success each
    time and the app showed a row that kept updating. Silence made that
    invisible; this makes it loud.
    """
    from django.utils import timezone as _tz
    if supplied in (None, '') or resolved is None:
        return None
    today = user_today(user) if user is not None else _tz.now().date()
    age = (today - resolved).days
    if age < HEALTH_STALE_DATE_DAYS:
        return None
    return (
        'date %s is %d days old — if your client is meant to be syncing TODAY, '
        'it is sending a static date. Omit the date field entirely and the '
        'server will use today.' % (resolved.isoformat(), age)
    )


def _coerce_health_fields(payload, allow_clear=False):
    """
    Cast and range-check the daily summary fields.

    Returns (stored, problems).

    `allow_clear=False` (the SYNC path) treats an explicit null exactly like an
    absent key, so a partial payload can never wipe previously-synced values.
    That matters: an Apple Shortcut that sends only steps must not blank out
    sleep and heart rate.

    `allow_clear=True` (the EDIT path) distinguishes the two, so a wrong value
    can actually be cleared rather than only overwritten. That was the gap
    behind "Sometimes wrong data is being sent which needs correction" -- you
    could replace a bad number but never remove it.

    Same absent-vs-null distinction `workout_session_log_set` already uses for
    set fields.
    """
    stored, problems = {}, []
    for key, cast in _HEALTH_DAILY_FIELDS:
        if key not in payload:
            continue
        if payload.get(key) is None or payload.get(key) == '':
            if allow_clear:
                stored[key] = None
            continue
        try:
            value = cast(_clean_number(payload[key]))
        except (TypeError, ValueError):
            problems.append('%s: %r is not a number' % (key, payload[key]))
            continue
        low, high = _HEALTH_LIMITS.get(key, (None, None))
        if low is not None and not (low <= value <= high):
            problems.append('%s: %s outside %s-%s' % (key, value, low, high))
            continue
        stored[key] = value
    return stored, problems


def _store_health_workouts(user, workouts):
    """
    Upsert workouts, scoped to the owning user.

    Returns (count_stored, problems). The lookup is filtered by user: with
    global uniqueness and an unscoped update_or_create, a client reusing another
    account's workout id reassigned that account's row to itself.
    """
    stored, problems = 0, []
    if not isinstance(workouts, list):
        return 0, ['workouts must be a list']

    for index, entry in enumerate(workouts):
        if not isinstance(entry, dict):
            problems.append('workouts[%d] is not an object' % index)
            continue
        start_raw = entry.get('start_time') or ''
        start_time = parse_datetime(str(start_raw)) if start_raw else None
        if not start_time:
            problems.append(
                'workouts[%d]: start_time missing or unparseable (%r)'
                % (index, start_raw))
            continue

        external_id = str(entry.get('id') or '%s-%s' % (user.id, start_raw))
        defaults = {
            'activity_type': str(entry.get('activity_type') or 'Workout')[:128],
            'start_time': start_time,
        }
        for key, cast in _HEALTH_WORKOUT_FIELDS:
            if entry.get(key) is None:
                continue
            try:
                defaults[key] = cast(_clean_number(entry[key]))
            except (TypeError, ValueError):
                problems.append('workouts[%d].%s: %r is not a number'
                                % (index, key, entry[key]))

        HealthWorkout.objects.update_or_create(
            user=user, terra_workout_id=external_id, defaults=defaults)
        stored += 1

    return stored, problems


@api_view(['GET', 'POST'])
@permission_classes([AllowAny])
def health_shortcuts_sync(request):
    """GET: validates the sync token — Shortcut calls this first to confirm connection.
    POST: receives the health data payload.
    Both authenticated via permanent sync token (Authorization: Sync <token>)."""
    from django.utils import timezone as _tz

    auth_header = request.META.get('HTTP_AUTHORIZATION', '')
    if not auth_header.startswith('Sync '):
        return Response({'detail': 'Sync token required.'}, status=status.HTTP_401_UNAUTHORIZED)
    sync_token = auth_header[5:].strip()
    try:
        conn = HealthConnection.objects.select_related('user').get(sync_token=sync_token)
    except HealthConnection.DoesNotExist:
        return Response({'detail': 'Invalid sync token.'}, status=status.HTTP_401_UNAUTHORIZED)

    sync_user = conn.user

    if request.method == 'GET':
        return Response({'status': 'ready', 'user': sync_user.email})

    parsed, parse_error = _parse_health_payload(request.body)
    if parse_error:
        # Previously this swallowed every exception and returned 200 with
        # nothing stored, so an agent syncing daily could fail silently forever.
        logger.warning('health sync: unparseable payload for %s: %s',
                       sync_user.email, parse_error)
        return Response({'detail': 'Could not parse payload: %s' % parse_error},
                        status=status.HTTP_400_BAD_REQUEST)

    summary_date, date_error = _parse_health_date(
        parsed.get('date'), user=sync_user)
    if date_error:
        return Response({'detail': date_error},
                        status=status.HTTP_400_BAD_REQUEST)

    stored_fields, field_errors = _coerce_health_fields(parsed)
    stale_warning = _stale_date_warning(
        parsed.get('date'), summary_date, user=sync_user)

    created_summary = False
    if stored_fields:
        _obj, created_summary = HealthDailySummary.objects.update_or_create(
            user=sync_user, date=summary_date, defaults=stored_fields)

    stored_workouts, workout_errors = _store_health_workouts(
        sync_user, parsed.get('workouts') or [])

    conn.last_sync_at = _tz.now()
    conn.save(update_fields=['last_sync_at'])

    problems = field_errors + workout_errors
    if stale_warning:
        problems.append(stale_warning)
    if problems:
        logger.warning('health sync for %s completed with %d problem(s): %s',
                       sync_user.email, len(problems), problems[:5])

    # Report what THIS call did. The old response returned the all-time summary
    # row count, which told a syncing agent nothing about whether it worked.
    return Response({
        'status': 'ok',
        'date': summary_date.isoformat(),
        'summary_created': created_summary,
        'fields_stored': sorted(stored_fields.keys()),
        'workouts_stored': stored_workouts,
        'problems': problems,
    })


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def health_recovery(request):
    rows = list(
        HealthDailySummary.objects
        .filter(user=request.user, resting_heart_rate__isnull=False)
        .order_by('-date')[:7]
    )
    if not rows:
        return Response({'score': None, 'label': 'No data yet', 'today_rhr': None, 'baseline_rhr': None})

    # Use most recent record as "today" — avoids UTC vs local date mismatch
    today_rhr = rows[0].resting_heart_rate
    baseline_rows = [r.resting_heart_rate for r in rows[1:]]

    if not baseline_rows:
        return Response({'score': None, 'label': 'No data yet', 'today_rhr': round(today_rhr, 1), 'baseline_rhr': None})

    baseline = sum(baseline_rows) / len(baseline_rows)
    diff = today_rhr - baseline

    if diff <= 0:
        score, label = 10, 'Optimal'
    elif diff <= 3:
        score, label = round(9 - diff), 'Good'
    elif diff <= 6:
        score, label = round(6 - (diff - 3)), 'Take it easy'
    else:
        score, label = max(1, round(3 - (diff - 6))), 'Rest day'

    return Response({
        'score': max(1, score),
        'label': label,
        'today_rhr': round(today_rhr, 1),
        'baseline_rhr': round(baseline, 1),
    })


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def health_calorie_balance(request):
    today = user_today(request.user)

    todays_logs = MealLog.objects.filter(user=request.user, date=today)
    calories_in = sum(m.calories for m in todays_logs)

    burned = None
    try:
        from django.db.models import Q
        summary = (
            HealthDailySummary.objects
            .filter(user=request.user)
            .filter(Q(active_calories__isnull=False) | Q(resting_calories__isnull=False))
            .order_by('-date')
            .first()
        )
        if summary:
            burned = round((summary.active_calories or 0) + (summary.resting_calories or 0))
    except Exception as e:
        import logging; logging.getLogger(__name__).error('calorie_balance burned error: %s', e)

    net = (calories_in - burned) if burned is not None else None

    target = None
    try:
        active_plan = request.user.diet_plans.filter(is_active=True).first()
        if active_plan:
            target = active_plan.target_calories
    except Exception:
        pass

    if target is None:
        try:
            p = request.user.profile
            GOAL_DELTAS = {'lose_fat': -400, 'build_muscle': 300, 'maintain': 0}
            goal_delta = GOAL_DELTAS.get(p.fitness_goal or '', 0)
            if p.weight_kg and p.height_cm and p.age and p.gender:
                if p.gender == 'male':
                    bmr = 10 * p.weight_kg + 6.25 * p.height_cm - 5 * p.age + 5
                else:
                    bmr = 10 * p.weight_kg + 6.25 * p.height_cm - 5 * p.age - 161
                activity_factor = {
                    'sedentary': 1.2,
                    'lightly_active': 1.375,
                    'moderately_active': 1.55,
                    'very_active': 1.725,
                }.get(p.activity_level or '', 1.375)
                target = round(bmr * activity_factor + goal_delta)
        except Exception:
            pass

    net_goal_delta = 0
    try:
        p = request.user.profile
        GOAL_DELTAS = {'lose_fat': -400, 'build_muscle': 300, 'maintain': 0}
        net_goal_delta = GOAL_DELTAS.get(p.fitness_goal or '', 0)
    except Exception:
        pass

    burn_target = (target - net_goal_delta) if target is not None else None

    remaining_eat = None
    remaining_burn = None
    if target is not None and burned is not None and burn_target is not None:
        burn_overflow = max(0, burned - burn_target)
        eat_overflow  = max(0, calories_in - target)
        remaining_eat  = round((target - calories_in) + burn_overflow)
        remaining_burn = round((burn_target - burned) + eat_overflow)

    return Response({
        'calories_in': calories_in,
        'burned': burned,
        'net': net,
        'target': target,
        'burn_target': burn_target,
        'remaining_eat': remaining_eat,
        'remaining_burn': remaining_burn,
    })


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def health_activity_suggestion(request):
    from datetime import timedelta
    today = user_today(request.user)

    rows = list(
        HealthDailySummary.objects
        .filter(user=request.user, date__gte=today - timedelta(days=14), active_calories__isnull=False)
    )
    if len(rows) < 3:
        return Response({'suggested': None})

    avg_calories = sum(r.active_calories for r in rows) / len(rows)

    if avg_calories < 200:
        suggested = 'sedentary'
    elif avg_calories < 350:
        suggested = 'lightly_active'
    elif avg_calories < 500:
        suggested = 'moderately_active'
    else:
        suggested = 'very_active'

    ACTIVITY_ORDER = ['sedentary', 'lightly_active', 'moderately_active', 'very_active']
    weekly_workouts = (
        request.user.workout_sessions
        .filter(is_completed=True, started_at__date__gte=today - timedelta(days=7))
        .count()
    )
    if weekly_workouts >= 3:
        if ACTIVITY_ORDER.index(suggested) < ACTIVITY_ORDER.index('moderately_active'):
            suggested = 'moderately_active'

    try:
        current = request.user.profile.activity_level or ''
    except Exception:
        current = ''

    if suggested == current:
        return Response({'suggested': None})

    return Response({
        'suggested': suggested,
        'avg_calories': round(avg_calories),
        'weekly_workouts': weekly_workouts,
        'current': current,
    })


# ---------------------------------------------------------------------------
# Feedback
# ---------------------------------------------------------------------------

def _require_superuser(request):
    """
    Guard for the feedback queue.

    This is the security boundary for the automated implementation loop: that
    loop reads this table and writes code from it, so the table must only ever
    contain content authored by a trusted operator. Hiding the button in the UI
    is a convenience, not access control -- this check is.

    Returns a Response to return early, or None if the caller may proceed.
    """
    if not request.user.is_superuser:
        return Response(
            {'detail': 'Feedback submission is restricted to administrators.'},
            status=status.HTTP_403_FORBIDDEN,
        )
    return None


@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
def feedback(request):
    """
    POST  — queue a feedback item (superuser only).
    GET   — list the queue, newest first (superuser only).
            ?status=new filters by status.
    """
    denied = _require_superuser(request)
    if denied is not None:
        return denied

    if request.method == 'POST':
        serializer = FeedbackSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        item = serializer.save(user=request.user)
        logger.info('feedback queued by %s: %s', request.user.email,
                    item.body[:120])
        return Response(FeedbackSerializer(item).data,
                        status=status.HTTP_201_CREATED)

    # The thread ships with the item: the loop needs the follow-ups to know
    # it is continuing a conversation rather than reading a fresh request.
    qs = Feedback.objects.all().select_related('user').prefetch_related('messages')
    status_filter = request.GET.get('status')

    # An unknown filter used to match nothing and return 200 with [], so a
    # client asking for a status this server does not support could not tell
    # that apart from an empty queue. That is exactly what happened: the
    # runner was changed to ask for 'claimable' before the server knew the
    # word, and it logged "queue empty" with real work waiting. Fail loudly.
    if status_filter:
        allowed = {c for c, _ in Feedback.STATUS_CHOICES} | {'claimable'}
        if status_filter not in allowed:
            return Response(
                {'detail': 'unknown status %r; expected one of %s'
                           % (status_filter, sorted(allowed))},
                status=status.HTTP_400_BAD_REQUEST,
            )

    if status_filter == 'claimable':
        # What the loop asks for: work it may take now.
        #
        # It used to ask for `status=new`, which meant a run that died after
        # setting 'in_progress' orphaned the item -- nothing polled for that
        # state and the bell only counts finished items, so one sat invisible
        # for 14 days. Asking the SERVER what is claimable keeps that rule in
        # one place instead of encoding "which rows are mine" in the runner.
        stale_before = timezone.now() - Feedback.STALE_AFTER
        qs = qs.filter(
            Q(status='new')
            | Q(status='in_progress',
                claimed_at__isnull=True)       # claimed before this existed
            | Q(status='in_progress', claimed_at__lt=stale_before),
            attempts__lt=Feedback.MAX_ATTEMPTS,
        )
    elif status_filter:
        qs = qs.filter(status=status_filter)

    return Response(FeedbackSerializer(qs[:200], many=True).data)


@api_view(['GET', 'POST', 'DELETE'])
@permission_classes([IsAuthenticated])
def feedback_notifications(request):
    """
    The submitter's own feedback threads, newest first.

    GET    -> {'unseen': n, 'items': [...]}, where `unseen` counts unread
              AGENT REPLIES across all threads, not threads.
    POST    -> mark threads read. {'ids': [...]} for specific ones; no ids
              means everything, which is what "Mark all read" sends.
    DELETE -> dismiss threads: hide them from this list without deleting the
              record. {'ids': [...]} for a swipe, no ids to clear the lot.

    Read threads STAY in the list. The bell is a log of what the automation
    did to the codebase, and the only way to find out was to open the queue
    admin; clearing on read would hide that again the moment you glanced at
    it. Dismissing is the explicit way out.

    Scoped to the caller's own submissions. The queue listing is shared
    between superusers deliberately -- it is one work queue -- but a
    notification is about something you asked for, and being told another
    operator's item shipped is not news you can act on.

    In-flight items ('new', 'in_progress') are listed too, now that a thread
    can be reopened by a reply: an item you just answered vanishing until the
    agent got round to it looked like the reply had been dropped.
    """
    denied = _require_superuser(request)
    if denied is not None:
        return denied

    mine = Feedback.objects.filter(user=request.user)

    if request.method in ('POST', 'DELETE'):
        ids = request.data.get('ids') if isinstance(request.data, dict) else None
        targets = mine.filter(id__in=ids) if ids else mine
        if request.method == 'DELETE':
            n = targets.update(dismissed_at=timezone.now())
            return Response({'dismissed': n})
        now = timezone.now()
        FeedbackMessage.objects.filter(
            feedback__in=targets, role='agent', seen_at__isnull=True,
        ).update(seen_at=now)
        marked = targets.filter(seen_at__isnull=True).update(seen_at=now)
        return Response({'marked': marked})

    items = list(
        mine.filter(dismissed_at__isnull=True)
        .select_related('user')
        .prefetch_related('messages')[:30]
    )
    data = FeedbackSerializer(items, many=True).data
    return Response({
        'unseen': sum(row['unread'] for row in data),
        'items': data,
    })


@api_view(['GET', 'PATCH', 'DELETE'])
@permission_classes([IsAuthenticated])
def feedback_detail(request, feedback_id):
    """
    Read, update or delete one feedback item (superuser only).

    PATCH is how the automation reports back: it sets `status`, `result_notes`,
    `commit_sha` and `branch`. Those are read-only on the submit serializer, so
    they are applied explicitly here rather than through it.
    """
    denied = _require_superuser(request)
    if denied is not None:
        return denied

    item = get_object_or_404(Feedback, pk=feedback_id)

    if request.method == 'GET':
        return Response(FeedbackSerializer(item).data)

    if request.method == 'DELETE':
        item.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    was_finished = item.status in Feedback.FINISHED
    was_claimed = item.status == 'in_progress'
    new_status = request.data.get('status')
    if new_status is not None:
        valid = [choice for choice, _label in Feedback.STATUS_CHOICES]
        if new_status not in valid:
            return Response(
                {'detail': 'status must be one of %s' % (valid,)},
                status=status.HTTP_400_BAD_REQUEST,
            )
        item.status = new_status
    if 'result_notes' in request.data:
        item.result_notes = request.data['result_notes'] or ''
    if 'commit_sha' in request.data:
        item.commit_sha = (request.data['commit_sha'] or '')[:40]
    # Which branch the fix landed on, so 'done' can say WHERE rather than
    # just "Fixed". A fix on staging is not in front of the submitter, and
    # for twelve days eleven of them were reported as though they were.
    if 'branch' in request.data:
        item.branch = (request.data['branch'] or '')[:100]

    # The runner may reset the attempt count when the fault was its own.
    #
    # Attempts are counted when an item is TAKEN, which is right -- a run
    # that dies has still used one. But it means a bug in the runner spends
    # the item's budget: three of these were burned on an empty prompt the
    # runner built itself, and nothing could give them back. Without this,
    # a runner bug permanently retires whatever was in the queue when it
    # shipped. Superuser-only, like everything on this endpoint.
    if 'attempts' in request.data:
        try:
            item.attempts = max(0, int(request.data['attempts']))
        except (TypeError, ValueError):
            return Response({'detail': 'attempts must be an integer'},
                            status=status.HTTP_400_BAD_REQUEST)

    # Taking an item stamps the claim and counts the attempt. Done here
    # rather than in the runner so a runner that dies mid-item has already
    # recorded that it tried -- which is exactly the case the cap exists for.
    # Gated on the TRANSITION so a second PATCH cannot inflate the count.
    if item.status == 'in_progress' and not was_claimed:
        item.claimed_at = timezone.now()
        item.attempts = (item.attempts or 0) + 1

    item.save()

    # Finishing is the agent speaking, so record it as a turn in the thread.
    #
    # Done here rather than in the runner so the loop script stays a queue
    # driver: it already PATCHes its summary in, and every other client that
    # reports back gets threaded for free. Gated on the TRANSITION, not on
    # the status, or a second PATCH carrying a commit sha would post the
    # same reply twice.
    now_finished = item.status in Feedback.FINISHED
    if now_finished and not was_finished and item.result_notes.strip():
        FeedbackMessage.objects.create(
            feedback=item, role='agent', body=item.result_notes.strip())

    item.refresh_from_db()
    return Response(FeedbackSerializer(item).data)


@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
def feedback_messages(request, feedback_id):
    """
    The conversation about one feedback item (superuser only).

    GET  -> every turn, oldest first.
    POST -> add a reply from the submitter, and REOPEN the item.

    Reopening is the point. Posting a reply sets status back to 'new', which
    is exactly what the loop polls for, so a follow-up re-enters the same
    queue carrying the whole thread rather than arriving as an unrelated
    request that has to rediscover the context. There is no second pipeline
    to keep in step -- it is the one queue, talked to twice.

    Scoped to the caller's own submissions: the queue is shared between
    operators, but replying inside someone else's thread would put words in
    their conversation and re-queue work they own.
    """
    denied = _require_superuser(request)
    if denied is not None:
        return denied

    item = get_object_or_404(Feedback, pk=feedback_id, user=request.user)

    if request.method == 'GET':
        # Reading the thread is what marks it read -- unlike the bell, where
        # glancing at a badge should not clear it.
        item.messages.filter(role='agent', seen_at__isnull=True).update(
            seen_at=timezone.now())
        if item.seen_at is None:
            item.seen_at = timezone.now()
            item.save(update_fields=['seen_at'])
        return Response(FeedbackSerializer(item).data)

    serializer = FeedbackMessageSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    message = serializer.save(feedback=item, role='user',
                              seen_at=timezone.now())

    item.status = 'new'
    # The thread is in flight again, so there is nothing finished to report.
    # Leaving these set would show a stale "shipped" badge on an item the
    # agent has not looked at yet.
    item.seen_at = None
    item.dismissed_at = None
    item.save(update_fields=['status', 'seen_at', 'dismissed_at'])

    logger.info('feedback %s reopened by %s: %s', item.id, request.user.email,
                message.body[:120])
    item.refresh_from_db()
    return Response(FeedbackSerializer(item).data,
                    status=status.HTTP_201_CREATED)


# ---------------------------------------------------------------------------
# Diet document parsing (dietitian PDFs / photos)
# ---------------------------------------------------------------------------

# Gemini accepts PDFs as inline_data, so a dietitian's plan can be parsed
# without any file-persistence infrastructure (this project has no MEDIA_ROOT
# and no object storage). The bytes are read, sent, and discarded -- only the
# extracted text is kept.
DIET_DOC_MIME_TYPES = (
    'application/pdf',
    'image/jpeg', 'image/jpg', 'image/png', 'image/webp', 'image/heic',
    'image/heif',
)
DIET_DOC_MAX_BYTES = 18 * 1024 * 1024   # under the 20MB upload cap


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def diet_document_parse(request):
    """
    Extract a dietitian's instructions from an uploaded PDF or photo.

    Parse-and-discard: the uploaded bytes are never written to disk. The
    returned `summary` is what should be passed back to diet plan generation as
    `dietitian_notes`, and optionally saved to the user's profile notes.
    """
    from .gemini import call_gemini_vision_json, GeminiError as _GeminiError

    upload = request.FILES.get('document') or request.FILES.get('image')
    if not upload:
        return Response({'detail': 'document is required.'},
                        status=status.HTTP_400_BAD_REQUEST)

    mime_type = (upload.content_type or '').lower()
    if mime_type not in DIET_DOC_MIME_TYPES:
        return Response(
            {'detail': 'Unsupported file type %r. Upload a PDF or an image.'
                       % (mime_type or 'unknown')},
            status=status.HTTP_400_BAD_REQUEST,
        )

    if upload.size and upload.size > DIET_DOC_MAX_BYTES:
        return Response(
            {'detail': 'File is too large (max %dMB).'
                       % (DIET_DOC_MAX_BYTES // (1024 * 1024))},
            status=status.HTTP_400_BAD_REQUEST,
        )

    document_bytes = upload.read()
    if not document_bytes:
        return Response({'detail': 'Uploaded file is empty.'},
                        status=status.HTTP_400_BAD_REQUEST)

    unit = _user_unit(request.user)

    system = (
        'You are a registered dietitian reading a colleague\'s written plan for a '
        'client. Extract what it actually says. Return JSON only, no markdown.'
    )
    user_prompt = (
        'This document is a diet plan or set of dietary instructions written for '
        'the user by their dietitian. Extract its contents faithfully.\n\n'
        'Rules:\n'
        '- Transcribe what the document says. Do NOT invent targets, foods or '
        'restrictions that are not present.\n'
        '- If a value is not stated, return null for it rather than guessing.\n'
        f'- Express any body weights in {unit}.\n'
        '- `summary` must be a compact instruction block suitable for handing to '
        'a meal-planning model: targets, must-include foods, foods to avoid, '
        'meal timing, and any medical constraints.\n\n'
        'Return JSON matching exactly this schema:\n'
        '{\n'
        '  "is_diet_document": boolean,\n'
        '  "title": "string or null",\n'
        '  "target_calories": number or null,\n'
        '  "protein_g": number or null,\n'
        '  "carbs_g": number or null,\n'
        '  "fat_g": number or null,\n'
        '  "meals_per_day": number or null,\n'
        '  "foods_to_include": ["string"],\n'
        '  "foods_to_avoid": ["string"],\n'
        '  "restrictions": ["string"],\n'
        '  "meal_timing": ["string"],\n'
        '  "notes": ["string"],\n'
        '  "summary": "string"\n'
        '}'
    )

    try:
        parsed = call_gemini_vision_json(
            system_prompt=system,
            user_prompt=user_prompt,
            image_bytes=document_bytes,
            mime_type='application/pdf' if mime_type == 'application/pdf' else mime_type,
        )
    except _GeminiError as e:
        return Response({'detail': str(e)},
                        status=status.HTTP_503_SERVICE_UNAVAILABLE)
    finally:
        # Drop the reference promptly; nothing is persisted.
        document_bytes = None

    if not isinstance(parsed, dict):
        return Response({'detail': 'AI returned unexpected format.'},
                        status=status.HTTP_502_BAD_GATEWAY)

    if parsed.get('is_diet_document') is False:
        return Response(
            {'detail': "That file doesn't look like a diet plan. "
                       'Upload the instructions from your dietitian.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    # Optionally remember it on the profile so the AI chat has it too.
    if str(request.data.get('save_to_profile', '')).lower() in ('1', 'true', 'yes'):
        summary = (parsed.get('summary') or '').strip()
        if summary:
            try:
                profile = request.user.profile
                existing = (profile.personal_notes or '').strip()
                marker = 'Dietitian plan:'
                # Replace a previous block rather than appending forever.
                if marker in existing:
                    existing = existing.split(marker)[0].strip()
                profile.personal_notes = (
                    (existing + '\n\n' if existing else '') + marker + ' ' + summary
                )[:4000]
                profile.save(update_fields=['personal_notes'])
                parsed['saved_to_profile'] = True
            except Exception:
                logger.exception('diet_document_parse: failed to save to profile')
                parsed['saved_to_profile'] = False

    return Response(parsed)


# ---------------------------------------------------------------------------
# MCP (Model Context Protocol) endpoint
# ---------------------------------------------------------------------------

@api_view(['POST'])
@permission_classes([IsAuthenticated])
def mcp_endpoint(request):
    """
    JSON-RPC 2.0 endpoint implementing the MCP server methods.

    Authenticates with the same `Authorization: Token <key>` header as the rest
    of the API, so an agent can be pointed at this URL with an existing token.
    Every tool scopes its queries to request.user.

    Supported methods: initialize, notifications/initialized, ping, tools/list,
    tools/call.
    """
    from . import mcp

    body = request.data if isinstance(request.data, dict) else {}
    rpc_id = body.get('id')
    method = body.get('method')

    def ok(result):
        return Response({'jsonrpc': '2.0', 'id': rpc_id, 'result': result})

    def err(code, message):
        return Response({
            'jsonrpc': '2.0', 'id': rpc_id,
            'error': {'code': code, 'message': message},
        })

    if not method:
        return err(mcp.INVALID_REQUEST, 'Missing "method".')

    if method == 'initialize':
        return ok({
            'protocolVersion': mcp.PROTOCOL_VERSION,
            'capabilities': {'tools': {'listChanged': False}},
            'serverInfo': {'name': mcp.SERVER_NAME, 'version': mcp.SERVER_VERSION},
        })

    # Notifications carry no id and expect no result.
    if method.startswith('notifications/'):
        return Response({'jsonrpc': '2.0', 'id': rpc_id, 'result': {}})

    if method == 'ping':
        return ok({})

    if method == 'tools/list':
        return ok({'tools': mcp.tool_definitions()})

    if method == 'tools/call':
        params = body.get('params') or {}
        name = params.get('name')
        if not name:
            return err(mcp.INVALID_PARAMS, 'params.name is required.')
        try:
            result = mcp.call_tool(request.user, name, params.get('arguments'))
        except mcp.McpError as exc:
            # An unknown tool name is a protocol-level mistake, so it gets a real
            # JSON-RPC error. Everything else (bad arguments, missing object) is
            # a tool-execution failure and comes back as isError content, which
            # is what the MCP spec expects and what lets an agent recover.
            if exc.code == mcp.METHOD_NOT_FOUND:
                return err(exc.code, exc.message)
            return ok({
                'content': [{'type': 'text', 'text': exc.message}],
                'isError': True,
            })
        except Http404 as exc:
            return ok({
                'content': [{'type': 'text',
                             'text': str(exc) or 'Not found, or not yours.'}],
                'isError': True,
            })
        except Exception as exc:
            logger.exception('mcp tools/call failed: %s', name)
            return ok({
                'content': [{'type': 'text', 'text': 'Tool failed: %s' % exc}],
                'isError': True,
            })

        return ok({
            'content': [{'type': 'text', 'text': json.dumps(result, default=str)}],
            'structuredContent': result,
            'isError': False,
        })

    return err(mcp.METHOD_NOT_FOUND, 'Unknown method %r.' % method)


# ---------------------------------------------------------------------------
# Admin: superuser-issued password resets
# ---------------------------------------------------------------------------
#
# This project has no outbound email configured (RESEND_API_KEY is unset), so
# the normal self-service reset flow cannot deliver its link. Rather than
# dropping the verification step -- a page that sets a new password from just an
# email address would let anyone who knows a user's address take over their
# account -- the operator issues the link and delivers it out of band.
#
# The identity check moves from "can you read this inbox" to "the operator
# vouches for you". Every issued link is logged with who issued it.

# Admin-issued links are delivered by hand (WhatsApp, in person), so the 1-hour
# default on the model is impractical. Still bounded, and single-use.
ADMIN_RESET_DEFAULT_HOURS = 24
ADMIN_RESET_MAX_HOURS = 72


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def admin_users(request):
    """List accounts so the operator can pick one. Superuser only."""
    denied = _require_superuser(request)
    if denied is not None:
        return denied

    users = User.objects.all().order_by('email')
    return Response([{
        'id': str(u.id),
        'email': u.email,
        'name': u.name,
        'is_superuser': u.is_superuser,
        'is_active': u.is_active,
        'last_login': u.last_login.isoformat() if u.last_login else None,
        'created_at': u.created_at.isoformat(),
    } for u in users])


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def admin_issue_reset_link(request):
    """
    Mint a password-reset link for another account. Superuser only.

    Returns the URL for the operator to pass to the user directly. The link is
    single-use and expires; using it goes through the existing
    password_reset_confirm endpoint, so the reset page needs no changes.

    Note this deliberately does NOT reveal the user's existing password -- it
    cannot, since passwords are stored only as hashes. It grants a one-time
    opportunity to set a new one.
    """
    denied = _require_superuser(request)
    if denied is not None:
        return denied

    email = (request.data.get('email') or '').strip().lower()
    if not email:
        return Response({'detail': 'email is required.'},
                        status=status.HTTP_400_BAD_REQUEST)

    user = User.objects.filter(email__iexact=email).first()
    if user is None:
        # Safe to be specific: the caller is already a trusted operator who can
        # list every account anyway.
        return Response({'detail': 'No account with that email.'},
                        status=status.HTTP_404_NOT_FOUND)

    # Absent or unparseable -> default. A supplied number is clamped, so an
    # explicit 0 becomes 1 hour rather than silently becoming the default
    # (`0 or DEFAULT` would evaluate to DEFAULT, which is surprising).
    raw_hours = request.data.get('hours')
    if raw_hours in (None, ''):
        hours = ADMIN_RESET_DEFAULT_HOURS
    else:
        try:
            hours = int(raw_hours)
        except (TypeError, ValueError):
            hours = ADMIN_RESET_DEFAULT_HOURS
        hours = max(1, min(hours, ADMIN_RESET_MAX_HOURS))

    from django.utils import timezone as _tz
    from datetime import timedelta as _timedelta

    # Invalidate any outstanding link so only one is ever live per user.
    superseded = PasswordResetToken.objects.filter(
        user=user, used_at__isnull=True, expires_at__gt=_tz.now()
    ).update(used_at=_tz.now())

    token = PasswordResetToken.objects.create(
        user=user, expires_at=_tz.now() + _timedelta(hours=hours))

    frontend_base = (request.data.get('frontend_base') or '').rstrip('/')
    if not frontend_base:
        frontend_base = request.build_absolute_uri('/').rstrip('/')
    reset_url = '%s/reset-password/%s' % (frontend_base, token.token)

    # Audit trail: one operator resetting another person's credentials is
    # exactly the kind of action that should be reconstructable later.
    logger.warning(
        'ADMIN PASSWORD RESET issued by %s for %s (expires %s, superseded %d)',
        request.user.email, user.email, token.expires_at.isoformat(), superseded,
    )

    return Response({
        'email': user.email,
        'name': user.name,
        'reset_url': reset_url,
        'expires_at': token.expires_at.isoformat(),
        'expires_in_hours': hours,
        'superseded_links': superseded,
    }, status=status.HTTP_201_CREATED)


# ---------------------------------------------------------------------------
# Integration keys
# ---------------------------------------------------------------------------
# Long-lived credentials for external agents. Deliberately NOT the DRF session
# token: that is one row per user and logout() deletes it, so the web app's
# 30-minute idle timeout was silently revoking the user's phone agent.


# A soft cap, so a compromised session cannot mint keys without bound.
API_KEY_LIMIT = 10


def _api_key_payload(api_key, reveal=False):
    """
    Serialise a key. The secret is returned ONCE, at creation.

    Afterwards only a prefix, so a leaked screenshot of the settings page is
    not a leaked credential.
    """
    data = {
        'id': str(api_key.id),
        'label': api_key.label,
        'prefix': api_key.prefix,
        'scope': api_key.scope,
        'scope_display': api_key.get_scope_display(),
        'created_at': api_key.created_at.isoformat(),
        'last_used_at': (api_key.last_used_at.isoformat()
                         if api_key.last_used_at else None),
        'revoked_at': (api_key.revoked_at.isoformat()
                       if api_key.revoked_at else None),
        'is_active': api_key.is_active,
    }
    if reveal:
        data['key'] = api_key.key
    return data


@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
def api_keys(request):
    """
    List or create integration keys for the signed-in user.

    Creation requires a SESSION token: an integration key must not be able to
    mint another integration key, which would let a scoped credential escalate
    by issuing itself a new one. `scope_allows` already blocks `auth/` paths,
    but this lives under profile-adjacent routes, so the check is explicit.
    """
    if isinstance(request.auth, ApiKey):
        return Response(
            {'detail': 'Integration keys cannot manage other integration keys.'},
            status=status.HTTP_403_FORBIDDEN)

    if request.method == 'GET':
        return Response([
            _api_key_payload(k)
            for k in ApiKey.objects.filter(user=request.user)
        ])

    label = str(request.data.get('label') or '').strip()[:64]
    if not label:
        return Response({'detail': 'label is required.'},
                        status=status.HTTP_400_BAD_REQUEST)

    scope = request.data.get('scope') or ApiKey.SCOPE_LOGGING
    valid_scopes = {choice for choice, _label in ApiKey.SCOPE_CHOICES}
    if scope not in valid_scopes:
        return Response(
            {'detail': 'scope must be one of %s.' % ', '.join(sorted(valid_scopes))},
            status=status.HTTP_400_BAD_REQUEST)

    active = ApiKey.objects.filter(user=request.user, revoked_at__isnull=True)
    if active.count() >= API_KEY_LIMIT:
        return Response(
            {'detail': 'You already have %d active keys. Revoke one first.'
                       % API_KEY_LIMIT},
            status=status.HTTP_400_BAD_REQUEST)

    api_key = ApiKey.objects.create(user=request.user, label=label, scope=scope)
    logger.info('api key created for %s (scope=%s)', request.user.email, scope)
    return Response(_api_key_payload(api_key, reveal=True),
                    status=status.HTTP_201_CREATED)


@api_view(['DELETE'])
@permission_classes([IsAuthenticated])
def api_key_revoke(request, key_id):
    """
    Revoke a key. Soft delete, so `last_used_at` survives for diagnosis.

    Session token only, for the same reason as creation.
    """
    if isinstance(request.auth, ApiKey):
        return Response(
            {'detail': 'Integration keys cannot manage other integration keys.'},
            status=status.HTTP_403_FORBIDDEN)

    api_key = ApiKey.objects.filter(pk=key_id, user=request.user).first()
    if api_key is None:
        return Response({'detail': 'Not found.'},
                        status=status.HTTP_404_NOT_FOUND)
    if api_key.is_active:
        api_key.revoked_at = timezone.now()
        api_key.save(update_fields=['revoked_at'])
        logger.info('api key %s… revoked for %s',
                    api_key.prefix, request.user.email)
    return Response(_api_key_payload(api_key))


# ---------------------------------------------------------------------------
# Per-week generation
# ---------------------------------------------------------------------------
# Weeks after the first are generated when the user reaches them, in a
# background thread, because an 8-week plan in one call is ~25,000 output
# tokens and that size produced unparseable (truncated) JSON about 14% of the
# time across four models.
#
# The other half of the point: a week prepared now can be written against what
# the user ACTUALLY lifted in the weeks before it. Weeks 2+ used to be guessed
# at plan-creation time, before a single session existed.


def _week_history_summary(user, exercises, unit='lb'):
    """
    One line per exercise describing recent performance, and where to start.

    Takes plan ROWS, not names. Names were enough for the trend sentence and
    not enough for the number: pooled history cannot tell the third chest
    movement on push day from the same machine opened fresh on an accessory
    day, so the week prompt was asked to write next week's loading from a
    worse number than the app shows the client on the day.

    The trend sentence still comes from `_analyze_progression`, so the prompt
    and the per-exercise advice cannot disagree about what was lifted. The
    starting weight comes from `weights.suggest_weight`, which is the one
    engine both screens now use. Exercises that carry no load get no number
    -- an invented "lb" on a set of push-ups is noise the model would try to
    honour.
    """
    from . import weights

    out = {}
    for row in exercises:
        # Tolerates a bare name for any caller that still has only that.
        if isinstance(row, str):
            name = row
            row = _prescription_row(user, name)
        else:
            name = row.name
        measurement_type = ((row.measurement_type if row else None)
                            or exercise_types.classify(name))
        prescribed = row.reps if row else None

        logs, _metric = _exercise_history(user, name, measurement_type, limit=30)
        if not logs:
            continue
        low, high = _target_rep_range(prescribed)
        prog = _analyze_progression(
            logs, target_reps=(low, high),
            measurement_type=measurement_type, unit=unit, exercise_name=name)

        line = prog.get('summary')
        if not line and prog.get('last_value') is not None:
            line = 'last session %s' % prog['last_value']
        if not line:
            continue

        if row is not None and row.pk:
            start = weights.suggest_weight(
                user, row, target_reps=prescribed, unit=unit).get('weight')
            if start is not None:
                line += '; start around %s%s' % (start, unit)
        out[name] = line
    return out


def _previous_week_structure(plan, week_number):
    """The split and loading of the most recent prepared week, for continuity."""
    source = max(1, week_number - 1)
    days = (plan.days.filter(week_number=source)
            .prefetch_related('exercises').order_by('day_number'))
    out = []
    for day in days:
        if day.is_rest_day:
            continue
        out.append({
            'day_number': day.day_number,
            'name': day.name,
            'exercises': list(day.exercises.all().order_by('order')),
        })
    return out


def _generate_week(plan_id, week_number, user_note=''):
    """
    Generate and persist one week. Runs in a background thread.

    Everything is wrapped so a failure records `prepare_error` and releases the
    lock rather than leaving the plan stuck in "preparing" forever.
    """
    from .claude import call_claude_json, ClaudeError as _GeminiError

    plan = WorkoutPlan.objects.filter(pk=plan_id).first()
    if plan is None:
        return

    try:
        unit = _user_unit(plan.user)
        profile = getattr(plan.user, 'profile', None)
        previous = _previous_week_structure(plan, week_number)
        # The rows, not their names: the engine needs the slot.
        rows = [ex for day in previous for ex in day['exercises']]
        history = _week_history_summary(plan.user, rows, unit)

        system, user_prompt = _week_generate_prompt(
            plan, week_number, profile, preferred_unit=unit,
            user_note=user_note, history=history, previous_week=previous)

        data = call_claude_json(system_prompt=system, user_prompt=user_prompt)
        days = _plan_days(data)
        if not days:
            raise ValueError('no days returned')

        notes_by_name = data.get('exercise_notes') or None

        # One transaction: a partial week is worse than no week, because the
        # user would train an incomplete split and `weeks_ready` would lie.
        with transaction.atomic():
            if plan.days.filter(week_number=week_number).exists():
                logger.info('week %d of plan %s already exists, skipping',
                            week_number, plan_id)
            else:
                base_order = (plan.days.aggregate(
                    m=models.Max('order'))['m'] or 0) + 1
                for offset, day_data in enumerate(days):
                    day = _create_day(plan, day_data, week_number,
                                      base_order + offset)
                    for j, ex_data in enumerate(day_data.get('exercises', [])):
                        _create_exercise(day, ex_data, j, notes_by_name)

        # VERIFY before claiming success. The branch above skips creation when
        # the week already exists, and a day written under the wrong week
        # number would also leave nothing here -- either way the old code
        # released the lock with an empty error, so the plan reported "not
        # preparing, no error, week still missing" and the user was left with
        # a button that appeared to do nothing.
        created = plan.days.filter(week_number=week_number).count()
        if not created:
            raise ValueError(
                'week %d produced no days' % week_number)

        WorkoutPlan.objects.filter(pk=plan_id).update(
            preparing_week=None, prepare_started_at=None, prepare_error='')
        logger.info('prepared week %d of plan %s (%d days)',
                    week_number, plan_id, created)

    except (_GeminiError, ValueError, KeyError, TypeError) as exc:
        logger.exception('week %d of plan %s failed', week_number, plan_id)
        WorkoutPlan.objects.filter(pk=plan_id).update(
            preparing_week=None, prepare_started_at=None,
            prepare_error=str(exc)[:500] or 'Generation failed')
    except Exception as exc:                            # noqa: BLE001
        logger.exception('week %d of plan %s failed unexpectedly',
                         week_number, plan_id)
        WorkoutPlan.objects.filter(pk=plan_id).update(
            preparing_week=None, prepare_started_at=None,
            prepare_error='Generation failed unexpectedly')


def _start_week_preparation(plan, week_number, user_note=''):
    """
    Claim the lock and spawn the generation thread.

    Returns (started, reason). The claim is a conditional UPDATE, so two
    concurrent triggers cannot both win -- the second sees 0 rows updated.
    """
    if week_number < 2:
        return False, 'week 1 is created with the plan'
    if plan.duration_weeks and week_number > plan.duration_weeks:
        return False, 'week %d is beyond the %d-week program' % (
            week_number, plan.duration_weeks)
    if plan.days.filter(week_number=week_number).exists():
        return False, 'week %d already exists' % week_number
    if plan.is_preparing:
        return False, 'week %d is already preparing' % plan.preparing_week

    # Only claim if nobody holds a live lock. A stale lock (older than
    # PREPARE_LOCK_TIMEOUT) is reclaimable, which is what stops a dyno restart
    # mid-generation from wedging the plan forever.
    cutoff = timezone.now() - WorkoutPlan.PREPARE_LOCK_TIMEOUT
    claimed = (WorkoutPlan.objects
               .filter(pk=plan.pk)
               .filter(models.Q(preparing_week__isnull=True)
                       | models.Q(prepare_started_at__lt=cutoff))
               .update(preparing_week=week_number,
                       prepare_started_at=timezone.now(),
                       prepare_error=''))
    if not claimed:
        return False, 'another week is already preparing'

    import threading
    threading.Thread(target=_generate_week,
                     args=(plan.pk, week_number, user_note),
                     daemon=True).start()
    return True, 'preparing'


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def workout_plan_prepare_next_week(request, plan_id, week_number):
    """
    Start generating one week, in the background.

    Named `prepare_next_week` deliberately: `workout_plan_prepare_week` already
    exists and pre-warms ExerciseGuide rows, which is a different job.

    Returns 202 immediately; the client polls the plan detail for
    `preparing_week` / `weeks_ready` / `prepare_error`.
    """
    plan = get_object_or_404(WorkoutPlan, pk=plan_id, user=request.user)
    note = str(request.data.get('notes') or '')[:600]

    started, reason = _start_week_preparation(plan, int(week_number), note)
    plan.refresh_from_db()
    payload = {
        'detail': reason,
        'started': started,
        'preparing_week': plan.preparing_week,
        'weeks_ready': plan.weeks_ready,
    }
    if started:
        return Response(payload, status=status.HTTP_202_ACCEPTED)
    # Not an error when the week is simply already there — the client may have
    # raced its own auto-trigger.
    already = 'already exists' in reason
    return Response(
        payload,
        status=status.HTTP_200_OK if already else status.HTTP_409_CONFLICT)


def _maybe_autoprepare_next_week(session):
    """
    Called when a workout session is completed.

    Fires preparation for the following week once the last training day of the
    current one is done, so the user normally never waits. Entirely
    best-effort: a failure here must never affect completing a workout.
    """
    try:
        day = session.exercise_day
        if day is None or day.plan_id is None:
            return
        plan = day.plan
        week = day.week_number or 1
        if plan.duration_weeks and week >= plan.duration_weeks:
            return
        if plan.days.filter(week_number=week + 1).exists():
            return

        # Every non-rest day of this week must have a completed session.
        day_ids = list(plan.days.filter(week_number=week, is_rest_day=False)
                       .values_list('id', flat=True))
        if not day_ids:
            return
        completed = set(
            WorkoutSession.objects
            .filter(user=plan.user, exercise_day_id__in=day_ids,
                    is_completed=True)
            .values_list('exercise_day_id', flat=True))
        if len(completed) < len(day_ids):
            return

        started, reason = _start_week_preparation(plan, week + 1)
        logger.info('autoprepare week %d of plan %s: %s',
                    week + 1, plan.pk, reason)
    except Exception:                                   # noqa: BLE001
        logger.exception('autoprepare check failed')


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def workout_day_supersets(request, day_id):
    """
    Set a day's superset grouping, atomically.

    One endpoint for the whole day rather than a per-exercise PATCH, because
    the invariants are about the SET of groups (adjacency, the per-day cap, not
    including the first working lift). A per-exercise write could leave a day
    in a state no validation pass would ever have accepted.

    Body: {"groups": [["<exercise-id>", "<exercise-id>"], ...]}
    An empty list clears all grouping on the day.
    """
    from . import exercise_muscles

    day = get_object_or_404(WorkoutDay, pk=day_id, plan__user=request.user)
    groups = request.data.get('groups')
    if not isinstance(groups, list):
        return Response({'detail': 'groups must be a list of id lists.'},
                        status=status.HTTP_400_BAD_REQUEST)

    exercises = list(day.exercises.all().order_by('order'))
    by_id = {str(ex.id): ex for ex in exercises}
    has_back_limitation = _has_back_limitation(request.user)

    # Resolve and validate before writing anything.
    resolved = []
    for group in groups:
        if not isinstance(group, list) or len(group) < 2:
            return Response({'detail': 'each group needs at least two exercises.'},
                            status=status.HTTP_400_BAD_REQUEST)
        if len(group) > MAX_SUPERSET_MEMBERS:
            return Response(
                {'detail': 'at most %d exercises per group; beyond that it is '
                           'a circuit, not a superset.' % MAX_SUPERSET_MEMBERS},
                status=status.HTTP_400_BAD_REQUEST)
        members = []
        for raw_id in group:
            exercise = by_id.get(str(raw_id))
            if exercise is None:
                return Response(
                    {'detail': 'exercise %s is not on this day.' % raw_id},
                    status=status.HTTP_400_BAD_REQUEST)
            members.append(exercise)
        resolved.append(members)

    if len(resolved) > MAX_SUPERSET_GROUPS_PER_DAY:
        return Response(
            {'detail': 'at most %d superset groups per day.'
                       % MAX_SUPERSET_GROUPS_PER_DAY},
            status=status.HTTP_400_BAD_REQUEST)

    seen = set()
    first_working = next(
        (ex for ex in exercises
         if not exercise_types.is_warmup_name(ex.name)), None)

    for members in resolved:
        ids = {ex.id for ex in members}
        if ids & seen:
            return Response({'detail': 'an exercise cannot be in two groups.'},
                            status=status.HTTP_400_BAD_REQUEST)
        seen |= ids
        if first_working is not None and first_working.id in ids:
            return Response(
                {'detail': '%s is the first working exercise of this day and '
                           'should be done fresh, not in a superset.'
                           % first_working.name},
                status=status.HTTP_400_BAD_REQUEST)
        if len({ex.sets for ex in members}) > 1:
            return Response(
                {'detail': 'superset members must have the same number of sets.'},
                status=status.HTTP_400_BAD_REQUEST)
        for i in range(len(members)):
            for j in range(i + 1, len(members)):
                ok, kind, reason = exercise_muscles.superset_verdict(
                    members[i].name, members[j].name, has_back_limitation,
                    day.plan.equipment)
                if not ok:
                    return Response(
                        {'detail': '%s + %s is not a good superset: %s.'
                                   % (members[i].name, members[j].name, reason),
                         'kind': kind},
                        status=status.HTTP_400_BAD_REQUEST)

    # Reorder so members are contiguous, then rebuild the containers.
    with transaction.atomic():
        # Detach first, then delete the old containers. SET_NULL means the
        # delete alone would leave the exercises intact anyway, but detaching
        # explicitly keeps the intent obvious: this rewrites GROUPING, never
        # training data.
        Exercise.objects.filter(day=day).update(composite=None)
        Composite.objects.filter(day=day).delete()

        sequence = []
        placed = set()
        for exercise in exercises:
            if exercise.id in placed:
                continue
            owning = next((m for m in resolved
                           if exercise.id in {e.id for e in m}), None)
            if owning is None:
                sequence.append((exercise, None))
                placed.add(exercise.id)
                continue
            index = resolved.index(owning)
            for member in owning:
                sequence.append((member, index))
                placed.add(member.id)

        # Rest comes from the LAST member, matching migration 0045 and what
        # the card rendered before containers existed.
        containers = {}
        for index, members in enumerate(resolved):
            containers[index] = Composite.objects.create(
                day=day, order=index,
                rest_seconds=next(
                    (m.rest_seconds for m in reversed(members)
                     if m.rest_seconds is not None), None))

        for order, (exercise, index) in enumerate(sequence):
            Exercise.objects.filter(pk=exercise.pk).update(
                order=order,
                composite=containers[index] if index is not None else None)

    logger.info('day %s supersets set: %d group(s)', day_id, len(resolved))
    day.refresh_from_db()
    return Response(WorkoutDaySerializer(day).data)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def workout_day_superset_options(request, day_id):
    """
    Which pairings are offered for this day, and why.

    The picker only shows partners `superset_verdict` accepts, so a bad
    pairing is not reachable by hand either -- and the reason is returned so
    the UI can explain why something is or is not on the list.
    """
    from . import exercise_muscles

    day = get_object_or_404(WorkoutDay, pk=day_id, plan__user=request.user)
    exercises = list(day.exercises.all().order_by('order'))
    has_back_limitation = _has_back_limitation(request.user)

    first_working = next(
        (ex for ex in exercises
         if not exercise_types.is_warmup_name(ex.name)), None)

    out = []
    for exercise in exercises:
        if exercise_types.is_warmup_name(exercise.name):
            continue
        if first_working is not None and exercise.id == first_working.id:
            continue
        candidates = [
            other for other in exercises
            if other.id != exercise.id
            and not exercise_types.is_warmup_name(other.name)
            and not (first_working is not None and other.id == first_working.id)
        ]
        partners = []
        rejected = []
        for other in candidates:
            ok, kind, reason = exercise_muscles.superset_verdict(
                exercise.name, other.name, has_back_limitation,
                day.plan.equipment)
            entry = {'id': str(other.id), 'name': other.name,
                     'kind': kind, 'reason': reason,
                     'same_sets': other.sets == exercise.sets}
            (partners if ok else rejected).append(entry)
        if partners:
            # Rejections are RETURNED, not hidden. Silently omitting a partner
            # looks like a bug to the user -- they can see the exercise is on
            # the day, so the question is why it is not offered. "Both push,
            # both chest, each ruins the other" is an answer; an absence is not.
            out.append({'id': str(exercise.id), 'name': exercise.name,
                        'partners': partners, 'rejected': rejected})
    return Response({'exercises': out,
                     'max_groups': MAX_SUPERSET_GROUPS_PER_DAY,
                     'max_members': MAX_SUPERSET_MEMBERS})


def _has_back_limitation(user):
    """
    Whether the user has stated a back problem.

    Read from the profile's free-text notes, which is where it actually lives
    ("I am dealing with some lower back and upper back issue").
    """
    try:
        notes = (user.profile.personal_notes or '').lower()
    except Exception:                                   # noqa: BLE001
        return False
    return bool(re.search(r'\b(lower\s+)?back\b|\blumbar\b|\bspine\b|\bdisc\b',
                          notes))


# ---------------------------------------------------------------------------
# Correcting health data
# ---------------------------------------------------------------------------
# Sync is append/merge by design -- a partial Shortcut payload must never wipe
# previously synced values. Correction is a different intent, so it gets a
# different endpoint: here an explicit null CLEARS a field.
#
# Reported as "Let's allow updates to health endpoint. Sometimes wrong data is
# being sent which needs correction." Before this, a wrong number could be
# overwritten but never removed, and a bogus day or workout row could not be
# deleted at all.


@api_view(['PATCH', 'DELETE'])
@permission_classes([IsAuthenticated])
def health_summary_detail(request, date):
    """
    Correct or remove one day's health summary.

    PATCH: only the keys present in the body are touched. An explicit null
    clears that field; an absent key leaves it alone. DELETE drops the day.
    """
    day = parse_date(str(date))
    if day is None:
        return Response({'detail': 'date must be ISO format (YYYY-MM-DD).'},
                        status=status.HTTP_400_BAD_REQUEST)

    summary = HealthDailySummary.objects.filter(
        user=request.user, date=day).first()
    if summary is None:
        return Response({'detail': 'No health data for %s.' % day.isoformat()},
                        status=status.HTTP_404_NOT_FOUND)

    if request.method == 'DELETE':
        summary.delete()
        logger.info('health summary %s deleted for %s', day, request.user.email)
        return Response({'detail': 'Deleted %s.' % day.isoformat(),
                         'date': day.isoformat()})

    stored, problems = _coerce_health_fields(request.data, allow_clear=True)
    if problems:
        return Response({'detail': '; '.join(problems)},
                        status=status.HTTP_400_BAD_REQUEST)
    if not stored:
        return Response(
            {'detail': 'Nothing to update. Send at least one of: %s.'
                       % ', '.join(key for key, _cast in _HEALTH_DAILY_FIELDS)},
            status=status.HTTP_400_BAD_REQUEST)

    for key, value in stored.items():
        setattr(summary, key, value)
    summary.save(update_fields=list(stored))
    logger.info('health summary %s corrected for %s: %s',
                day, request.user.email, sorted(stored))

    return Response({
        'date': summary.date.isoformat(),
        'steps': summary.steps,
        'active_calories': summary.active_calories,
        'resting_calories': summary.resting_calories,
        'resting_heart_rate': summary.resting_heart_rate,
        'sleep_hours': summary.sleep_hours,
        'cleared': sorted(k for k, v in stored.items() if v is None),
    })


@api_view(['DELETE'])
@permission_classes([IsAuthenticated])
def health_workout_detail(request, workout_id):
    """
    Remove one synced workout.

    Scoped by user, and matched on the DB id rather than the provider's
    `terra_workout_id` -- that column is only unique per user, so matching on
    it alone would be ambiguous across accounts.
    """
    workout = HealthWorkout.objects.filter(
        user=request.user, pk=workout_id).first()
    if workout is None:
        return Response({'detail': 'Workout not found.'},
                        status=status.HTTP_404_NOT_FOUND)
    label = workout.activity_type
    workout.delete()
    logger.info('health workout %s (%s) deleted for %s',
                workout_id, label, request.user.email)
    return Response({'detail': 'Deleted %s.' % label, 'id': str(workout_id)})
