# Technical guide

Setup, architecture and operations for Smart Coach. For the short
overview, see the [README](../README.md).

## Requirements

- Docker + Docker Compose (recommended), or Python 3.11+ directly
- A Garmin account (watch syncing to Garmin Connect) — exercise
  sessions and sleep are fetched from the Garmin API directly
  (unofficial `garminconnect` client, interactive login once, tokens
  cached ~1 year per user)
- Health Connect on Android, exporting automatically to Google Drive
  (Settings > Health Connect > backup/export) — this project reads
  the raw exported `health_connect_export.db` for everything else
  (steps, weight, nutrition, ...)
- [rclone](https://rclone.org) configured with read access to that
  Drive folder
- Claude Code installed and logged in (`claude -p`, subscription
  auth, no API key) — or set `LLM_PROVIDER=anthropic_api` +
  `ANTHROPIC_API_KEY` to use the Anthropic API instead
- Optional, for the in-app chat: an [Ollama](https://ollama.com)
  server the web container can reach, serving a tool-calling model
  (`gemma4:12b` by default) -- see "Assistant chat" below
- The ntfy app on your phone, subscribed to a secret topic
- A Google account with a target calendar (any name, e.g. "Sport" —
  set it per user in Settings > "Calendrier Google"; created
  automatically on first push if it doesn't exist yet, so a
  dedicated calendar needs no manual setup). The one-time Google
  Cloud setup is step 3 below — nothing to prepare beforehand.

## Input and expected output

**Input**, two sources:

- **Garmin API** (`ingest/garmin_api.py`): exercise sessions
  (correct activity types, per-session HR series, GPS route points
  when the activity has a track), sleep (sessions + stages, plus
  Garmin's own sleep score and overnight HRV/SpO2/respiration), the
  whole-day rollup (`get_stats`: steps, resting/min/max HR, calories,
  intensity minutes, active-vs-sedentary seconds), and daily HRV /
  training readiness / body battery / stress / respiration / SpO2 /
  VO2max. Garmin's Health Connect writer mislabels activity types and
  never syncs workout HR series, GPS tracks, or any of the recovery
  signals — the API has all of it, so these domains bypass Health
  Connect entirely.
- **`health_connect_export.db`** — Android's raw internal Health
  Connect SQLite backup — for every other record type (steps, heart
  rate, weight, body fat, nutrition, hydration, ...), from whichever
  apps write to it (Garmin Connect, MyFitnessPal, ...).

Where the two overlap, `metrics.daily_wellness` picks per field.
Steps are Garmin's own daily total, the number Garmin Connect shows
(`metrics.steps_for_range`): Health Connect's, rebuilt from several
apps with the phone's app priority, drifted from it. Health Connect
only fills a day with no Garmin total (watch not worn) or one under
half of its own (a total frozen early that day). Health Connect wins
on resting HR/floors/distance/calories: it merges every app writing to
the phone, not just the watch. But it
only syncs overnight, so it never has *today* — Garmin's rollup fills
those in rather than leaving the current day blank on the dashboard.
Intensity minutes invert that: the rollup's field names are the ones
the Garmin client library models explicitly, so they beat the
undocumented per-metric endpoint's guessed ones. Sleep score works
the same way — Garmin's own score replaces `metrics.score_sleep`'s
stage-derived approximation whenever Garmin has scored the night, and
`sleep_score_source` records which one you're looking at.

HRV status and training readiness feed real votes in the daily
green/yellow/red status (`training.compute_status`), alongside a
resting-HR baseline computed from your own ingested history, a
sleep-score approximation from sleep stages, and an activity-load
signal from recent exercise volume. Body battery and stress have no
vote — body battery is a running energy gauge, not a morning score,
and a separate stress vote would double-count what
training-readiness's own aggregate already factors in — both are
dashboard/LLM context only. VO2max, respiration, SpO2 and intensity
minutes are ingested as context too; `get_max_metrics` still has no
stable typed schema in the Garmin client, so VO2max is read
best-effort out of its "generic" block and simply stays NULL when the
shape doesn't match.

Two capabilities were explicitly checked and are **not available**:
Garmin Explore's route-suggestion/popularity-routing feature has no
endpoint in the `garminconnect` client (or any known reverse-engineered
one) — it's bound to Garmin Connect's own map UI and Explore-badged
devices. Conversely, **the week's sessions are on the watch as
Garmin workouts** (`ingest/garmin_api.py`, called from
`run_coach.py`): `plan_week_ahead` pushes each planned day of the next
six once, at its level that morning, and `sync_planned_workout`
replaces today's only when the morning decision differs from what is
already there (rest removes it, a recovery walk or a new level
replaces it; an identical plan makes no Garmin call). Workouts are
built from `training.session_values()` (a single timed step for
treadmill, a repeat-group of rep/time steps for the circuits, with
timed rest steps for the kettlebell intervals); days older than
yesterday are deleted. A replacement uploads the new workout before
deleting the old one; when that delete failed on Garmin's side, both
stayed on the day ("Tapis niveau 1" next to "Tapis niveau 3"), so
after each week-ahead run and each "Envoyer sur la montre"
`garmin_api.remove_strays` reads Garmin's calendar back and
unschedules and deletes every "Smart Coach - " workout that is not the
one tracked for its day (the person's own and the "Smart Coach TEST -"
ones are left alone).
Each rep step carries a `category`/`exerciseName` pair from Garmin's
own exercise catalog (`garminconnect.exercises`), which is what drives
the exercise name and muscle diagram on the watch — the free-text
`description` field it used to rely on is not rendered on-device at
all. The segment is typed `strength_training` for circuits and
`cardio_training` for the treadmill; `walking` (sportTypeId 17) looked
right but Garmin renders it as a pool swim, verified against a real
account.

Three more life-integration pieces:

- **Calendar-aware scheduling** (`gcal.py:find_available_start`):
  before pushing tonight's event, a freebusy query checks a real
  calendar (Settings → "calendrier vérifié pour les conflits",
  `busy_calendar_name`, "primary" if unset) for the planned slot. A
  conflict moves the session to the next free slot before 22:00; no
  free slot keeps the original time rather than picking something
  unreasonable.
- **Weather context** (`weather.py`, Open-Meteo — free, no API key):
  if a city is set, today's forecast rides in `weather_today` and
  the prompt may mention it (e.g. suggesting an outdoor alternative
  on a nice day) — it never changes the prescribed session, since
  none of this project's session types have an outdoor equivalent.
- **Menstrual cycle** (`ingest/garmin_api.py:upsert_menstrual_cycle`,
  Settings → "suivre le cycle menstruel", opt-in and off by
  default): like Garmin badges, `get_menstrual_data_for_date` has no
  typed wrapper or test fixture upstream, so the phase is a
  best-effort field guess — never fetched unless opted in, surfaced
  as LLM context only, never a hard training/nutrition rule.

**Output**: every morning, one concrete plan — tonight's session
(level-adapted numbers, also pushed to the watch) plus the day's
calorie/macro/hydration budget — delivered as an ntfy push and
Google Calendar event update, phrased by Claude from your full
history (last 7 days of real sessions with HR/RPE/calories,
planned-vs-done adherence, daily status streak, CTL/ATL/TSB training
load, weight/nutrition trends). Plus two optional daily nudges
(`run_checkin.py`, 16:00 and 21:00) if hydration/steps fall behind
pace or recent sleep is running short — silent when you're on track.
Plus a dashboard at
`http://<host>:8080` with Today (targets card with live progress
bars; tonight's level is editable inline and the edit is pushed
straight to the calendar event), Progress, Trends (including a
30-day HRV/training-readiness chart), Sessions (a Leaflet map of
every GPS-tracked route across all activity types -- click one for
that session's details -- plus per-workout avg/max HR, an HR-zone
breakdown bar, and a small route-shape preview per session),
Achievements (homegrown unlocks plus earned Garmin Connect badges,
surfaced as achievements rather than a separate section; a full
history view lists every one with its unlock date), and Settings
(goals, weekly plan editor, ingestion health check). The look is
flat cards on a zinc (dark) or warm paper (light) background, Inter,
icon navigation (a bottom tab bar on phones) and one accent colour,
teal or blue, picked under Settings > Apparence (`accent` setting,
`<html data-accent>`, tokens in `web/static/theme.css`). Today is laid
out in three columns on a wide screen: level, quick actions and 7/30-day
activity (`metrics.period_stats`) on the left, the session and the
coach's message in the middle, goals and signals on the right. How a
session felt (too easy / right / too hard) is asked on Today for
yesterday's session first, and for today's only once a workout is
recorded or its slot is over (`training.pending_feedback`); any
session of the last two weeks can be rated or re-rated from Sessions
(`training.rateable_sessions`).

Each move on Today (tonight's moves, the bonus sessions) and on the
Programme page has a small drawing (`web/move_art.py`, Jinja global
`move_art`): a stick figure drawn in SVG, moving between the start and
the end position of the move (SMIL, about 2.5 s a loop, still when the
system asks for reduced motion), with the kettlebell in the accent
colour. Every library variant maps to one of the drawings
(`VARIANT_ART`); the self-check fails when a new variant has none. They
are drawn here rather than taken from an exercise image bank, whose
pictures are copyrighted or of unclear origin. A move added by hand has
no drawing.

Hard days. A declared or sensor-read illness rests the day; the day
after a rest is a gentle flat walk (20 min). A red day trains lighter
that day only (`training.lighten`: one tour less, never under two, or a
shorter and flatter walk) and keeps its level; three red days in a row,
a very negative TSB or an illness make a week of lighter sessions, the
level kept too. The morning's choice is stored in `level_days` (`light`)
and applied in `user_session_values`, so the site, the watch and the
calendar agree. Only a red day with the level already at its floor becomes
an active uphill walk (5 km/h, 5 %, 35 min or the session cap if shorter), at most once per rolling
week (`training.tier_after_guardrail`, `coach_log.recovery_kind`). The
calendar event is retitled on those days.

Missed sessions (`missed_sessions.py`). Nothing is made up: a missed
session's work is never added to the next ones, and the level just
holds (`progression_gate`). At the evening check-in (after a fresh
Garmin fetch, so a workout done at 20:00 is seen), a training day whose
slot is over with nothing recorded or declared gets "what happened?"
instead of the rating question: "Pas fait", "Fait sans montre" and,
only when tomorrow is a rest day in the plan, nothing has been moved
there yet and the session was not itself moved, "Je la fais demain"
(signed links, `quick_links` kind "missed"; the same answers on Today's
rating card). A moved session is stored in `postponed_sessions`;
`missed_sessions.day_template` then gives that rest day the session
(its type, the original slot), and every place that reads the day's plan
uses it -- the morning decision, the watch, the calendar, Today, the
chat. After a break -- none of a type done for more than sixteen days, so
that a weekly session missed once is not one -- the morning starts that
type one level lower, with no step up on top, once per break
(`missed_sessions.apply_layoff`). Sunday's review says how many
sessions were done out of those planned.

The coach's call is advice:
on a day it cancelled (rest), replaced (a walk) or lightened (a red
morning, or a lower level than last time), Today offers to send the planned session anyway
(`day_actions.anyway_offer` / `send_anyway`, table `day_overrides`, at
the current level or last time's). `garmin_api.refresh_today` then puts
that session on the watch, and every later push from the site keeps it;
"Revenir au choix du coach" removes it. The coach's own decision
(`coach_log`) is never rewritten. Protein and fat targets use
the target weight when it is set below the current one
(`progress.macro_weight_kg`).

The calorie target starts from the watch's expenditure without the
workouts: the 7-day average of `total_calories_burned` minus the active
calories recorded during each workout (`progress.exercise_kcal_per_day`).
The watch counts workouts high (strength, intervals), and a target that
does not eat them back keeps that error on the safe side. The
expenditure the scale shows (`progress.observed_tdee`: over 28 days with
at least 14 days logged at 1000 kcal or more, the logged average minus
the weight slope's energy, 7700 kcal/kg) is shown next to it on the
Progrès page, not used to lower the target any more: both together put
a real account on the floor (2,150 kcal logged with the weight creeping
up read as 1,900 kcal burned), a gap that comes from a log missing
things or water on the scale more than from the body. It is the base
only when the watch reports no expenditure at all. Réglages "Base du
calcul" (`tdee_method`) also offers the basal rate plus the watch's
active calories (`bmr_actif`, what an unticked `trust_device_tdee`
meant) and no watch at all (`formule`: `bmr_manual_kcal`, else
Mifflin-St Jeor from height/age/sex, times `activity_factor` -- 1.2
sitting most of the day to 1.5 physical work, workouts not counted). A cut never goes below 1500 kcal. A fixed target set by hand
(`calorie_target_fixed_kcal`, Réglages or the chat's `regler_objectif`;
1200-5000 kcal, empty or 0 = computed again) wins over all of this; the
carbs follow it, and the Progrès page shows what the computed target
would be.

Kettlebell days use one of two interval circuits, 10 s of rest between
moves (`training.KETTLEBELL_CIRCUITS`). A is the standing video workout
(one waist pass, changing direction half way) with a single-leg
deadlift, a one-arm row, the overhead triceps extension and a squeeze
press added (full how-to in
`exercise_library.DETAILED_CUES`, shown on Today and the Programme
page): everything B works plus the back and the hinge, so it is
the only circuit by default and can replace the upper-body day. B
(floor press, Russian twist, overhead extension, pull-over, hammer
curl, sit-up press) stays for "Circuits kettlebell" in Réglages
(`kettlebell_circuits`: A, B or AB, read through
`exercise_library.equipment_for`, so the watch, the Programme page and
the two-way sync all follow it) and for the bonus workouts. The tour
bands (levels 0-3, 4-7, 8-10) each add a tour; a longer circuit does
fewer tours for about the same number of efforts (3 x 11 at level 0,
like 5 x 7). The work time climbs to 30 s inside a band; the next one
starts at the work time that keeps the total where it was, with harder
versions of most moves (held 2 s, lowered in 3 s). A move done one side
after the other (`exercise_library.ONE_SIDED`: row, single-leg deadlift,
hammer curl) gets a full work time per side: its amount is both sides
together, its variant says `sides`, the watch gets two steps in a row
and the guided session says when to change. An own move goes between "every tour" and "once at the
end" from the Programme page (`custom_moves.set_placement`). The
session cap shortens the work time before it takes a tour away, so the
top levels are not lighter than the ones below. Today also
lists optional bonus workouts (`bonus.py`: abs & arms, chest &
triceps, an active walk), sized from the person's levels, with tired
muscles flagged; none on a rest day, only the walk on a recovery day,
and they never move a level.

Exercise names sent to the watch are checked against Garmin's own
catalog (official FIT SDK, `scripts/garmin_catalog.mjs` +
`scripts/build_garmin_names.py`); the checked list lives in
`library/garmin_exercises_used.json` and the `ingest/garmin_api.py`
self-check refuses any name not in it. `watch_test.py` previews, sends
and removes "Smart Coach TEST" workouts (both kettlebell circuits, the
bonus workouts) without touching the planned week.

Programme (`/programme`, `custom_moves.py`): the person edits their
circuits on the website -- takes library moves out, adds moves of their
own (reps or seconds, in every tour or once at the end, with an optional
Garmin exercise from a checked list), per kettlebell circuit or both.
Stored in `custom_moves` / `removed_moves` and applied by
`training.user_session_values`, which every real session goes through
(morning run, dashboard, level edit, week ahead on the watch), so an edit
is never undone by the next morning. Own moves keep a fixed count; a
change that would empty a session is ignored. "Envoyer sur la montre" (Programme page,
and next to tonight's moves on Today) runs `garmin_api.push_programme`:
today's workout rebuilt from this morning's decision, and every coming
day already on the watch rebuilt at its type's current level with the
person's own moves -- only the changed ones re-uploaded, no new decision,
no level change. The web container mounts `data/garmin-tokens` for it.

Planning changed after the morning run (`run_coach.replan_today`):
when today's session in the planning no longer matches this morning's
decision, the day is decided again for the new session (its own level,
the same morning signals) -- a new coach_log row replaces the morning's,
the watch, the calendar and "Envoyer sur la montre" follow, and the
message goes out again with a line saying why. Saving Réglages does it
in the background; Today shows "Refaire la séance du jour" when they
differ; `python run_coach.py --replan` does it from a terminal.

Two-way watch sync (`watch_sync.py`): each workout put on the watch is
stored with its shape (steps, the slot each came from, counts). Before
the morning run builds today's session and before "Envoyer sur la
montre", the planned workouts are read back from Garmin
(`get_workout_by_id`) and what the person changed in Garmin Connect is
taken into the programme instead of overwritten: a move added (own
move, in every tour or at the end), removed (taken out), a count
changed (fixed: `slot_overrides`, or their own move's amount), the
number of tours (fixed), the workout deleted (that day stays empty).
Kettlebell changes apply to that day's circuit. Every change is logged
in `watch_edits` and shown on the Programme page, with "Rétablir" for
fixed counts. Treadmill and recovery walks are not compared.

Sessions done other than planned (`done_sessions.py`): what was done
on a day is what the person declared on the Sessions page ("Ce n'est
pas ce que j'ai fait", or a day not listed), else what the recorded
activity's name or corrected category says ("Smart Coach - Kettlebell
...", "Calisthenie"...), else the plan. Muscle fatigue, ratings (and so
the level of the type actually done), the progression gate, "session
skipped yesterday" and the dashboard all read it; the morning message
gets `yesterday_session` when yesterday's session was not the plan.

Daily status (`training.compute_status`): red on a strong red signal
(resting-HR spike, low HRV) or any two reds;
green when nothing is red, a core signal is green, still-tired muscles
do not block it, and the yellows weigh at most 40 % of the signals
(battery and stress count half). The vote bands are gentler than the
"good night" marks (sleep 70+, readiness 55+ is green). The status says
how the body is today, not how strong it is: a green morning raises
nothing by itself. The level follows the sessions done
(`training.sessions_at_level`): up after `STEADY_SESSIONS` (2) done at
that level without "too hard", or after one rated "too easy"
(`steady_progress`), on any day that is not red nor after a night felt
bad; down after two "too hard" in a row (`too_hard`). A session missed,
lighter, short or away neither counts nor starts the count again. The
morning message gets `progress_hint` with what will make the session go
up. A green morning used to raise the level at every session: the
treadmill went from 1 to 10 in three weeks.

One-tap rating (`quick_links.py`): the 21:00 check-in, when a session
was planned and is not rated yet, sends an ntfy notification with three
buttons ("Trop facile", "Bien", "Trop dur"). Each button POSTs to
`/quick/rate/<user>/<date>/<rating>/<signature>`, a public route: the
signature is an HMAC of exactly that action under a random per-user
secret (`link_secret` setting), so a link can rate that one session and
nothing else, and stops working after 3 days. The buttons need the
site's public address: `public_url` in Réglages, or `PUBLIC_URL`.

Heavier kettlebell (`training.heavier_bell_hint`): once a loaded type
(kettlebell, circuits) is at the top of its levels with the current
bell, Today, the Programme page and the morning message suggest the
next one (+2 kg up to 16 kg: 6 -> 8 -> 10 ..., then 20, 24, 32).
Saving a heavier bell in Réglages lowers those levels so the new weight
starts gently: kettlebell -5 and circuits -3 for a third more weight
(6 -> 8, 12 -> 16), proportionally less for a smaller step. Ratings
of loaded sessions given before the bell went up no longer count
(`kettlebell_changed_at`, `training.recent_feedback`): a "too easy" at
6 kg must not also lengthen the first sessions at 8.

Heavier or longer (`progression_choice.py`): once a loaded session is
rated too easy, Today (and, when it was rated from the notification, a
second notification with two signed buttons, kind "progress") offers
both ways up for the next session: longer (the next level, shown as
what it changes, e.g. "30 -> 35 s d'effort"; not offered when the
session cap leaves it the same) or heavier (the next bell for every
session, levels lowered as above). The offer stands until the next
session of that type is planned; unanswered, the level goes up as
before.

Meals (`/repas`, `meals.py`): a photo of the plate gives an estimate
per food and in total (calories, protein, carbs, fat); a photo of a
menu or canteen board gives the best choice for what is left of today's
targets. The image is cleaned (EXIF stripped), sent once to the model
(`body.vision_json`, structured output, `MEAL_ANALYSIS_MODEL`) and never
stored; only the estimate is (`meal_estimates`). "Ajouter à ma journée"
writes the total into the day's nutrition under uuid
`smartcoach-meal-<id>`; the Health Connect reconciliation leaves
`smartcoach-` rows alone, so the import does not delete it.
MyFitnessPal has no API to write into and reads no food from Health
Connect, so each estimate shows a "Copier pour MyFitnessPal" line for
its quick add. When the meal comes back from the diary through Health
Connect (`meals.match_logged`, after each ingest, on the Repas page and
on "Ajouter"), an added estimate whose meal type (from the photo's
local time) and calories (within 25 % or 120 kcal, one entry or the
sum of that meal's entries) match loses its own row: the meal counts
once. Each diary meal matches one estimate (`diary_uuids`); "Pas le
même repas" undoes a wrong match and keeps it from matching again.
Days the current export no longer reaches are not reconciled, and kept
two generations of every MyFitnessPal meal (8 to 10 rows a day for 3
to 5 meals); after each import `parse_health_connect.dedupe_nutrition`
keeps one row per date, meal type and time, the newest.

A day the export reached short (MyFitnessPal not synced before it) can
be corrected on the Repas page (`nutrition_fixes.py`): the totals typed
from MyFitnessPal are stored, and the gap between them and what Health
Connect has is kept as one `smartcoach-fix-<date>` nutrition row, so
every sum of that day is right at once (the reconciliation and the
meal de-duplication leave `smartcoach-` rows alone). After each import
the gap is recomputed, and the correction removes itself once Health
Connect is within 50 kcal of it. Yesterday corrected after the morning
run: `run_coach.rewrite_message` writes the message again from the data
as it is now (the decision unchanged, the same function as Home's
"Réécrire") and sends it again, "Message du matin corrigé" first.
The morning push carries a "Mauvaises donnees" button (when the
dashboard address is known, `run_coach.wrong_data_action`): it opens
Today's "Mauvaises données ?" form under the coach's message, which
shows what Health Connect had for yesterday and takes MyFitnessPal's
totals -- the same correction, the same rewrite and resend.

The day's targets cannot be sent to MyFitnessPal either (Health
Connect carries no goals), so the Repas page shows them as typed into
its goals (`mfp_goals.py`): grams for Premium, and for the free
version the closest split in 5 % steps (protein short of its target
weighs double). "C'est fait dans MyFitnessPal" stores what was typed
(`mfp_goal` setting); once the calorie target has moved 100 kcal, or
protein or fat 5 g, the evening check-in says what to type, once per
new target. MyFitnessPal writes the diary to Health Connect only when
it syncs, one record per meal stamped 08:00 UTC whatever the real time,
and Health Connect's scheduled export runs when Android picks (no time
can be set): a dinner logged at 22:00 but not synced before the export
reaches the coach a day late, so the morning review counts the day
short until the next export replaces it. For anyone with a food diary
the evening check-in reminds to open MyFitnessPal once after the last
meal (`remind_mfp_sync`, Settings).

Waist (`waist.py`, Corps page): entered by hand, once a week. The
latest measure is compared with the one closest to four weeks before
it (two to six), with the weight over the same span: both down is fat
loss, waist down with the weight up or flat is muscle and water
("recomposition"), both up is fat. Sunday's message carries that
reading, and the week's food against the target
(`progress.week_review`: days logged at 1000 kcal or more, how many at
or under that day's target, the average against the average target),
in both the written message and the plain card.

Medications and supplements (`meds.py`, Médicaments page): each item
has a free-text dose, its times of day, its weekdays and a reminder
interval (5-240 min, default 15). `run_meds.py` runs every 5 minutes
from cron (silent unless something is due): at each dose's time it
sends a notification with "Pris" and "Sauter" (signed links,
`quick_links` kind "med", value `<id>.<HHMM>.<taken|skipped>`), and
again every interval until the dose is marked -- from the buttons, the
page or the chat -- 8 reminders at most (`med_reminders`). Doses taken
or skipped are kept in `med_log`. The chat reads the list and today's
doses (`medicaments`) and keeps the list as the person states it
(`medicament`: add, change, pause, delete, taken, skipped, with undo);
its prompt forbids suggesting a drug, a supplement or a dose.

Every notification goes through `sent_log.send`, which pushes it and
keeps a copy in `sent_messages` (kind, local time, text; a failed push
too, marked as not sent). The Messages page lists the last 30 days by
day; days from before the log show the morning message kept in
`coach_log`.

Sleep, read beyond the watch's score (`sleep_analysis.py`, page
Sommeil): the night's series are kept in `sleep_samples` -- heart rate
from Garmin's sleep payload (`garmin_api.sleep_series`, also SpO2,
breathing and restless moments when the watch records them) and per
minute from the phone's export (`parse_health_connect._parse_sleep_hr`,
last 60 nights). A probable awakening is the heart rate staying at least
2 minutes 10 bpm above the night's median, or an awake stage the watch
logged (merged within 10 minutes); a rise after 3:30 in the last two
hours that never comes back down is a final awakening, awake until
getting up. The estimated sleep is the time in bed minus those moments,
never more than the watch's count. Over 14 nights the page gives the
averages, the bedtime spread, the 7-night shortfall against 7 h 30, when
awakenings happen, and plain conclusions (including the bedtime that
would give 7 hours). The morning message gets last night as `night`
(estimated length, awakening times) and, from 5 nights on, the two
weeks as `sleep_trend` (`sleep_analysis.morning_trend`): the bedtime for
7 hours tonight first when the nights are short, then one other
conclusion of the page that changes from day to day. It is an estimate: the heart rate
shows getting up, not the time spent awake lying down again.

Morning message (Réglages "Message du matin"): three short paragraphs.
(1) Yesterday reviewed with a conclusion -- the session planned and done,
its length and rating (`day_review.yesterday_training`), protein and
calories eaten against the target, calories eaten against those burned
per the watch and the gap (`review.energy`, the eaten figure only when
the log is credible), steps against the goal, and a verdict with what
went well and what was missing (`coach_brief.review_brief`; a food log
the export never reached is said as such, never turned into a miss),
then the night as the person said it. A protein gap gets no list of
foods to eat (the person found it unnecessary); a calorie excess still
gets its lighter dinner. (2) What changes tonight and why: tonight
against the last session of the same type
(`day_review.since_last_session`: level, tours, effort time, length,
the bell's weight, moves stepped up, added or removed) and the level
decision in plain words. (3) Tonight concretely and how it goes up.
Written by the model by default ("texte"); "fiche" says the same points
without one, and is also what goes out when no model answers. No desk
exercises (the afternoon check-in keeps its silent break), no "rate it
on the dashboard" close on a training day (the evening buttons ask), and
no "sitting" hours: Garmin's sedentary time is every awake minute
without much movement, not time sitting.

Night as felt (`sleep_feedback.py`): at `CHECKIN_MORNING_TIME` the
morning check-in asks "Comment as-tu dormi ?" with three signed
buttons (Mal / Normal / Bien, `quick_links` kind "sleep",
`/quick/sleep/...`), also on Today. The answer is `sleep_felt` in
`metrics.daily_wellness` and the sleep vote follows it instead of the
watch's score -- lying awake and still with a low heart rate reads as
sleep to the watch. "Mal" holds the day: never green, no level step
up, but it never cancels or lightens the session on its own (nights can
be bad for weeks, and the sessions are what the goals need); it stays
red only when the watch's score is red too. "Normal" (stored "ok")
is the usual night, not a middling one: the watch's score decides,
never below yellow. The
message never calls a bad night good; Tendances draws the answers over
the score. Off with "ask_sleep" in Réglages.

History per session (`session_history.py`, Progrès page): the morning
run keeps what each session asked for (`coach_log.values_json`: tours,
moves with their counts, own moves and Garmin edits included). Per
session type, the page lists every session (level, tours, moves, reps
and seconds of effort, planned and recorded minutes, rating, done or
not) and compares the latest with the one about four weeks before --
the same kettlebell circuit when there is one, moves matched by their
slot so a harder variant shows as a step up, not as fewer reps. Days
logged before the column existed, and sessions done instead of the
plan, are rebuilt from the library at their level (marked).

## Architecture

```text
worker container cron (times are the defaults; all four are
configurable per deployment -- see "What runs on its own
afterwards" below)
  07:15  run_ingest.py    Garmin API fetch (activities + sleep,
                           trailing GARMIN_LOOKBACK_DAYS window),
                           then rclone-sync the Drive export,
                           extract, upsert the rest into
                           data/db/smart_coach.db (idempotent --
                           full snapshot each time)
  07:45  run_coach.py     metrics.py + progress.py compute today's
                           wellness + weekly trends; training.py
                           applies the deload guardrail (3 reds in a
                           row, OR a single critically negative TSB
                           reading -> forced lighter week) on top of
                           the daily status and the level (training.plan_day:
                           an illness -- declared with sick_until or
                           read from RHR/HRV/readiness plus battery,
                           stress and breathing -- turns the day into
                           REST; a red day makes the session lighter,
                           and at level 0 becomes a RECOVERY walk, never the same level-0 treadmill);
                           circuits come from exercise_library.py
                           (kettlebell_kg in Settings swaps squat,
                           lunge, bridge, dips and superman for loaded
                           goblet squat/swing/press/row ladders; the
                           "kettlebell" session type is a 20 s on /
                           10 s off interval workout, timed on the
                           watch)
                           ladders (double progression: reps climb a
                           range, then a harder variant; the week's
                           alternative rotates); muscles.py turns
                           every logged activity into per-muscle
                           fatigue (36 h half-life), which counts in
                           the day's status; each level change is stored with its
                           reason (coach_log.level_reason);
                           metrics.movement_summary judges yesterday's
                           steps/floors/intensity minutes/sitting time/
                           stress/battery against the goals, and
                           desk.py picks silent exercises for a shared
                           office from those flags; gcal.py checks the
                           user's real calendar for conflicts and
                           moves tonight's slot if needed before
                           updating the event; garmin_api.py pushes
                           tonight's session to the watch as a
                           scheduled workout; weather.py adds today's
                           forecast as context if a city is set;
                           coach_brief.py decides the day's angle and
                           the ONE point about yesterday worth making
                           (all data-quality caveats applied there);
                           day_review.py reviews yesterday and what
                           changed since the last session of that type;
                           llm.py (claude -p) writes the brief up as
                           three short paragraphs (yesterday, what
                           changes and why, tonight; try it:
                           preview_message.py --live), or
                           plain_message.card says the same points with
                           no model ("message_style" = "fiche"); COACH_MODEL
                           picks the model, LLM_FALLBACKS the
                           providers tried when it fails (API,
                           OpenAI-compatible/Ollama), and the card
                           always goes out last; achievements.py checks/
                           announces unlocks; notify.py pushes it;
                           logged to coach_log
  16:00  run_checkin.py   afternoon: refreshes today's Garmin
                           rollups, then nudges if hydration/steps are
                           meaningfully behind pace or you have sat
                           7 h+, with one silent desk exercise --
                           silent if on track (no running commentary)
  21:00  run_checkin.py   evening: nudges to wind down early if the
                           last 3 nights are meaningfully short on
                           sleep -- silent otherwise

Note: exercise/sleep/wellness are Garmin-API-fresh (same day), and
Garmin's whole-day rollup covers today's steps/resting HR too. The
Health-Connect-only fields it does not carry (weight, nutrition,
body fat, ...) still lag a day -- that export syncs once overnight,
so those numbers reflect yesterday until the next ingest.

web container (always on)
  web/app.py               FastAPI reads the same db read-mostly;
                            Home's "Regenerate" button re-runs only
                            the LLM phrasing step, live
  assistant.py             the in-app coach chat (every page's
                            floating button): POST /assistant/chat,
                            answered by the LOCAL model through
                            Ollama, with read tools over the same
                            module functions and a few undoable
                            writes -- see "Assistant chat" below
```

## Setup

Everything runs through `docker compose` — there is no virtualenv to
create and no file to copy by hand. Count about twenty minutes, most of
it waiting on Google and Garmin.

### 1. Settings

```bash
cp .env.example .env
nano .env
```

Four values matter now; the fifth comes back in step 4.

| Variable | What it is |
|---|---|
| `TZ` | your timezone, e.g. `Europe/Paris` — the whole schedule keys off it |
| `NTFY_TOPIC` | a secret topic name of your choosing. Install the **ntfy** app and subscribe to the same name: that is where the coaching message lands |
| `RCLONE_REMOTE` | where your phone drops its Health Connect export, e.g. `gdrive:HealthConnectExports`. The remote itself is created in step 2 |
| `SESSION_SECRET` | `python3 -c "import secrets; print(secrets.token_hex(32))"` |
| `CLAUDE_CODE_OAUTH_TOKEN` | filled in at step 4 |

### 2. Access to your phone's export

Your Android phone backs Health Connect up to Google Drive on its own
(Settings > Health Connect > backup/export). Point rclone at that
folder:

```bash
docker compose run --rm -it smart_coach-worker rclone config
```

Pick `drive`, follow the prompts, and name the remote exactly as in
`RCLONE_REMOTE`. The configuration is kept in `data/rclone/`.

Two things that bite here. **The value needs a colon** --
`gdrive:HealthConnectExports`, or bare `gdrive:` for the Drive root,
but never `gdrive`. rclone reads a colonless value as a *local* path
and fails with `directory not found`, which points nowhere near the
mistake.

**Finding the export:** it is named from the phone's locale ("Santé
Connect.zip" on a French device), and `rclone lsd` lists directories
only, so it never appears there. Use
`rclone lsf gdrive: -R --include "*.zip"`. Several Android builds
don't let you choose the destination at all and always write to the
Drive root. That's fine — **point `RCLONE_REMOTE` straight at the
file**, quoting included:

```bash
RCLONE_REMOTE=gdrive:Santé Connect.zip
```

That fetches exactly that one file and touches nothing else, which is
what you want when the export shares a folder with unrelated
archives. Pointing at a folder (`gdrive:` for the root) also works:
only the zips directly inside it are fetched — never a recursive
sweep of the account — rclone transfers them incrementally, and the
export is recognised by its contents, so neighbours are ignored
rather than mistaken for it when they happen to be newer.

**And if rclone's prompt asked for a `client_id` and you pasted the
OAuth client from step 3** -- the natural thing to do, since you've
just made one -- that Cloud project only has the *Calendar* API
enabled. Drive calls then fail with `Error 403: Google Drive API has
not been used in project N before or it is disabled`. Enable the Drive
API for that same project
(`console.developers.google.com/apis/api/drive.googleapis.com/overview?project=<N>`,
the error quotes the number) and give it a couple of minutes. Leaving
`client_id` blank avoids this entirely by using rclone's own shared
credentials, at the cost of sharing their rate limit.

`RCLONE_REMOTE` in `.env` only names *that rclone remote itself* --
`run_ingest.py` actually reads a separate **per-user** `rclone_remote`
setting to decide whose export to sync, and it defaults to empty for
every account, admin included. Set it once you've signed up (step 6):
Settings page -> "Remote rclone" -> the same value as `RCLONE_REMOTE`
(e.g. `gdrive:HealthConnectExports`). Skipping this leaves
steps/nutrition/hydration/weight silently empty forever -- `run_ingest.py`
prints `no rclone_remote configured, skipping HC export` for that
account, but nothing surfaces it on the dashboard.

### 3. Google Calendar

**a. Create the credentials, once, in the Google Cloud Console.**

1. [console.cloud.google.com](https://console.cloud.google.com) → create
   or pick a project
2. **APIs & Services → Library** → enable **Google Calendar API**
3. **APIs & Services → Credentials → Create credentials → OAuth client
   ID**
4. *Which API are you using?* → **Google Calendar API**;
   *what data will you be accessing?* → **User data**.
   Not "Application data": that creates a service account, which has
   its own empty calendar and cannot see yours
5. *Application type* → **Desktop app**. This is the one that matters —
   a "Web application" client rejects the local redirect used below
6. **Download JSON**, then on the server:

```bash
mkdir -p data/gcal-config
cp ~/Downloads/client_secret_*.json data/gcal-config/calendar_client_secret.json
```

If the consent screen stays in **Testing** mode, add your own address
under **Test users** — otherwise Google refuses the approval in the next
step.

**b. Approve the access, once per account.**

```bash
docker compose run --rm -it -p 8765:8765 \
    smart_coach-worker python setup_calendar.py <your-account>
```

It prints a URL: open it in a browser, approve, done. The token is
written straight where the containers read it — nothing to copy.

> **Working over SSH.** Google redirects back to
> `http://localhost:8765`, which has to reach the server. Open the
> session with that port forwarded and the browser on your own machine
> will do:
>
> ```bash
> ssh -L 8765:localhost:8765 you@your-server
> ```
>
> **Working through a jump host, or can't forward ports at all?** Add
> `--manual` to the command:
>
> ```bash
> docker compose run --rm -it -p 8765:8765 \
>     smart_coach-worker python setup_calendar.py <your-account> --manual
> ```
>
> It skips the local callback server. Open the printed URL, approve
> access — the page it redirects to afterwards will fail to load, which
> is fine; copy the full URL from the browser's address bar (it starts
> with `http://localhost:8765/?...`) and paste it back at the prompt.

`<your-account>` is the Smart Coach account name — you create it in step
6 at `/signup`, or now with `manage_users.py` (see *Adding a user*). Its
Garmin and Calendar credentials are keyed by that name, so two people on
one deployment never share either.

### 4. Claude

```bash
docker compose run --rm -it smart_coach-worker claude setup-token
```

Copy the printed token into `.env` as `CLAUDE_CODE_OAUTH_TOKEN`. This
uses a Claude subscription; to use the Anthropic API instead, set
`LLM_PROVIDER=anthropic_api` and `ANTHROPIC_API_KEY`.

### 5. Garmin

```bash
docker compose run --rm -it smart_coach-worker python setup_garmin.py <your-account>
```

E-mail, password, and the MFA code if your account has one. The tokens
land in `data/garmin-tokens/<account>` and last about a year.

### 6. Check it end to end, then start

```bash
docker compose run --rm -it smart_coach-worker python run_ingest.py
docker compose run --rm -it smart_coach-worker python run_coach.py
docker compose up -d --build
```

`run_ingest.py` pulls the data, `run_coach.py` produces the day's message
— run both once before trusting the schedule, so a failure shows up in
front of you rather than at 6 a.m.

Any time something feels off afterwards, one command answers most of it:

```bash
docker compose run --rm smart_coach-worker python doctor.py
```

It checks disk space, the rclone remote, the Claude token, ntfy, that
every module the cron jobs need is actually importable, the age of each
ingestion source, the Garmin tokens and the calendar consent — and exits
non-zero if anything is broken, so it also works from cron.

To backfill more than the default 30 days, once:

```bash
docker compose run --rm -e GARMIN_LOOKBACK_DAYS=365 \
    smart_coach-worker python run_ingest.py
```

Dashboard: `http://<host>:8080`. Create your account at `/signup` — the
first account ever created is the admin.

### What runs on its own afterwards

| Time | What happens |
|---|---|
| `INGEST_TIME` (07:15) | ingestion: Garmin + the phone's export |
| `CHECKIN_MORNING_TIME` (07:15) | "Comment as-tu dormi ?" with three buttons; answer before `COACH_TIME` for it to count today |
| `COACH_TIME` (07:45) | readiness, tonight's session, calendar, coaching message |
| `CHECKIN_AFTERNOON_TIME` (16:00) | afternoon check-in — silent unless you are falling behind |
| `CHECKIN_EVENING_TIME` (21:00) | evening check-in, same rule |
| every 5 min | medication reminders (silent unless one is due); today's NutriTrace diary read again |

All five are `HH:MM` in `TZ`, set in `.env`; the defaults above apply
when they're unset. **`INGEST_TIME` has to fall after you actually get
up.** Garmin only publishes a night's sleep score, HRV and training
readiness once the sleep session has *ended* and the watch has synced,
so an ingest that runs while you're still asleep collects none of them
and the coaching message goes out with no recovery signals behind its
verdict — body battery and stress are all it will have. Allow ~15-30
minutes after waking for the watch to sync. An unparseable value falls
back to the default rather than writing a crontab cron would reject.

### Changes during the day

After `COACH_TIME`, the home page keeps recomputing the day. When
something changes what tonight's session should be, it shows an
"Adaptation" card; **Approuver** applies it and sends the day as it now
stands to the watch (Garmin workout replaced or removed) and to the
calendar event (description and title; the start time stays). Nothing
reaches the watch or the calendar without that tap.

| Trigger | What "Approuver" does |
|---|---|
| Illness shield (self-reported or detected) | session removed: rest day |
| ≥ 6 h of meetings, or the "cognitive" mode | session replaced by the Zone 2 walk (~35 min) |
| Shield lifted after approving one of the above | the morning's session is put back |
| Sore joint (≥ 2/3), new injury, bodyweight-only trip | same session, rebuilt without the protected muscles |

"Annuler / garder le plan" undoes the adaptation for the day and resends
the morning's session. Levels and streaks are not touched: the morning
decision is not re-made. Editing today's level and "faire quand même"
also update both the watch and the calendar. An account with no Garmin
login only gets the calendar update; a workout you deleted yourself in
Garmin Connect is never sent again.

## Assistant chat

Every page has a floating button that opens a chat with the coach
("Pourquoi je suis en jaune aujourd'hui ?", "Je m'entraîne ce soir ou
je me repose ?"). Unlike the morning message, it runs on a **local
model** through Ollama: the questions, the answers and every figure
the tools read stay on your network. Nothing is sent to Anthropic or
any other service.

### Configuration

| Variable | Default | What it is |
|---|---|---|
| `ASSISTANT_OLLAMA_URL` | *(empty)* | Ollama's base URL as seen from the web container, e.g. `http://ollama:11434`. Empty disables the chat: the panel says so and `/assistant/chat` answers 503. |
| `ASSISTANT_MODEL` | `gemma4:12b` | Any Ollama model with tool calling. |
| `ASSISTANT_NUM_CTX` | `8192` | Context size sent with every request. **Keep it equal to the `num_ctx` every other app sends to the same Ollama**: a different value makes Ollama reload the model for that context size, evicting it for the other apps (and them for you). |

Every request also sends `think: false`, `stream: true`, the tools and
`temperature: 0.4` (fewer detours and hedges than Ollama's 0.8). The
prompt asks for the answer first, in 1 to 3 sentences, asserted with
its figures, one caveat at most and only for a missing data point.
Only the web container needs these variables.

### How it answers

Same split as the morning message -- code decides, the model writes:

- The model never sees the database. It gets **tools**, each a thin
  wrapper over the functions the pages already use, scoped to the
  logged-in account (the `user_id` comes from the session, never from
  the model), returning compact JSON capped at about 2,500 characters:
  summaries (min/max/average/direction, the code's own verdicts), with
  raw rows only through `donnees_brutes`. A tool error goes back to the
  model as `{"error": ...}`; a `donnees` domain asked for in other words
  ("coeur", "workouts", "sport"...) is routed to the right tool rather
  than refused.
- Read tools: `bilan` (the morning message's own decision-ready brief,
  `coach_payload` + `coach_brief`), `aujourdhui` (status and every
  signal behind it with the thresholds, tonight's session, illness
  signs, budget), `sommeil`, `tendances` (weight, resting HR, HRV,
  steps, calories, protein, sleep score), `seances`, `entrainements`
  (what the watch recorded: time, type, duration, active calories,
  average/max heart rate, time per zone from the 220-age max, effort
  felt; with `jour`, one workout with its heart rate per 5 minutes and
  the session planned), `coeur` (resting HR and its baseline, HRV,
  heart rate over the day, at night, during recent workouts, the zone
  limits), `donnees_brutes` (any of the account's tables, newest rows
  first, at most 50, linking columns dropped; `users`, `passkeys`,
  `settings` and `body_photos` are not among them), `programme`
  (levels and the progression rules), `repas` (with protein ideas
  sized by `aids.food_help`), `progres` (plateau, recalibration), and
  `donnees` for the rest: body, activities, training load, muscle
  recovery, health, movement, past messages, achievements, weather,
  settings, sync freshness, calendar.
- Write tools, only the edits the dashboard already offers, through the
  very same functions: `noter_nuit` (how the night felt), `regler_niveau`
  (tonight's level, calendar included), `declarer_malade`,
  `declarer_seance` ("J'ai fait : ..."), `regler_objectif` (a few
  numeric goals, range-checked, the fixed daily calorie target among
  them), `regler_parametre` (kettlebell weight -- a heavier one lowers
  the loaded levels like the Settings form, and its undo restores them
  --, max session length, kettlebell circuits, morning message style,
  the morning sleep question, the evening MyFitnessPal reminder, the
  desk break, the weather city; never addresses, topics, calendar or
  Drive names), `regler_planning` (one day of the week plan: session or
  rest, start, length; today changed = the Home "Replanifier" banner)
  and `seance_du_jour` (send the planned session anyway / back to the
  coach's call, not done / done without the watch / tomorrow, heavier /
  longer after "too easy": the very functions behind those buttons).
  The prompt forbids saying a setting changed without the tool's ok. Each shows an action chip with
  **Annuler**, which puts the previous value back. Nothing is ever
  deleted, and nothing changes unless asked.
- Body photos, passwords, tokens, the ntfy topic and the Drive remote
  are never reachable from the chat, and the Google Calendar itself is
  not read (the week plan is).
- At most 5 model calls per question, the last one without tools so it
  has to answer. History is trimmed to the context (about 4 characters
  per token, oldest first); a single question too long for it gets 413.
- One answer at a time per account, 180 s deadline, an error in the
  user's language past it. The GPU is shared and serial: a chat may wait
  behind another app's job, and a cold model load takes about 10 s --
  the panel says "busy" after 8 s with no word. The stop button closes
  the request, which closes the Ollama call.
- The conversation lives in the browser only (localStorage, per
  account, cleared on logout) and is sent back with each question.

Protocol: `POST /assistant/chat` with `{"messages": [{"role", "content"}...]}`
answers NDJSON, one event per line: `status`, `tool` (a tool is
running), `card` (a source consulted), `action` (a write, with its
`undo`), `delta` (answer text), `error`, `done`. `POST /assistant/undo`
replays an action's `undo`.

### Reaching a shared Ollama in another compose project

If Ollama runs in another compose project on the same host, join its
Docker network from the web service **and the worker** (the worker
writes the morning message, the web service answers the chat). Do not edit `docker-compose.yml`
for this -- an `external` network that does not exist breaks
`docker compose up` for everyone else. Use an override file next to it,
which compose merges automatically:

```yaml
# docker-compose.override.yml
services:
  smart_coach-web:
    networks: [default, ollama_shared]
  smart_coach-worker:
    networks: [default, ollama_shared]
networks:
  ollama_shared:
    external: true   # created by the stack that runs Ollama
```

```bash
# .env
ASSISTANT_OLLAMA_URL=http://ollama:11434   # the Ollama container's name on that network
```

Check it from the web container:
`docker compose exec smart_coach-web python -c "import httpx; print(httpx.get('http://ollama:11434/api/tags').status_code)"`.
Ollama on the host itself instead: `http://host.docker.internal:11434`
with `extra_hosts: ["host.docker.internal:host-gateway"]` in the same
override.

### Holidays and trips

Programme, "Vacances & déplacements" (`life_modes.add_travel`). *Repos
complet* (`rest_only`): `missed_sessions.day_template` gives no session on
those days, so nothing is planned, asked in the evening or counted as
missed; the week's calendar event says it is a holiday and the coming
workouts leave the watch. *Rester actif*: sessions without equipment, a
walk outside for the treadmill (`outdoor`), and no level goes up there nor
on the first session back. Adding or removing a period redoes today and
the watch in the background.

### The morning message on Ollama

Settings, "Qui écrit le message du matin": **Automatique** (the default)
uses Ollama as soon as `ASSISTANT_OLLAMA_URL` is set, else `LLM_PROVIDER`;
**Ollama** or **Claude** force one. The page says who wrote each message.

- The local model gets the brief plus the dossier (`coach_dossier.py`: the
  last ten days, weight against food, sessions, links in the data, what the
  answers taught, the last messages), and may call the chat's read-only
  tools first, five at most (`local_coach.py`). Medicines and body photos
  are never given: the message goes out as a notification.
- Every number it writes must exist in what it was given. It gets one
  chance to correct itself, then the wrong sentences are cut; too little
  left, or no Ollama, and the plain message built without a model goes out,
  saying so. Claude is only a plan B if `LLM_FALLBACKS` names it.
- `COACH_OLLAMA_MODEL` picks another model than the chat's. Do not set
  `LLM_PROVIDER=ollama`: that variable also drives the photo analyses,
  which need Claude.

The worker must reach Ollama too. `bash scripts/mise_en_place.sh`, on the
server, does it all and can be run again: a copy of the database, `git
pull`, the build, then it finds the Docker network that leads to Ollama,
keeps it in `docker-compose.ollama.yml` (loaded through `COMPOSE_FILE` in
`.env`; an existing override file is not touched) and shows a trial
message. To try a message alone, neither stored nor sent: `docker compose
exec smart_coach-worker python run_coach.py --essai [account]`. To check
the link by hand:
`docker compose exec smart_coach-worker python -c "import local_coach; print(local_coach.reachable())"`.

## Adding a user

Every account gets its own data, settings, weekly plan, calendar
and notifications — the deployment is shared, nothing else is.

The **first account ever created is the admin** (whether via the web
form or the CLI). After that, new people sign up themselves at
`/signup`; their account stays pending — no login, no pipeline —
until the admin approves it from Settings > "Comptes en attente".

Once logged in, anyone can add **passkeys** (fingerprint/face/security
key, Settings > Passkeys) and sign in without a password from the
login page. Passkeys need HTTPS (or localhost) — the public profile
below provides exactly that.

The CLI alternative still works (creates pre-approved accounts), and the
per-account credentials are exactly the same three commands as the first
setup:

```bash
# 1. Create the account
docker compose run --rm -it smart_coach-worker python manage_users.py alice

# 2. Their own Health Connect export
docker compose run --rm -it smart_coach-worker rclone config   # new remote
# then set rclone_remote for that user (Settings page)

# 3. Their calendar
docker compose run --rm -it -p 8765:8765 \
    smart_coach-worker python setup_calendar.py alice

# 4. Their Garmin account
docker compose run --rm -it smart_coach-worker python setup_garmin.py alice
```

Then the user logs in and fills in Settings: goals and macro ratios,
Google Calendar name, ntfy topic, and the weekly plan (per-weekday
session type, title, start time, duration — "libre" days sit outside
the leveling system but still drive the calendar event).

## Exposing it on the internet

The dashboard stays self-hosted; the login (per-user accounts,
PBKDF2 passwords, rate-limited form) is the only gate — so the
transport has to be HTTPS. The compose file ships an optional Caddy
front that handles certificates automatically:

```bash
# .env: set these four
#   DOMAIN=sport.example.com     # DNS A/AAAA record -> your host
#   SESSION_SECRET=<python3 -c "import secrets; print(secrets.token_hex(32))">
#   COOKIE_SECURE=1              # session cookie never sent over HTTP
#   WEB_BIND=127.0.0.1:8080      # app port no longer reachable directly

docker compose --profile public up -d --build
```

Forward ports 80 + 443 to the host (and nothing else). Caddy
obtains/renews the Let's Encrypt certificate and proxies to the app;
failed logins are throttled per client IP (5 tries / 15 min).

## Testing

```bash
docker compose run --rm smart_coach-worker python tests/run_all.py
```

Every module's plain-assert self-check, no framework.
`tests/selfcheck_assistant.py` covers the chat end to end without a
model: every tool on a seeded account, the scoping between two
accounts, the writes and their undo, the tool loop against a fake
Ollama, and the web endpoints.

## Troubleshooting

Start here:

```bash
docker compose run --rm smart_coach-worker python doctor.py
```

Every failure this project has actually suffered was silent — a module
missing from the image, a full disk, an ingestion stopped for days,
expired tokens. Nothing crashed, nothing restarted, the dashboard kept
serving yesterday's numbers. `doctor.py` asks the questions nobody
thinks to ask until something is already wrong, and names the command
that fixes each one.

- A "Coach failed: ..." ntfy notification means the ingest/coach
  pipeline itself failed and sent you the error; a silent morning
  means cron/rclone trouble, not a swallowed exception.
- A "(Calendrier non mis a jour: ...)" note appended to an otherwise
  normal message means only the Calendar step failed — rerun
  `setup_calendar.py` for that account. It tests the existing token
  first: one Google refuses is kept as `.bak` and replaced; a working
  one is left alone unless you pass `--replace`.
- `setup_calendar.py` prints a URL and then seems to hang: that is it
  waiting for the approval. If the browser says the page cannot be
  reached after you approve, the redirect never got back — open the SSH
  session with `-L 8765:localhost:8765` and try again, or rerun with
  `--manual` if nothing can reach `localhost:8765` on the server at all
  (e.g. you only reach it through a jump host).
- Google refuses the approval with "app is blocked" or "not verified":
  the consent screen is in Testing mode and your address is not in
  **Test users**.
- `ModuleNotFoundError` or "can't open file" in the worker's logs means
  the image is older than the code: `docker compose up -d --build`.
- `rclone` fails with `Error 403: Google Drive API has not been used in
  project N` (or `SERVICE_DISABLED`): the OAuth client rclone is using
  belongs to a Cloud project without the Drive API turned on — usually
  because the step 3 Calendar client got reused here. Enable it at
  `console.developers.google.com/apis/api/drive.googleapis.com/overview?project=N`
  and wait a couple of minutes. `doctor.py` reports this one by name.
- `rclone` fails with `directory not found` and a notice that the remote
  "refers to a local folder": the remote is missing its colon. It must
  be `gdrive:HealthConnectExports`, not `gdrive` — in `.env`
  (`RCLONE_REMOTE`) *and* in Settings > "Remote rclone", which are read
  independently.
- `setup_garmin.py` fails with `429` from `mobile+cffi`/`mobile+requests`
  then a `widget+cffi` error: the first two are Garmin's IP rate limit
  (wait it out, don't keep retrying — that extends the block) and the
  third is Garmin's now-mandatory email MFA, which `garminconnect`'s
  bundled login can't complete. `get_client` (`ingest/garmin_api.py`)
  hands the interactive login to `garmin-auth` instead, which prompts
  for the emailed code correctly — this needs `docker compose build`
  to pick up if the image predates it.
- `nutrition_today` / Progress page empty: nutrition logging is new
  and sparse by design — Progress degrades to "pas assez de donnees"
  rather than a misleading chart until enough history accumulates.
- Settings page's ingestion status table shows the last row count
  per table — a stale timestamp there means rclone/cron is the thing
  to check, not the dashboard.

## NutriTrace (repas en temps réel)

Le service `nutritrace` (`ghcr.io/traceapps/nutritrace:latest`) démarre
en parallèle de Smart Coach via `docker compose up -d` (port `3001` par
défaut) et remplace l'attente de l'export quotidien MyFitnessPal →
Health Connect → Drive :

> **Sécurité.** Au premier lancement, le premier venu sur le réseau crée le
> compte admin de NutriTrace : le créer tout de suite (étape 1). Ne jamais
> désactiver la gestion des utilisateurs (*Settings → User Management*) :
> NutriTrace tournerait alors sans aucune connexion. Pour l'utiliser
> dehors, passer par un tunnel ou un reverse proxy HTTPS (jamais le port
> 3001 ouvert tel quel), et seulement **après** avoir créé le compte admin.

1. **Créer son compte sur NutriTrace (`http://<serveur>:3001`)** : ouvrir
   l'interface web (ou l'APK Android officiel `TraceApps/nutritrace`),
   créer le compte admin (le premier compte créé), puis un compte par autre
   membre du foyer qui utilise Smart Coach, **passé admin le temps des
   étapes 2 et 3** : NutriTrace réserve la création des tokens API et des
   webhooks aux admins, et chacun ne pousse que ses propres repas. Les
   remettre ensuite en simple utilisateur : token et webhook continuent de
   marcher. L'APK Android officiel refuse `http://` : il lui faut une
   adresse HTTPS (tunnel Cloudflare, reverse proxy). En option,
   importer votre historique MyFitnessPal
   dans *Settings → Import*.
2. **Générer un token API** (chaque personne, connectée à son propre
   compte des deux côtés) : dans NutriTrace, *Settings → API Tokens*,
   créer un token avec le scope `mcp:read` (plus `mcp:write` et
   `read:foods` pour l'envoi des photos de repas, voir plus bas), puis le coller dans Smart
   Coach (*Réglages → Sources & Sécurité → NutriTrace*) en laissant l'URL à
   `http://nutritrace:3001` sur le même Docker Compose. Cliquer **Enregistrer** :
   le secret du webhook n'apparaît qu'ensuite.
3. **Brancher le webhook temps réel** : dans NutriTrace (*Settings →
   Webhooks*, même compte), créer un webhook avec l'URL interne et le
   secret générés dans Smart Coach (*Réglages → Sources & Sécurité*), en
   cochant `meal.logged`, `water.logged`, `body_stat.logged` et
   `goal.achieved`, puis cliquer sur **Tester & synchroniser**.

Les repas, l'eau et les mesures ajoutés arrivent alors instantanément
(signés HMAC-SHA256) dans Smart Coach. NutriTrace n'envoie rien quand un
aliment est modifié ou supprimé : la journée est donc relue à l'ouverture
de l'accueil ou de Repas (au plus toutes les 30 s) et toutes les 5 min
(`run_nutritrace.py`), et `run_ingest.py` resynchronise les
3 derniers jours en filet de sécurité (sans aucun double comptage avec
Health Connect ni les photos de repas `smartcoach-meal-`).

**Envoyer une photo de repas dans NutriTrace.** NutriTrace n'enregistre une
ligne du journal qu'à partir d'un aliment du catalogue, et son API n'en
crée pas (l'outil MCP `create_food` exige le droit « destroy », qui permet
aussi d'effacer le journal). On crée donc une fois trois aliments dont le
nom contient `photo Smart Coach` : *Protéines (photo Smart Coach)* (100 g =
100 g de protéines, 400 kcal), *Glucides (photo Smart Coach)* (100 g =
100 g de glucides, 400 kcal), *Lipides (photo Smart Coach)* (100 g = 100 g
de lipides, 900 kcal). Smart Coach les retrouve par ce nom
(`GET /api/v1/foods`, droit `read:foods`) et reconnaît chacun à sa macro
principale. Sur une estimation, **Envoyer à NutriTrace**
(`nutritrace_api.push_estimate`) fait un `POST /api/v1/diary/:date/food`
par macro (portion = grammes de la macro, repas = créneau de la photo,
le plat en note). Il faut `PUBLIC_API_WRITE_ENABLED=1` côté NutriTrace
(dans `docker-compose.yml`) et un jeton avec `mcp:write`. Les calories de
NutriTrace sont alors 4/4/9 kcal par gramme : elles peuvent s'écarter un
peu de l'estimation (alcool, fibres). Dès qu'une ligne est passée, la
ligne `smartcoach-meal-` quitte la journée (la copie NutriTrace compte,
une fois) ; un envoi coupé en route ne renvoie que le reste. Smart Coach
ne peut pas supprimer dans NutriTrace : on retire le repas là-bas.

