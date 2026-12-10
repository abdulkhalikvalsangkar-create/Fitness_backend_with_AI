# Biological-age module: three-layer architecture — implementation plan (v2)

Status: design-only, nothing implemented yet. **This replaces the v1 plan**
that lived in this same file (a 200-1,000-habit catalog scored by
hazard-ratio math). That design was abandoned after two rounds of research
(documented below) showed it didn't scale; this version reflects what was
actually decided. Written against the code as it exists on `main`,
2026-12-10.

---

## 0. Resource-readiness check — is everything needed now in hand?

Going layer by layer, with what changed since v1:

**1. Physiological layer — complete, already in production, unchanged.**
The existing 12-parameter missing-aware Linear Regression model
(`packages/biological_age/`). Nothing about this plan touches it.

**2. Lifestyle layer — rescoped from 200-1,000 habits down to 3 factors,
logic now confirmed from a real precedent.** The original plan tried to
source hazard ratios for hundreds of self-reported habits. That was
abandoned for two confirmed reasons:
- IHME/GBD (the one source broad enough to cover dozens of risk factors at
  once) requires portal registration with no accessible sign-up path found
  — not usable as a bulk source.
- PubMed-sourced hazard ratios only scale to ~20-30 well-studied habits
  before the literature thins out (verified directly — see
  `docs/hazard_ratio_source_verification.md` — Carter 2015, GBD 2018
  Alcohol, Arem 2015, Cappuccio 2010 were fetched and checked against their
  live abstracts).

Decision: match Bevel's own public mechanics instead of inventing a bigger
system. Verified by fetching `bevel.health/blog/lifestyle-age-factors`
directly — Bevel's own "Lifestyle" group has **exactly 3 self-reported
factors**: Smoking, Alcohol, Nutrition Score. No hazard-ratio math; a plain
**threshold → scaling → decay** model (quoted, not paraphrased):
- *Smoking:* "Never smoked or effects fully reversed → zero years added.
  Currently smoking or vaping → adds years based on duration, intensity,
  and frequency. Quit → years added will decay over time."
- *Alcohol:* "assessed based on average drinks per week... 2 drinks/week
  for women, 4 for men → no years added. Exceeding threshold → adds
  years."
- *Nutrition:* a 0-100 score; "50 or above → subtracts years. Below 50 →
  adds years."

This is **resource-complete for our purposes**: the exact published
years-per-level slopes aren't public (Bevel doesn't disclose them either),
but that's a calibration we set ourselves, same as Bevel does — not a
missing external resource. The *structure* of the logic is what needed
confirming, and it has been.

**3. Biomarker layer — complete, fully verified against the primary
source, no gaps remain.** The 9 biomarkers the user listed (Albumin,
Creatinine, Glucose, hs-CRP, Lymphocytes, MCV, RDW, ALP, WBC Count) are
exactly Levine et al.'s 2018 "PhenoAge" set. The full formula — including
the intercept, gamma, and final-conversion constant that were missing from
every secondary source checked earlier — is now confirmed directly from
`docs/aging-10-101414-s001.pdf` (the paper's own Supplementary Methods,
p.1-2, and Supplementary Table S1, p.10 — downloaded and read in full this
session):

```
xb = -19.9067
     + (-0.0336 × Albumin[g/L])
     + ( 0.0095 × Creatinine[µmol/L])
     + ( 0.1953 × Glucose[mmol/L])
     + ( 0.0954 × ln(CRP[mg/dL]))
     + (-0.0120 × Lymphocyte%[%])
     + ( 0.0268 × MCV[fL])
     + ( 0.3306 × RDW[%])
     + ( 0.0019 × ALP[U/L])
     + ( 0.0554 × WBC[1000 cells/µL])
     + ( 0.0804 × Age[years])

MortalityScore = 1 - exp( -exp(xb) × (exp(120 × γ) - 1) / γ )     γ = 0.0076927

PhenoAge = 141.50225 + ln(-0.00553 × ln(1 - MortalityScore)) / 0.090165
```

