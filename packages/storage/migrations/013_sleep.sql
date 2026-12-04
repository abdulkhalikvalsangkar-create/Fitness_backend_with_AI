-- Sleep Intelligence: settings, one row per wake-up date, and the habit journal.

CREATE TABLE IF NOT EXISTS user_sleep_settings (
  user_id              VARCHAR(64)  NOT NULL,
  sleep_goal_mins      INT          NOT NULL DEFAULT 480,
  wake_alarm_time      CHAR(5)      NULL,      -- HH:MM, user's local time
  avg_sleep_efficiency DECIMAL(4,3) NOT NULL DEFAULT 0.900,
  updated_at           DATETIME(3)  NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
  PRIMARY KEY (user_id),
  CONSTRAINT fk_sleep_settings_user FOREIGN KEY (user_id) REFERENCES app_user (user_id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- sleep_date is the morning the user woke up.
CREATE TABLE IF NOT EXISTS daily_sleep_summary (
  user_id           VARCHAR(64)  NOT NULL,
  sleep_date        DATE         NOT NULL,
  time_asleep_mins  INT          NULL,
  time_in_bed_mins  INT          NULL,
  nap_mins          INT          NULL,
  latency_mins      INT          NULL,      -- NULL = device does not track it
  deep_mins         INT          NULL,
  rem_mins          INT          NULL,
  light_mins        INT          NULL,
  awake_mins        INT          NULL,
  bed_time          VARCHAR(32)  NULL,
  wake_time         VARCHAR(32)  NULL,
  synced_score      DECIMAL(5,1) NULL,      -- only if the app sends its own
  sleep_score       DECIMAL(5,1) NULL,
  sleep_bank_mins   INT          NULL,      -- snapshot taken at last sync
  sleep_debt_mins   INT          NULL,
  sleep_needed_mins INT          NULL,
  strain_score      DECIMAL(4,1) NULL,
  updated_at        DATETIME(3)  NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
  PRIMARY KEY (user_id, sleep_date),
  CONSTRAINT fk_sleep_summary_user FOREIGN KEY (user_id) REFERENCES app_user (user_id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS habit_logs (
  user_id     VARCHAR(64) NOT NULL,
  log_date    DATE        NOT NULL,
  habit_key   VARCHAR(48) NOT NULL,
  habit_value TINYINT(1)  NOT NULL,
  source      VARCHAR(8)  NOT NULL,          -- auto | manual
  logged_at   DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
  PRIMARY KEY (user_id, log_date, habit_key),
  CONSTRAINT fk_habit_user FOREIGN KEY (user_id) REFERENCES app_user (user_id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
