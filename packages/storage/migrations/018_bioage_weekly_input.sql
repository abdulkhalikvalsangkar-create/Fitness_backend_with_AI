-- Weekly inputs for the biological-age model: one row per user per calendar
-- week (Monday to Sunday), holding the model's 12 features on ONE scale: the
-- average per day over the week. See docs/biological_age_weekly_inputs.md.

ALTER TABLE user_profile
  ADD COLUMN IF NOT EXISTS fitness_level VARCHAR(16) NULL AFTER weight_kg;

CREATE TABLE IF NOT EXISTS bioage_weekly_input (
  user_id             VARCHAR(64)   NOT NULL,
  week_start          DATE          NOT NULL,   -- the Monday
  week_end            DATE          NOT NULL,   -- the Sunday, or today for the running week
  days_in_window      TINYINT       NOT NULL,   -- days of the week that have happened, 1-7
  age                 SMALLINT      NULL,       -- whole years on week_end, from date of birth
  gender              VARCHAR(16)   NULL,       -- Male | Female
  height_cm           DECIMAL(5,1)  NULL,
  weight_kg           DECIMAL(5,1)  NULL,       -- latest weight on or before week_end
  hrv                 DECIMAL(6,2)  NULL,       -- ms, mean of the daily values
  resting_heart_rate  DECIMAL(5,1)  NULL,       -- bpm, mean of the daily values
  calories_burned     DECIMAL(9,1)  NULL,       -- kcal per day, mean of days with a logged workout
  activity_type       VARCHAR(32)   NULL,       -- model category of the week's main workout type
  activity_type_raw   VARCHAR(64)   NULL,       -- what the app / device called it
  fitness_level       VARCHAR(16)   NULL,       -- Beginner | Intermediate | Advanced | Elite
  recovery_score      DECIMAL(5,1)  NULL,       -- 0-100, mean of the daily scores
  day_strain          DECIMAL(4,1)  NULL,       -- 0-21, mean of the daily scores
  sleep_hours         DECIMAL(4,2)  NULL,       -- hours, mean of the daily values
  days_with_data      JSON          NULL,       -- {"hrv": 3, "sleep_hours": 7, ...} days behind each average
  updated_at          DATETIME(3)   NOT NULL DEFAULT CURRENT_TIMESTAMP(3) ON UPDATE CURRENT_TIMESTAMP(3),
  PRIMARY KEY (user_id, week_start),
  KEY ix_bioage_weekly_week (week_start),
  CONSTRAINT fk_bioage_weekly_user FOREIGN KEY (user_id) REFERENCES app_user (user_id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
