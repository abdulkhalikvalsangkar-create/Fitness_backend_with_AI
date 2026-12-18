# Chatbot database access — current state and proposed additions

**Purpose of this document:** a complete, verified list of exactly which database tables and columns the AI chatbot can currently **read** and **write**, cross-checked directly against the SQL migration files (`packages/storage/migrations/*.sql`, 17 files) and the chatbot's own code (`packages/tools/health_tools.py`, `packages/orchestrator/nodes.py`, `packages/jobs/handlers.py`, `packages/chains/*`). A second section proposes additional parameters that exist in the database today but the chatbot cannot yet read or write, for sign-off before any of them are enabled.

This document is about the **conversational chatbot** specifically — not the mobile app's own screens (which already read/write most of this data directly via their own REST actions, e.g. manual weight entry, meal logging, workout logging). The question this answers is narrower: *what can the chatbot itself see or change, when a user is talking to it.*

---

## How to read this document

- **Read access** means: the chatbot can retrieve this value and use it to answer a question (automatically, as part of every message's context, or on demand via a named tool).
- **Write access** is split into two kinds, because they behave very differently:
  - **Staged + confirmed** — the chatbot proposes a value, shows it to the user, and only writes it to the database after the user explicitly says yes in their own next message. (`save_lab_biomarkers`, `save_vitals` → `confirm_pending_write`.)
  - **Automatic (no confirmation)** — a background job reads the last few chat messages and writes certain fields directly, with no confirmation step, if the user's account has granted the relevant consent. This happens quietly, after the chatbot has already answered.
- Every data access the chatbot performs is scoped to the one user in that conversation — there is no path by which it can read or write another user's row.

---

## Master table — every parameter, one line each (as of 2026-12-18)

Everything in Parts 1–4 below, collapsed into a single lookup: every table and parameter the chatbot touches at all, and exactly what it can currently do with it. Parts 1–4 keep the detail (which tool, staged vs. automatic, consent required, the reasoning behind each decision) — use this table to find a row fast, then jump to the matching Part for the why.

| Table | Parameter(s) | Current access |
|---|---|---|
| `user_profile` | `display_name` | Read only |
| `user_profile` | `date_of_birth` (shown to the model only as a computed age), `age_band` (fallback when `date_of_birth` is missing) | Read only |
| `user_profile` | `sex` | Read only |
| `user_profile` | `height_cm` | Read only |
| `user_profile` | `weight_kg` | Read only |
| `user_profile` | `goals` | Read only |
| `user_profile` | `preferences` | Read only |
| `user_profile` | `pregnancy_status` | Read only |
| `health_metric` | `recovery`, `strain`, `sleep`, `sleep_hours`, `rhr`, `hrv`, `weight`, `steps`, `spo2`, `respiratory_rate`, `body_fat`, `vo2max` | Read only |
| `medical_report` | `conditions`, `allergies`, `medications` | Read only |
| `medical_report` | `flags` | Read only |
| `medical_report` | `report_date`, `bmi`, `systolic`, `diastolic`, `hba1c`, `lipids`, `labs` | Read + Write (staged, user must confirm) |
| `medical_report` | 9 PhenoAge biomarkers: `albumin_g_per_l`, `creatinine_umol_per_l`, `glucose_mmol_per_l`, `crp_mg_per_dl`, `lymphocyte_percent`, `mcv_fl`, `rdw_percent`, `alp_u_per_l`, `wbc_k_per_ul` | Read + Write (staged, user must confirm) |
| `activity_session` | `activity_type`, `started_at`, `duration_min`, `load_score` | Read only |
| `nutrition_day` | `calories`, `protein_g`, `carbs_g`, `fat_g`, `fiber_g`, `sugar_g`, `sodium_mg`, `water_ml`, `diet_quality` | Read only |
| `daily_sleep_summary` | `time_asleep_mins`, `time_in_bed_mins`, `nap_mins`, `latency_mins`, `deep_mins`, `rem_mins`, `light_mins`, `awake_mins`, `bed_time`, `wake_time`, `synced_score`, `sleep_score`, `sleep_bank_mins`, `sleep_debt_mins`, `sleep_needed_mins`, `strain_score` | Read only |
| `user_sleep_settings` | `sleep_goal_mins`, `avg_sleep_efficiency` | Read only |
| `user_sleep_settings` | `wake_alarm_time` | None (fetched from the DB internally, but not currently shown to the model) |
| `sleep_session` | `start_time`, `end_time`, `stages_json` (raw per-session detail) | None |
| `health_sample` | `steps`, `heart_rate`, `resting_heart_rate`, `hrv` (raw sub-day samples) | Read only |
| `user_lifestyle_factor` | `smoking`, `alcohol`, `nutrition` | Read only |
| `bioage_weekly_input` | `age`, `gender`, `height_cm`, `weight_kg`, `hrv`, `resting_heart_rate`, `calories_burned`, `activity_type`, `activity_type_raw`, `fitness_level`, `recovery_score`, `day_strain`, `sleep_hours`, `calculated_bio_age`, `week_start`, `week_end`, `days_in_window`, `days_with_data` | Read only |
| `user_memory` | `kind`, `value`, `confidence` | Read + Write (write is automatic, no confirmation) |
| `blob_object` | `extracted_text` | Read only (only the attachment just uploaded, that turn) |
| `conversation_turn` | `role`, `content` | Read + Write (infrastructure — both sides of every message) |
| `conversation_summary` | rolling summary text | Read + Write (infrastructure) |
| `pending_write` | `token`, `tool_name`, `payload`, `summary`, `expires_at` | Write only (infrastructure — staging rows for the table above, never shown to the user as data) |
| `reminder` | *(all)* | None |
| `habit_logs` | *(all)* | None |
| `nutrition_day` (as a meal-logging target) | writing a new meal | None |
| `activity_session` (as a workout-logging target) | writing a new workout | None |
| `admin_user`, `admin_session`, `auth_session`, `password_reset_otp`, `email_change_otp`, `chat_feedback`, and any billing/credential table | *(all)* | None — out of scope by design, not personal health data |
| Shared reference data: `chemical`, `chemical_synonym`, `chemical_assertion`, `evidence_document`, `hazard_rule`, `faq_item`, `faq_surface`, etc. | *(all)* | Read only — not personal data at all (see Appendix); not tied to any one user |

---

## Part 1 — What the chatbot currently has READ access to

*(Updated 2026-12-18 to reflect the Part 3/Part 4 decisions below, now implemented.)*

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
| `get_latest_labs` | `medical_report` | `bmi`, `systolic`/`diastolic` (as blood pressure), `hba1c`, `lipids`, `labs` (any other named lab value), `conditions`, `allergies`, `medications`, `flags`, plus all 9 PhenoAge biomarkers: `albumin_g_per_l`, `creatinine_umol_per_l`, `glucose_mmol_per_l`, `crp_mg_per_dl`, `lymphocyte_percent`, `mcv_fl`, `rdw_percent`, `alp_u_per_l`, `wbc_k_per_ul` |
| `get_sleep_data` | `daily_sleep_summary`, `user_sleep_settings` | For one date: time asleep/in bed, nap, latency, stage breakdown (deep/REM/light/awake), bed/wake time, sleep score, sleep bank/debt, plus this user's `sleep_goal_mins` and `avg_sleep_efficiency` (`wake_alarm_time` is fetched internally but not currently returned to the model). `sleep_session` (the raw per-session rows) is not read by this or any other tool. |
| `get_health_samples` | `health_sample` | For one date: per-metric sample count, mean, min, max for `steps`, `heart_rate`, `resting_heart_rate`, or `hrv` — the sub-day detail behind `health_metric`'s single daily figure |
| `get_lifestyle_factors` | `user_lifestyle_factor` | Whatever this user has on file for `smoking`, `alcohol`, `nutrition` — read-only; see Part 2.4 for why this is no longer also a write path |
| `get_biological_age_history` | `bioage_weekly_input` | The last 4 stored weeks (newest first): all 12 model inputs (`age`, `gender`, `height_cm`, `weight_kg`, `hrv`, `resting_heart_rate`, `calories_burned`, `activity_type`, `activity_type_raw`, `fitness_level`, `recovery_score`, `day_strain`, `sleep_hours`) plus `calculated_bio_age`, `week_start`, `week_end`, `days_in_window`, `days_with_data`. Never calculates a new result — only reads what is already stored. |
| `recall_memory` | `user_memory` | `kind` + `value` for every active structured memory (goals, dietary restrictions, injuries, preferences, etc.) |
| *(uploaded document)* | `blob_object` | `extracted_text` — only for the specific attachment the user just uploaded in that message, never another user's or another upload's |
| *(automatic, every turn)* | `conversation_turn` | The session's own recent messages (role + content, last 6), so the chatbot has short-term memory of the conversation |
| *(automatic, every turn)* | `conversation_summary` | The session's rolling long-term summary |

### 1.3 Explicitly NOT read by the chatbot today

- Raw `habit_logs` (the day-by-day habit journal) is not reachable by any tool.
- `reminder` is not reachable at all.

Everything else that used to be listed here (`medical_report.labs`/`medications`, `user_lifestyle_factor`, Sleep Intelligence data, raw `health_sample`, `bioage_weekly_input`) was approved as read-only in Part 3 and is now covered by the tools in 1.2 above.

---

## Part 2 — What the chatbot currently has WRITE access to

*(Updated 2026-12-18 — several items below were removed per the Part 4 decisions.)*

All writes are scoped to the signed-in user and gated by that user's consent settings.

### 2.1 Staged, then written only after the user explicitly confirms

| Tool → confirms via `confirm_pending_write` | Table written | Columns |
|---|---|---|
| `save_lab_biomarkers` | `medical_report` | The 9 PhenoAge biomarker columns: `albumin_g_per_l`, `creatinine_umol_per_l`, `glucose_mmol_per_l`, `crp_mg_per_dl`, `lymphocyte_percent`, `mcv_fl`, `rdw_percent`, `alp_u_per_l`, `wbc_k_per_ul` |
| `save_vitals` | `medical_report` | `bmi`, `systolic`, `diastolic`, `hba1c`, `lipids` (free-form sub-values, e.g. LDL/HDL/triglycerides), `labs` (any other named lab value, free-form) |

`save_lifestyle_factor` (→ `user_lifestyle_factor`) was **removed** — Part 4, item A: the app's own `lifestyle.sync` action already owns this data, so the chatbot would be writing into a table the app can't know it changed. The chatbot can still read this data back (`get_lifestyle_factors`, Part 1.2).

Nothing above is ever written on the same turn it is proposed — the user must confirm in their own next message.

### 2.2 Written automatically, no confirmation step (background job, after the turn is already answered)

Triggered only when a message looks like it states something concrete and personal (a cheap keyword check, not every message), and only for the consent scopes the user has actually granted.

| Table | Columns | Consent required | Notes |
|---|---|---|---|
| `user_memory` | `kind`, `value`, `confidence` | PROFILE | Structured long-term facts: `goal`, `dietary_restriction`, `disliked_exercise`, `preferred_exercise`, `constraint`, `injury`, `schedule`, `equipment`, `motivation`. User-visible and user-deletable (via `recall_memory` / a "forget" action). The only auto-write left — see below for why the other three were removed. |

Three auto-writes that used to be in this section were **removed** (Part 4, items B/C/D), all for the same reason: the app's own `sync` action already owns each of these fields, so a chat-driven write here could go stale on the app's side with no way for the app to know:

- `health_metric` (`recovery`, `strain`, `sleep`, `sleep_hours`, `rhr`, `hrv`, `weight`, `steps`, `spo2`, `respiratory_rate`, `body_fat`, `vo2max`) — conflicted with `sync.metrics[]`, the app's primary, routinely-used path for these.
- `user_profile.pregnancy_status` — conflicted with `sync.profile`.
- `medical_report.allergies`/`conditions`/`medications` — conflicted with `sync.medical`'s accepted field list.

All three are still chatbot-**readable** (Part 1.1, `get_latest_labs`): the extraction job that used to write them now extracts the same facts but only ever acts on preferences (`user_memory`); the metric/medical/pregnancy facts it still parses out of the conversation are simply not written anywhere any more.

`save_lab_biomarkers` and `save_vitals` (2.1) were reviewed under the same principle (Part 4, item E) and **kept unchanged** — the app has no documented screen that actually sends these fields today, so there is no real app-side value for a chat write to go stale against.

### 2.3 Written by the chatbot's own infrastructure (not user health data, but still a write)

| Table | What |
|---|---|
| `conversation_turn` | Every message, both the user's and the assistant's, logged for history/support/audit |
| `conversation_summary` | The rolling long-term summary of the conversation |
| `pending_write` | The staging rows for section 2.1, consumed once confirmed or expiring unused after a short window |

### 2.4 Explicitly NOT written by the chatbot today

- `user_profile.display_name`, `sex`, `height_cm`, `weight_kg`, `date_of_birth`, `age_band`, `goals`, `preferences`, `pregnancy_status` — a user mentioning their height, weight or pregnancy status in chat is **not** saved to these profile columns; `sync.profile` is the app's own path for all of these (Part 3 rows 4/5, Part 4 item C).
- `health_metric` — no metric a user mentions in chat is written here any more; `sync.metrics[]` is the app's own path (Part 4 item B).
- `medical_report.allergies`, `conditions`, `medications` — no longer added to from chat; `sync.medical` is the app's own path (Part 4 item D).
- `user_lifestyle_factor` — no longer written from chat at all (Part 4 item A); `lifestyle.sync` is the app's own, and now only, path.
- `nutrition_day` — the chatbot cannot log a meal.
- `activity_session` — the chatbot cannot log a workout.
- `reminder` — the chatbot cannot create or change a reminder.
- `daily_sleep_summary`, `sleep_session`, `user_sleep_settings`, `habit_logs` — no sleep data can be written via chat.

---

## Part 3 — Proposed additions — **decided and IMPLEMENTED 2026-12-18**

These are parameters that exist in the database today, are already fully built and used by the app's own screens, but the chatbot could not yet read or write when this was first drafted. The table below now also records what was decided for each row. The governing principle applied across all ten: **if the app already has its own sync/write action for a data type, the chatbot does not get write access to it** — a chat-driven write the app has no way of knowing about would leave the app showing a stale value until the user happens to refetch it. See Part 4 for what this principle also means for *existing* chatbot write access.

| # | Table(s) | Parameter(s) | Proposed access | Decision |
|---|---|---|---|---|
| 1 | `daily_sleep_summary`, `sleep_session`, `user_sleep_settings` | Sleep duration, efficiency, stages (deep/REM/light/awake), sleep score, sleep debt/bank, bed/wake time, sleep goal | Read-only | ✅ **Approved as proposed** — read-only. |
| 2 | `health_sample` | Raw steps / resting-heart-rate / HRV samples (not just the daily `heart_rate` average already read) | Read-only | ✅ **Approved as proposed** — read-only. |
| 3 | `user_lifestyle_factor` | Current smoking / alcohol / nutrition-score values | Read-only | ✅ **Approved as proposed** — read-only. This decision also revokes the chatbot's *existing* write access to this table (section 2.1's `save_lifestyle_factor`) — see Part 4, item A. |
| 4 | `user_profile` | `display_name`, `sex`, `height_cm`, `weight_kg`, `date_of_birth` | Write, staged + confirmed | ❌ **Write rejected — read-only instead.** The app's own `sync.profile` action already writes every one of these fields; a chat-driven write here would go stale on the app's side with no way for it to know. No new access needed either way — all five are already chatbot-readable today (Part 1.1). |
| 5 | `user_profile` | `goals`, `preferences` (the profile's own JSON fields) | Write, staged + confirmed | ❌ **Write rejected — read-only instead**, same reasoning as #4 (`sync.profile` already writes these). Already chatbot-readable today (Part 1.1) — no new access needed. |
| 6 | `nutrition_day` | Logging a meal/food the user describes in chat (calories, protein, carbs, fat, etc.) | Write, staged + confirmed | ❌ **Write rejected — read-only instead.** The app's `sync` action is the existing path for nutrition logging. Already chatbot-readable today via `get_nutrition_day` (Part 1.2) — no new access needed. |
| 7 | `activity_session` | Logging a workout the user describes in chat (type, duration, date) | Write, staged + confirmed | ❌ **Write rejected — read-only instead**, same reasoning as #6 (`sync` already logs workouts). Already chatbot-readable today via `list_activities` (Part 1.2) — no new access needed. |
| 8 | `medical_report.labs`, `medical_report.medications` | Reading these back (already writable, not currently read) | Read-only | ✅ **Approved as proposed** — read-only. |
| 9 | `reminder` | Creating/updating/viewing a reminder (dosage, medication, activity, etc.) | Read + write, staged + confirmed for writes | ⏸ **Deferred** — set aside for now, not decided either way. |
| 10 | `bioage_weekly_input` | **Expanded scope:** all 12 stored model inputs (`age`, `gender`, `height_cm`, `weight_kg`, `hrv`, `resting_heart_rate`, `calories_burned`, `activity_type`, `activity_type_raw`, `fitness_level`, `recovery_score`, `day_strain`, `sleep_hours`) plus `calculated_bio_age`, `week_start`, `week_end`, `days_in_window`, `days_with_data` — the full row, for the last 4 stored weeks | Read-only | ✅ **Approved, scope expanded.** Everything in this table is already synced/computed elsewhere — nothing here is ever chat-written, so the whole row is read-only, including the inputs behind a given week's number, not just the result. Only ever answers for a week that has actually been calculated at least once (`calculated_bio_age` is `null` until then); the 12 inputs can still be shown even if `calculated_bio_age` is null, since those are filled independently of whether `biological_age_calculator` has run. |

**Net effect of these decisions:** no new write access was granted anywhere in Part 3 — every write proposal (#4, #5, #6, #7) was declined in favour of read-only, and four of those six needed no new backend work at all, since the equivalent read access already existed (Part 1). Rows #3, #8 and #10 each got a new read-only tool: `get_lifestyle_factors`, `get_latest_labs` (extended), and `get_biological_age_history`, plus `get_sleep_data`/`get_health_samples` for rows #1/#2 — all now live, see Part 1.2.

**Columns deliberately NOT proposed above, and why:** nothing in `admin_user`, `admin_session`, `auth_session`, `password_reset_otp`, `email_change_otp`, `chat_feedback`, or any billing/credential-adjacent table — these are account-security or admin-only data with no legitimate reason for a chat conversation to read or write them, and are out of scope for this request regardless of consent.

---

## Part 4 — Existing write access audited against the same principle — **decided and IMPLEMENTED 2026-12-18**

Part 3's principle — *no chatbot write access where the app already has its own sync/write path* — applies just as much to what the chatbot can **already** write today (Part 2) as it does to new proposals. Below is every current write path, checked against the app's actual `sync`/`lifestyle.sync` field lists (`apps/api/actions.py`'s `sync` handler, `packages/storage/repositories/health.py`'s `MEDICAL_FIELDS`/`PROFILE_FIELDS`), not assumed.

| # | Current write access | Does the app's own sync already cover this? | Decision |
|---|---|---|---|
| A | `save_lifestyle_factor` → `user_lifestyle_factor` (section 2.1) | **Yes, directly** — the app has a dedicated `lifestyle.sync` action for exactly this (smoking/alcohol/nutrition). | ✅ **Removed.** The tool no longer exists; `get_lifestyle_factors` (read-only) replaces it. |
| B | `health_metric` auto-write (section 2.2) — `recovery`, `strain`, `sleep`, `sleep_hours`, `rhr`, `hrv`, `weight`, `steps`, `spo2`, `respiratory_rate`, `body_fat`, `vo2max` | **Yes, directly and heavily** — `sync.metrics[]` is the app's *primary*, routinely-used path for every one of these. | ✅ **Removed.** Read access is unaffected (`get_metrics_for_date` and friends, Part 1.2). |
| C | `user_profile.pregnancy_status` auto-write (section 2.2) | **Yes, directly** — `sync.profile` already accepts `pregnancy_status`. | ✅ **Removed.** Still read automatically every turn (Part 1.1). |
| D | `medical_report.allergies`/`conditions`/`medications` auto-write (section 2.2) | **Yes, at the field-list level** — `sync.medical` technically accepts all three. | ✅ **Removed — read-only kept.** `conditions`/`allergies` stay in the automatic context (1.1); `medications` is now also readable via `get_latest_labs` (1.2). |
| E | `save_vitals` (bmi/systolic/diastolic/hba1c/lipids/labs) and `save_lab_biomarkers` (the 9 PhenoAge biomarkers) — both section 2.1, both write to `medical_report` | **Technically yes** — both sets of fields are in `sync.medical`'s accepted field list. *However*, flutter_api.md documents no actual app-facing write action for these, and the chat path validates more strictly than the generic sync path would. | ✅ **No change — kept as-is.** Both tools still read and write; this was a theoretical, not an active, overlap. |
| — | `user_memory` auto-write (`goal`, `dietary_restriction`, `disliked_exercise`, `preferred_exercise`, `constraint`, `injury`, `schedule`, `equipment`, `motivation`) | **No** — there is no app-side "memory sync" action; this is a chatbot-only concept with nothing to conflict with. | No conflict — left as-is. |

**Also implemented alongside the above:** the chatbot's system prompt (`packages/chains/personal.py::SYSTEM`) now distinguishes two different "I don't have that" situations, so it never implies it checked something it has no tool for at all. When a tool it *did* call returns nothing, it says so and still offers general guidance (unchanged). When something has **no tool to read it at all** — today: `reminder` and the raw habit journal (`habit_logs`) only — it says plainly that it doesn't have access to read that, rather than a flat "you have none."

---

## Appendix — scope note on reference/knowledge-base data

Separately from user data, the chatbot's product-scanning and general-knowledge (FAQ) features already read a large, separate set of tables that are **not personal data at all** — a shared ingredient-safety knowledge base (`chemical`, `chemical_synonym`, `chemical_assertion`, `evidence_document`, `hazard_rule`, etc.) and the FAQ library (`faq_item`, `faq_surface`). These are curated reference data, not tied to any individual user, and are out of scope for this sign-off — they are listed here only so it's clear they were considered and intentionally excluded, not missed.
