-- Biological-age module, layer 2 and 3: lifestyle factors and PhenoAge
-- blood biomarkers. See docs/biological_age_habit_pipeline_plan.md.
--
-- Range/unit enforcement for the 9 biomarker columns below lives in
-- application code (packages/biological_age/biomarker_validator.py), the
-- same way the physiological model's 12 inputs are validated in
-- parameter_validator.py rather than with SQL CHECK constraints — and,
-- concretely, because this migration runner (packages/storage/migrate.py)
-- requires every statement to be safely re-runnable (`ADD COLUMN IF NOT
-- EXISTS`); `ALTER TABLE ... ADD CONSTRAINT` has no such IF-NOT-EXISTS
-- form in MySQL/MariaDB and would break that re-run safety on a second
-- apply. A CHECK constraint is used below only on the brand-new table,
-- where `CREATE TABLE IF NOT EXISTS` is itself safely re-runnable as a
-- whole.
--
-- Column names carry their expected unit (e.g. `_g_per_l`, `_mmol_per_l`)
-- deliberately — the PhenoAge formula's correctness depends on exact
-- units, and baking the unit into the schema removes any ambiguity about
-- what a raw column value means.

ALTER TABLE medical_report
  ADD COLUMN IF NOT EXISTS albumin_g_per_l       DECIMAL(5,2) NULL AFTER labs;
ALTER TABLE medical_report
  ADD COLUMN IF NOT EXISTS creatinine_umol_per_l  DECIMAL(6,2) NULL AFTER albumin_g_per_l;
ALTER TABLE medical_report
  ADD COLUMN IF NOT EXISTS glucose_mmol_per_l     DECIMAL(5,2) NULL AFTER creatinine_umol_per_l;
ALTER TABLE medical_report
  ADD COLUMN IF NOT EXISTS crp_mg_per_dl          DECIMAL(6,3) NULL AFTER glucose_mmol_per_l;
ALTER TABLE medical_report
  ADD COLUMN IF NOT EXISTS lymphocyte_percent     DECIMAL(5,2) NULL AFTER crp_mg_per_dl;
ALTER TABLE medical_report
  ADD COLUMN IF NOT EXISTS mcv_fl                 DECIMAL(5,2) NULL AFTER lymphocyte_percent;
ALTER TABLE medical_report
  ADD COLUMN IF NOT EXISTS rdw_percent            DECIMAL(5,2) NULL AFTER mcv_fl;
ALTER TABLE medical_report
  ADD COLUMN IF NOT EXISTS alp_u_per_l            DECIMAL(6,2) NULL AFTER rdw_percent;
ALTER TABLE medical_report
  ADD COLUMN IF NOT EXISTS wbc_k_per_ul           DECIMAL(5,2) NULL AFTER alp_u_per_l;

-- Lifestyle factors: exactly 3 known factors (smoking | alcohol |
-- nutrition) — not a catalog, see the plan doc's Section 2.2 for why.
-- One row per (user, factor); whichever source (form or chat) writes last
-- simply overwrites it, which is the entire conflict-resolution rule.
CREATE TABLE IF NOT EXISTS user_lifestyle_factor (
  user_id     VARCHAR(64) NOT NULL,
  factor      VARCHAR(16) NOT NULL,
  payload     JSON        NOT NULL,
  source      VARCHAR(16) NOT NULL,
  confidence  DECIMAL(4,3) NOT NULL DEFAULT 1.000,
  updated_at  DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3) ON UPDATE CURRENT_TIMESTAMP(3),
  PRIMARY KEY (user_id, factor),
  CONSTRAINT chk_lifestyle_factor CHECK (factor IN ('smoking', 'alcohol', 'nutrition')),
  CONSTRAINT fk_lifestyle_user FOREIGN KEY (user_id) REFERENCES app_user (user_id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
