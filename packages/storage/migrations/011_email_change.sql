-- One-time-code email change for a signed-in email/password user.
--
-- At most one pending change per user. The new address is stored only as a
-- SHA-256 (the confirm call sends it again, and the code is bound to it), and
-- only a keyed hash of the code is kept. Throttling columns mirror
-- password_reset_otp so both flows share the same limits.
CREATE TABLE IF NOT EXISTS email_change_otp (
  user_id           VARCHAR(64) NOT NULL,
  new_email_hash    CHAR(64)    NOT NULL,
  otp_hash          CHAR(64)    NOT NULL,
  expires_at        DATETIME(3) NOT NULL,
  attempts          INT         NOT NULL DEFAULT 0,
  sends_in_window   INT         NOT NULL DEFAULT 1,
  window_started_at DATETIME(3) NOT NULL,
  last_sent_at      DATETIME(3) NOT NULL,
  created_at        DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
  PRIMARY KEY (user_id),
  KEY ix_email_change_expiry (expires_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
