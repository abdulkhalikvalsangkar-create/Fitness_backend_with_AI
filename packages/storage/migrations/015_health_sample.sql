-- Raw device readings. Daily values in health_metric are derived from these.

CREATE TABLE IF NOT EXISTS health_sample (
  user_id      VARCHAR(64)   NOT NULL,
  metric       VARCHAR(32)   NOT NULL,   -- steps | heart_rate | resting_heart_rate | hrv
  start_time   VARCHAR(32)   NOT NULL,   -- ISO 8601 with the device's offset
  source       VARCHAR(64)   NOT NULL,
  end_time     VARCHAR(32)   NULL,
  sample_value DECIMAL(12,3) NOT NULL,
  sample_date  DATE          NOT NULL,   -- the device's local date
  PRIMARY KEY (user_id, metric, start_time, source),
  KEY ix_health_sample_day (user_id, sample_date, metric),
  CONSTRAINT fk_health_sample_user FOREIGN KEY (user_id) REFERENCES app_user (user_id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
