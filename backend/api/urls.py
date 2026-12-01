from django.urls import path
from django.views.decorators.csrf import csrf_exempt
from . import views

urlpatterns = [
    path('health/', views.health, name='health'),
    # Auth
    path('auth/signup/', views.signup, name='signup'),
    path('auth/login/', views.login, name='login'),
    path('auth/logout/', views.logout, name='logout'),
    path('auth/me/', views.me, name='me'),
    path('auth/password-change/', views.password_change, name='password-change'),
    path('auth/password-reset/', views.password_reset_request, name='password-reset-request'),
    path('auth/password-reset/confirm/', views.password_reset_confirm, name='password-reset-confirm'),
    # Admin (superuser only — enforced in the views)
    path('auth/admin/users/', views.admin_users, name='admin-users'),
    path('auth/admin/reset-link/', views.admin_issue_reset_link, name='admin-reset-link'),
    # Profile
    path('profile/', views.profile, name='profile'),
    # Integration keys (session token only — an integration key cannot mint
    # another one). See api/auth_keys.py for the Bearer scheme they enable.
    path('profile/api-keys/', views.api_keys, name='api-keys'),
    path('profile/api-keys/<uuid:key_id>/', views.api_key_revoke,
         name='api-key-revoke'),
    # Chat
    path('chat/sessions/', views.chat_sessions, name='chat-sessions'),
    path('chat/sessions/<uuid:session_id>/', views.chat_session_detail, name='chat-session-detail'),
    path('chat/sessions/<uuid:session_id>/messages/', csrf_exempt(views.chat_message_stream), name='chat-message-stream'),
    # Workout Planner
    path('workouts/plans/suggest-target/', views.workout_plan_suggest_target, name='workout-plan-suggest-target'),
    path('workouts/plans/generate/', views.workout_plan_generate, name='workout-plan-generate'),
    # A way to start training when generation is down. See plan_templates.
    path('workouts/plans/templates/', views.workout_plan_templates, name='workout-plan-templates'),
    path('workouts/plans/', views.workout_plans, name='workout-plans'),
    path('workouts/plans/<uuid:plan_id>/', views.workout_plan_detail, name='workout-plan-detail'),
    path('workouts/plans/<uuid:plan_id>/activate/', views.workout_plan_activate, name='workout-plan-activate'),
    path('workouts/plans/<uuid:plan_id>/advance-week/', views.workout_plan_advance_week, name='workout-plan-advance-week'),
    path('workouts/plans/<uuid:plan_id>/prepare-week/', views.workout_plan_prepare_week, name='workout-plan-prepare-week'),
    # Generates one WEEK of the plan (distinct from prepare-week above, which
    # only pre-warms ExerciseGuide rows for a week that already exists).
    path('workouts/plans/<uuid:plan_id>/weeks/<int:week_number>/prepare/',
         views.workout_plan_prepare_next_week, name='workout-plan-prepare-next-week'),
    path('workouts/plans/<uuid:plan_id>/summary/', views.workout_plan_summary, name='workout-plan-summary'),
    path('workouts/plans/<uuid:plan_id>/checkin/', views.workout_plan_checkin, name='workout-plan-checkin'),
    path('workouts/plans/<uuid:plan_id>/mark-rest-day/', views.workout_plan_mark_rest_day, name='workout-plan-mark-rest-day'),
    # Draft -> confirm -> apply -> verify. See api/plan_changes.py.
    # Plan-agnostic: the chat page has no plan id until it reads the draft.
    path('workouts/changes/pending/', views.workout_pending_change, name='workout-pending-change'),
    path('workouts/plans/<uuid:plan_id>/snapshot/', views.workout_plan_snapshot, name='workout-plan-snapshot'),
    path('workouts/plans/<uuid:plan_id>/changes/', views.workout_plan_propose_change, name='workout-plan-propose-change'),
    path('workouts/plans/<uuid:plan_id>/changes/<uuid:change_id>/apply/', views.workout_plan_apply_change, name='workout-plan-apply-change'),
    path('workouts/sessions/', views.workout_sessions, name='workout-sessions'),
    path('workouts/sessions/<uuid:session_id>/', views.workout_session_detail, name='workout-session-detail'),
    path('workouts/sessions/<uuid:session_id>/sets/', views.workout_session_log_set, name='workout-session-log-set'),
    path('workouts/sessions/<uuid:session_id>/suggestions/', views.workout_session_suggestions, name='workout-session-suggestions'),
    # Superset grouping for one day. One endpoint for the whole day, because
    # the invariants are about the SET of groups, not one exercise.
    path('workouts/days/<uuid:day_id>/supersets/', views.workout_day_supersets,
         name='workout-day-supersets'),
    path('workouts/days/<uuid:day_id>/superset-options/',
         views.workout_day_superset_options, name='workout-day-superset-options'),
    path('workouts/exercises/', views.workout_exercises_list, name='workout-exercises-list'),
    path('workouts/exercises/guide/', views.exercise_guide, name='exercise-guide'),
    path('workouts/exercises/<str:exercise_name>/history/', views.workout_exercise_history, name='workout-exercise-history'),
    # Diet Planner
    path('diet/meals/guide/', views.meal_guide, name='meal-guide'),
    path('diet/plans/generate/', views.diet_plan_generate, name='diet-plan-generate'),
    path('diet/plans/', views.diet_plans, name='diet-plans'),
    path('diet/plans/<uuid:plan_id>/', views.diet_plan_detail, name='diet-plan-detail'),
    path('diet/plans/<uuid:plan_id>/activate/', views.diet_plan_activate, name='diet-plan-activate'),
    path('diet/documents/parse/', views.diet_document_parse, name='diet-document-parse'),
    path('diet/food-scan/', views.food_scan, name='food-scan'),
    path('diet/food-scan/history/', views.food_scan_history, name='food-scan-history'),
    # Body Scanner
    path('body/scan/', views.body_scan, name='body-scan'),
    path('body/scan/history/', views.body_scan_history, name='body-scan-history'),
    # Meal Log
    path('diet/meal-logs/', views.meal_logs, name='meal-logs'),
    path('diet/meal-logs/daily/', views.meal_log_daily, name='meal-log-daily'),
    path('diet/meal-logs/<uuid:log_id>/', views.meal_log_detail, name='meal-log-detail'),
    # Health Sync (Apple Shortcuts)
    path('health/connect/', views.health_connect, name='health-connect'),
    path('health/connect/rotate/', views.health_connect_rotate, name='health-connect-rotate'),
    path('health/status/', views.health_status, name='health-status'),
    path('health/summary/', views.health_summary, name='health-summary'),
    path('health/series/', views.health_series, name='health-series'),
    path('health/workouts/', views.health_workouts, name='health-workouts'),
    # Correcting data. Separate from the sync endpoints on purpose: here an
    # explicit null CLEARS a field, whereas sync must never wipe.
    path('health/summary/<str:date>/', views.health_summary_detail,
         name='health-summary-detail'),
    path('health/workouts/<int:workout_id>/', views.health_workout_detail,
         name='health-workout-detail'),
    path('health/shortcuts/sync/', views.health_shortcuts_sync, name='health-shortcuts-sync'),
    path('health/recovery/', views.health_recovery, name='health-recovery'),
    path('health/calorie-balance/', views.health_calorie_balance, name='health-calorie-balance'),
    path('health/activity-suggestion/', views.health_activity_suggestion, name='health-activity-suggestion'),
    # Feedback (superuser only — enforced in the view)
    path('feedback/', views.feedback, name='feedback'),
    # Before the <uuid:...> route, or 'notifications' would be matched as an id.
    path('feedback/notifications/', views.feedback_notifications,
         name='feedback-notifications'),
    path('feedback/<uuid:feedback_id>/', views.feedback_detail, name='feedback-detail'),
    path('feedback/<uuid:feedback_id>/messages/', views.feedback_messages,
         name='feedback-messages'),
    # MCP — JSON-RPC for external AI agents, Token auth, csrf_exempt like the
    # other non-browser POST endpoint (chat streaming).
    path('mcp/', csrf_exempt(views.mcp_endpoint), name='mcp'),
]