Every coefficient and unit is cross-checked against the paper's own
Table 1 (main text, fetched and quoted earlier) and Table S1 (this PDF) —
identical in both, including the easy-to-mistype ALP coefficient (0.0019).

**Conclusion: yes — all three layers now have everything needed to
implement them. Nothing is missing. Proceeding to the build plan.**

---

## 1. Final architecture — three independent, missing-aware layers

```
Physiological (existing model)  -> an absolute biological age (unchanged)
Lifestyle (3 factors)           -> a ± years delta, capped
Biomarkers (up to 9 markers)    -> PhenoAge - chronological_age = a ± years delta, capped,
                                    only computed if enough markers are present

final_biological_age = physiological_model_output + lifestyle_delta + biomarker_delta
                        clipped to [1, 120]   (same clip the model already applies)
```

The biomarker layer produces an *absolute age* (PhenoAge), not a delta
directly — so, exactly like the existing
`biological_age_advance = predicted_biological_age - chronological_age`
field already does for the physiological model, the biomarker layer's
*contribution* is `PhenoAge - chronological_age`. This keeps all three
layers expressed in the same unit (years, relative to chronological age)
before they're summed.

Both deltas populate the response's existing `adjustments: []` field
(already reserved, never used until now — `biological_age_calculator.py:291`)
as separate entries, so the app can show "lifestyle: +1.8y, biomarkers:
-0.6y" without the response contract changing shape.

