-- Human-confirmation staging for chat-driven writes (lab biomarkers,
-- lifestyle factors). Neither writes directly from a single tool call any
-- more: the model stages a proposed write here, must ask the user to
-- confirm in plain text, and only on an explicit yes calls
-- confirm_pending_write with this row's token. See
-- packages/storage/repositories/pending_write.py and
-- packages/tools/health_tools.py.

CREATE TABLE IF NOT EXISTS pending_write (
  token       CHAR(32)     NOT NULL,
  user_id     VARCHAR(64)  NOT NULL,
  session_id  VARCHAR(64)  NOT NULL,
  tool_name   VARCHAR(64)  NOT NULL,
  payload     JSON         NOT NULL,
  summary     VARCHAR(512) NOT NULL,
  created_at  DATETIME(3)  NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
  expires_at  DATETIME(3)  NOT NULL,
  consumed    TINYINT(1)   NOT NULL DEFAULT 0,
  PRIMARY KEY (token),
  KEY ix_pending_user (user_id, session_id, consumed),
  CONSTRAINT fk_pending_user FOREIGN KEY (user_id) REFERENCES app_user (user_id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
