#!/usr/bin/env python3
"""Run every module's self-check. No framework, matching garmin-coach's
test_coach.py posture -- this is the one-command "run the tests" entry.
"""

from _helpers import run_module_selfcheck

MODULES = [
    "db.py", "training.py", "training_load.py", "metrics.py", "progress.py",
    "achievements.py", "llm.py", "notify.py", "gcal.py", "weather.py",
    "run_checkin.py --selfcheck", "setup_calendar.py --selfcheck", "set_schedule.py --selfcheck", "push_week.py --selfcheck",
    "ingest/sync_drive.py", "ingest/parse_health_connect.py",
    "ingest/garmin_api.py", "ingest/nutritrace_api.py", "desk.py", "exercise_library.py", "muscles.py", "bodymap.py", "coach_brief.py", "plain_message.py", "body.py", "web/icons.py", "bonus.py", "custom_moves.py", "done_sessions.py", "watch_sync.py", "quick_links.py", "meals.py", "session_history.py", "sleep_feedback.py", "day_review.py", "sleep_analysis.py", "web/move_art.py", "mfp_goals.py", "sent_log.py", "progression_choice.py", "waist.py", "missed_sessions.py", "nutrition_fixes.py", "meds.py", "quests.py", "export_data.py", "settings_check.py", "weight_stall.py", "move_memory.py", "habits.py", "coach_dossier.py", "local_coach.py", "run_meds.py --selfcheck", "run_nutritrace.py --selfcheck", "day_actions.py", "assistant.py", "workout_logs.py", "life_modes.py", "correlations.py", "weekly_review.py", "social.py", "tdee_engine.py", "longevity.py", "joint_prehab.py", "experiments.py", "coach_brain.py", "tests/selfcheck_run_coach.py", "tests/selfcheck_assistant.py", "tests/selfcheck_tailored.py", "tests/selfcheck_holiday.py", "tests/selfcheck_lumen_web.py",
]

if __name__ == "__main__":
    for module in MODULES:
        print(run_module_selfcheck(module))
    print("\nrun_all.py: every module self-check passed")