Missing-aware by design at every layer:
- Physiological: already handles any subset of its 12 features (unchanged).
- Lifestyle: any of the 3 factors can be absent; absent = 0 contribution.
- Biomarkers: computed only if a minimum count of the 9 are present (e.g.
  at least 5 of 9 — mirrors the physiological model's own "at least 1
  non-age feature" floor in `_predict()`); otherwise skipped entirely,
  same as the physiological layer's `can_predict: false` path but silent
  here (the physiological result still returns normally — biomarkers are
  a bonus layer, never a blocker).

---

## 2. Database changes

### 2.1 Biomarkers — 9 new named columns on `medical_report` (your decision)

Rather than the schemaless `labs` JSON column (which has no enforced key
names today — confirmed by reading `health.py`'s `MEDICAL_JSON_FIELDS`),
add 9 explicit columns, **with the unit baked into the column name** —
given how much the PhenoAge formula's correctness depends on exact units
(confirmed the hard way, chasing conflicting secondary sources earlier),
putting the unit in the schema itself removes that ambiguity permanently:

```sql
-- packages/storage/migrations/016_phenoage_biomarkers.sql
ALTER TABLE medical_report
  ADD COLUMN IF NOT EXISTS albumin_g_per_l      DECIMAL(5,2) NULL AFTER labs,
  ADD COLUMN IF NOT EXISTS creatinine_umol_per_l DECIMAL(6,2) NULL AFTER albumin_g_per_l,
  ADD COLUMN IF NOT EXISTS glucose_mmol_per_l    DECIMAL(5,2) NULL AFTER creatinine_umol_per_l,
  ADD COLUMN IF NOT EXISTS crp_mg_per_dl         DECIMAL(6,3) NULL AFTER glucose_mmol_per_l,
  ADD COLUMN IF NOT EXISTS lymphocyte_percent    DECIMAL(5,2) NULL AFTER crp_mg_per_dl,
  ADD COLUMN IF NOT EXISTS mcv_fl                DECIMAL(5,2) NULL AFTER lymphocyte_percent,
  ADD COLUMN IF NOT EXISTS rdw_percent           DECIMAL(5,2) NULL AFTER mcv_fl,
  ADD COLUMN IF NOT EXISTS alp_u_per_l           DECIMAL(6,2) NULL AFTER rdw_percent,
  ADD COLUMN IF NOT EXISTS wbc_k_per_ul          DECIMAL(5,2) NULL AFTER alp_u_per_l;
```

Plausibility guardrails for each (same spirit as `parameter_validator.py`'s
`NUMERIC_RANGES` — wide clinically-plausible bounds meant to catch garbled
OCR, not to flag "abnormal but real" values):

| Column | Plausible range |
|---|---|
| `albumin_g_per_l` | 10 - 70 |
| `creatinine_umol_per_l` | 10 - 1500 |
| `glucose_mmol_per_l` | 1 - 40 |
| `crp_mg_per_dl` | 0 - 50 |
| `lymphocyte_percent` | 0 - 100 |
| `mcv_fl` | 40 - 150 |
| `rdw_percent` | 5 - 30 |
| `alp_u_per_l` | 5 - 1000 |
| `wbc_k_per_ul` | 0.1 - 100 |

### 2.2 Lifestyle — one small table, not a catalog

Only 3 factors exist now (not 200-1,000), so the earlier `habit_catalog` /
`user_habit_value` two-table design is unnecessary complexity. One flat
table is enough:

```sql
-- same migration file, 016_phenoage_biomarkers.sql (or a second,
-- 017_lifestyle_factors.sql, if migrations should stay one-concern-each)
CREATE TABLE IF NOT EXISTS user_lifestyle_factor (
  user_id     VARCHAR(64) NOT NULL,
  factor      VARCHAR(16) NOT NULL,   -- 'smoking' | 'alcohol' | 'nutrition'
  payload     JSON        NOT NULL,   -- shape depends on factor, see below
  source      VARCHAR(16) NOT NULL,   -- 'form' | 'chat'
  confidence  DECIMAL(4,3) NOT NULL DEFAULT 1.000,
  updated_at  DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3) ON UPDATE CURRENT_TIMESTAMP(3),
  PRIMARY KEY (user_id, factor),
  CONSTRAINT fk_lifestyle_user FOREIGN KEY (user_id) REFERENCES app_user (user_id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
```

`payload` shape per factor (JSON is fine here — only 3 known, fixed
shapes, not an open-ended catalog):
- `smoking`: `{"years_active": 5, "intensity_per_day": 10, "years_since_quit": 0}`
- `alcohol`: `{"avg_drinks_per_week": 6}`
- `nutrition`: `{"score": 42}`

Same upsert-on-primary-key pattern as `user_memory`'s `remember()` —
whichever source (form or chat) writes last simply overwrites the one row
per `(user_id, factor)`.

---

## 3. Write path — a hardcoded, parameterized tool, not LLM-generated SQL

Per your decision: the chatbot never writes or assembles SQL itself. Two
new tools are added to `packages/tools/health_tools.py`'s existing
tool-call list (same mechanism as `recall_memory` today), each backed by
plain Python that runs a parameterized query — the LLM only ever supplies
named arguments, never query text:

- **`save_lab_biomarkers(albumin_g_per_l=None, creatinine_umol_per_l=None, ...)`**
  — any subset of the 9 fields, each validated against the ranges in 2.1
  before being written into `medical_report`'s new columns for the
  current (or extracted) `report_date`, via `health.save_medical(...)`
  (already exists, already does the upsert — no change needed there).
- **`save_lifestyle_factor(factor, **fields)`** — validates `factor` is
  one of the 3 known values and `fields` matches that factor's expected
  shape, then upserts into `user_lifestyle_factor` via
  `ON DUPLICATE KEY UPDATE`, `source='chat'`.

Both tools are called by the LLM only after it has already read the OCR'd
report text as chat context (the existing upload → OCR → extracted-text
pipeline in `apps/api/actions.py:286-301` needs no change) — the NLP
extraction happens in the model's own reasoning, the *write* happens
through these two validated, parameterized functions.

---

## 4. Computation pipeline — two new enrichment steps

Same insertion point and same best-effort philosophy as
`_stored_bio_features` already uses in `handle_biological_age_calculator`
(`apps/api/actions.py:1219`) — each step is wrapped in its own try/except
so a bug in either new layer can never turn a working bio-age response
into a 500:

```
result = calculate_biological_age_from_features(...)        # unchanged, existing

try:
    lifestyle = LifestyleRepository(session).active_factors(user_id)
    lifestyle_delta = compute_lifestyle_delta(lifestyle)      # pure function, Section 5
    result["adjustments"].append({"layer": "lifestyle", "years": lifestyle_delta})
except Exception:
    logger.warning(..., exc_info=True)                        # absent, not fatal

try:
    markers = HealthRepository(session, user_id).latest_biomarkers()
    phenoage = compute_phenoage(markers, chronological_age)    # pure function, None if <5 of 9 present
    if phenoage is not None:
        biomarker_delta = round(phenoage - chronological_age, 2)
        result["adjustments"].append({"layer": "biomarkers", "years": biomarker_delta, "phenoage": phenoage})
except Exception:
    logger.warning(..., exc_info=True)

result["predicted_biological_age"] = clip(1, 120, result["predicted_biological_age"] + sum(a["years"] for a in result["adjustments"]))
result["biological_age_advance"] = round(result["predicted_biological_age"] - result["chronological_age"], 2)
```

---

## 5. Step-by-step build order

1. **Migration** `016_phenoage_biomarkers.sql` — the 9 `medical_report`
   columns (2.1) + the `user_lifestyle_factor` table (2.2).
2. **`compute_phenoage(markers: dict, chronological_age: float) -> Optional[float]`**
   — pure function in `packages/biological_age/`, implementing the exact
   verified formula from Section 0.3. Returns `None` if fewer than 5 of
   the 9 markers are present. No DB/network access — unit-testable with
   fixed inputs.
3. **`compute_lifestyle_delta(factors: dict) -> float`** — pure function
   implementing the threshold → scale → decay rule for all 3 factors, with
   the slope constants clearly marked in code comments as *our own
   calibration, not independently published* (same honesty standard as
   the rest of this module).
4. **Repository methods** — extend `HealthRepository` with
   `latest_biomarkers()`, add a new `LifestyleRepository` with
   `active_factors(user_id)` / `set_factor(user_id, factor, payload, source, confidence)`,
   following `conversation.py`'s existing upsert style.
5. **Two new chat tools** (Section 3) in `health_tools.py` — validated,
   parameterized, never raw SQL.
6. **Wire both enrichment steps** into
   `handle_biological_age_calculator` (Section 4), guarded exactly like
   `_stored_bio_features` already is.
7. **Tests** — `compute_phenoage()`: full-9-markers case, partial case
   (≥5), insufficient case (<5 → `None`), known-value sanity check built
   by hand against the formula. `compute_lifestyle_delta()`: below/above
   threshold for each factor, smoking decay over time. Integration test:
   output is byte-for-byte unchanged when a user has no rows in either new
   table/columns (the explicit backward-compatibility guarantee carried
   over from v1 of this plan).

---

## 6. Explicit non-goals / open calibration items

- The lifestyle layer's exact years-per-level slopes (how fast smoking
  intensity, alcohol-over-threshold, or a low nutrition score scale into
  years) are **not** independently published — Bevel doesn't disclose
  theirs either. These are ours to set deliberately and document as a
  product/clinical judgment call, not to present as evidence-based the way
  the PhenoAge formula is.
- PhenoAge (Levine 2018) was validated for mortality prediction in an
  older general-population NHANES cohort. Applying it to a general fitness
  app's user base carries the same "plausible heuristic, not a medical
  diagnosis" caveat this module already discloses elsewhere
  (`packages/biological_age/README.md`'s own provenance section).
- No change to the physiological model or its 12 features — both new
  layers are strictly additive, never retrain the existing model.
