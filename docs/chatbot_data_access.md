# Chatbot database access — current state and proposed additions

**Purpose of this document:** a complete, verified list of exactly which database tables and columns the AI chatbot can currently **read** and **write**, cross-checked directly against the SQL migration files (`packages/storage/migrations/*.sql`, 17 files) and the chatbot's own code (`packages/tools/health_tools.py`, `packages/orchestrator/nodes.py`, `packages/jobs/handlers.py`, `packages/chains/*`). A second section proposes additional parameters that exist in the database today but the chatbot cannot yet read or write, for sign-off before any of them are enabled.

This document is about the **conversational chatbot** specifically — not the mobile app's own screens (which already read/write most of this data directly via their own REST actions, e.g. manual weight entry, meal logging, workout logging). The question this answers is narrower: *what can the chatbot itself see or change, when a user is talking to it.*

---

## How to read this document

- **Read access** means: the chatbot can retrieve this value and use it to answer a question (automatically, as part of every message's context, or on demand via a named tool).
- **Write access** is split into two kinds, because they behave very differently:
  - **Staged + confirmed** — the chatbot proposes a value, shows it to the user, and only writes it to the database after the user explicitly says yes in their own next message. (`save_lab_biomarkers`, `save_lifestyle_factor`, `save_vitals` → `confirm_pending_write`.)
  - **Automatic (no confirmation)** — a background job reads the last few chat messages and writes certain fields directly, with no confirmation step, if the user's account has granted the relevant consent. This happens quietly, after the chatbot has already answered.
- Every data access the chatbot performs is scoped to the one user in that conversation — there is no path by which it can read or write another user's row.

---

## Part 1 — What the chatbot currently has READ access to

### 1.1 Automatically included in every personal question (no tool call needed)

Assembled once per message by `context_build()` and summarised into the prompt. Gated by the user's consent settings (`consent_scope` table) — if a scope isn't granted, that section is withheld and the chatbot says so rather than guessing.

| Table | Columns | Notes |
|---|---|---|
| `user_profile` | `display_name`, `date_of_birth`, `sex`, `height_cm`, `weight_kg`, `goals`, `preferences`, `pregnancy_status` | `date_of_birth` itself is never shown to the model — only an exact age in years, computed from it. `age_band` is used only as a fallback when `date_of_birth` is not on file. |
| `health_metric` | `value`, `unit`, `metric` (latest reading per metric, up to 8 shown in the summary) | Covers whichever of the known metrics (see 1.2) the user has recent values for. |
| `medical_report` | `conditions`, `allergies` | Read live (not from a precomputed snapshot) specifically so a brand-new allergy mentioned seconds ago is never missed — this is a deliberate safety exception, gated only on PROFILE consent even if LABS consent is not granted. |
| *(derived, computed, not a raw column)* | trends summary | A short text summary of recent directional trends (e.g. "sleep improving"), computed from the above. |

### 1.2 Available on demand, via a named tool call

The chatbot calls these only when a question needs the detail; all are scoped to the signed-in user.

| Tool | Table(s) read | Columns / scope |
|---|---|---|
| `get_metrics_for_date` | `health_metric` | Every metric for one date: `recovery`, `strain`, `sleep`, `sleep_hours`, `rhr`, `hrv`, `weight`, `steps`, `spo2`, `respiratory_rate`, `body_fat`, `vo2max` (plus derived `heart_rate`, computed from `health_sample`) |
| `summarise_metric` | `health_metric`, `health_sample` | Mean/min/max/change for one of the metrics above over a window |
| `get_trend` | `health_metric`, `health_sample` | Daily series for one metric over recent days |
| `compare_periods` | `health_metric`, `health_sample` | One metric, two equal windows compared |
| `list_activities` | `activity_session` | `activity_type`, `started_at`, `duration_min`, `load_score`; plus `weekly_volume_by_type` |
| `get_nutrition_day` | `nutrition_day` | `calories`, `protein_g`, `carbs_g`, `fat_g`, `fiber_g`, `sugar_g`, `sodium_mg`, `water_ml`, `diet_quality`, for one date |
| `get_latest_labs` | `medical_report` | `bmi`, `systolic`/`diastolic` (as blood pressure), `hba1c`, `lipids`, `conditions`, `allergies`, `flags`, plus all 9 PhenoAge biomarkers: `albumin_g_per_l`, `creatinine_umol_per_l`, `glucose_mmol_per_l`, `crp_mg_per_dl`, `lymphocyte_percent`, `mcv_fl`, `rdw_percent`, `alp_u_per_l`, `wbc_k_per_ul` |
| `recall_memory` | `user_memory` | `kind` + `value` for every active structured memory (goals, dietary restrictions, injuries, preferences, etc.) |
| *(uploaded document)* | `blob_object` | `extracted_text` — only for the specific attachment the user just uploaded in that message, never another user's or another upload's |
| *(automatic, every turn)* | `conversation_turn` | The session's own recent messages (role + content, last 6), so the chatbot has short-term memory of the conversation |
| *(automatic, every turn)* | `conversation_summary` | The session's rolling long-term summary |

### 1.3 Explicitly NOT read by the chatbot today

- `medical_report.labs`, `medical_report.medications` are stored and writable (see 2.1) but are **not** included in `get_latest_labs`'s response or the automatic context summary — only `conditions`/`allergies` are surfaced that way.
- `user_lifestyle_factor` (smoking / alcohol / nutrition-score) can be **written** by the chatbot (section 2.1) but there is **no tool to read it back** — the chatbot cannot currently answer "what smoking status do I have on file?".
- Sleep Intelligence data (`daily_sleep_summary`, `sleep_session`, `user_sleep_settings`), raw `habit_logs`, and most of `health_sample` (only `heart_rate` is read, via `health_metric`'s derived path) are not reachable by any tool.
- `reminder` is not reachable at all.
- `bioage_weekly_input` — the backend's own stored biological-age data (the 12 model inputs as weekly averages, and each week's own computed `calculated_bio_age` result) — has no chatbot tool at all today. A user asking "what was my biological age last week?" in chat currently gets no real answer, even though the number is already sitting in the database from the last time the app called `biological_age_calculator` for that week.

---

## Part 2 — What the chatbot currently has WRITE access to

All writes are scoped to the signed-in user and gated by that user's consent settings.

### 2.1 Staged, then written only after the user explicitly confirms

| Tool → confirms via `confirm_pending_write` | Table written | Columns |
|---|---|---|
| `save_lab_biomarkers` | `medical_report` | The 9 PhenoAge biomarker columns: `albumin_g_per_l`, `creatinine_umol_per_l`, `glucose_mmol_per_l`, `crp_mg_per_dl`, `lymphocyte_percent`, `mcv_fl`, `rdw_percent`, `alp_u_per_l`, `wbc_k_per_ul` |
| `save_vitals` | `medical_report` | `bmi`, `systolic`, `diastolic`, `hba1c`, `lipids` (free-form sub-values, e.g. LDL/HDL/triglycerides), `labs` (any other named lab value, free-form) |
| `save_lifestyle_factor` | `user_lifestyle_factor` | One row per factor (`smoking`, `alcohol`, `nutrition`), free-form JSON `payload` matching that factor's known fields |

Nothing above is ever written on the same turn it is proposed — the user must confirm in their own next message.

### 2.2 Written automatically, no confirmation step (background job, after the turn is already answered)

Triggered only when a message looks like it states something concrete and personal (a cheap keyword check, not every message), and only for the consent scopes the user has actually granted.

| Table | Columns | Consent required | Notes |
|---|---|---|---|
| `health_metric` | `value`, `unit` for one of: `recovery`, `strain`, `sleep`, `sleep_hours`, `rhr`, `hrv`, `weight`, `steps`, `spo2`, `respiratory_rate`, `body_fat`, `vo2max` | VITALS | Only values the extraction model is reasonably confident about are written; low-confidence ones are dropped. |
| `medical_report` | `allergies`, `conditions`, `medications` | PROFILE | **Additive only** — chat can add a newly-mentioned allergy/condition/medication, but can never remove one this way, by design (removing a safety-relevant allergy is left to the user doing it deliberately in the app). |
| `user_profile` | `pregnancy_status` | PROFILE | Only written when a pregnancy status is actually mentioned. |
| `user_memory` | `kind`, `value`, `confidence` | PROFILE | Structured long-term facts: `goal`, `dietary_restriction`, `disliked_exercise`, `preferred_exercise`, `constraint`, `injury`, `schedule`, `equipment`, `motivation`. User-visible and user-deletable (via `recall_memory` / a "forget" action). |

### 2.3 Written by the chatbot's own infrastructure (not user health data, but still a write)

| Table | What |
|---|---|
| `conversation_turn` | Every message, both the user's and the assistant's, logged for history/support/audit |
| `conversation_summary` | The rolling long-term summary of the conversation |
| `pending_write` | The staging rows for section 2.1, consumed once confirmed or expiring unused after a short window |

### 2.4 Explicitly NOT written by the chatbot today

- `user_profile.display_name`, `sex`, `height_cm`, `weight_kg`, `date_of_birth`, `age_band`, `goals`, `preferences` — a user mentioning their height or weight in chat is **not** saved to these profile columns at all today (a mentioned *weight* instead goes to `health_metric`, a separate table — see the note on this discrepancy in Part 3).
- `nutrition_day` — the chatbot cannot log a meal.
- `activity_session` — the chatbot cannot log a workout.
- `reminder` — the chatbot cannot create or change a reminder.
- `daily_sleep_summary`, `sleep_session`, `user_sleep_settings`, `habit_logs` — no sleep data can be written via chat.

---

## Part 3 — Proposed additions, for your sign-off

These are parameters that exist in the database today, are already fully built and used by the app's own screens, but the chatbot cannot yet read or write. Each is something a user has already asked the chatbot about in testing. Nothing below is implemented yet — this list is only to get your approval on which ones should be enabled, and whether as read-only, write-with-confirmation (matching section 2.1's pattern), or automatic (matching section 2.2's pattern).

| # | Table(s) | Parameter(s) | Proposed access | Why |
|---|---|---|---|---|
| 1 | `daily_sleep_summary`, `sleep_session`, `user_sleep_settings` | Sleep duration, efficiency, stages (deep/REM/light/awake), sleep score, sleep debt/bank, bed/wake time, sleep goal | **Read-only** | Users already ask the chatbot sleep questions; it currently can only see the single generic `sleep`/`sleep_hours` number, not the detailed breakdown the app's own Sleep screen shows. |
| 2 | `health_sample` | Raw steps / resting-heart-rate / HRV samples (not just the daily `heart_rate` average already read) | **Read-only** | Lets the chatbot answer finer-grained questions ("what was my HRV this morning specifically") instead of only daily averages. |
| 3 | `user_lifestyle_factor` | Current smoking / alcohol / nutrition-score values | **Read-only** | The chatbot can already *write* these (staged) but cannot read them back — it cannot currently answer "what do you have on file for my smoking status?" |
| 4 | `user_profile` | `display_name`, `sex`, `height_cm`, `weight_kg`, `date_of_birth` | **Write, staged + confirmed** (same pattern as section 2.1) | Today, saying "my height is 180cm" in chat is not saved to the profile at all. A mentioned *weight* currently goes to `health_metric` (a daily log) rather than the profile's own `weight_kg` field — worth deciding whether chat should update the profile field directly, the daily log, or both. |
| 5 | `user_profile` | `goals`, `preferences` (the profile's own JSON fields) | **Write, staged + confirmed** | The chatbot already writes a separate `goal`/`preference` memory via `user_memory`, but never updates these profile fields directly, so the two can disagree. Worth deciding whether to keep both, or make `user_memory` the single source of truth. |
| 6 | `nutrition_day` | Logging a meal/food the user describes in chat (calories, protein, carbs, fat, etc.) | **Write, staged + confirmed** | Users may describe what they ate in chat expecting it to count toward their nutrition log, the same way the app's own meal-logging does. |
| 7 | `activity_session` | Logging a workout the user describes in chat (type, duration, date) | **Write, staged + confirmed** | Same reasoning as #6, for workouts. |
| 8 | `medical_report.labs`, `medical_report.medications` | Reading these back (already writable, not currently read) | **Read-only** | Closes a gap: the chatbot can stage a medication or an "other lab value," but cannot currently answer a question about one it already has on file. |
| 9 | `reminder` | Creating/updating/viewing a reminder (dosage, medication, activity, etc.) | **Read + write, staged + confirmed for writes** | Users may ask the chatbot to "remind me to take my vitamins at 8am" the same way they'd set it in the app. |
| 10 | `bioage_weekly_input` | `calculated_bio_age`, `week_start`, `week_end` (the last 4 stored weeks) | **Read-only** | Lets the chatbot directly answer "what was my biological age last week?" or "what is my biological age this week?" from the result already computed and stored the last time `biological_age_calculator` ran for that week — no new calculation, no new model call, just reading a value that already exists. Only ever answers for a week that has actually been calculated at least once (`calculated_bio_age` is `null` until then) — if asked about a week with no stored result yet, the chatbot should say so plainly (and can suggest the user run the calculation from the app) rather than guessing or estimating one. |

**Columns deliberately NOT proposed above, and why:** nothing in `admin_user`, `admin_session`, `auth_session`, `password_reset_otp`, `email_change_otp`, `chat_feedback`, or any billing/credential-adjacent table — these are account-security or admin-only data with no legitimate reason for a chat conversation to read or write them, and are out of scope for this request regardless of consent.

---

## Appendix — scope note on reference/knowledge-base data

Separately from user data, the chatbot's product-scanning and general-knowledge (FAQ) features already read a large, separate set of tables that are **not personal data at all** — a shared ingredient-safety knowledge base (`chemical`, `chemical_synonym`, `chemical_assertion`, `evidence_document`, `hazard_rule`, etc.) and the FAQ library (`faq_item`, `faq_surface`). These are curated reference data, not tied to any individual user, and are out of scope for this sign-off — they are listed here only so it's clear they were considered and intentionally excluded, not missed.
