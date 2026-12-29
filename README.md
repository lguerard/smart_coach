# Smart Coach

Your own AI coach for training, food, sleep and your real schedule —
running on your own machine, built on the health data your phone
already collects. Not just a workout tracker: it fits around your
actual day.

Every morning it sends you one short message: how recovered your body
is, exactly what tonight's workout should look like, and what to eat
today. No subscription, no cloud service holding your health data —
just you, your numbers, and a plan.

## What it does

- **Reads your real data.** Workouts and sleep come straight from
  your Garmin account; steps, heart rate, weight, body fat and
  nutrition flow in from Android's Health Connect — whatever your
  watch and apps already record.
- **Judges your readiness.** Each day gets a green, yellow or red
  status from your sleep, resting heart rate, HRV and training
  readiness, and recent training load. Three red days in a row force
  an easier week — the coach protects you from yourself.
- **Adapts your workout.** Each session type (treadmill, lower body,
  upper body, calisthenics) has its own level that rises with the
  sessions you actually complete, and a rough morning makes tonight
  lighter without costing you that level — and the numbers get pushed straight to your watch as a workout.
- **Talks like a coach.** Claude turns the numbers into a short,
  personal morning message, pushed to your phone and written into
  tonight's calendar event.
- **Fits your real day.** If tonight's usual slot conflicts with
  something already on your calendar, it moves the session instead
  of ignoring your life. A quick check mid-afternoon and again in
  the evening nudges you only when you're actually falling behind on
  hydration, steps or sleep — silent the rest of the time.
- **Answers your questions.** A chat on every page lets you ask the
  coach why today is yellow, how you slept this week or whether to
  train tonight, and helps you decide from your own numbers. It runs
  on a local model on your server, so those questions and your health
  data never leave it.
- **Shows the big picture.** A dashboard you can pin to your home
  screen tracks progress, trends, sessions and achievements — and
  lets you tweak tonight's plan with one tap.

## How it works

1. Overnight, your phone backs up its Health Connect data to Google
   Drive — automatically, like it already does.
2. Early morning, Smart Coach asks Garmin for your latest workouts
   and sleep, pulls the Drive backup for the rest, and updates its
   local database.
3. It scores your recovery, picks tonight's training level, and
   computes the day's calorie and macro budget.
4. Claude phrases it all as one coaching message — delivered by
   push notification, calendar event and dashboard before you're
   out of bed.

Everything runs self-hosted in two small Docker containers. Several
people can share one deployment, each with their own data, plan,
calendar and notifications.

## Get started

Setup, architecture and operations live in the
[technical guide](docs/TECHNICAL.md).

## License

[MIT](LICENSE). The two data files in `library/` come from
third-party MIT-licensed projects: see [library/NOTICE.md](library/NOTICE.md).
