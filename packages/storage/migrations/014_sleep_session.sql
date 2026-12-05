-- Sleep sessions exactly as the device recorded them; daily numbers derive from these.

CREATE TABLE IF NOT EXISTS sleep_session (
  user_id     VARCHAR(64) NOT NULL,
  start_time  VARCHAR(32) NOT NULL,   -- ISO 8601 with the device's offset
  end_time    VARCHAR(32) NOT NULL,
  sleep_date  DATE        NOT NULL,   -- day this session counts towards
  source      VARCHAR(64) NULL,
  stages_json MEDIUMTEXT  NOT NULL,   -- [{"stage","start","end"}]
  updated_at  DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
  PRIMARY KEY (user_id, start_time),
  KEY ix_sleep_session_day (user_id, sleep_date),
  CONSTRAINT fk_sleep_session_user FOREIGN KEY (user_id) REFERENCES app_user (user_id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
