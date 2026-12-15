# Biological age: weekly inputs

The model's 12 features are stored **once per user per week**, every value on the
same scale: **the average per day over that week**. Fetch them from the table
`bioage_weekly_input` or from the action `biological_age.inputs`.

## Scale rules (why every column is comparable)

| Raw data | Step 1: to one value per day | Step 2: to one value per week |
|---|---|---|
| Heart rate, HRV, resting heart rate (many readings a day) | Averaged per day when the app syncs (`health.sync`) | Mean of the daily values |
| Sleep (one or more sessions a night) | Total hours slept that night | Mean of the daily values |
| Workouts (several a day) | Calories of the day's workouts added up | Mean of days that have a workout |
| Recovery / strain | Calculated per day from the day's data (same as the dashboard) | Mean of the daily scores |
| Height, weight, age, gender, fitness level | Not averaged: the value as at the end of the week | the same |
| Activity type | Not averaged | The workout type with the most minutes that week |

Days with no value are **left out of the average** (they are not counted as 0).
`days_with_data` says how many days stand behind each average, so a week where HRV
is the mean of 1 day can be told apart from one with 7.

A week is **Monday to Sunday**. The running week stops at today
(`week_end` = today, `days_in_window` < 7), and is recalculated whenever new data
arrives. A finished week still gets recalculated for the following week, in case
late data lands in it.

## Table `bioage_weekly_input` (migration 018)

Primary key `(user_id, week_start)`.

| Column | Model feature | Unit / values | How it is filled |
|---|---|---|---|
| `week_start`, `week_end` | | dates | Monday; Sunday, or today for the running week |
| `days_in_window` | | 1 to 7 | Days of the week that have happened |
| `age` | `age` | whole years | Date of birth at `week_end`; NULL if no date of birth |
| `gender` | `gender` | `Male` / `Female` | Profile `sex`; NULL for any other value |
| `height_cm` | `height_cm` | cm | Profile |
| `weight_kg` | `weight_kg` | kg | Latest `weight` metric on or before `week_end`, else profile |
| `hrv` | `hrv` | ms | Mean of daily HRV |
| `resting_heart_rate` | `resting_heart_rate` | bpm | Mean of daily resting heart rate |
| `calories_burned` | `calories_burned` | kcal per day | Mean over days with a logged workout of that day's workout calories |
| `activity_type` | `activity_type` | the model's categories (below) | Main workout type of the week, mapped; NULL if none or not mappable |
| `activity_type_raw` | | text | The unmapped name the app or device used (for example `Basketball`) |
| `fitness_level` | `fitness_level` | `Beginner` `Intermediate` `Advanced` `Elite` | Profile; NULL until the user sets it |
| `recovery_score` | `recovery_score` | 0 to 100 | Mean of the daily scores |
| `day_strain` | `day_strain` | 0 to 21 | Mean of the daily scores |
| `sleep_hours` | `sleep_hours` | hours | Mean of nightly hours |
| `days_with_data` | | JSON, e.g. `{"hrv": 3, "sleep_hours": 7}` | Days behind each average |

`activity_type` categories the model knows: CrossFit, Cycling, HIIT, Lying,
Rest Day, Running, Running 3/5/7 METs, Self Pace walk, Sitting, Swimming,
Walking, Weight Training, Yoga. The backend maps workout names onto CrossFit,
HIIT, Weight Training, Cycling, Swimming, Yoga, Running and Walking; anything else
(Basketball, ...) is NULL here with the original name in `activity_type_raw`. A
NULL is a missing value for the model, not a guess.

NULL means "the backend has no data": the model's missing-value mask should treat
it as absent.

## How to fetch

SQL, newest week first:

```sql
SELECT * FROM bioage_weekly_input
WHERE user_id = :uid ORDER BY week_start DESC LIMIT 8;
```

All users for one finished week:

```sql
SELECT * FROM bioage_weekly_input WHERE week_start = '2026-12-07';
```

API (authenticated as that user; `weeks` 1 to 52, default 8, but only the kept weeks exist; also refreshes the
running week first):

```json
{ "action": "biological_age.inputs", "weeks": 4 }
```

```json
{ "action": "biological_age.inputs", "weeks": [{
  "week_start": "2026-12-07", "week_end": "2026-12-13", "days_in_window": 7,
  "age": 35, "gender": "Male", "height_cm": 180.0, "weight_kg": 78.0,
  "hrv": 46.0, "resting_heart_rate": 62.0, "calories_burned": 300.0,
  "activity_type": "Running", "activity_type_raw": "Running",
  "fitness_level": "Intermediate", "recovery_score": 71.4, "day_strain": 6.2,
  "sleep_hours": 7.5,
  "days_with_data": { "hrv": 7, "resting_heart_rate": 2, "calories_burned": 2,
                      "recovery_score": 7, "day_strain": 7, "sleep_hours": 7 } }] }
```

`biological_age_calculator` itself now fills any feature the app does not send
from the 7 days ending today, calculated the same way as these rows, and lists
what it filled in `filled_from_account`.

## When rows are written, updated and deleted

- **Kept:** the last **4 weeks** per user (the running week plus the 3 before it;
  `WEEKS_KEPT` in `packages/biological_age/weekly_inputs.py`). A week older than
  that is **deleted**.
- **Updated:** after every `sync`, `health.sync` and `sleep.sync` the background
  job recalculates this week and last week, and deletes the weeks that aged out.
- **Every week:** a cron job runs `scripts/weekly_bioage_refresh.py` early on
  Monday. It recalculates this week and last week for **all users** (also those who
  did not sync), so last week is closed off at its final values, and prunes old rows.
  cPanel cron, Monday 00:30:
  `30 0 * * 1 cd /home/movenetics/public_html/fitness.moveneticsdigital.com && /home/movenetics/virtualenv/public_html/fitness.moveneticsdigital.com/3.12/bin/python scripts/weekly_bioage_refresh.py`
- **No data, no row:** a week in which nothing was measured (no sleep, HRV,
  resting heart rate, workout calories, recovery or strain) has no row.
- **Existing data:** `python scripts/backfill_bioage_weekly.py` fills the kept weeks
  for all users (`--weeks N`, `--user <id>`). Safe to repeat.
- Deleting an account deletes its rows.

Read the table as "the latest 4 weeks"; for the model, `week_start` of the newest
row is the current input. Copy rows elsewhere if older history is needed.

## What the backend cannot fill yet

- `hrv`, `resting_heart_rate`: only when Health Connect provides them and the app
  sends them through `health.sync`.
- `fitness_level`: the app must send `profile.fitness_level` in `sync`.
- `age`: needs `profile.date_of_birth`.
- `calories_burned` is workout calories only, not total daily energy.
